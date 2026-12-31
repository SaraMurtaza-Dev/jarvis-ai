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

### M4 — Safety Engine *(Next — Implementation Plan Under Review; Hard Gate Before M5)*
* **Scope**: Full independent default-deny permission engine; terminal `y/n` approval prompts with timeouts; application allowlists; step/rate/time limits; credential and consequential-action blocking; log redaction; immediate emergency stop mechanism.
* **Acceptance Criteria**: Full `M4` safety acceptance test suite passes, verifying mandatory validation/approval checks, prompt-injection resistance against untrusted screen instructions, timeout/rejection blocking, and emergency stop halting. **Real desktop control (`M5`) cannot begin until `M4` passes.**

---

## Phase 2 — Supervised Execution & Planning (`M5`–`M8`)

* **M5 — Desktop Control**: `PyAutoGUI` executor restricted exclusively to actions carrying valid `M4` approval tokens within allowlisted macOS apps.
* **M6 — Execution Loop**: End-to-end single-agent custom orchestration loop (`observe → propose → validate → approve → act → verify`) with empirical latency/cost telemetry.
* **M7 — Planning**: Bounded multi-step plan proposals (Level 2 opt-in); evaluate multi-agent concepts only if justified after single-agent stability.
* **M8 — Memory**: Local `SQLite` persistence for task runs, session state, and redacted audit logs with retention enforcement.

---

## Phase 3 — Local API, Interface & Packaging (`M9`–`M12`)

* **M9 — FastAPI**: Local HTTP endpoints for task intake, live status, approval submission, audit queries, and emergency stop.
* **M10 — Dashboard**: `Next.js` / `TypeScript` / `Tailwind CSS` local web dashboard for task supervision, approvals, and audit review.
* **M11 — Voice**: Evaluate Gemini Live voice interaction with explicit microphone consent controls.
* **M12 — Native App**: Evaluate macOS desktop packaging via Tauri.
