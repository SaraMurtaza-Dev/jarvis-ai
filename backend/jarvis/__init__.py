"""JARVIS AI — Local-first, human-supervised AI desktop assistant runtime.

Milestone 1–3 scope: Pydantic configuration validation, strict action/approval
contracts, provider-neutral Gemini model adapter, read-only `mss` screen
perception with retention controls, and testing-only mocked approval gate and
mocked executor. No full permission engine (`M4`) or real desktop control (`M5`)
is enabled yet.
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
from jarvis.perception import (
    CapturedFrame,
    CaptureRegion,
    DisplayMetadata,
    InvalidCaptureRegionError,
    MssScreenCapturer,
    ScreenCapturer,
    ScreenPerceptionError,
    ScreenPermissionError,
    cleanup_expired_screenshots_on_startup,
)
from jarvis.schemas import (
    ActionProposal,
    ActionType,
    ApprovalDecision,
    ApprovalStatus,
    MockExecutionRecord,
    StepOutcomeStatus,
)

__version__ = "0.3.0"

__all__ = [
    "ActionProposal",
    "ActionType",
    "ApprovalDecision",
    "ApprovalStatus",
    "CaptureRegion",
    "CapturedFrame",
    "DisplayMetadata",
    "GeminiModelProvider",
    "InvalidCaptureRegionError",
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
    "MssScreenCapturer",
    "ProposalRequest",
    "ScreenCapturer",
    "ScreenPerceptionError",
    "ScreenPermissionError",
    "StepOutcomeStatus",
    "TokenUsage",
    "VisualContext",
    "__version__",
    "cleanup_expired_screenshots_on_startup",
    "load_settings",
]
