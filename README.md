# JARVIS AI

**Your AI. Your Computer. Your Control.**

JARVIS AI is a **local-first, human-supervised AI desktop assistant for macOS**. It observes task-relevant screen context, proposes structured candidate actions using Gemini, enforces independent permission rules, obtains explicit user approval, and executes approved actions within strict boundaries.

* **Local-first, not fully offline**: Task state, configuration, and redacted audit logs remain locally on macOS, while inference requests use the Gemini API with screen images restricted strictly to the context required for the active task.
* **Safety before control**: Built around a custom Python single-agent orchestration loop with mandatory Pydantic schema validation and independent approval gating. Real desktop control (`M5`) is strictly disabled until the full `M4` safety engine passes acceptance testing.

---

## Milestone Status

* **M1 — Project Foundation**: Complete & approved (`bc20a70`)
* **M2 — Gemini Integration**: Complete & approved (`754fdf1`)
* **M3 — Screen Perception**: Complete & approved
  * Read-only `mss` + Pillow screen capturer (`backend/jarvis/perception/capture.py`) implementing the `ScreenCapturer` protocol
  * **Explicit user consent required before screen capture**: requires both macOS Screen Recording OS authorization and explicit user task/session consent
  * Task-scoped `CaptureRegion` cropping, explicit separation of logical points vs. native captured pixels (`original_pixel_*`) vs. resized encoded pixels (`encoded_pixel_*`, `was_resized`) in `DisplayMetadata`, and direct `CapturedFrame.to_visual_context()` handoff to `M2`
  * Privacy-by-default in-memory capture (`persist=False`) with automatic `.screenshot.*` retention cleanup on application startup (`cleanup_expired_screenshots_on_startup` / `MssScreenCapturer.__init__`) and on persist
* **M4 — Safety Engine**: Complete & approved *(77 passing tests; mock-only execution boundary verified)*
  * Independent default-deny `PermissionEngine` (`backend/jarvis/safety/policy.py`) classifying `click` and `type_text` as higher-risk (`ELEVATED`), enforcing allowlist intersections, blocking sensitive apps, and hard-denying suspected credential-entry proposals
  * `TerminalApprovalGate` (`backend/jarvis/safety/approval.py`) with stricter `'yes'` confirmation for higher-risk actions, non-interfering `select`-based timeout and emergency-stop polling, and 5-tuple approval binding (`session_id`, `task_id`, `proposal_id`, `step_number`, `payload_fingerprint`) with `expires_at`
  * Separated `ConsentScope.LOCAL_SCREEN_CAPTURE` and `ConsentScope.SEND_VISUAL_TO_GEMINI` (`backend/jarvis/safety/consent.py`)
  * `ExecutionLimiter` (step, task wall-clock time, and sliding-window rate limits), `SensitiveDataRedactor`, permanently latched per-session `EmergencyStopController`, and `SafeMockOrchestrator` backed strictly by `MockDesktopExecutor`
* **M5 — Desktop Control (Phase 5A & 5B)**: Complete & approved *(98 passing tests with 100% mocked backends; `noop`, `wait`, `focus_app` only; real `click` and `type_text` hard-disabled)*
  * Stable target identity binding (`TargetStateSnapshot`: `app_name`, `bundle_id`, `pid`, `window_id`, `window_title`, `screen_state_hash`) and immediate pre-execution revalidation in `backend/jarvis/executor/macos.py`
  * Native ARM64 read-only `MacOSTargetStateVerifier` (`backend/jarvis/executor/macos_verifier.py`) with zero new dependencies, multi-window ambiguity rejection, overlay/modal detection, multi-display/Retina coordinate checks, and strictly in-memory bracketed consistency verification
  * Append-only session-shared `SessionApprovalLedger` blocking cross-executor, concurrent, and session-ID reuse attacks
  * Separate `RealDesktopAuthorization` requiring destination `authorized_bundle_id` for `focus_app`
  * Hard capability lock (`REAL_INPUT_ACTIONS_ENABLED = False`) preventing real `click`/`type_text` from being unlocked via config or agent arguments; mocked inter-chunk focus/stop guard (`MockChunkedTextGuard`) verified in automated tests
* **M6 — Execution Loop**: Next *(awaiting approval to begin)*

---

## Repository Structure

```text
jarvis-ai/
├── backend/jarvis/   # Python runtime: config, schemas, model (M2), perception (M3), safety (M4), executor (M5), mocks
├── frontend/         # Reserved placeholder for Next.js dashboard (M10)
├── docs/             # Blueprint v2.1 (canonical), ADRs, Vision, PRD, SRS, Architecture, Backlog
├── tests/            # Pytest unit, integration, M4 safety, and mocked M5 executor tests
├── pyproject.toml    # uv project metadata and dependencies
├── .env.example      # Safe environment template (never commit real secrets)
├── .gitignore        # Excludes .env, keys, screenshots, SQLite DBs, virtualenvs
└── README.md
```

---

## Quickstart (Milestone 1)

### Prerequisites
* macOS
* Python 3.12+
* [`uv`](https://docs.astral.sh/uv/)

### Setup & Run Tests

```bash
# 1. Create virtual environment and sync dependencies
uv sync

# 2. (Optional) Copy environment template for local customization
cp .env.example .env

# 3. Run the automated pytest suite
.venv/bin/pytest
```

---

## Documentation

* [Engineering Blueprint & Product Specification v2.1](docs/BLUEPRINT.md) *(Single Source of Truth)*
* [Blueprint v2.1 PDF Export](docs/JARVIS_AI_Blueprint_v2.1.pdf)
* [Architecture Decision Records (ADRs)](docs/ARCHITECTURE_DECISIONS.md)
* [Project Vision](docs/PROJECT_VISION.md)
* [Product Requirements Document (PRD)](docs/PRD.md)
* [Software Requirements Specification (SRS)](docs/SRS.md)
* [System Architecture](docs/ARCHITECTURE.md)
* [Product Backlog & Roadmap](docs/PRODUCT_BACKLOG.md)
