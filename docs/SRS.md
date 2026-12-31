# Software Requirements Specification (SRS) — JARVIS AI

> Canonical specification: [BLUEPRINT.md](BLUEPRINT.md) (Version 2.1)

## 1. System Overview

JARVIS AI is a Python 3.12+ macOS desktop assistant runtime managed with `uv`. It implements a custom single-agent orchestration loop using Gemini for multimodal proposals, Pydantic v2 for data and schema validation, an independent permission engine (`M4`), `mss` for perception (`M3`), `PyAutoGUI` for approved execution (`M5`), and `SQLite` for local persistence (`M8`).

## 2. Functional Requirements

| ID | Requirement | Target Milestone |
| :--- | :--- | :--- |
| **FR-01** | Load and validate runtime settings from environment variables / `.env` using Pydantic, masking secrets (`SecretStr`) in diagnostic outputs. | `M1` |
| **FR-02** | Validate every candidate action against strict Pydantic schemas (`ActionProposal`), rejecting unknown fields, blank targets, and credential/password parameters. | `M1` |
| **FR-03** | Provide a mocked proposal generator and mocked approval gate for isolated testing prior to `M4` permission engine implementation. | `M1` |
| **FR-04** | Submit task context and task-scoped screen inputs to Gemini and parse structured Pydantic action proposals. | `M2` |
| **FR-05** | Require explicit user consent before screen capture; capture macOS screen context via `mss`, tracking logical vs. native vs. resized image dimensions, scoping images sent to Gemini strictly to task context, and purging expired local screenshots on startup and persist. | `M3` |
| **FR-06** | Enforce default-deny policies in an independent permission engine: app allowlists, step limits, timeouts, terminal `y/n` approval, secret blocking, and emergency stop. | `M4` |
| **FR-07** | Execute explicitly approved desktop actions via `PyAutoGUI` — strictly disabled until all `M4` safety acceptance tests pass. | `M5` |
| **FR-08** | Run the end-to-end single-agent loop (`observe → propose → validate → approve → act → verify`) and record redacted outcomes. | `M6` |
| **FR-09** | Persist redacted audit logs and task state locally in `SQLite` with configurable retention. | `M8` |
| **FR-10** | Expose local `FastAPI` endpoints (`M9`) and a `Next.js` dashboard (`M10`) for tasks, approvals, status, logs, and emergency stop. | `M9`–`M10` |

## 3. Nonfunctional Requirements

* **NFR-01 (Mandatory Gating & Safety)**: No execution path may reach the desktop executor without passing Pydantic schema validation, policy checks, and explicit approval. Automated `pytest` suites must verify that no action can bypass these checks.
* **NFR-02 (Prompt-Injection Risk Reduction)**: All on-screen text and imagery must be treated strictly as untrusted data. Independent permission enforcement and human approval ensure screen content cannot grant permissions or modify allowlists.
* **NFR-03 (Privacy & Local-First Scope)**: The system operates local-first (not fully offline). Local databases, logs, and temporary screenshots remain on macOS outside Git; screen images sent to Gemini are restricted to task-relevant context; secrets are never logged.
* **NFR-04 (Reliability & Determinism)**: All external calls and approval prompts enforce bounded timeouts and fail closed (deny execution) on error, timeout, or ambiguity.
* **NFR-05 (Maintainability)**: Python 3.12+ codebase managed with `uv`, modular package separation under `backend/jarvis`, typed Pydantic contracts, and automated `pytest` verification at every milestone gate.
* **NFR-06 (Performance Observability)**: Record empirical step latency and Gemini token consumption rather than relying on unmeasured assumptions.
