"""JARVIS AI — Milestone 1 Foundation Package.

Local-first, human-supervised desktop assistant runtime skeleton.
Milestone 1 contains configuration validation, data schemas, and testing-only
mocked proposal/approval/executor components. No real desktop control or live
model calls are enabled in Milestone 1.
"""

from jarvis.config import JarvisSettings, load_settings
from jarvis.mocks import (
    MockApprovalGate,
    MockDesktopExecutor,
    MockOrchestratorLoop,
    MockProposalGenerator,
)
from jarvis.schemas import (
    ActionProposal,
    ActionType,
    ApprovalDecision,
    ApprovalStatus,
    MockExecutionRecord,
    StepOutcomeStatus,
)

__version__ = "0.1.0"

__all__ = [
    "ActionProposal",
    "ActionType",
    "ApprovalDecision",
    "ApprovalStatus",
    "JarvisSettings",
    "MockApprovalGate",
    "MockDesktopExecutor",
    "MockExecutionRecord",
    "MockOrchestratorLoop",
    "MockProposalGenerator",
    "StepOutcomeStatus",
    "__version__",
    "load_settings",
]
