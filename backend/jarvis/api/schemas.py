"""Frozen Pydantic v2 request and response contracts for Milestone 9 local FastAPI API."""

from __future__ import annotations

import base64
import binascii
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from jarvis.orchestrator.models import LoopAuditEvent, TaskRunResult
from jarvis.planning.models import AwareUTC, PlanRunResult
from jarvis.safety.redaction import SensitiveDataRedactor
from jarvis.schemas import ApprovalStatus
from jarvis.storage.models import StoredTaskRunSummary
from jarvis.storage.sqlite import MAX_QUERY_LIMIT
from jarvis.voice.models import (
    MAX_AUDIO_CHUNK_BYTES,
    MAX_TURN_AUDIO_BYTES,
    MAX_TURN_DURATION_SECONDS,
    MIN_TURN_DURATION_SECONDS,
    AudioChunk,
    AudioFormatSpec,
    VoiceTurnRequest,
)

_DEFAULT_REDACTOR = SensitiveDataRedactor()
MAX_AUDIO_BASE64_LENGTH = 2_600_000


class ApiTaskState(StrEnum):
    """Lifecycle states for a task managed by the local FastAPI control plane."""

    QUEUED = "queued"
    RUNNING = "running"
    AWAITING_APPROVAL = "awaiting_approval"
    COMPLETED = "completed"
    REJECTED = "rejected"
    ABORTED = "aborted"
    FAILED = "failed"
    MAX_STEPS_REACHED = "max_steps_reached"


