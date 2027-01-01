# System Architecture — JARVIS AI

> Canonical specification: [BLUEPRINT.md](BLUEPRINT.md) (Version 2.1) | Decisions: [ARCHITECTURE_DECISIONS.md](ARCHITECTURE_DECISIONS.md)

## 1. High-Level Control Flow

```mermaid
flowchart TD
    User["User (CLI / Next.js Dashboard, M10)"] -->|"Task + Allowed Scope"| Orch["Custom Task Orchestrator"]
    Orch -->|"Capture Task-Scoped Context (M3)"| Perc["Screen Perception (mss)"]
    Perc -->|"Scoped Image + Task Prompt"| Model["Gemini Adapter (google-genai, M2)"]
    Model -->|"Raw Candidate Output"| Schema["Pydantic ActionProposal Validation"]
    Schema -->|"Validated Proposal"| Perm["Permission Engine & Human Approval (M4)"]
    Perm -->|"Denied / Timeout / Emergency Stop"| Audit["Redacted Audit Log (SQLite, M8)"]
    Perm -->|"Explicitly Approved"| Exec["Approved Desktop Executor (M5: noop/wait/focus_app only; PyAutoGUI future target)"]
    Exec -->|"Outcome Observation"| Audit
    Audit -->|"Status / Completion / Failure"| Orch
```

> **Current M5–M10 Execution Boundary**: `PyAutoGUI` is a future blueprint target and is **not** installed or active in Milestones 5–10. Real mouse clicks and keyboard typing remain hard-disabled (`REAL_INPUT_ACTIONS_ENABLED = False`), only `noop`, `wait`, and `focus_app` can reach `MacOSDesktopExecutor`, and no autonomous desktop execution is enabled.

## 2. Architectural Invariants

1. **Custom Single-Agent Loop (`ADR-002`, `ADR-006`)**: A deterministic Python loop coordinates each step (`observe → propose → validate → approve → act → verify`). There is no external agent SDK or implicit auto-tool-execution.
2. **Mandatory Validation & Approval Gates (`ADR-002`, `ADR-004`)**: Every candidate action must pass Pydantic schema validation, policy verification, and human approval before reaching the executor. Automated `pytest` tests verify that no code path bypasses these checks. Independent permission enforcement reduces prompt-injection risk from untrusted screen content.
3. **Milestone Gating (`ADR-005`)**:
   * `M1` implements configuration validation, core schemas, and a **mocked approval gate and mocked executor for testing only**.
   * `M4` implements the full default-deny permission engine.
   * `M5` introduces the target-bound desktop executor (`noop`, `wait`, `focus_app` only) and native read-only macOS target-state verifier **only after `M4` passes**; real mouse/keyboard input automation (`PyAutoGUI`) remains a future blueprint target and is not installed or enabled in `M5`.
4. **Local-First, Not Fully Offline (`ADR-007`)**: Configuration, state, and redacted audit logs remain on the local macOS filesystem (`SQLite`). Outbound network communication is restricted to Gemini API requests, and screen images transmitted to Gemini are limited strictly to the visual context required for the task.
5. **Screen Perception Consent, Dimensions & Retention (`ADR-003`)**:
   * **Explicit user consent** (macOS Screen Recording OS permission plus explicit user task/session consent) is mandatory before capturing screen content.
   * `DisplayMetadata` explicitly records logical macOS point dimensions (`logical_width`/`logical_height`), native captured pixel dimensions (`original_pixel_width`/`original_pixel_height`), and final encoded pixel dimensions (`encoded_pixel_width`/`encoded_pixel_height`, `was_resized`) so downscaled images never corrupt Retina coordinate scaling.
   * Expired local `.screenshot.*` files are purged automatically on application startup (`cleanup_expired_screenshots_on_startup` / `MssScreenCapturer.__init__`) as well as on optional local persistence.
