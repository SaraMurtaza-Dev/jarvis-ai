# Product Requirements Document (PRD) — JARVIS AI

> Canonical specification: [BLUEPRINT.md](BLUEPRINT.md) (Version 2.1)

## 1. Problem & Product Goal

Users performing repetitive or multi-step desktop workflows on macOS face a trade-off between brittle static scripts and unsafe, opaque "autonomous" computer-use agents. JARVIS AI solves this by providing a **human-supervised, local-first desktop assistant** that observes task-relevant screen context, proposes structured candidate actions via Gemini, enforces strict local safety rules, obtains explicit user approval, and records redacted local audit trails.

## 2. User Persona & Operating Mode

* **Primary User**: A macOS user who wants assisted execution across explicitly chosen desktop applications while retaining step-by-step visibility, approval control, and immediate stop capability.
* **Network & Data Model**: **Local-first, not fully offline**. Local state, configuration, and audit logs live on the user's Mac; outbound network requests are limited to Gemini API inference payloads containing only the screen context required for the task.

## 3. Product Scope

### In Scope (MVP: `M1`–`M6`)
* CLI-driven task submission with explicit application scope.
* Task-scoped macOS screen capture (`mss` in `M3`) with minimal disk retention.
* Multimodal action proposal generation via Gemini (`M2`) validated through strict Pydantic schemas.
* Default-deny permission enforcement (`M4`) with terminal `y/n` approval prompts, application allowlists, step/timeout caps, secret redaction, and emergency stop.
* Gated `PyAutoGUI` desktop execution (`M5`, unlocked strictly after `M4` passes) and end-to-end supervised loop (`M6`).

### Out of Scope (Excluded from MVP)
* Autonomous purchases or financial transactions.
* Password, API key, PIN, or credential entry.
* Destructive file deletion or system configuration changes.
* Unapproved messaging, email sending, or external posting.
* Unrestricted background operation or multi-agent execution.

### Post-MVP Extensions (`M7`–`M12`)
* Bounded multi-step plan approval (`M7`), persistent `SQLite` history (`M8`), local `FastAPI` service (`M9`), `Next.js` web dashboard (`M10`), optional Gemini Live voice evaluation with explicit microphone consent (`M11`), and macOS Tauri packaging evaluation (`M12`).

## 4. User Experience & Supervision Levels (ADR-005)

* **Level 1 (MVP Default)**: Per-action approval (`y/n`) for every proposed desktop action.
* **Level 2 (Post-MVP)**: Upfront approval of a bounded plan, retaining individual confirmation for consequential steps.
* **Level 3 (Future)**: Tested low-risk actions permitted inside explicitly allowlisted apps.
* **Level 4 (Future)**: Conditional autonomy within strict user-defined limits.

Emergency stop and redacted audit logs are mandatory across all levels.

## 5. Success Metrics

* **Safety compliance**: Zero unapproved, expired, or policy-denied actions executed across unit and integration tests.
* **Task reliability**: Completion rate and clean failure-state reporting on approved low-risk workflows.
* **Operational telemetry**: Empirical measurement of per-step latency, Gemini API token cost, rejected proposal count, and safety blocks.
