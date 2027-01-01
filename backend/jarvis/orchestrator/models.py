"""Frozen Milestone 6 orchestrator contracts and sanitized audit/result models.

Design invariants:
- Full `ActionProposal`, `TargetStateSnapshot`, `ApprovalDecision`, and
  `DesktopExecutionResult` objects remain strictly in ephemeral step-local memory
  for cryptographic/structural verification and are never retained in returned
  `LoopStepRecord` or `TaskRunResult` instances.
- Every model uses `ConfigDict(extra="forbid", frozen=True)`.
- Only 12-character prefixes of `screen_state_hash` and `proposal_fingerprint`
  are exposed in sanitized summaries and audit events.
- User/model-derived free text (`window_title`, `rationale`, `reason`, `detail`,
  `task_description`, and parameter keys) is redacted via `SensitiveDataRedactor`
  prior to storage; raw parameter values and raw screen pixels are never stored.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, field_validator

from jarvis.executor.base import DesktopExecutionResult, DesktopExecutionStatus
from jarvis.safety.redaction import REDACTED_PLACEHOLDER, SensitiveDataRedactor
from jarvis.schemas import (
    ActionProposal,
    ActionType,
    ApprovalDecision,
    ApprovalStatus,
    StepOutcomeStatus,
    TargetStateSnapshot,
)


class LoopStage(StrEnum):
    """Deterministic stages of the single-agent Milestone 6 execution loop."""

    PRE_STEP = "pre_step"
    OBSERVE = "observe"
    PROPOSE = "propose"
    VALIDATE = "validate"
    APPROVE = "approve"
    ACT = "act"
    VERIFY = "verify"
    TERMINATE = "terminate"


class TaskRunStatus(StrEnum):
    """Terminal lifecycle status of an orchestration run."""

    COMPLETED = "completed"
    REJECTED = "rejected"
    ABORTED = "aborted"
    FAILED = "failed"
    MAX_STEPS_REACHED = "max_steps_reached"


class TerminalReasonCode(StrEnum):
    """Stable machine-readable reason codes distinguishing all terminal outcomes."""

    TASK_COMPLETED = "task_completed"
    POLICY_DENIED = "policy_denied"
    ACTION_HARD_DISABLED = "action_hard_disabled"
    AUTHORIZATION_MISMATCH = "authorization_mismatch"
    APPROVAL_DENIED = "approval_denied"
    APPROVAL_EXPIRED = "approval_expired"
    EMERGENCY_STOP = "emergency_stop"
    CONSENT_DENIED = "consent_denied"
    TASK_TIMEOUT = "task_timeout"
    RATE_LIMIT_EXCEEDED = "rate_limit_exceeded"
    TARGET_STATE_CHANGED = "target_state_changed"
    UNEXPECTED_FOCUS = "unexpected_focus"
    PARTIAL_EXECUTION = "partial_execution"
    APPROVAL_REPLAY_BLOCKED = "approval_replay_blocked"
    OBSERVE_VERIFICATION_FAILED = "observe_verification_failed"
    VERIFY_FAILED = "verify_failed"
    MODEL_TIMEOUT = "model_timeout"
    MODEL_VALIDATION_FAILED = "model_validation_failed"
    MODEL_PROVIDER_ERROR = "model_provider_error"
    MODEL_WORKER_SATURATED = "model_worker_saturated"
    UNEXPECTED_ERROR = "unexpected_error"
    MAX_STEPS_REACHED = "max_steps_reached"
    PLAN_STEP_LIMIT_EXCEEDED = "plan_step_limit_exceeded"


_DEFAULT_REDACTOR = SensitiveDataRedactor()


def _sanitize_key_name(raw_key: str, redactor: SensitiveDataRedactor) -> str:
    key_str = str(raw_key)
    if SensitiveDataRedactor._is_sensitive_key(key_str):
        return REDACTED_PLACEHOLDER
    return redactor.redact_text(key_str)


def _sanitize_parameter_keys(
    proposal: ActionProposal,
    redactor: SensitiveDataRedactor,
) -> tuple[str, ...]:
    """Return sorted, sanitized parameter key names only (never raw parameter values)."""
    return tuple(sorted(_sanitize_key_name(str(raw_key), redactor) for raw_key in proposal.parameters))


class SanitizedTargetSummary(BaseModel):
    """Allowlisted, redacted target metadata (never exposes full 64-char hash)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    app_name: str = Field(min_length=1)
    bundle_id: str = Field(min_length=1)
    pid: int = Field(gt=0)
    window_id: str = Field(min_length=1)
    redacted_window_title: str = Field(min_length=1)
    screen_state_hash_prefix: str = Field(min_length=12, max_length=12)
    captured_at: datetime

    @field_validator(
        "app_name",
        "bundle_id",
        "window_id",
        "redacted_window_title",
        "screen_state_hash_prefix",
    )
    @classmethod
    def _strip_non_empty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Sanitized target summary fields must not be blank.")
        return cleaned

    @field_validator("redacted_window_title")
    @classmethod
    def _redact_window_title(cls, value: str) -> str:
        return _DEFAULT_REDACTOR.redact_text(value)

    @classmethod
    def from_snapshot(
        cls,
        snapshot: TargetStateSnapshot,
        redactor: SensitiveDataRedactor,
    ) -> SanitizedTargetSummary:
        """Build a sanitized summary from an ephemeral `TargetStateSnapshot`."""
        return cls(
            app_name=snapshot.app_name,
            bundle_id=snapshot.bundle_id,
            pid=snapshot.pid,
            window_id=snapshot.window_id,
            redacted_window_title=redactor.redact_text(snapshot.window_title),
            screen_state_hash_prefix=snapshot.screen_state_hash[:12],
            captured_at=snapshot.captured_at,
        )


