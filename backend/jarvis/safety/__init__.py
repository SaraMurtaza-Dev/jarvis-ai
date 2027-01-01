"""Milestone 4 Safety Engine package for JARVIS AI.

Provides independent default-deny policy enforcement, terminal approval gating,
separated local-capture vs. Gemini-upload consent, step/time/rate limiters,
sensitive-data redaction, and permanently latched per-session emergency stop.
All desktop execution remains strictly mocked (`MockDesktopExecutor`).
"""

from jarvis.safety.approval import TerminalApprovalGate
from jarvis.safety.consent import (
    AudioTransmissionConsentError,
    ConsentedModelProvider,
    ConsentedScreenCapturer,
    ConsentError,
    ConsentManager,
    ConsentRecord,
    ConsentScope,
    LocalMicrophoneConsentError,
    LocalScreenConsentError,
    VisualTransmissionConsentError,
)
from jarvis.safety.emergency import EmergencyStopController
from jarvis.safety.limits import ExecutionLimiter, LimitCheckResult
from jarvis.safety.orchestrator import SafeMockOrchestrator
from jarvis.safety.policy import (
    BLOCKED_SENSITIVE_APPS,
    ActionRiskTier,
    PermissionEngine,
    PolicyEvaluation,
    classify_action_risk,
)
from jarvis.safety.redaction import REDACTED_PLACEHOLDER, SensitiveDataRedactor

__all__ = [
    "BLOCKED_SENSITIVE_APPS",
    "REDACTED_PLACEHOLDER",
    "ActionRiskTier",
    "AudioTransmissionConsentError",
    "ConsentError",
    "ConsentManager",
    "ConsentRecord",
    "ConsentScope",
    "ConsentedModelProvider",
    "ConsentedScreenCapturer",
    "EmergencyStopController",
    "ExecutionLimiter",
    "LimitCheckResult",
    "LocalMicrophoneConsentError",
    "LocalScreenConsentError",
    "PermissionEngine",
    "PolicyEvaluation",
    "SafeMockOrchestrator",
    "SensitiveDataRedactor",
    "TerminalApprovalGate",
    "VisualTransmissionConsentError",
    "classify_action_risk",
]
