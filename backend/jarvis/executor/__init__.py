"""Milestone 5 desktop execution package (Phase 5A: noop, wait, focus_app only).

Real `click` and `type_text` remain hard-disabled (`REAL_INPUT_ACTIONS_ENABLED = False`)
and require separate human authorization in a future milestone.
"""

from jarvis.executor.base import (
    M5_ALLOWED_DESKTOP_ACTIONS,
    REAL_INPUT_ACTIONS_ENABLED,
    AppIdentity,
    DesktopAuthorizationError,
    DesktopExecutionError,
    DesktopExecutionResult,
    DesktopExecutionStatus,
    DesktopExecutor,
    DesktopFailSafeTriggeredError,
    InputActionDisabledError,
    RealDesktopAuthorization,
    TargetStateChangedError,
    TargetStateVerifier,
    TargetVerificationError,
)
from jarvis.executor.macos import (
    MacOSDesktopExecutor,
    MockChunkedTextGuard,
    SessionApprovalLedger,
    get_session_approval_ledger,
)
from jarvis.executor.macos_verifier import (
    DisplayBounds,
    DockState,
    MacOSTargetStateVerifier,
    VisibleFrame,
    WindowEntry,
    WindowProbePayload,
)

__all__ = [
    "M5_ALLOWED_DESKTOP_ACTIONS",
    "REAL_INPUT_ACTIONS_ENABLED",
    "AppIdentity",
    "DesktopAuthorizationError",
    "DesktopExecutionError",
    "DesktopExecutionResult",
    "DesktopExecutionStatus",
    "DesktopExecutor",
    "DesktopFailSafeTriggeredError",
    "DisplayBounds",
    "DockState",
    "InputActionDisabledError",
    "MacOSDesktopExecutor",
    "MacOSTargetStateVerifier",
    "MockChunkedTextGuard",
    "RealDesktopAuthorization",
    "SessionApprovalLedger",
    "TargetStateChangedError",
    "TargetStateVerifier",
    "TargetVerificationError",
    "VisibleFrame",
    "WindowEntry",
    "WindowProbePayload",
    "get_session_approval_ledger",
]
