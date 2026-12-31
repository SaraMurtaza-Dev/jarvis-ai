# Product Backlog & Milestone Roadmap — JARVIS AI

> Canonical specification: [BLUEPRINT.md](BLUEPRINT.md) (Version 2.1)

Milestones follow a strict safety-first sequence (`ADR-005`). Each milestone requires explicit acceptance criteria, `pytest` verification, documentation alignment, and review before advancing.

---

## Phase 1 — Core Foundation & Safety Gate (`M1`–`M4`)

### M1 — Project Foundation *(Current)*
* **Scope**: `uv` Python 3.12+ setup, repository layout, `.gitignore`, `.env.example`, Pydantic configuration loader (`JarvisSettings`), `ActionProposal` / `ApprovalDecision` schemas, testing-only mocked proposal generator and mocked approval gate, `pytest` test suite, and baseline documentation.
* **Restrictions**: Mocked approval gate is for testing only (full permission engine remains in `M4`). Zero real desktop control, zero mouse/keyboard automation, zero live Gemini API calls.
* **Acceptance Criteria**: `uv` environment resolves cleanly; `pytest` passes config, secret-redaction, schema validation, default-deny mock gating, emergency-stop, and bypass-prevention tests.

### M2 — Gemini Integration *(Pending M1 Approval)*
* **Scope**: Official `google-genai` adapter behind an internal `ModelProvider` interface; multimodal input support; structured Pydantic `ActionProposal` parsing; retry/timeout bounds; latency and token logging.
* **Restrictions**: Still paired strictly with mocked approval gate and mocked executor (no real desktop control).

### M3 — Screen Perception *(Pending)*
* **Scope**: macOS screenshot capture via `mss`; Retina/HiDPI metadata tracking; task-scoped capture so images sent to Gemini are limited strictly to the context needed for the task; minimal local retention and cleanup.
* **Restrictions**: Read-only screen observation; no desktop control.

### M4 — Safety Engine *(Hard Gate Before M5)*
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
