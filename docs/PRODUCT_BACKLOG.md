# Product Backlog & Milestone Roadmap — JARVIS AI

> Canonical specification: [BLUEPRINT.md](BLUEPRINT.md) (Version 2.1)

Milestones follow a strict safety-first sequence (`ADR-005`). Each milestone requires explicit acceptance criteria, `pytest` verification, documentation alignment, and review before advancing.

---

## Phase 1 — Core Foundation & Safety Gate (`M1`–`M4`)

### M1 — Project Foundation *(Completed & Approved)*
* **Scope**: `uv` Python 3.12+ setup, repository layout, `.gitignore`, `.env.example`, Pydantic configuration loader (`JarvisSettings`), deeply immutable `ActionProposal` / `ApprovalDecision` schemas, testing-only mocked proposal generator and fingerprint-bound mocked approval gate, `pytest` test suite, and baseline documentation.
* **Restrictions**: Mocked approval gate is for testing only (full permission engine remains in `M4`). Zero real desktop control, zero mouse/keyboard automation, zero live Gemini API calls.
* **Status**: Completed and approved (`bc20a70`, 41 passing tests).

### M2 — Gemini Integration *(Completed & Approved)*
* **Scope**: Official `google-genai` adapter (`GeminiModelProvider`) behind the provider-neutral `ModelProvider` protocol; task-scoped multimodal `VisualContext` support; structured JSON parsing into strictly validated `ActionProposal` models; bounded retries, timeout handling, API key redaction, and empirical latency/token telemetry; integration with `MockOrchestratorLoop` + `MockApprovalGate` + `MockDesktopExecutor`.
* **Status**: Completed, live-verified (`gemini-3.5-flash-lite`), and committed (`754fdf1`).

### M3 — Screen Perception *(Completed & Approved)*
* **Scope**: Read-only macOS screenshot capture via `mss` + Pillow (`MssScreenCapturer`) requiring explicit user consent before capture; `DisplayMetadata` explicitly distinguishing logical coordinates, native captured pixel dimensions (`original_pixel_*`), and resized encoded pixel dimensions (`encoded_pixel_*`, `was_resized`); task-scoped `CaptureRegion` cropping so images sent to Gemini are limited strictly to the context needed for the task; in-memory capture by default (`persist=False`) with automatic `.screenshot.*` retention cleanup on application startup and on persist.
* **Status**: Completed, local-capture verified (not sent to Gemini), and approved (66 passing tests).

### M4 — Safety Engine *(Completed & Approved — Hard Gate Before M5)*
* **Scope**: Independent default-deny `PermissionEngine` treating `click` and `type_text` as higher-risk (`ELEVATED`) and hard-denying suspected credential-entry proposals; `TerminalApprovalGate` with non-interfering timeout/emergency-stop polling and 5-tuple binding (`session_id`, `task_id`, `proposal_id`, `step_number`, `payload_fingerprint`) plus `expires_at`; separated `LOCAL_SCREEN_CAPTURE` and `SEND_VISUAL_TO_GEMINI` consents; `ExecutionLimiter` (step, task-time, rate limits); `SensitiveDataRedactor`; permanently latched per-session `EmergencyStopController`; `SafeMockOrchestrator` paired strictly with `MockDesktopExecutor`.
* **Status**: Completed and approved (**77 passing tests**; mock-only execution boundary verified with zero real desktop control).

---

## Phase 2 — Supervised Execution & Planning (`M5`–`M8`)