6. **Desktop Execution Binding, `focus_app` Semantics & Residual Timing Risks (`M5`)**:
   * **Hard Capability Lock**: `REAL_INPUT_ACTIONS_ENABLED = False` in `backend/jarvis/executor/base.py` ensures real `click` and `type_text` cannot be unlocked via `.env`, `JarvisSettings`, or agent-generated arguments; enabling them requires separate human authorization in a future milestone.
   * **Stable Target Identity**: Approvals for desktop execution bind to `TargetStateSnapshot` (`app_name`, `bundle_id`, `pid`, `window_id`, `window_title`, `screen_state_hash`). Any drift or verification error aborts fail-closed and invalidates the approval.
   * **`focus_app` Semantics**: Source state is revalidated pre-activation, destination `target_app` must match `RealDesktopAuthorization.authorized_app`, and frontmost destination `(app_name, bundle_id, pid)` is verified post-activation; unexpected focus changes record `ABORTED_UNEXPECTED_FOCUS` (`partial=True`, `auto_retry_allowed=False`) and invalidate approval.
   * **Consent & macOS Screen Recording Preflight (`Phase 5B`)**: `MacOSTargetStateVerifier.observe_target_state()` enforces a mandatory callable `require_local_consent(task_id)` gate **before** OS preflight, JXA window probing, and capture (with `ConsentedScreenCapturer.capture()` re-checking `LOCAL_SCREEN_CAPTURE` and emergency stop immediately before pixel capture). Before probing or capturing, the verifier also executes a read-only CoreGraphics `CGPreflightScreenCaptureAccess()` check (`argtypes = []`, `restype = ctypes.c_bool`, never prompting macOS) with strict boolean enforcement (`type(granted) is bool` and `granted is True`), failing closed with `TargetVerificationError` on `False`, non-boolean values, or unavailable CoreGraphics libraries/symbols.
   * **Capture Geometry & Observed Scale Validation (`Phase 5B`)**: In-memory target captures (`persist=False`, `frame.saved_path is None`) reject monitor mismatches, logical-dimension mismatches, `was_resized=True`, `encoded != original`, non-uniform x/y scaling, and invalid intermediate scales. Only exact `1.0x` logical pixel dimensions or native Retina backing resolution (`display.scale_factor ± 1px`) are accepted, and `last_observed_capture_scale` is derived directly from captured original pixel dimensions divided by logical region dimensions (never copied from the display backing scale).
   * **Dock Provenance (`Phase 5B`)**: `DockState` distinguishes explicit preferences (`explicit`), genuinely absent preferences (`unset`, where macOS defaults `autohide=False`, `magnification=False`, and `orientation="bottom"` are accepted only when corroborated by a matching non-menu-bar Dock inset), and `invalid`/`unreadable` states (which always fail closed).
   * **Residual TOCTOU & CoreGraphics Visibility Limits**: A brief OS-level race window remains between pre-execution revalidation and macOS processing an activation or future input event, and `MacOSTargetStateVerifier`'s bracketed metadata capture (`Query #1 -> In-Memory Capture -> Query #2`, including `DockState` consistency) is a **consistency check, not an atomic OS guarantee** (a transient ABA flicker between queries cannot be ruled out by user-space polling). Even with `DockState` and `visible_frame` containment, CoreGraphics metadata cannot establish per-pixel opacity/hit-test masks, compositor/Accessibility visual overlays (Zoom, VoiceOver, dimming), or intra-window popovers/menus rendered inside the same `window_id`. JARVIS mitigates these risks via hard-disabled `click`/`type_text` in M5, strict single-window / overlay / multi-display / Retina validation, post-activation destination bundle verification, append-only session-shared approval consumption, zero automatic retries, and fail-closed rejection whenever target identity or Dock state is uncertain.
