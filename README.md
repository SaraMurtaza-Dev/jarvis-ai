# JARVIS AI

**Your AI. Your Computer. Your Control.**

JARVIS AI is a **local-first, human-supervised AI desktop assistant for macOS**. It observes task-relevant screen context, proposes structured candidate actions using Gemini, enforces independent permission rules, obtains explicit user approval, and executes approved actions within strict boundaries.

* **Local-first, not fully offline**: Task state, configuration, and redacted audit logs remain locally on macOS, while inference requests use the Gemini API with screen images restricted strictly to the context required for the active task.
* **Safety before control**: Built around a custom Python single-agent orchestration loop with mandatory Pydantic schema validation and independent approval gating. Real desktop control (`M5`) is strictly disabled until the full `M4` safety engine passes acceptance testing.

---

## Milestone Status

* **Current Milestone**: **M1 — Project Foundation** *(Complete — awaiting review before `M2`)*
  * Python 3.12+ workspace managed with `uv`
  * Pydantic v2 configuration loader (`backend/jarvis/config.py`) with `SecretStr` redaction
  * Strict Pydantic action & approval schemas (`backend/jarvis/schemas.py`)
  * Testing-only mocked proposal generator, mocked approval gate, and mocked loop harness (`backend/jarvis/mocks.py`)
  * Automated `pytest` unit test suite (`tests/`)
  * Canonical engineering documentation (`docs/`)

---

## Repository Structure

```text
jarvis-ai/
├── backend/jarvis/   # Python runtime: config, schemas, and M1 testing mocks
├── frontend/         # Reserved placeholder for Next.js dashboard (M10)
├── docs/             # Blueprint v2.1 (canonical), ADRs, Vision, PRD, SRS, Architecture, Backlog
├── tests/            # Pytest unit tests for configuration, schemas, and mandatory gating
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
