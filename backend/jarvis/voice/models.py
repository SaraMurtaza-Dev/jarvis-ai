"""Frozen Pydantic v2 domain contracts for Milestone 11 Voice Integration.

All contracts enforce strict typing (`extra="forbid"`, `frozen=True`), UTC-aware
timestamps, exact PCM audio duration & byte-size validation, default pattern
redaction on free-text fields, and non-authoritative voice boundaries.
"""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from jarvis.planning.models import AwareUTC
from jarvis.safety.redaction import SensitiveDataRedactor

MAX_AUDIO_CHUNK_BYTES = 65_536
MAX_TURN_AUDIO_BYTES = 1_920_000
MAX_TURN_DURATION_SECONDS = 30
MIN_TURN_DURATION_SECONDS = 1
DEFAULT_RETAINED_VOICE_TURNS = 50
MAX_RETAINED_VOICE_TURNS = 200
MAX_DRAFT_DESCRIPTION_LENGTH = 1000

_DEFAULT_REDACTOR = SensitiveDataRedactor()


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _require_strict_int(value: Any, *, field_name: str) -> int:
    if type(value) is not int:
        raise ValueError(f"{field_name} must be an integer (booleans and strings are rejected).")
    return value


def _require_strict_bool(value: Any, *, field_name: str) -> bool:
    if type(value) is not bool:
        raise ValueError(f"{field_name} must be a boolean.")
    return value


def _require_non_blank(value: str, *, field_name: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} must not be blank.")
    return cleaned


class VoiceSessionState(StrEnum):
    """Deterministic push-to-talk voice session lifecycle states."""

    IDLE = "idle"
    ARMED = "armed"
    CAPTURING = "capturing"
    STREAMING = "streaming"
    PROCESSING = "processing"
    STOPPED = "stopped"
    ERROR = "error"


class VoiceTurnStatus(StrEnum):
    """Terminal outcomes for a single bounded voice turn."""

    COMPLETED = "completed"
    CANCELLED = "cancelled"
    CONSENT_DENIED = "consent_denied"
    EMERGENCY_STOPPED = "emergency_stopped"
    TIMED_OUT = "timed_out"
    FAILED = "failed"


class VoiceReasonCode(StrEnum):
    """Machine-readable reason codes for voice turn and session transitions."""

    TURN_COMPLETED = "turn_completed"
    USER_CANCELLED = "user_cancelled"
    CONSENT_REQUIRED = "consent_required"
    CONSENT_REVOKED = "consent_revoked"
    EMERGENCY_STOP = "emergency_stop"
    TURN_TIMEOUT = "turn_timeout"
    SESSION_TIMEOUT = "session_timeout"
    AUDIO_LIMIT_EXCEEDED = "audio_limit_exceeded"
    PROVIDER_ERROR = "provider_error"
    PROVIDER_UNAVAILABLE = "provider_unavailable"
    ACTIVE_SESSION_CONFLICT = "active_session_conflict"
    INVALID_STATE_TRANSITION = "invalid_state_transition"


class AudioFormatSpec(BaseModel):
    """PCM audio format specification for bounded voice chunks."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    encoding: Literal["pcm_s16le"] = "pcm_s16le"
    sample_rate_hz: Literal[16000, 24000] = 16000
    channels: Literal[1] = 1
    sample_width_bytes: Literal[2] = 2

    @field_validator("sample_rate_hz", mode="before")
    @classmethod
    def _strict_sample_rate(cls, value: Any) -> int:
        val = _require_strict_int(value, field_name="sample_rate_hz")
        if val not in (16000, 24000):
            raise ValueError("sample_rate_hz must be 16000 or 24000.")
        return val

    @field_validator("channels", mode="before")
    @classmethod
    def _strict_channels(cls, value: Any) -> int:
        val = _require_strict_int(value, field_name="channels")
        if val != 1:
            raise ValueError("channels must be 1 (mono).")
        return val

    @field_validator("sample_width_bytes", mode="before")
    @classmethod
    def _strict_sample_width(cls, value: Any) -> int:
        val = _require_strict_int(value, field_name="sample_width_bytes")
        if val != 2:
            raise ValueError("sample_width_bytes must be 2 for pcm_s16le.")
        return val

    @property
    def frame_size_bytes(self) -> int:
        return self.channels * self.sample_width_bytes

    @property
    def bytes_per_second(self) -> int:
        return self.sample_rate_hz * self.channels * self.sample_width_bytes


class AudioChunk(BaseModel):
    """Strictly in-memory bounded PCM audio chunk; never persisted to disk or audit logs."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    sequence_number: int = Field(ge=0)
    pcm_bytes: bytes = Field(min_length=1, max_length=MAX_AUDIO_CHUNK_BYTES)
    audio_format: AudioFormatSpec = Field(default_factory=AudioFormatSpec)
    captured_at: AwareUTC = Field(default_factory=_utc_now)

    @field_validator("sequence_number", mode="before")
    @classmethod
    def _strict_sequence_number(cls, value: Any) -> int:
        val = _require_strict_int(value, field_name="sequence_number")
        if val < 0:
            raise ValueError("sequence_number must be >= 0.")
        return val

    @model_validator(mode="after")
    def _validate_pcm_frame_alignment(self) -> AudioChunk:
        frame_bytes = self.audio_format.frame_size_bytes
        if len(self.pcm_bytes) % frame_bytes != 0:
            raise ValueError(
                f"pcm_bytes length ({len(self.pcm_bytes)}) must be a multiple of "
                f"frame size ({frame_bytes} bytes)."
            )
        return self

    @property
    def duration_seconds(self) -> float:
        return len(self.pcm_bytes) / self.audio_format.bytes_per_second


