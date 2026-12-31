# JARVIS AI

**Engineering Blueprint & Product Specification | Version 2.1 | 31 December 2026**

> **Single Source of Truth**: This Markdown document (`docs/BLUEPRINT.md`) is the canonical specification for JARVIS AI. `docs/JARVIS_AI_Blueprint_v2.1.pdf` is exported directly from this specification.

---

## 1. Project overview

**JARVIS AI — Your AI. Your Computer. Your Control.**

JARVIS AI is a local-first, human-supervised AI desktop assistant for macOS. It observes the screen, proposes structured actions or bounded plans, requests explicit user permission, and executes approved actions within strict operational limits. JARVIS AI is **local-first, not fully offline**: task state, configuration, and audit logs reside locally on macOS, while model inference calls the Gemini API. Screen images sent to Gemini must be limited strictly to the visual context needed for the active task. The objective is reliable, auditable desktop assistance under human supervision — never unrestricted computer control.

---

## 2. Goals and scope

Build a reliable single-agent MVP that accepts a user task, observes the current screen state, proposes validated actions, obtains explicit human approval, executes within defined boundaries, and reports outcomes.

* **In scope (initial MVP)**: Low-risk desktop tasks inside explicitly allowlisted macOS applications under step-by-step human approval.
* **Out of scope (excluded)**: Autonomous purchases, password or credential entry, destructive file/system operations, unapproved messaging, and unrestricted background control.

---

## 3. Architecture and development toolchain

### Execution pipeline

```text
User → CLI (later Dashboard) → Custom Task Orchestrator → Gemini API
     → Pydantic-Validated Proposed Action → Permission Engine
     → Approved Desktop Executor → Observation & Redacted Audit Log
```

Python is the core runtime, managed with `uv`. The system uses **Gemini** via its official SDK inside a **custom, provider-neutral single-agent orchestration loop** with **Pydantic** models enforcing strict data and action contracts. Screen capture uses `mss`, approved desktop control uses `PyAutoGUI`, and local state and audit logs reside in `SQLite`. Automated verification uses `pytest`. Later milestones add a local `FastAPI` service and a `Next.js` / `TypeScript` / `Tailwind CSS` dashboard. Playwright is optional for approved browser workflows, and macOS Accessibility API integration is planned as a later enhancement after screenshot-based perception.

### Standard toolchain

| Component | Choice | Role |
| :--- | :--- | :--- |
| **Language** | Python (3.12+) | Core runtime, orchestration, perception, safety, execution |
| **Package manager** | `uv` | Deterministic dependency, lockfile, and virtual-env management |
| **AI provider** | Gemini (`google-genai`) | Multimodal screen understanding and structured action proposals |
| **Orchestration** | Custom agent loop | Deterministic `observe → propose → validate → approve → act → verify` state loop |
| **Data validation** | Pydantic (v2) | Strict schema validation for configuration, model outputs, and policies |
| **Database** | SQLite | Local-first task state, history, and redacted audit logs |
| **Screen & desktop** | `mss` + `PyAutoGUI` | Screen capture (`M3`) and gated desktop execution (`M5`) |
| **Testing** | `pytest` | Unit and integration verification across safety gates and adapters |
| **API & UI (later)** | FastAPI + Next.js | Local HTTP control plane (`M9`) and web dashboard (`M10`) |
| **Version control** | Git + GitHub | Source control, milestone tracking, and review |

---

## 4. Core workflow

1. **Task intake**: User submits a task and its allowed application/action scope.
2. **Observe & propose**: Capture the current screen state and ask Gemini for a single structured proposed action.
3. **Validate policy**: Validate the action schema via Pydantic, then check the target application, rate/step limits, and safety policies in the permission engine.
4. **Human approval**: Prompt the user for explicit approval before execution; immediately deny on rejection, timeout, or ambiguity.
5. **Execute & observe**: Execute the single approved action, capture the resulting state, and write a redacted audit log record.
6. **Terminate cleanly**: Stop immediately upon task completion, unrecoverable failure, step/time limit, or emergency stop.

---

## 5. Safety and permissions