* **M5 — Desktop Control (Phase 5A & 5B)** *(Completed & Approved — `bb90f87`, 138 passing mocked tests + live macOS C1–C4 validations passed; `noop`, `wait`, `focus_app` only)*: `MacOSDesktopExecutor` enforcing separate `RealDesktopAuthorization` with mandatory `authorized_bundle_id` for `focus_app`, append-only process-wide + session-shared `SessionApprovalLedger`, stable `TargetStateSnapshot` revalidation, explicit `focus_app` source/destination verification, hard-disabled real `click`/`type_text` (`REAL_INPUT_ACTIONS_ENABLED = False`), and read-only native ARM64 `MacOSTargetStateVerifier` with mandatory `require_local_consent` gate, strict-boolean `CGPreflightScreenCaptureAccess()` preflight, `visible_frame`/Dock provenance checks, `1.0x`/native Retina capture-scale validation, and in-memory bracketed consistency verification.
* **M6 — Execution Loop** *(Completed & Closed — `3b20fdd` / `2587617`, 162 passing mocked tests; real desktop input remains hard-disabled)*: Deterministic, single-agent `ExecutionLoopOrchestrator` (`PRE_STEP → OBSERVE → PROPOSE → VALIDATE → APPROVE → ACT → VERIFY → TERMINATE`), sanitized immutable contracts (`SanitizedTargetSummary`, `SanitizedProposalSummary`, `SanitizedApprovalSummary`, `SanitizedExecutionSummary`, `LoopAuditEvent`, `LoopStepRecord`, `TaskRunResult`), target-bound `TerminalApprovalGate` binding and single-use `SessionApprovalLedger` consumption (including `COMPLETE` control-flow verification without executor dispatch), bounded model workers (`MAX_OUTSTANDING_MODEL_WORKERS = 2`) with fail-closed retry-capability validation, strict emergency-stop/timeout precedence, configured literal-secret + default pattern audit redaction, and `visual_context=None` by default.
* **M7 — Planning** *(Completed & Approved — `6255f0c` / `340d152`, **179 passing mocked tests**; `REAL_INPUT_ACTIONS_ENABLED = False`, provider-neutral `PlanProvider` only, no concrete Gemini plan adapter or live API calls)*: Bounded multi-step action plans under explicit Level 2 opt-in (`BoundedPlanOptIn`; Level 1 remains the default), immutable UTC-aware plan contracts (`ActionPlan` with full-summary/step `plan_fingerprint()`, `PlanApprovalDecision`, `SanitizedPlanSummary`, `PlanRunResult`), whole-plan default-deny `PlanValidator` (`PLAN_STEP_LIMIT_EXCEEDED`, policy, hard input lock, authorization), upfront `'yes'` `TerminalApprovalGate.request_plan_approval()` with atomic process-wide `SessionApprovalLedger` single-use plan consumption and non-extending expiry, single-agent `BoundedPlanOrchestrator` sharing Level 1's worker cap (`2`) and active-task lock, structured `FOCUS_APP` `verified_destination` and `(app_name, bundle_id, pid, window_id)` post-step verification, optional trailing `COMPLETE` without executor dispatch, sanitized fail-closed records, and zero automatic retries, resumption, or replanning.
* **M8 — Memory** *(Completed & Ready for Closure — `d202b1d` / `76d1826`, **194 passing mocked/local SQLite tests**; `REAL_INPUT_ACTIONS_ENABLED = False`, no live API calls or desktop interactions)*: Local-first SQLite audit and task-history storage (`backend/jarvis/storage/`: `@runtime_checkable AuditStore`, immutable query/purge models, `SQLiteMemoryStore` with v1 schema, dedicated `0o700` private directory, `0o600` `.db`/`-wal`/`-shm` permissions, symlink rejection, and fail-closed validation of PKs, FKs + `ON DELETE CASCADE`, `UNIQUE(run_id, step_number)`, `CHECK` constraints, and all 7 indexes); configurable retention (`jarvis_audit_retention_days: 1..365`, default `30`), fixed-width microsecond UTC timestamps, inclusive expiry purge preserving sessions with active runs, and `wal_checkpoint(TRUNCATE)` + `incremental_vacuum` cleanup (documented as standard cleanup, not forensic erasure); opt-in `audit_store: AuditStore | None = None` integration into both Level 1 (`ExecutionLoopOrchestrator`) and Level 2 (`BoundedPlanOrchestrator`) persisting every terminal outcome exactly once at termination with monotonic emergency-stop latching, conflicting `authorized_by` rejection, strict non-authoritative memory boundaries, configured redaction across all persisted fields, and detached `AuditPersistenceError(run_result=...)` raised outside `except` without leaking raw secrets in `__cause__`, `__context__`, or tracebacks.

---

## Phase 3 — Local API, Interface & Packaging (`M9`–`M12`)

* **M9 — FastAPI**: Local HTTP endpoints for task intake, live status, approval submission, audit queries, and emergency stop.
* **M10 — Dashboard**: `Next.js` / `TypeScript` / `Tailwind CSS` local web dashboard for task supervision, approvals, and audit review.
* **M11 — Voice**: Evaluate Gemini Live voice interaction with explicit microphone consent controls.
* **M12 — Native App**: Evaluate macOS desktop packaging via Tauri.