7. **Deterministic Single-Agent Execution Loop & Sanitized Contracts (`M6`)**:
   * **Architecture & Lifecycle**: `ExecutionLoopOrchestrator` (`backend/jarvis/orchestrator/loop.py`) coordinates one human-supervised task per run through `PRE_STEP → OBSERVE → PROPOSE → VALIDATE → APPROVE → ACT → VERIFY → TERMINATE`, serialized by a non-blocking per-instance lock and process-wide active `(session_id, task_id)` registry. `ActionType.COMPLETE` is strictly a control-flow transition (policy-validated, human-approved, consumed once in `SessionApprovalLedger`, freshly verified against `pre_snapshot`, and stop-checked) and never invokes `MacOSDesktopExecutor`.
   * **Target-Bound Approval & Observation Invariants**: `TerminalApprovalGate.request_approval(..., target_snapshot=pre_snapshot)` binds the full `TargetStateSnapshot` onto `ApprovalDecision` (backwards-compatible with M4 callers). Normal desktop actions (`noop`, `wait`, `focus_app`) perform 3 target observations (`OBSERVE`, executor live pre-`ACT` revalidation, post-`ACT` `VERIFY`); `COMPLETE` performs 2 observations (`OBSERVE`, post-`COMPLETE` `VERIFY`) and 0 executor calls.
   * **Bounded Model Workers & Retry Capability Validation**: Model calls run under a process-wide reservation cap (`MAX_OUTSTANDING_MODEL_WORKERS = 2`) with atomic reservation, exact-once release (including rollback on thread-factory or `worker.start()` failure), worker-`finally` cleanup, and per-call `cancelled` discard of late results (without claiming forced OS socket cancellation of synchronous SDK calls). `ExecutionLoopOrchestrator` defaults to `max_model_retries = 0` and validates provider retry capability via cycle-safe `_get_provider_max_retries()` (using `GeminiModelProvider.max_retries`), rejecting unknown, invalid, or overlapping retry configurations when `max_model_retries > 0`.
   * **Precedence, Limits & Timing**: Strict terminal precedence is enforced at pre-step, model polling, and stage boundaries: `EMERGENCY_STOP` → `TASK_TIMEOUT` → `MODEL_WORKER_SATURATED` → `MODEL_TIMEOUT` → `RATE_LIMIT_EXCEEDED` → `MAX_STEPS_REACHED`. `max_steps` rejects booleans, non-integers, and values `< 1` and clamps positive integers to `settings.jarvis_max_steps`. Durations and deadlines use monotonic time (`time.monotonic()`); audit timestamps use UTC.
   * **Sanitized Audit Records & Privacy**: Returned `TaskRunResult`, `LoopStepRecord`, and `LoopAuditEvent` (`backend/jarvis/orchestrator/models.py`, all `extra="forbid"`, `frozen=True`) retain only allowlisted sanitized summaries (`SanitizedTargetSummary`, `SanitizedProposalSummary`, `SanitizedApprovalSummary`, `SanitizedExecutionSummary`) with 12-character hash/fingerprint prefixes and sanitized parameter keys only (never raw parameter values, full 64-character hashes, raw proposals/snapshots/decisions, or raw pixels). Configured `SensitiveDataRedactor.from_settings(settings)` plus default pattern-redaction validators scrub secrets across all free-text fields and exceptions. `ProposalRequest.visual_context` remains `None` by default (`SEND_VISUAL_TO_GEMINI` stays separately consent-gated).
   * **Current Verification Baseline**: `162 passed` automated mocked `pytest` tests at M6 closure (`2587617`).