class SanitizedProposalSummary(BaseModel):
    """Allowlisted, redacted proposal summary (sanitized keys only; zero parameter values)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    proposal_id: str = Field(min_length=1)
    action_type: ActionType
    target_app: str = Field(min_length=1)
    proposal_fingerprint_prefix: str = Field(min_length=12, max_length=12)
    parameter_keys: tuple[str, ...] = ()
    redacted_rationale: str = ""

    @field_validator("proposal_id", "target_app", "proposal_fingerprint_prefix")
    @classmethod
    def _strip_non_empty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Sanitized proposal summary fields must not be blank.")
        return cleaned

    @field_validator("redacted_rationale")
    @classmethod
    def _redact_rationale(cls, value: str) -> str:
        return _DEFAULT_REDACTOR.redact_text(value)

    @field_validator("parameter_keys")
    @classmethod
    def _redact_parameter_keys(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(_sanitize_key_name(k, _DEFAULT_REDACTOR) for k in value)

    @classmethod
    def from_proposal(
        cls,
        proposal: ActionProposal,
        redactor: SensitiveDataRedactor,
    ) -> SanitizedProposalSummary:
        """Build a sanitized summary from an ephemeral `ActionProposal`."""
        return cls(
            proposal_id=proposal.proposal_id,
            action_type=proposal.action_type,
            target_app=proposal.target_app,
            proposal_fingerprint_prefix=proposal.payload_fingerprint()[:12],
            parameter_keys=_sanitize_parameter_keys(proposal, redactor),
            redacted_rationale=redactor.redact_text(proposal.rationale),
        )


class SanitizedApprovalSummary(BaseModel):
    """Allowlisted, redacted approval decision summary."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: ApprovalStatus
    risk_tier: str | None = None
    target_bound: bool
    decided_at: datetime
    expires_at: datetime | None = None
    redacted_reason: str = ""

    @field_validator("redacted_reason")
    @classmethod
    def _redact_reason(cls, value: str) -> str:
        return _DEFAULT_REDACTOR.redact_text(value)

    @classmethod
    def from_decision(
        cls,
        decision: ApprovalDecision,
        redactor: SensitiveDataRedactor,
    ) -> SanitizedApprovalSummary:
        """Build a sanitized summary from an ephemeral `ApprovalDecision`."""
        return cls(
            status=decision.status,
            risk_tier=decision.risk_tier,
            target_bound=decision.target_snapshot is not None,
            decided_at=decision.decided_at,
            expires_at=decision.expires_at,
            redacted_reason=redactor.redact_text(decision.reason),
        )


