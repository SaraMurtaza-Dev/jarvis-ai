# Architecture Decision Records (ADRs)

This document records the foundational architectural decisions for **JARVIS AI** aligned with [BLUEPRINT.md](BLUEPRINT.md) (Version 2.1, 31 December 2026).

| ID | Title | Status | Date |
| :--- | :--- | :--- | :--- |
| [ADR-001](#adr-001-gemini-as-initial-model-provider) | Gemini as Initial Model Provider | Accepted | 2026-12-31 |
| [ADR-002](#adr-002-custom-python-agent-orchestration-loop) | Custom Python Agent Orchestration Loop | Accepted | 2026-12-31 |
| [ADR-003](#adr-003-hybrid-screen-perception) | Hybrid Screen Perception | Proposed (Screenshots Accepted for MVP) | 2026-12-31 |
| [ADR-004](#adr-004-human-supervised-execution) | Human-Supervised Execution | Accepted | 2026-12-31 |
| [ADR-005](#adr-005-safety-before-control-and-gradual-autonomy) | Safety Before Control and Gradual Autonomy | Accepted | 2026-12-31 |
| [ADR-006](#adr-006-single-agent-before-multi-agent-coordination) | Single Agent Before Multi-Agent Coordination | Accepted | 2026-12-31 |
| [ADR-007](#adr-007-local-first-macos-deployment) | Local-First macOS Deployment | Accepted | 2026-12-31 |

---

## ADR-001: Gemini as Initial Model Provider

* **Status**: Accepted
* **Date**: 2026-12-31
* **Context**: JARVIS AI requires native multimodal understanding of macOS desktop screenshots paired with reliable structured JSON/schema output for proposed desktop actions.
* **Decision**: Use Google **Gemini** via the official Google GenAI Python SDK (`google-genai`) as the initial model provider behind a clean internal `ModelProvider` interface.
* **Rationale**:
  * Native multimodal support handles high-resolution screen captures directly alongside task context.
  * Native structured output support integrates cleanly with **Pydantic** action schemas.
  * Wrapping Gemini behind an internal provider interface avoids coupling safety or execution layers to vendor-specific SDK types.
* **Consequences**:
  * Requires a `GEMINI_API_KEY` configured locally via environment variables (`.env`), excluded from version control.
  * Because inference calls an external API, screen images sent to Gemini must be limited strictly to the context needed for the active task.
  * Step latency and token usage must be measured and logged per request.

---

## ADR-002: Custom Python Agent Orchestration Loop

* **Status**: Accepted *(supersedes v2.0 proposal to evaluate OpenAI Agents SDK)*
* **Date**: 2026-12-31
* **Context**: Earlier drafts considered using the OpenAI Agents SDK for orchestration, requiring compatibility testing with Gemini and workarounds to disable OpenAI-specific tracing when no OpenAI key is present. Meanwhile, JARVIS AI's primary safety invariant requires an explicit, auditable `observe → propose → validate → approve → execute → verify` loop where model output is strictly separated from permission enforcement and tool execution.
* **Decision**: Implement a **custom, provider-neutral Python agent orchestration loop** using **Pydantic** schemas for data and action validation. Make schema validation, deterministic policy checks, and human approval mandatory prerequisites before any action reaches the executor, and require automated tests verifying that no action can bypass those checks. Remove all dependencies on the OpenAI Agents SDK.
* **Rationale**:
  1. **Safety & Mandatory Gating**: In a desktop-control assistant, an LLM wrapper must never auto-invoke tools. The custom state machine makes Pydantic validation, deterministic policy evaluation, and human approval mandatory steps in the execution path rather than optional callbacks, with automated tests required to verify that no action bypasses those checks.
  2. **Zero Cross-Provider Friction**: Eliminates OpenAI SDK shims, unused OpenAI API key checks, and external tracing side effects when running natively on Gemini.
  3. **Testability & Transparency**: Pure Python loop steps with explicit state transitions are straightforward to unit-test with `pytest`, mock end-to-end, interrupt via emergency stop, and persist to local `SQLite`.
  4. **Alignment with Single-Agent MVP (ADR-006)**: Avoids premature multi-agent framework abstractions while keeping interfaces clean should bounded multi-agent delegation be evaluated in `M7` or beyond.
* **Consequences**:
  * The codebase directly owns step budgets, retry bounds, timeout handling, and state transitions.
  * Automated `pytest` suites must explicitly test and verify that unvalidated, policy-denied, unapproved, or timed-out actions cannot reach the desktop executor under any code path.
  * No OpenAI SDK packages or environment variables are included in the project.

---

## ADR-003: Hybrid Screen Perception

* **Status**: Proposed *(Screenshots Accepted for MVP)*
* **Date**: 2026-12-31
* **Context**: Desktop agents can perceive state visually via screenshots, structurally via macOS Accessibility (`AXUIElement`) trees, or through a hybrid of both.
* **Decision**: Implement screenshot-based perception first using `mss` (`M3`) for universal visibility across macOS apps, and defer macOS Accessibility tree integration to a later enhancement.
* **Rationale**:
  * Screenshot capture via `mss` works uniformly across native, Electron, and browser windows with minimal platform-specific fragility during initial milestones.
  * Accessibility metadata can improve coordinate precision and token efficiency later without blocking the core safety and execution loop (`M1`–`M6`).
* **Consequences**:
  * Requires macOS Screen Recording permission for the terminal/runtime host when `M3` is active.
  * Screen images transmitted to Gemini must be limited strictly to the context needed for the task (no continuous or unrelated background streaming).
  * Local screenshot retention must be minimized and excluded from Git to protect user privacy.

---

## ADR-004: Human-Supervised Execution

* **Status**: Accepted
* **Date**: 2026-12-31
* **Context**: Unsupervised UI automation risks unintended clicks, data loss, prompt-injected actions from untrusted screen content, or unauthorized external communication.
* **Decision**: Require explicit human supervision for desktop execution, beginning with mandatory terminal `y/n` approval per action, an independent default-deny permission engine, and an always-active emergency stop.
* **Rationale**:
  * Keeps the user in authoritative control of every side effect on their machine.
  * Independent permission enforcement and mandatory human approval reduce prompt-injection risk from untrusted on-screen text, because screen content cannot grant permissions, alter allowlists, or approve actions.
* **Consequences**:
  * Interactive approval latency is an expected part of Level 1 operation.
  * Rejected, timed-out, or ambiguous proposals fail closed (no action executed).

---

## ADR-005: Safety Before Control and Gradual Autonomy

* **Status**: Accepted
* **Date**: 2026-12-31
* **Context**: Enabling `PyAutoGUI` mouse/keyboard synthesis before policy checks and emergency stops are verified creates unacceptable operational risk during development.
* **Decision**:
  1. Use only a mocked approval gate for testing in `M1`, build and verify the full permission and safety engine in `M4` against a mocked executor, and **do not enable real desktop control (`M5`) before `M4` passes**.
  2. Structure autonomy into four explicit opt-in levels:
     * **Level 1**: Approve every individual action.
     * **Level 2**: Approve a bounded plan upfront, with explicit confirmation for consequential actions.
     * **Level 3**: Permit tested, low-risk actions inside explicitly allowlisted apps.
     * **Level 4**: Conditional autonomy within strict user-defined limits.
* **Rationale**:
  * Ensures safety gates are verified by automated tests prior to enabling real cursor/keyboard control.
  * Provides a controlled progression path without ever sacrificing emergency stop or audit logging.
* **Consequences**:
  * Development follows the strict `M1 → M2 → M3 → M4 (gate) → M5 → M6` order.
  * Consequential domains (purchases, password entry, destructive file operations, unapproved messaging) remain blocked in the MVP.

---

## ADR-006: Single Agent Before Multi-Agent Coordination

* **Status**: Accepted
* **Date**: 2026-12-31
* **Context**: Multi-agent topologies add coordination overhead, non-determinism, multiplied token cost, and harder safety attribution when controlling a single physical cursor and keyboard.
* **Decision**: Build and validate JARVIS AI as a **single-agent system** through `M6`, deferring any multi-agent evaluation until bounded planning (`M7`) or later, and only if empirically justified.
* **Rationale**:
  * A macOS desktop has a single active focus, cursor, and keyboard stream, which maps naturally to a serialized single-agent control loop.
  * Simplifies audit trails, error recovery, and permission attribution.
* **Consequences**:
  * `M1`–`M6` contain one deterministic orchestrator loop rather than agent-to-agent handoffs.

---

## ADR-007: Local-First macOS Deployment

* **Status**: Accepted
* **Date**: 2026-12-31
* **Context**: Desktop perception and UI control interact closely with personal workspace data and macOS system permissions, while multimodal reasoning relies on cloud-hosted Gemini inference.
* **Decision**: Target macOS as a **local-first (not fully offline)** runtime environment: store task state, configuration, and redacted audit logs locally in `SQLite`, and restrict network payloads to the Gemini API so that screen images sent to Gemini are limited strictly to the context needed for the task.
* **Rationale**:
  * Keeps user history, audit trails, and state under local user ownership without requiring a custom cloud backend, while being transparent that Gemini inference requires outbound API calls.
  * Limiting screen captures to task-relevant context minimizes data exposure to external model endpoints.
  * Focuses OS-specific screen capture, coordinate scaling (Retina/HiDPI), and later Accessibility/Tauri work on a single well-defined target platform.
* **Consequences**:
  * Outbound network access is required for Gemini API calls; offline operation is out of scope.
  * Platform-specific assumptions (macOS display scaling, permissions) are documented explicitly.
  * Local `.db` files, `.env` secrets, and temporary screenshots must remain gitignored and access-restricted.