8. **Bounded Multi-Step Planning — Level 2 Explicit Opt-In (`M7`)**:
   * **Level 1 Default & Explicit Level 2 Opt-In**: Level 1 (`ExecutionLoopOrchestrator`, `jarvis_autonomy_level = 1`) remains the mandatory default. Level 2 (`BoundedPlanOrchestrator` in `backend/jarvis/orchestrator/runner.py`) requires an explicit, human-constructed `BoundedPlanOptIn(explicit_level2_opt_in=True)` with strict integer `max_plan_steps` bound to `(session_id, task_id)`.
   * **Provider-Neutral Plan Contracts & Whole-Plan Validation**: `backend/jarvis/planning/models.py` defines immutable, UTC-aware contracts (`ActionPlan`, `PlanRequest`, `PlanProposalResult`, `PlanProvider` protocol, `PlanApprovalDecision`, `SanitizedPlanSummary`, `PlanRunResult`). `ActionPlan.plan_fingerprint()` hashes `plan_id`, `task_id`, user-visible `summary`, and every step's `(step_number, proposal_id, proposal_fingerprint, rationale)`. `PlanValidator` (`backend/jarvis/planning/validator.py`) validates the entire plan before approval (rejecting oversized plans with `PLAN_STEP_LIMIT_EXCEEDED`, running `PermissionEngine` on every step, hard-blocking `click`/`type_text`, and enforcing `RealDesktopAuthorization`).
   * **Upfront Human Approval & Atomic Single-Use Consumption**: `TerminalApprovalGate.request_plan_approval()` requires explicit `'yes'` confirmation, displays redacted plan and target summaries, and binds `PlanApprovalDecision` to all 6 identity/fingerprint/snapshot fields. `SessionApprovalLedger.try_consume_plan()` and `invalidate_plan()` enforce `isinstance(..., PlanApprovalDecision)` and atomic process-wide in-memory consumption before Step 1 (non-persistent across process restarts; SQLite persistence is deferred to `M8`). Per-step derived approvals inherit the original `plan_decision.expires_at` verbatim without extension.
   * **Target Verification, `COMPLETE` & Fail-Closed Execution**: Every step verifies exact target continuity before acting (`pre_snapshot.identity_tuple() == expected_prev_snapshot.identity_tuple()`) and fresh `VERIFY` afterward. `FOCUS_APP` requires structured `DesktopExecutionResult.verified_destination` matching `(authorized_app, authorized_bundle_id)` and exact `(app_name, bundle_id, pid, window_id)` post-execution match (rejecting unauthorized windows or process restarts). An optional trailing `COMPLETE` counts toward the action budget and never invokes `MacOSDesktopExecutor`. Emergency stop, expiry, verification failure, or unexpected in-step exceptions fail closed with sanitized `PlanRunResult` records and **zero automatic retries, zero partial-plan resumption, and zero silent replanning**.
   * **Shared Concurrency & Privacy**: `BoundedPlanOrchestrator` shares the process-wide `MAX_OUTSTANDING_MODEL_WORKERS = 2` worker cap, `_ACTIVE_TASK_KEYS` concurrency guard, and fail-closed `_get_provider_max_retries()` validation with `ExecutionLoopOrchestrator`. `PlanRequest.visual_context` remains `None` (`SEND_VISUAL_TO_GEMINI` stays separately consent-gated), and all audit/result text passes through `SensitiveDataRedactor.from_settings(settings)` plus default pattern validators.
   * **Current Limitations & Verification Baseline (`179 passed`)**: `REAL_INPUT_ACTIONS_ENABLED = False`, no real desktop input execution, no concrete Gemini plan adapter (provider-neutral `PlanProvider` + mocked tests only), and zero live API calls introduced by M7.
