# Project Vision — JARVIS AI

> Canonical specification: [BLUEPRINT.md](BLUEPRINT.md) (Version 2.1)

## Vision Statement

**JARVIS AI — Your AI. Your Computer. Your Control.**

JARVIS AI is a local-first, human-supervised AI desktop assistant for macOS that helps users complete routine desktop tasks safely without surrendering control of their machine. Rather than pursuing unrestricted computer autonomy, JARVIS AI prioritizes predictable execution, explicit human consent, and transparent local auditability.

## Core Principles

1. **Human Authority First**: Every desktop side effect is subordinate to explicit user authorization and an always-available emergency stop.
2. **Safety Before Control**: Permission enforcement, operational limits, and automated safety verification precede any real cursor or keyboard control.
3. **Local-First, Not Fully Offline**: Task state, configuration, and redacted audit logs remain locally stored on macOS (`SQLite`), while multimodal inference uses the Gemini API. Screen images transmitted to Gemini are restricted strictly to the visual context required for the active task.
4. **Independent Policy Enforcement**: Model outputs are treated exclusively as untrusted proposals. Pydantic validation, deterministic policy checks, and approval gates stand independently between model output and execution, reducing prompt-injection risk from on-screen content.
5. **Gradual, Opt-In Autonomy**: Execution begins at Level 1 (per-action human approval) and advances only through tested, bounded, opt-in stages.

## Target Environment & Boundaries

* **Platform**: macOS (local-first runtime).
* **Initial Scope**: Low-risk workflows inside explicitly allowlisted desktop applications under direct human supervision.
* **Explicit Exclusions**: Autonomous purchases, password/credential entry, destructive file or system operations, unapproved external messaging, and unsupervised background control.
