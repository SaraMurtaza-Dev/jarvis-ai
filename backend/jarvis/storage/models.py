"""Immutable Pydantic query and storage models for Milestone 8 SQLite memory."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from jarvis.orchestrator.models import (
    LoopAuditEvent,
    LoopStepRecord,
    TaskRunStatus,
    TerminalReasonCode,
)
from jarvis.planning.models import AwareUTC
from jarvis.safety.redaction import SensitiveDataRedactor

_DEFAULT_REDACTOR = SensitiveDataRedactor()


class StoredSessionRecord(BaseModel):
    """Immutable, redacted session metadata persisted in local SQLite."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    session_id: str = Field(min_length=1)
    authorized_by: str = Field(min_length=1)
    created_at: AwareUTC
    expires_at: AwareUTC
    emergency_stop_triggered: bool = False
    emergency_stop_reason: str | None = None
    emergency_stop_at: AwareUTC | None = None

    @field_validator("emergency_stop_reason")
    @classmethod
    def _redact_stop_reason(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _DEFAULT_REDACTOR.redact_text(value)


class StoredTaskRunSummary(BaseModel):
    """Immutable, redacted summary of a persisted Level 1 or Level 2 run."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str = Field(min_length=1)
    session_id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    autonomy_level: Literal[1, 2]
    redacted_task_description: str = Field(min_length=1)
    plan_id: str | None = None
    plan_fingerprint_prefix: str | None = Field(default=None, min_length=12, max_length=12)
    plan_approved: bool = False
    terminal_status: TaskRunStatus
    reason_code: TerminalReasonCode
    reason: str = ""
    steps_planned: int = Field(default=0, ge=0)
    steps_attempted: int = Field(default=0, ge=0)
    steps_completed: int = Field(default=0, ge=0)
    total_prompt_tokens: int = Field(default=0, ge=0)
    total_completion_tokens: int = Field(default=0, ge=0)
    total_tokens: int = Field(default=0, ge=0)
    total_latency_ms: float = Field(ge=0.0)
    started_at: AwareUTC
    finished_at: AwareUTC
    expires_at: AwareUTC

    @field_validator("redacted_task_description", "reason")
    @classmethod
    def _redact_text_fields(cls, value: str) -> str:
        return _DEFAULT_REDACTOR.redact_text(value)


class StoredTaskRunDetail(BaseModel):
    """Complete redacted detail view of a persisted run, its steps, and audit events."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    summary: StoredTaskRunSummary
    step_records: tuple[LoopStepRecord, ...] = ()
    audit_events: tuple[LoopAuditEvent, ...] = ()


class PurgeResult(BaseModel):
    """Summary of an expired-record retention cleanup pass."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    runs_deleted: int = Field(ge=0)
    sessions_deleted: int = Field(ge=0)
    purged_at: AwareUTC