9. **Local-First SQLite Audit Memory & Opt-In Orchestrator Persistence (`M8`)**:
   * **SQLite Audit Storage & Filesystem Privacy**: `backend/jarvis/storage/` provides the `@runtime_checkable` `AuditStore` protocol (`base.py`), immutable UTC-aware query/purge models (`models.py`), and `SQLiteMemoryStore` (`sqlite.py`) backed by local SQLite (`WAL`, `PRAGMA foreign_keys = ON`, `auto_vacuum = INCREMENTAL`, `busy_timeout = 5000`, `BEGIN IMMEDIATE` atomic transactions). `SQLiteMemoryStore` requires a dedicated private storage directory (`0o700`), refuses to share or `chmod` directories containing unrelated files, rejects symlinks on the directory, `.db`, `-wal`, and `-shm` (`StorageSecurityError`), and enforces `0o600` permissions on database files. On open, existing databases undergo fail-closed schema validation (`StorageSchemaError`, never silently repairing or overwriting) covering `schema_migrations` version, required tables/columns, primary keys, foreign keys with `ON DELETE CASCADE`, `UNIQUE(run_id, step_number)`, `CHECK` constraints, and all 7 required indexes and sort orders.
   * **Opt-In Level 1 & Level 2 Orchestrator Integration**: Both `ExecutionLoopOrchestrator` (Level 1 default) and `BoundedPlanOrchestrator` (Level 2 opt-in) accept an optional keyword-only `audit_store: AuditStore | None = None` (default `None` preserves zero disk I/O backward compatibility). Constructors validate `isinstance(audit_store, AuditStore)` fail-closed, reset `last_persisted_run_id` at the start of every run, and persist every terminal outcome (`COMPLETED`, `REJECTED`, `ABORTED`, `FAILED`, `MAX_STEPS_REACHED`) exactly once at termination via `save_task_run()` / `save_plan_run()`.
   * **Non-Authoritative Memory & Consent Boundaries**: Persisted history is strictly read-only audit/history memory. Orchestrators perform write-at-termination only and never read from `audit_store` during execution; memory can never restore approvals, authorize actions, bypass `LOCAL_SCREEN_CAPTURE` / `SEND_VISUAL_TO_GEMINI` consent gates, or reset emergency-stop state. `sessions.emergency_stop_triggered` latches monotonically (`0 -> 1` only) and conflicting `session_id` reuse with a different `authorized_by` fails closed (`StorageSecurityError`) across separate SQLite connections.
   * **Retention, Redaction & Persistence Failure Behavior**: Retention is configured via `JarvisSettings.jarvis_audit_retention_days` (`1..365`, default `30`) using fixed-width microsecond UTC ISO-8601 timestamps and an inclusive `expires_at <= now` boundary. `purge_expired_records()` deletes expired runs (cascading to `step_records` and `audit_events`) and preserves sessions that still have non-expired runs (`NOT EXISTS`), runs automatically on startup, and executes `PRAGMA wal_checkpoint(TRUNCATE)` + `PRAGMA incremental_vacuum` as standard SQLite cleanup (not guaranteed forensic secure deletion on APFS/SSD media). Only allowlisted sanitized fields (12-char hash/fingerprint prefixes, `parameter_keys` only, redacted text via `SensitiveDataRedactor` including `target_app`, `window_id`, `authorized_by`, and recursive `step_records.sanitized_payload_json`) are persisted. On storage failure or invalid/blank `run_id`, orchestrators raise `AuditPersistenceError(redacted_message, run_result=result)` **outside** the `except` block (detaching the raw storage exception from both `__cause__` and `__context__`), preserve the exact in-memory result, release `_ACTIVE_TASK_KEYS` and `_run_lock`, leave `last_persisted_run_id = None`, and never retry model calls or desktop actions.
   * **Remaining Limitations, Future Live-Testing Scope & Verification Baseline (`194 passed`)**: `REAL_INPUT_ACTIONS_ENABLED = False`, no real mouse/keyboard input execution, no concrete Gemini plan adapter, and zero live API calls or live desktop runs introduced by M8 (verified via 194 automated mocked/local SQLite `pytest` tests). SQLite checkpoint/vacuum is standard storage reclamation rather than forensic erasure.