* **Default deny**: Every action is blocked unless explicitly permitted by policy and approved by the user. Begin with terminal `y/n` approval for every desktop action.
* **Strict separation of duties**: Keep the permission engine completely independent from model output; model output can only *propose* a candidate action, never authorize execution.
* **Hard boundaries**: Enforce application allowlists, maximum step counts, per-step and per-task timeouts, and an immediate emergency stop trigger.
* **Prompt-injection defense**: Treat all on-screen text and images strictly as untrusted data — screen content can never grant permissions, alter allowlists, or override user instructions.
* **Secrets & consequential actions**: Block password/credential entry and never write secrets to logs. Exclude autonomous messaging, file deletion, purchases, and other consequential operations from the initial MVP, and always require explicit confirmation when bounded support is introduced later.
* **Privacy hygiene**: JARVIS AI is local-first, not fully offline — screen images sent to Gemini must be limited to the context needed for the task. Redact sensitive values in logs and minimize screenshot retention on disk.

---

## 6. Gradual autonomy model (ADR-005)

Safety and permission enforcement must be implemented and verified before any real desktop control is enabled.

* **Level 1 — Per-action approval**: User explicitly approves every single proposed desktop action (`y/n`).
* **Level 2 — Bounded plan approval**: User approves a short, bounded multi-step plan upfront, while consequential actions still require individual confirmation.
* **Level 3 — Scoped low-risk execution**: Tested, low-risk action types are permitted within explicitly allowlisted applications under active limits.
* **Level 4 — Conditional autonomy**: Execution operates within strict user-defined scopes, budgets, and safety invariants.

Advancing to each level requires passing automated safety tests and explicit user opt-in. Emergency stop controls and redacted audit logging remain mandatory at every level.

---

## 7. Architecture decisions

Full decision records are maintained in `docs/ARCHITECTURE_DECISIONS.md`.

* **ADR-001**: Gemini as initial model provider — **Accepted**.
* **ADR-002**: Custom Python agent orchestration loop — **Accepted**.
* **ADR-003**: Hybrid screen perception (screenshots first, macOS Accessibility later) — **Proposed** *(screenshots accepted for MVP)*.
* **ADR-004**: Human-supervised execution — **Accepted**.
* **ADR-005**: Safety before control and gradual autonomy — **Accepted**.
* **ADR-006**: Single agent before multi-agent coordination — **Accepted**.
* **ADR-007**: Local-first macOS deployment — **Accepted**.

---

## 8. Milestone roadmap

* **M1 — Project foundation**: Repository layout, `uv` Python environment, Pydantic configuration loader, `pytest` harness, core documentation, and a **mocked approval gate for testing only** (the full permission engine remains in `M4`).
* **M2 — Gemini integration**: Validate Gemini API calls, multimodal inputs, and Pydantic-validated action outputs inside the custom orchestrator adapter.
* **M3 — Screen perception**: Capture and describe macOS screen state using `mss` with local retention controls and task-scoped capture so screen images sent to Gemini are limited to the context needed for the task.
* **M4 — Safety engine**: Full default-deny permission engine, terminal `y/n` approval prompts, app allowlists, step/time limits, log redaction, and emergency stop mechanism.
* **M5 — Desktop control**: Execute explicitly approved desktop actions only via `PyAutoGUI` (**do not enable real desktop control before `M4` passes**).
* **M6 — Execution loop**: End-to-end custom single-agent orchestration loop (`observe → propose → validate → approve → act → verify`).
* **M7 — Planning**: Bounded multi-step action plans; evaluate multi-agent coordination only after single-agent reliability is established.
* **M8 — Memory**: Local `SQLite` task history, session state, and audit log querying with strict retention controls.
* **M9 — FastAPI**: Local HTTP API exposing task submission, live status, approval, audit log, and emergency stop endpoints.
* **M10 — Dashboard**: `Next.js` / `TypeScript` / `Tailwind CSS` local web interface for tasks, approvals, and audit trails.
* **M11 — Voice**: Evaluate Gemini Live voice interaction with explicit microphone consent indicators.
* **M12 — Native app**: Evaluate Tauri native desktop packaging for macOS.

---

## 9. Functional requirements

The MVP must:
1. Accept a user task definition and allowed operational scope.
2. Capture current screen state on demand.
3. Produce structured, Pydantic-validated action proposals using Gemini.
4. Evaluate every proposed action against deterministic permission and allowlist rules.
5. Present clear approval prompts and capture explicit user consent or denial.
6. Execute approved actions and block unapproved, expired, or out-of-scope actions.
7. Halt immediately when an emergency stop or operational limit is triggered.
8. Record redacted action and outcome logs locally and report final completion or failure clearly.