class VoiceConsentStatus(BaseModel):
    """Snapshot of separated voice capture and cloud audio transmission consents."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    session_id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    local_microphone_capture: bool
    send_audio_to_gemini: bool
    emergency_stop_active: bool
    updated_at: AwareUTC = Field(default_factory=_utc_now)

    @field_validator("session_id", "task_id")
    @classmethod
    def _non_blank_ids(cls, value: str, info: Any) -> str:
        return _require_non_blank(value, field_name=info.field_name)

    @field_validator(
        "local_microphone_capture",
        "send_audio_to_gemini",
        "emergency_stop_active",
        mode="before",
    )
    @classmethod
    def _strict_bools(cls, value: Any, info: Any) -> bool:
        return _require_strict_bool(value, field_name=info.field_name)


class VoiceTaskDraft(BaseModel):
    """Non-authoritative task draft produced from voice; always requires human review."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    draft_id: str = Field(min_length=1)
    session_id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    redacted_task_description: str = Field(min_length=1, max_length=MAX_DRAFT_DESCRIPTION_LENGTH)
    suggested_app: str | None = None
    requires_human_review: Literal[True] = True
    created_at: AwareUTC = Field(default_factory=_utc_now)

    @field_validator("draft_id", "session_id", "task_id")
    @classmethod
    def _non_blank_ids(cls, value: str, info: Any) -> str:
        return _require_non_blank(value, field_name=info.field_name)

    @field_validator("redacted_task_description")
    @classmethod
    def _redact_description(cls, value: str) -> str:
        cleaned = _require_non_blank(value, field_name="redacted_task_description")
        return _DEFAULT_REDACTOR.redact_text(cleaned)

    @field_validator("suggested_app")
    @classmethod
    def _redact_optional_app(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = _require_non_blank(value, field_name="suggested_app")
        return _DEFAULT_REDACTOR.redact_text(cleaned)

    @field_validator("requires_human_review", mode="before")
    @classmethod
    def _strict_requires_review(cls, value: Any) -> Literal[True]:
        val = _require_strict_bool(value, field_name="requires_human_review")
        if val is not True:
            raise ValueError("requires_human_review must be boolean True.")
        return True


class VoiceTurnRequest(BaseModel):
    """Bounded in-memory voice turn request with strict PCM byte & duration enforcement."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    turn_id: str = Field(min_length=1)
    session_id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    audio_chunks: tuple[AudioChunk, ...] = Field(min_length=1)
    max_turn_seconds: int = Field(
        default=MAX_TURN_DURATION_SECONDS,
        ge=MIN_TURN_DURATION_SECONDS,
        le=MAX_TURN_DURATION_SECONDS,
    )
    request_audio_reply: bool = False

    @field_validator("turn_id", "session_id", "task_id")
    @classmethod
    def _non_blank_ids(cls, value: str, info: Any) -> str:
        return _require_non_blank(value, field_name=info.field_name)

    @field_validator("max_turn_seconds", mode="before")
    @classmethod
    def _strict_max_turn_seconds(cls, value: Any) -> int:
        val = _require_strict_int(value, field_name="max_turn_seconds")
        if val < MIN_TURN_DURATION_SECONDS or val > MAX_TURN_DURATION_SECONDS:
            raise ValueError(
                f"max_turn_seconds must be between {MIN_TURN_DURATION_SECONDS} "
                f"and {MAX_TURN_DURATION_SECONDS}."
            )
        return val

    @field_validator("request_audio_reply", mode="before")
    @classmethod
    def _strict_audio_reply(cls, value: Any) -> bool:
        return _require_strict_bool(value, field_name="request_audio_reply")

    @model_validator(mode="after")
    def _validate_audio_bounds(self) -> VoiceTurnRequest:
        total_bytes = sum(len(chunk.pcm_bytes) for chunk in self.audio_chunks)
        if total_bytes > MAX_TURN_AUDIO_BYTES:
            raise ValueError(
                f"Total audio payload ({total_bytes} bytes) exceeds maximum allowed "
                f"({MAX_TURN_AUDIO_BYTES} bytes)."
            )
        total_duration = sum(chunk.duration_seconds for chunk in self.audio_chunks)
        if total_duration > float(self.max_turn_seconds):
            raise ValueError(
                f"Actual PCM audio duration ({total_duration:.3f}s) exceeds "
                f"max_turn_seconds ({self.max_turn_seconds}s)."
            )
        return self

    @property
    def total_audio_bytes(self) -> int:
        return sum(len(chunk.pcm_bytes) for chunk in self.audio_chunks)

    @property
    def audio_duration_seconds(self) -> float:
        return sum(chunk.duration_seconds for chunk in self.audio_chunks)


class VoiceTurnMetadata(BaseModel):
    """Bounded in-memory audit metadata for a voice turn — zero raw audio or transcripts."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    turn_id: str = Field(min_length=1)
    session_id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    status: VoiceTurnStatus
    reason_code: VoiceReasonCode
    provider_name: str = Field(min_length=1)
    model_name: str = Field(min_length=1)
    audio_bytes_sent: int = Field(ge=0)
    audio_bytes_received: int = Field(ge=0)
    duration_ms: float = Field(ge=0.0)
    latency_ms: float = Field(ge=0.0)
    draft_created: bool
    error_message: str | None = None
    started_at: AwareUTC
    finished_at: AwareUTC

    @field_validator("turn_id", "session_id", "task_id", "provider_name", "model_name")
    @classmethod
    def _non_blank_strings(cls, value: str, info: Any) -> str:
        return _require_non_blank(value, field_name=info.field_name)

    @field_validator("audio_bytes_sent", "audio_bytes_received", mode="before")
    @classmethod
    def _strict_byte_counts(cls, value: Any, info: Any) -> int:
        val = _require_strict_int(value, field_name=info.field_name)
        if val < 0:
            raise ValueError(f"{info.field_name} must be >= 0.")
        return val

    @field_validator("draft_created", mode="before")
    @classmethod
    def _strict_draft_created(cls, value: Any) -> bool:
        return _require_strict_bool(value, field_name="draft_created")

    @field_validator("error_message")
    @classmethod
    def _redact_error_message(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _DEFAULT_REDACTOR.redact_text(value)


class VoiceTurnResult(BaseModel):
    """Ephemeral result returned for a single voice turn; transcripts are never persisted."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    metadata: VoiceTurnMetadata
    redacted_user_transcript: str = ""
    redacted_assistant_reply: str = ""
    task_draft: VoiceTaskDraft | None = None

    @field_validator("redacted_user_transcript", "redacted_assistant_reply")
    @classmethod
    def _redact_ephemeral_text(cls, value: str) -> str:
        return _DEFAULT_REDACTOR.redact_text(value)


class VoiceSessionSnapshot(BaseModel):
    """Current live status view for API and dashboard microphone/streaming indicators."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    session_id: str | None = None
    task_id: str | None = None
    state: VoiceSessionState = VoiceSessionState.IDLE
    consent: VoiceConsentStatus | None = None
    active_turn_id: str | None = None
    provider_name: str = Field(min_length=1)
    real_input_actions_enabled: Literal[False] = False
    voice_approvals_enabled: Literal[False] = False
    recent_turns: tuple[VoiceTurnMetadata, ...] = ()
    updated_at: AwareUTC = Field(default_factory=_utc_now)

    @field_validator("provider_name")
    @classmethod
    def _non_blank_provider(cls, value: str) -> str:
        return _require_non_blank(value, field_name="provider_name")

    @field_validator("real_input_actions_enabled", "voice_approvals_enabled", mode="before")
    @classmethod
    def _strict_false_locks(cls, value: Any, info: Any) -> Literal[False]:
        val = _require_strict_bool(value, field_name=info.field_name)
        if val is not False:
            raise ValueError(f"{info.field_name} must remain boolean False.")
        return False
