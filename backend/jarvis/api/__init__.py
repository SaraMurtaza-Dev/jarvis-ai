"""Milestone 9 local-first FastAPI control plane package."""

from jarvis.api.app import ApiHttpError, create_app
from jarvis.api.approvals import ApprovalBrokerError, HttpApprovalGate, PendingApprovalBroker
from jarvis.api.auth import LocalApiAuthConfig, is_loopback_host, verify_api_token
from jarvis.api.manager import LocalTaskManager, TaskManagerError
from jarvis.api.schemas import (
    ApiErrorResponse,
    ApiTaskState,
    ApprovalDecisionAckResponse,
    ApprovalDecisionRequest,
    AuditEventListResponse,
    DeleteResponse,
    EmergencyStopRequest,
    EmergencyStopResponse,
    HealthResponse,
    PendingApprovalsResponse,
    PendingApprovalView,
    RunListResponse,
    SubmitTaskRequest,
    SubmitVoiceTurnRequest,
    TaskStatusResponse,
    VoiceConsentUpdateRequest,
    VoiceStopRequest,
)

__all__ = [
    "ApiErrorResponse",
    "ApiHttpError",
    "ApiTaskState",
    "ApprovalBrokerError",
    "ApprovalDecisionAckResponse",
    "ApprovalDecisionRequest",
    "AuditEventListResponse",
    "DeleteResponse",
    "EmergencyStopRequest",
    "EmergencyStopResponse",
    "HealthResponse",
    "HttpApprovalGate",
    "LocalApiAuthConfig",
    "LocalTaskManager",
    "PendingApprovalBroker",
    "PendingApprovalView",
    "PendingApprovalsResponse",
    "RunListResponse",
    "SubmitTaskRequest",
    "SubmitVoiceTurnRequest",
    "TaskManagerError",
    "TaskStatusResponse",
    "VoiceConsentUpdateRequest",
    "VoiceStopRequest",
    "create_app",
    "is_loopback_host",
    "verify_api_token",
]