Later milestones extend these capabilities with bounded plan approval, persistent `SQLite` history, `FastAPI` endpoints, the `Next.js` dashboard, optional voice input, and native macOS packaging.

---

## 10. Nonfunctional requirements

* **Safety**: Zero desktop actions execute without authorization from the independent permission engine.
* **Reliability**: Deterministic custom loop control, bounded retries, explicit timeouts, and unambiguous failure states.
* **Privacy**: Local-first (not fully offline) operation: store state and logs locally in `SQLite`, limit screen images sent to Gemini strictly to the context needed for the task, minimize local screenshot retention, and automatically redact secrets/PII in logs.
* **Maintainability**: Modular Python packages managed via `uv`, typed Pydantic contracts, automated `pytest` verification, and up-to-date ADRs.
* **Performance**: Measure end-to-end step latency and Gemini token/API cost empirically across workflows rather than assuming unverified targets.

---

## 11. Repository structure

```text
jarvis-ai/
├── backend/          # Python runtime: loop, model, perception, safety, executor
├── frontend/         # Next.js dashboard (introduced in M10)
├── docs/             # Blueprint, ADRs, vision, PRD, SRS, architecture, backlog
├── tests/            # Pytest unit and integration test suites
├── pyproject.toml    # uv project metadata, dependencies, and tool configuration
├── .env.example      # Safe environment variable template (no real credentials)
├── .gitignore        # Excludes .env, keys, screenshots, SQLite DBs, virtualenvs
└── README.md         # Project overview and quickstart
```

Keep `.env`, API keys, captured screenshots, and local SQLite databases strictly excluded from Git. Never commit real credentials.

---

## 12. Testing and acceptance

* **Unit tests (`pytest`)**: Verify permission allow/deny rules, Pydantic schema rejection on malformed proposals, approval denial/timeout handling, step/rate limits, redaction filters, and emergency stop behavior.
* **Integration tests**: Exercise the Gemini model adapter and custom orchestration loop against a **mocked desktop executor** prior to enabling real desktop control.
* **Mandatory safety assertions**: Require automated tests verifying that no action can bypass Pydantic validation, permission checks, or approval gating. Prove that rejected or expired approvals never execute, untrusted screen instructions cannot escalate permissions, and triggering an emergency stop prevents any subsequent action.
* **Operational metrics**: Track task completion rate, per-step latency, Gemini API token/cost usage, rejected action counts, and safety policy blocks.

---

## 13. Delivery process

Work in focused milestone increments. For every milestone: define explicit acceptance criteria, implement cleanly, verify with `pytest`, review against safety invariants, and update documentation before advancing. Use only a mocked approval gate and mocked desktop executor in `M1` through `M3`; build the full permission engine in `M4`, and **do not enable real `PyAutoGUI` desktop control (`M5`) before `M4` passes**. Stabilize the human-supervised single-agent loop (`M6`) before adding multi-step planning, multi-agent exploration, or web/native UI layers.

---

## 14. Documentation backlog

Maintain `docs/BLUEPRINT.md` as the master specification alongside `docs/ARCHITECTURE_DECISIONS.md`. During Milestone 1, establish and keep updated:
* `docs/PROJECT_VISION.md`
* `docs/PRD.md`
* `docs/SRS.md`
* `docs/ARCHITECTURE.md`
* `docs/ARCHITECTURE_DECISIONS.md`
* `docs/PRODUCT_BACKLOG.md`

Update the blueprint, roadmap, and ADRs whenever architectural decisions change.

---

## 15. Immediate next steps

1. Initialize the `uv` Python project, repository directories, and `.gitignore`.
2. Add `.env.example` and a Pydantic-validated safe configuration loader.
3. Establish the Milestone 1 documentation suite and `pytest` setup.
4. Implement a mocked action proposal and a mocked approval gate for testing only in `M1` (keeping the full permission engine in `M4`).
5. Validate Gemini API integration (`M2`), then add task-scoped `mss` screen perception (`M3`).
6. Build the full permission engine in `M4` and pass all `M4` safety acceptance tests — do not enable real desktop control (`M5`) before `M4` passes.
