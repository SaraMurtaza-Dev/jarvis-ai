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

* **M5 — Desktop Control (Phase 5A)** *(Completed & Approved — 91 passing tests, 100% mocked backends; `noop`, `wait`, `focus_app` only)*: `MacOSDesktopExecutor` enforcing separate `RealDesktopAuthorization` with mandatory `authorized_bundle_id` for `focus_app`, session-shared `SessionApprovalLedger` across executor instances, stable `TargetStateSnapshot` revalidation (`app_name`, `bundle_id`, `pid`, `window_id`, `window_title`, `screen_state_hash`), explicit `focus_app` source/destination verification, immediate approval invalidation, accurate partial reporting with zero auto-retry, and hard-disabled real `click`/`type_text` (`REAL_INPUT_ACTIONS_ENABLED = False`). Concrete `MacOSTargetStateVerifier` design under review prior to implementation.
* **M6 — Execution Loop**: End-to-end single-agent custom orchestration loop (`observe → propose → validate → approve → act → verify`) with empirical latency/cost telemetry.
* **M7 — Planning**: Bounded multi-step plan proposals (Level 2 opt-in); evaluate multi-agent concepts only if justified after single-agent stability.
* **M8 — Memory**: Local `SQLite` persistence for task runs, session state, and redacted audit logs with retention enforcement.

---

## Phase 3 — Local API, Interface & Packaging (`M9`–`M12`)

* **M9 — FastAPI**: Local HTTP endpoints for task intake, live status, approval submission, audit queries, and emergency stop.
* **M10 — Dashboard**: `Next.js` / `TypeScript` / `Tailwind CSS` local web dashboard for task supervision, approvals, and audit review.
* **M11 — Voice**: Evaluate Gemini Live voice interaction with explicit microphone consent controls.
* **M12 — Native App**: Evaluate macOS desktop packaging via Tauri.
