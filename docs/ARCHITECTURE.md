# System Architecture — JARVIS AI

> Canonical specification: [BLUEPRINT.md](BLUEPRINT.md) (Version 2.1) | Decisions: [ARCHITECTURE_DECISIONS.md](ARCHITECTURE_DECISIONS.md)

## 1. High-Level Control Flow

```mermaid
flowchart TD
    User["User (CLI / Later Dashboard)"] -->|"Task + Allowed Scope"| Orch["Custom Task Orchestrator"]
    Orch -->|"Capture Task-Scoped Context (M3)"| Perc["Screen Perception (mss)"]
    Perc -->|"Scoped Image + Task Prompt"| Model["Gemini Adapter (google-genai, M2)"]
    Model -->|"Raw Candidate Output"| Schema["Pydantic ActionProposal Validation"]
    Schema -->|"Validated Proposal"| Perm["Permission Engine & Human Approval (M4)"]
    Perm -->|"Denied / Timeout / Emergency Stop"| Audit["Redacted Audit Log (SQLite, M8)"]
    Perm -->|"Explicitly Approved"| Exec["Approved Desktop Executor (PyAutoGUI, M5)"]
    Exec -->|"Outcome Observation"| Audit
    Audit -->|"Status / Completion / Failure"| Orch
```

## 2. Architectural Invariants

1. **Custom Single-Agent Loop (`ADR-002`, `ADR-006`)**: A deterministic Python loop coordinates each step (`observe → propose → validate → approve → act → verify`). There is no external agent SDK or implicit auto-tool-execution.
2. **Mandatory Validation & Approval Gates (`ADR-002`, `ADR-004`)**: Every candidate action must pass Pydantic schema validation, policy verification, and human approval before reaching the executor. Automated `pytest` tests verify that no code path bypasses these checks. Independent permission enforcement reduces prompt-injection risk from untrusted screen content.
3. **Milestone Gating (`ADR-005`)**:
   * `M1` implements configuration validation, core schemas, and a **mocked approval gate and mocked executor for testing only**.
   * `M4` implements the full default-deny permission engine.
   * `M5` real desktop control (`PyAutoGUI`) **must not be enabled before `M4` passes**.
4. **Local-First, Not Fully Offline (`ADR-007`)**: Configuration, state, and redacted audit logs remain on the local macOS filesystem (`SQLite`). Outbound network communication is restricted to Gemini API requests, and screen images transmitted to Gemini are limited strictly to the visual context required for the task.
5. **Screen Perception Consent, Dimensions & Retention (`ADR-003`)**:
   * **Explicit user consent** (macOS Screen Recording OS permission plus explicit user task/session consent) is mandatory before capturing screen content.
   * `DisplayMetadata` explicitly records logical macOS point dimensions (`logical_width`/`logical_height`), native captured pixel dimensions (`original_pixel_width`/`original_pixel_height`), and final encoded pixel dimensions (`encoded_pixel_width`/`encoded_pixel_height`, `was_resized`) so downscaled images never corrupt Retina coordinate scaling.
   * Expired local `.screenshot.*` files are purged automatically on application startup (`cleanup_expired_screenshots_on_startup` / `MssScreenCapturer.__init__`) as well as on optional local persistence.
6. **Desktop Execution Binding, `focus_app` Semantics & Residual Timing Risks (`M5`)**:
   * **Hard Capability Lock**: `REAL_INPUT_ACTIONS_ENABLED = False` in `backend/jarvis/executor/base.py` ensures real `click` and `type_text` cannot be unlocked via `.env`, `JarvisSettings`, or agent-generated arguments; enabling them requires separate human authorization in a future milestone.
   * **Stable Target Identity**: Approvals for desktop execution bind to `TargetStateSnapshot` (`app_name`, `bundle_id`, `pid`, `window_id`, `window_title`, `screen_state_hash`). Any drift or verification error aborts fail-closed and invalidates the approval.
   * **`focus_app` Semantics**: Source state is revalidated pre-activation, destination `target_app` must match `RealDesktopAuthorization.authorized_app`, and frontmost destination `(app_name, bundle_id, pid)` is verified post-activation; unexpected focus changes record `ABORTED_UNEXPECTED_FOCUS` (`partial=True`, `auto_retry_allowed=False`) and invalidate approval.
   * **Residual TOCTOU Timing Risk**: A brief OS-level race window remains between pre-execution revalidation and macOS processing an activation or future input event (e.g., an asynchronous system popup stealing focus in that millisecond). Likewise, `MacOSTargetStateVerifier`'s bracketed metadata capture (`Query #1 -> In-Memory Capture -> Query #2`) is a **consistency check, not an atomic OS guarantee** — a transient ABA flicker between queries cannot be ruled out by user-space polling. JARVIS mitigates these risks via hard-disabled `click`/`type_text` in M5, strict single-window / overlay / multi-display / Retina validation, post-activation destination bundle verification, append-only session-shared approval consumption, zero automatic retries, and fail-closed rejection whenever target identity is uncertain.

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
│       └── perception/
│           ├── __init__.py   # Screen perception exports
│           └── capture.py    # Read-only mss/Pillow capturer, Retina metadata & retention (M3)
│       └── safety/
│           ├── __init__.py   # Safety engine exports (M4)
│           ├── emergency.py  # Permanently latched per-session EmergencyStopController
│           ├── redaction.py  # Deterministic SensitiveDataRedactor
│           ├── limits.py     # Step, task-time, and sliding-window rate ExecutionLimiter
│           ├── consent.py    # Separated local-capture vs. Gemini-upload ConsentManager
│           ├── policy.py     # Independent default-deny PermissionEngine & risk tiers
│           ├── approval.py   # TerminalApprovalGate with timeout, stop polling & 5-tuple binding
│           └── orchestrator.py # SafeMockOrchestrator wired strictly to MockDesktopExecutor
│       └── executor/
│           ├── __init__.py       # Desktop executor exports (M5)
│           ├── base.py           # RealDesktopAuthorization, DesktopExecutionResult, hard input lock
│           ├── macos.py          # MacOSDesktopExecutor (noop/wait/focus_app), append-only ledger
│           └── macos_verifier.py # Read-only native ARM64 MacOSTargetStateVerifier (Phase 5B)
├── frontend/                 # Reserved placeholder for Next.js dashboard (M10)
├── docs/                     # Blueprint v2.1, ADRs, Vision, PRD, SRS, Architecture, Backlog
├── tests/                    # Pytest unit, integration, M4 safety, and mocked M5 executor tests
├── pyproject.toml            # uv Python 3.12+ configuration
├── .env.example              # Safe environment variable template
├── .gitignore                # Excludes .env, keys, screenshots, SQLite DBs, virtualenvs
└── README.md                 # Quickstart and milestone status
```

As future milestones begin after formal sign-off, dedicated submodules under `backend/jarvis/` will be introduced for `orchestrator/` (`M6`–`M7`), `storage/` (`M8`), and `api/` (`M9`).
