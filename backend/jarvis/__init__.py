"""JARVIS AI — Local-first, human-supervised AI desktop assistant runtime.

Milestone 1–2 scope: Pydantic configuration validation, strict action/approval
contracts, provider-neutral Gemini model adapter, and testing-only mocked
approval gate and mocked executor. No screen capture (`M3`), full permission
engine (`M4`), or real desktop control (`M5`) is enabled yet.
"""

from jarvis.config import JarvisSettings, load_settings
from jarvis.mocks import (
    MockApprovalGate,
    MockDesktopExecutor,
    MockOrchestratorLoop,
    MockProposalGenerator,
)
from jarvis.model import (
    GeminiModelProvider,
    ModelConfigurationError,
    ModelProposalResult,
    ModelProvider,
    ModelProviderError,
    ModelResponseValidationError,
    ModelTimeoutError,
    ProposalRequest,
    TokenUsage,
    VisualContext,
)
from jarvis.schemas import (
    ActionProposal,
    ActionType,
    ApprovalDecision,
    ApprovalStatus,
    MockExecutionRecord,
    StepOutcomeStatus,
)

__version__ = "0.2.0"

__all__ = [
    "ActionProposal",
    "ActionType",
    "ApprovalDecision",
    "ApprovalStatus",
    "GeminiModelProvider",
    "JarvisSettings",
    "MockApprovalGate",
    "MockDesktopExecutor",
    "MockExecutionRecord",
    "MockOrchestratorLoop",
    "MockProposalGenerator",
    "ModelConfigurationError",
    "ModelProposalResult",
    "ModelProvider",
    "ModelProviderError",
    "ModelResponseValidationError",
    "ModelTimeoutError",
    "ProposalRequest",
    "StepOutcomeStatus",
    "TokenUsage",
    "VisualContext",
    "__version__",
    "load_settings",
]