class HealthResponse(BaseModel):
    """Minimal liveness and capability lock status response."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: Literal["ok"] = "ok"
    real_input_actions_enabled: Literal[False] = False
    autonomy_default: Literal[1] = 1


class SubmitTaskRequest(BaseModel):
    """Strict, human-authorized task submission contract for Level 1 or Level 2 opt-in."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    task_id: str = Field(min_length=1)
    session_id: str | None = None
    task_description: str = Field(min_length=1)
    authorized_by: str = Field(min_length=1)
    authorized_app: str = Field(min_length=1)
    authorized_bundle_id: str = Field(min_length=1)
    allowed_apps: tuple[str, ...] = Field(min_length=1)
    allowed_actions: tuple[Literal["noop", "wait", "focus_app"], ...] = Field(min_length=1)
    explicit_human_authorization: Literal[True]
    autonomy_level: Literal[1, 2] = 1
    explicit_level2_opt_in: bool = False
    max_steps: int | None = None
    max_plan_steps: int | None = None

    @field_validator(
        "task_id",
        "task_description",
        "authorized_by",
        "authorized_app",
        "authorized_bundle_id",
    )
    @classmethod
    def _non_blank_required(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Field must not be blank.")
        return cleaned

    @field_validator("session_id")
    @classmethod
    def _non_blank_optional_session(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("session_id must not be blank when supplied.")
        return cleaned

    @field_validator("allowed_apps")
    @classmethod
    def _non_blank_allowed_apps(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        cleaned = tuple(dict.fromkeys(app.strip() for app in value if app.strip()))
        if not cleaned:
            raise ValueError("allowed_apps must contain at least one non-blank app name.")
        return cleaned

    @field_validator("explicit_human_authorization", mode="before")
    @classmethod
    def _strict_human_auth_bool(cls, value: Any) -> bool:
        if type(value) is not bool or value is not True:
            raise ValueError("explicit_human_authorization must be boolean True.")
        return value

    @field_validator("explicit_level2_opt_in", mode="before")
    @classmethod
    def _strict_opt_in_bool(cls, value: Any) -> bool:
        if type(value) is not bool:
            raise ValueError("explicit_level2_opt_in must be a boolean.")
        return value

    @field_validator("autonomy_level", mode="before")
    @classmethod
    def _strict_autonomy_level(cls, value: Any) -> int:
        if type(value) is not int or value not in (1, 2):
            raise ValueError("autonomy_level must be integer 1 or 2.")
        return value

    @field_validator("max_steps", mode="before")
    @classmethod
    def _strict_max_steps(cls, value: Any) -> int | None:
        if value is None:
            return None
        if type(value) is not int or value < 1:
            raise ValueError("max_steps must be None or a positive integer >= 1.")
        return value

    @field_validator("max_plan_steps", mode="before")
    @classmethod
    def _strict_max_plan_steps(cls, value: Any) -> int | None:
        if value is None:
            return None
        if type(value) is not int or not (1 <= value <= 100):
            raise ValueError("max_plan_steps must be None or an integer between 1 and 100.")
        return value

    @model_validator(mode="after")
    def _validate_autonomy_level_consistency(self) -> SubmitTaskRequest:
        if self.autonomy_level == 1:
            if self.explicit_level2_opt_in:
                raise ValueError("explicit_level2_opt_in cannot be True when autonomy_level=1.")
            if self.max_plan_steps is not None:
                raise ValueError("max_plan_steps must be None when autonomy_level=1.")
        else:
            if not self.explicit_level2_opt_in:
                raise ValueError("explicit_level2_opt_in must be True when autonomy_level=2.")
            if self.max_plan_steps is None:
                raise ValueError("max_plan_steps is required when autonomy_level=2.")
        return self


class PendingApprovalView(BaseModel):
    """Sanitized view of an approval awaiting human decision over local HTTP."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    approval_id: str = Field(min_length=1)
    kind: Literal["action", "plan"]
    session_id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    step_number: int = Field(ge=0)
    proposal_or_plan_id: str = Field(min_length=1)
    fingerprint_prefix: str = Field(min_length=12, max_length=12)
    target_app: str = Field(min_length=1)
    window_id: str = Field(min_length=1)
    target_hash_prefix: str = Field(min_length=12, max_length=12)
    risk_tier: str = Field(min_length=1)
    requires_explicit_yes: bool
    redacted_summary: str = Field(min_length=1)
    created_at: AwareUTC
    expires_at: AwareUTC

    @field_validator("redacted_summary")
    @classmethod
    def _redact_summary(cls, value: str) -> str:
        return _DEFAULT_REDACTOR.redact_text(value)


class PendingApprovalsResponse(BaseModel):
    """List of currently pending human approvals."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    items: tuple[PendingApprovalView, ...] = ()
    count: int = Field(ge=0)

    @model_validator(mode="after")
    def _validate_count(self) -> PendingApprovalsResponse:
        if self.count != len(self.items):
            raise ValueError("count must match len(items).")
        return self


class ApprovalDecisionRequest(BaseModel):
    """Human approval/denial payload bound to exact fingerprint and target hash prefixes."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    decision: Literal["approve", "deny"]
    fingerprint_prefix: str = Field(min_length=12, max_length=12)
    target_hash_prefix: str = Field(min_length=12, max_length=12)
    confirm_text: str | None = None
    reason: str = ""


class ApprovalDecisionAckResponse(BaseModel):
    """Acknowledgement returned when a pending approval decision is accepted."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    approval_id: str = Field(min_length=1)
    status: ApprovalStatus
    decided_at: AwareUTC


class EmergencyStopRequest(BaseModel):
    """Request body for latching per-session emergency stop."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    reason: str = "Emergency stop triggered via local API."


class EmergencyStopResponse(BaseModel):
    """Response confirming monotonic emergency-stop latch and persistence outcome."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    session_id: str = Field(min_length=1)
    emergency_stop_triggered: Literal[True] = True
    reason: str = Field(min_length=1)
    triggered_at: AwareUTC
    persisted: bool
    persistence_failed: bool = False
    persistence_error: str | None = None

    @field_validator("reason")
    @classmethod
    def _redact_reason(cls, value: str) -> str:
        return _DEFAULT_REDACTOR.redact_text(value)

    @field_validator("persistence_error")
    @classmethod
    def _redact_persistence_error(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _DEFAULT_REDACTOR.redact_text(value)

    @model_validator(mode="after")
    def _validate_persistence_fields(self) -> EmergencyStopResponse:
        if self.persistence_failed and not self.persistence_error:
            raise ValueError("persistence_error must be populated when persistence_failed=True.")
        if not self.persistence_failed and self.persistence_error is not None:
            raise ValueError("persistence_error must be None when persistence_failed=False.")
        return self


class TaskStatusResponse(BaseModel):
    """Sanitized live or terminal task status returned by the local API."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    task_id: str = Field(min_length=1)
    session_id: str = Field(min_length=1)
    autonomy_level: Literal[1, 2]
    state: ApiTaskState
    pending_approval: PendingApprovalView | None = None
    task_result: TaskRunResult | None = None
    plan_result: PlanRunResult | None = None
    persisted_run_id: str | None = None
    persistence_failed: bool = False
    persistence_error: str | None = None
    created_at: AwareUTC
    updated_at: AwareUTC

    @field_validator("persistence_error")
    @classmethod
    def _redact_error(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _DEFAULT_REDACTOR.redact_text(value)


class RunListResponse(BaseModel):
    """Paginated list of redacted persisted run summaries."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    items: tuple[StoredTaskRunSummary, ...] = ()
    count: int = Field(ge=0)
    limit: int = Field(ge=1, le=MAX_QUERY_LIMIT)
    offset: int = Field(ge=0)

    @model_validator(mode="after")
    def _validate_count(self) -> RunListResponse:
        if self.count != len(self.items):
            raise ValueError("count must match len(items).")
        return self


class AuditEventListResponse(BaseModel):
    """Paginated list of redacted persisted audit events."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    items: tuple[LoopAuditEvent, ...] = ()
    count: int = Field(ge=0)
    limit: int = Field(ge=1, le=MAX_QUERY_LIMIT)
    offset: int = Field(ge=0)

    @model_validator(mode="after")
    def _validate_count(self) -> AuditEventListResponse:
        if self.count != len(self.items):
            raise ValueError("count must match len(items).")
        return self


class DeleteResponse(BaseModel):
    """Confirmation of an explicit audit run or session deletion."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    resource_type: Literal["run", "session"]
    resource_id: str = Field(min_length=1)
    deleted: Literal[True] = True


class ApiErrorResponse(BaseModel):
    """Uniform, redacted error response returned for all non-2xx API outcomes."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    error_code: str = Field(min_length=1)
    message: str = Field(min_length=1)
    detail: dict[str, Any] | None = None

    @field_validator("message")
    @classmethod
    def _redact_message(cls, value: str) -> str:
        return _DEFAULT_REDACTOR.redact_text(value)


class VoiceConsentUpdateRequest(BaseModel):
    """Explicit grant or revocation of a single separated voice consent scope."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    task_id: str = Field(min_length=1)
    scope: Literal["local_microphone_capture", "send_audio_to_gemini"]
    granted: bool
    actor: str = Field(default="user", min_length=1)

    @field_validator("task_id", "actor")
    @classmethod
    def _non_blank_fields(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Field must not be blank.")
        return cleaned

    @field_validator("granted", mode="before")
    @classmethod
    def _strict_granted_bool(cls, value: Any) -> bool:
        if type(value) is not bool:
            raise ValueError("granted must be a boolean.")
        return value


class SubmitVoiceTurnRequest(BaseModel):
    """Bounded push-to-talk voice turn payload decoded strictly in memory."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    turn_id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    audio_base64: str = Field(min_length=1, max_length=MAX_AUDIO_BASE64_LENGTH)
    audio_format: AudioFormatSpec = Field(default_factory=AudioFormatSpec)
    max_turn_seconds: int = Field(
        default=MAX_TURN_DURATION_SECONDS,
        ge=MIN_TURN_DURATION_SECONDS,
        le=MAX_TURN_DURATION_SECONDS,
    )
    request_audio_reply: Literal[False] = False

    @field_validator("turn_id", "task_id")
    @classmethod
    def _non_blank_ids(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Field must not be blank.")
        return cleaned

    @field_validator("max_turn_seconds", mode="before")
    @classmethod
    def _strict_max_turn_seconds(cls, value: Any) -> int:
        if type(value) is not int or not (
            MIN_TURN_DURATION_SECONDS <= value <= MAX_TURN_DURATION_SECONDS
        ):
            raise ValueError(
                f"max_turn_seconds must be an integer between "
                f"{MIN_TURN_DURATION_SECONDS} and {MAX_TURN_DURATION_SECONDS}."
            )
        return value

    @field_validator("request_audio_reply", mode="before")
    @classmethod
    def _strict_false_audio_reply(cls, value: Any) -> Literal[False]:
        if type(value) is not bool or value is not False:
            raise ValueError("request_audio_reply must be boolean False.")
        return False

    def _decode_pcm_bytes(self) -> bytes:
        cleaned = self.audio_base64.strip()
        if not cleaned:
            raise ValueError("audio_base64 must not be blank.")
        try:
            raw = base64.b64decode(cleaned, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("audio_base64 is not valid base64.") from exc
        if not raw:
            raise ValueError("Decoded audio payload must not be empty.")
        if len(raw) > MAX_TURN_AUDIO_BYTES:
            raise ValueError(
                f"Decoded audio payload ({len(raw)} bytes) exceeds maximum allowed "
                f"({MAX_TURN_AUDIO_BYTES} bytes)."
            )
        frame_bytes = self.audio_format.frame_size_bytes
        if len(raw) % frame_bytes != 0:
            raise ValueError(
                f"Decoded PCM length ({len(raw)}) must be a multiple of {frame_bytes} bytes."
            )
        duration_seconds = len(raw) / self.audio_format.bytes_per_second
        if duration_seconds > float(self.max_turn_seconds):
            raise ValueError(
                f"Decoded PCM duration ({duration_seconds:.3f}s) exceeds "
                f"max_turn_seconds ({self.max_turn_seconds}s)."
            )
        return raw

    @model_validator(mode="after")
    def _validate_decoded_audio(self) -> SubmitVoiceTurnRequest:
        self._decode_pcm_bytes()
        return self

    def to_voice_turn_request(self, *, session_id: str) -> VoiceTurnRequest:
        """Decode base64 into bounded in-memory AudioChunks without echoing raw audio."""
        raw = self._decode_pcm_bytes()
        now = datetime.now(UTC)
        chunks: list[AudioChunk] = []
        seq = 0
        for offset in range(0, len(raw), MAX_AUDIO_CHUNK_BYTES):
            chunks.append(
                AudioChunk(
                    sequence_number=seq,
                    pcm_bytes=raw[offset : offset + MAX_AUDIO_CHUNK_BYTES],
                    audio_format=self.audio_format,
                    captured_at=now,
                )
            )
            seq += 1
        return VoiceTurnRequest(
            turn_id=self.turn_id,
            session_id=session_id,
            task_id=self.task_id,
            audio_chunks=tuple(chunks),
            max_turn_seconds=self.max_turn_seconds,
            request_audio_reply=False,
        )


class VoiceStopRequest(BaseModel):
    """Explicit operator request to stop the active voice session."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    reason: str = Field(default="User stopped voice session", min_length=1)

    @field_validator("reason")
    @classmethod
    def _clean_reason(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("reason must not be blank.")
        return _DEFAULT_REDACTOR.redact_text(cleaned)
