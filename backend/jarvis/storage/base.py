"""Storage protocol and typed exception hierarchy for Milestone 8 local memory."""

from __future__ import annotations

from datetime import datetime
from typing import Protocol, runtime_checkable

from jarvis.orchestrator.models import LoopAuditEvent, LoopStage, TaskRunResult, TaskRunStatus
from jarvis.planning.models import PlanRunResult
from jarvis.storage.models import (
    PurgeResult,
    StoredSessionRecord,
    StoredTaskRunDetail,
    StoredTaskRunSummary,
)


class StorageError(Exception):
    """Base error for local SQLite storage and audit persistence failures."""


class StorageSchemaError(StorageError):
    """Raised when the SQLite database is malformed or has an incompatible schema."""


class StorageSecurityError(StorageError):
    """Raised when filesystem privacy, symlink, path, or session-identity invariants fail."""


class AuditPersistenceError(StorageError):
    """Raised when persisting a completed run fails while preserving the in-memory result."""

    def __init__(
        self,
        message: str,
        *,
        run_result: TaskRunResult | PlanRunResult,
    ) -> None:
        super().__init__(message)
        self.run_result = run_result


@runtime_checkable
class AuditStore(Protocol):
    """Read/write protocol for sanitized local audit and task-history persistence."""

    def record_session(
        self,
        session_id: str,
        *,
        authorized_by: str,
        created_at: datetime,
        emergency_stop_triggered: bool = False,
        emergency_stop_reason: str | None = None,
        emergency_stop_at: datetime | None = None,
    ) -> StoredSessionRecord: ...

    def record_emergency_stop(
        self,
        session_id: str,
        *,
        reason: str,
        triggered_at: datetime,
    ) -> None: ...

    def save_task_run(
        self,
        result: TaskRunResult,
        *,
        authorized_by: str = "user",
        emergency_stop_triggered: bool = False,
        emergency_stop_reason: str | None = None,
        emergency_stop_at: datetime | None = None,
    ) -> str: ...

    def save_plan_run(
        self,
        result: PlanRunResult,
        *,
        authorized_by: str = "user",
        emergency_stop_triggered: bool = False,
        emergency_stop_reason: str | None = None,
        emergency_stop_at: datetime | None = None,
    ) -> str: ...

    def get_session(self, session_id: str) -> StoredSessionRecord | None: ...

    def get_run(self, run_id: str) -> StoredTaskRunDetail | None: ...

    def list_runs(
        self,
        *,
        session_id: str | None = None,
        task_id: str | None = None,
        terminal_status: TaskRunStatus | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[StoredTaskRunSummary, ...]: ...

    def list_audit_events(
        self,
        *,
        run_id: str | None = None,
        session_id: str | None = None,
        task_id: str | None = None,
        stage: LoopStage | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[LoopAuditEvent, ...]: ...

    def delete_run(self, run_id: str) -> bool: ...

    def delete_session(self, session_id: str) -> bool: ...

    def purge_expired_records(self, *, now: datetime | None = None) -> PurgeResult: ...

    def close(self) -> None: ...