10. **Local-First FastAPI Control Plane (`M9`)**:
    * **Loopback-Only Local API & Token Auth**: `backend/jarvis/api/` (`app.py`, `auth.py`, `schemas.py`, `approvals.py`, `manager.py`) exposes a local-only FastAPI application (`create_app()`) with Swagger/ReDoc/OpenAPI disabled, cross-origin browser access disabled (no `CORSMiddleware` prior to M10), strict loopback `Host` header enforcement (`127.0.0.1`, `localhost`, `::1`; non-loopback hosts fail closed with `400 INVALID_HOST`), and mandatory constant-time (`hmac.compare_digest`) `X-Jarvis-Token` / `Authorization: Bearer` authentication (`401 UNAUTHORIZED`) on every route except minimal `GET /api/v1/health`. `JarvisSettings` validates loopback-only `jarvis_api_host` (`127.0.0.1`), `jarvis_api_port` (`8765`, `1024..65535`), and masks `jarvis_api_token` (`SecretStr`) in `redacted_summary()`.
    * **Implemented Endpoints (`/api/v1`)**:
      * Liveness: `GET /api/v1/health` (`real_input_actions_enabled: false`, `autonomy_default: 1`).
      * Task Lifecycle: `POST /api/v1/tasks` (`202 Accepted`), `GET /api/v1/tasks/{task_id}`.
      * Human Approvals: `GET /api/v1/approvals/pending`, `POST /api/v1/approvals/{approval_id}`.
      * Emergency Stop: `POST /api/v1/sessions/{session_id}/emergency-stop`.
      * Read-Only SQLite Audit & Retention: `GET /api/v1/sessions/{session_id}`, `GET /api/v1/runs`, `GET /api/v1/runs/{run_id}`, `GET /api/v1/audit-events`, `DELETE /api/v1/runs/{run_id}`, `DELETE /api/v1/sessions/{session_id}`, `POST /api/v1/retention/purge`.
      * Uniform redacted `ApiErrorResponse` across all non-2xx outcomes (`400`, `401`, `403`, `404`, `409`, `422 VALIDATION_ERROR` for all body/path/query validation failures, `500`, `503`), registering the API token with `SensitiveDataRedactor` so neither secrets nor raw input values leak in error responses.
    * **`LocalTaskManager`, Concurrency & Lifecycle**: `LocalTaskManager` (`manager.py`) bridges FastAPI to `ExecutionLoopOrchestrator` (Level 1 default) and `BoundedPlanOrchestrator` (Level 2 explicit opt-in) with strict single-active-task concurrency (`409 ACTIVE_TASK_CONFLICT`), duplicate `task_id` rejection (`409 DUPLICATE_TASK_ID`), and `session_id`/`authorized_by` consistency verified against both live sessions and persisted `AuditStore` records (`409 SESSION_IDENTITY_CONFLICT`). Task states transition through `queued → running ↔ awaiting_approval → completed | rejected | aborted | failed | max_steps_reached`. In-memory task status retention is bounded by `max_retained_tasks` (default `100`) with FIFO eviction of oldest terminal entries only (active tasks are never evicted), and FastAPI `lifespan` shutdown invokes `manager.shutdown()` to latch emergency stops, wake pending approvals, and join the active worker thread cleanly.
    * **HTTP Approval Binding & Single-Use Decisions**: `PendingApprovalBroker` and `HttpApprovalGate` (`approvals.py`) implement the exact `request_approval` and `request_plan_approval` interface expected by Level 1 and Level 2 orchestrators without modifying M4–M8 core modules. `POST /api/v1/approvals/{approval_id}` enforces exact 12-character `fingerprint_prefix` and `target_hash_prefix` binding, requires `confirm_text="yes"` for Level 2 plans (and elevated-risk actions), expires boundedly on timeout (`EXPIRED`), and rejects replays or mismatches with `409 APPROVAL_CONFLICT`.
    * **Emergency Stop & Audit Persistence Failure Handling**: `POST /api/v1/sessions/{session_id}/emergency-stop` latches live `EmergencyStopController.trigger()` and wakes blocked approvals immediately via `broker.notify_emergency_stop()` first, then records the monotonic stop in `AuditStore` if present. If persistence fails on a live session, the endpoint still returns `200 OK` with `emergency_stop_triggered: true, persisted: false, persistence_failed: true` and redacted `persistence_error`. Similarly, if `AuditPersistenceError` occurs at task termination, `LocalTaskManager` preserves the exact terminal `TaskRunResult`/`PlanRunResult`, sets `persistence_failed=True` with redacted `persistence_error`, and releases the active-task slot.
    * **Current Boundaries, Limitations & Verification Baseline (`202 passed`)**: `REAL_INPUT_ACTIONS_ENABLED = False`, no real mouse/keyboard input automation, no concrete Gemini plan adapter, and zero live API calls or desktop interactions introduced by M9 (verified via 202 automated mocked/local `TestClient` + SQLite `pytest` tests; `M11` voice, `M12` native packaging, and future real input automation remain unimplemented).