class SanitizedExecutionSummary(BaseModel):
    """Allowlisted, redacted desktop execution summary."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: DesktopExecutionStatus
    executed: bool
    partial: bool
    completed_chunks: int = Field(default=0, ge=0)
    total_chunks: int = Field(default=0, ge=0)
    approval_invalidated: bool
    redacted_detail: str = ""
    recorded_at: datetime

    @field_validator("redacted_detail")
    @classmethod
    def _redact_detail(cls, value: str) -> str:
        return _DEFAULT_REDACTOR.redact_text(value)

    @classmethod
    def from_result(
        cls,
        result: DesktopExecutionResult,
        redactor: SensitiveDataRedactor,
    ) -> SanitizedExecutionSummary:
        """Build a sanitized summary from an ephemeral `DesktopExecutionResult`."""
        return cls(
            status=result.status,
            executed=result.executed,
            partial=result.partial,
            completed_chunks=result.completed_chunks,
            total_chunks=result.total_chunks,
            approval_invalidated=result.approval_invalidated,
            redacted_detail=redactor.redact_text(result.detail),
            recorded_at=result.recorded_at,
        )


class LoopAuditEvent(BaseModel):
    """Immutable, redacted stage-level audit event emitted by the M6 orchestrator."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    session_id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    step_number: int = Field(ge=0)
    stage: LoopStage
    status: str = Field(min_length=1)
    reason_code: TerminalReasonCode | None = None
    proposal_id: str | None = None
    action_type: ActionType | None = None
    target_app: str | None = None
    window_id: str | None = None
    screen_state_hash_prefix: str | None = Field(default=None, min_length=12, max_length=12)
    latency_ms: float = Field(default=0.0, ge=0.0)
    detail: str = ""
    recorded_at: datetime

    @field_validator("detail")
    @classmethod
    def _redact_detail(cls, value: str) -> str:
        return _DEFAULT_REDACTOR.redact_text(value)


class LoopStepRecord(BaseModel):
    """Immutable, sanitized per-step outcome record (no raw proposals/snapshots/decisions)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    step_number: int = Field(ge=1)
    pre_target: SanitizedTargetSummary | None = None
    proposal: SanitizedProposalSummary | None = None
    policy_allowed: bool | None = None
    policy_denial_code: str | None = None
    approval: SanitizedApprovalSummary | None = None
    execution: SanitizedExecutionSummary | None = None
    post_target: SanitizedTargetSummary | None = None
    state_changed: bool | None = None
    outcome: StepOutcomeStatus
    reason_code: TerminalReasonCode | None = None
    detail: str = ""
    duration_ms: float = Field(default=0.0, ge=0.0)
    recorded_at: datetime

    @field_validator("detail")
    @classmethod
    def _redact_detail(cls, value: str) -> str:
        return _DEFAULT_REDACTOR.redact_text(value)


class TaskRunResult(BaseModel):
    """Immutable, redacted terminal result of a Milestone 6 orchestration run."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    session_id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    redacted_task_description: str = Field(min_length=1)
    terminal_status: TaskRunStatus
    reason_code: TerminalReasonCode
    reason: str = ""
    steps_attempted: int = Field(ge=0)
    steps_completed: int = Field(ge=0)
    step_records: tuple[LoopStepRecord, ...] = ()
    audit_events: tuple[LoopAuditEvent, ...] = ()
    total_latency_ms: float = Field(ge=0.0)
    total_prompt_tokens: int = Field(default=0, ge=0)
    total_completion_tokens: int = Field(default=0, ge=0)
    total_tokens: int = Field(default=0, ge=0)
    started_at: datetime
    finished_at: datetime

    @field_validator("redacted_task_description", "reason")
    @classmethod
    def _redact_text_fields(cls, value: str) -> str:
        return _DEFAULT_REDACTOR.redact_text(value)