11. **Local-First Next.js Supervision Dashboard & BFF Proxy (`M10`)**:
    * **Frontend Stack & Architecture**: `frontend/` implements a local supervision dashboard using `Next.js 16.5.3` (App Router, Turbopack), `React 19.3.1`, `TypeScript 5.9.3` (strict mode), and `Tailwind CSS v4`.
    * **Frontend → BFF → FastAPI Communication**: Browser components never contact FastAPI directly and never hold `JARVIS_API_TOKEN`. All browser requests go through the typed client (`frontend/src/lib/api-client.ts`) to the server-side Next.js Route Handler proxy (`frontend/src/app/api/jarvis/[...path]/route.ts`), which validates loopback-only `JARVIS_API_BASE_URL` (`127.0.0.1` / `localhost` / `::1`), injects the server-only `X-Jarvis-Token` header, and maps network/transport failures to structured `502 BACKEND_UNREACHABLE` (`JarvisApiError.isOffline = true`) responses.
    * **Task Submission, Live Monitoring & Session Recovery**:
      * `/tasks/new` defaults to Level 1, requires explicit human authorization, enforces explicit Level 2 opt-in and integer `max_plan_steps` (`1..100`) when Level 2 is selected, exposes only `noop`, `wait`, and `focus_app` (never `click` or `type_text`), prevents duplicate submissions, and preserves form state on API errors (e.g., `409 ACTIVE_TASK_CONFLICT`).
      * `/tasks/[taskId]` polls `GET /api/v1/tasks/{task_id}` every 1 second via abort-safe `usePolling`, halts polling immediately on terminal states (`completed`, `rejected`, `aborted`, `failed`, `max_steps_reached`), renders inline pending approvals via `ApprovalCard`, preserves terminal `TaskRunResult`/`PlanRunResult` when `persistence_failed = true`, and clears the `sessionStorage` active-task reference (`session-ref.ts`) on termination.
      * Overview (`/`) verifies any stored `sessionStorage` task reference against the backend on browser refresh so active tasks can be resumed in the UI without trusting unverified client state.
    * **Human Approval Workflow & Global Emergency Stop**:
      * `/approvals` and `ApprovalCard` enforce 12-character `fingerprint_prefix` and `target_hash_prefix` binding, countdown/expiry gating, explicit `"yes"` confirmation for Level 2 plans and elevated-risk actions, single-use submission locks, and explicit `409 APPROVAL_CONFLICT` handling.
      * `DashboardShell` keeps a global **Emergency Stop** button accessible on every route, opening `EmergencyStopModal` pre-filled with the active `session_id` and explicitly distinguishing live stop success, persistence-degraded live stop (`emergency_stop_triggered: true, persistence_failed: true`), and error/offline states.
    * **Audit Management, Retention Cleanup & Polling States**:
      * `/audit` and `/audit/runs/[runId]` provide read-only run/event/session inspection alongside `ConfirmModal`-gated Delete Run, cascading Delete Session, and Retention Purge (explicitly displaying SQLite's non-forensic-erasure warning), never rendering success banners on API or offline failures.
      * `usePolling` (`frontend/src/lib/hooks.ts`) cancels in-flight requests via `AbortController`, models `loading`, `empty`, `success`, `offline`, `error`, and `stale` states, and recovers cleanly once backend connectivity returns.
    * **Validation Baseline, Limitations & Deferred Work**: Verified with `25` automated mocked frontend tests (`Vitest 5.1.2` + `Testing Library` + `jsdom 29.1.1`), `0` TypeScript errors (`tsc --noEmit`), clean `next build`, `0` `npm audit` vulnerabilities, and `202` passing backend `pytest` tests (`REAL_INPUT_ACTIONS_ENABLED = False`). Automated frontend tests mock `fetch` responses against the frozen BFF/API contracts and do **not** constitute live end-to-end browser-to-FastAPI execution; live local browser smoke testing, `M11` voice interaction, `M12` native packaging, concrete Gemini planning, and future real input automation remain deferred.

## 3. Package & Directory Layout

```text
jarvis-ai/
├── backend/
│   └── jarvis/
│       ├── __init__.py       # Package exports & version
│       ├── config.py         # Pydantic BaseSettings loader & secret redaction
│       ├── schemas.py        # Deeply immutable ActionProposal, ApprovalDecision, audit records
│       ├── mocks.py          # Testing-only mocked proposal, approval gate, and loop harness
│       ├── model/
│       │   ├── __init__.py   # Model package exports
│       │   ├── base.py       # Provider-neutral ModelProvider protocol & contracts (M2)
│       │   └── gemini.py     # Official google-genai GeminiModelProvider adapter (M2)
│       ├── perception/
│       │   ├── __init__.py   # Screen perception exports
│       │   └── capture.py    # Read-only mss/Pillow capturer, Retina metadata & retention (M3)
│       ├── safety/
│       │   ├── __init__.py   # Safety engine exports (M4)
│       │   ├── emergency.py  # Permanently latched per-session EmergencyStopController
│       │   ├── redaction.py  # Deterministic SensitiveDataRedactor
│       │   ├── limits.py     # Step, task-time, and sliding-window rate ExecutionLimiter
│       │   ├── consent.py    # Separated local-capture vs. Gemini-upload ConsentManager
│       │   ├── policy.py     # Independent default-deny PermissionEngine & risk tiers
│       │   ├── approval.py   # TerminalApprovalGate with timeout, stop polling & 5-tuple binding
│       │   └── orchestrator.py # SafeMockOrchestrator wired strictly to MockDesktopExecutor
│       ├── executor/
│       │   ├── __init__.py       # Desktop executor exports (M5)
│       │   ├── base.py           # RealDesktopAuthorization, DesktopExecutionResult, hard input lock
│       │   ├── macos.py          # MacOSDesktopExecutor (noop/wait/focus_app), append-only ledger
│       │   └── macos_verifier.py # Read-only native ARM64 MacOSTargetStateVerifier (Phase 5B)
│       ├── orchestrator/
│       │   ├── __init__.py       # Execution loop & bounded plan orchestrator exports (M6–M7)
│       │   ├── models.py         # Sanitized summaries, LoopAuditEvent, LoopStepRecord, TaskRunResult
│       │   ├── loop.py           # Deterministic single-agent ExecutionLoopOrchestrator (M6, Level 1 default)
│       │   └── runner.py         # Deterministic Level 2 opt-in BoundedPlanOrchestrator (M7)
│       ├── planning/
│       │   ├── __init__.py       # Bounded planning package exports (M7)
│       │   ├── models.py         # ActionPlan, BoundedPlanOptIn, PlanProvider, PlanApprovalDecision, PlanRunResult
│       │   └── validator.py      # Whole-plan default-deny PlanValidator (M7)
│       ├── storage/
│       │   ├── __init__.py       # Local SQLite storage package exports (M8)
│       │   ├── base.py           # @runtime_checkable AuditStore protocol & typed storage exceptions (M8)
│       │   ├── models.py         # Immutable UTC-aware StoredSessionRecord, StoredTaskRunSummary/Detail, PurgeResult (M8)
│       │   └── sqlite.py         # Local-first SQLiteMemoryStore, schema validation, retention & privacy controls (M8)
│       └── api/
│           ├── __init__.py       # Local FastAPI control plane exports (M9)
│           ├── schemas.py        # Frozen Pydantic v2 request/response & ApiErrorResponse contracts (M9)
│           ├── auth.py           # Loopback Host enforcement & constant-time token verification (M9)
│           ├── approvals.py      # Stop-aware PendingApprovalBroker & HttpApprovalGate (M9)
│           ├── manager.py        # Single-active-task LocalTaskManager, bounded retention & shutdown (M9)
│           └── app.py            # FastAPI create_app() factory, lifespan, health/task/approval/stop/audit routes (M9)
├── frontend/                 # Local Next.js 16 + TypeScript + Tailwind CSS dashboard (M10)
│   ├── src/
│   │   ├── app/
│   │   │   ├── api/jarvis/[...path]/route.ts  # Server-side loopback BFF proxy injecting JARVIS_API_TOKEN
│   │   │   ├── page.tsx                       # Overview & backend-verified active-task recovery
│   │   │   ├── health/page.tsx                # Backend health & safety invariant view
│   │   │   ├── tasks/new/page.tsx             # Level 1 default / Level 2 opt-in task submission
│   │   │   ├── tasks/[taskId]/page.tsx        # 1s live task monitor & inline approval card
│   │   │   ├── approvals/page.tsx             # Dedicated pending approval queue
│   │   │   └── audit/                         # Audit history, session lookup, purge & run detail
│   │   ├── components/                        # DashboardShell, ApprovalCard, ConfirmModal, EmergencyStopModal, StatusBanners
│   │   ├── lib/                               # Frozen types.ts, api-client.ts, hooks.ts (usePolling), session-ref.ts, server-config.ts
│   │   └── __tests__/                         # Vitest + Testing Library mocked unit/integration tests (25 passed)
│   ├── package.json
│   └── package-lock.json
├── docs/                     # Blueprint v2.1, ADRs, Vision, PRD, SRS, Architecture, Backlog
├── tests/                    # Pytest unit, integration, M4 safety, M5 verifier, M6 loop, M7 planning, M8 memory, and M9 API tests (202 passed)
├── pyproject.toml            # uv Python 3.12+ configuration
├── .env.example              # Safe environment variable template
├── .gitignore                # Excludes .env, keys, screenshots, SQLite DBs, virtualenvs
└── README.md                 # Quickstart and milestone status
```

Future milestones (`M11` Voice and `M12` Native App packaging) remain unimplemented and gated on formal planning and approval.
