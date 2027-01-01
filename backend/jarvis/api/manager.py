"""Single-active-task local execution manager for Milestone 9 Phase 4 FastAPI API."""

from __future__ import annotations

import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from jarvis.api.approvals import PendingApprovalBroker
from jarvis.api.schemas import (
    ApiTaskState,
    EmergencyStopResponse,
    PendingApprovalView,
    SubmitTaskRequest,
    TaskStatusResponse,
)
from jarvis.config import JarvisSettings
from jarvis.executor.base import (
    DesktopAuthorizationError,
    RealDesktopAuthorization,
    TargetStateVerifier,
)
from jarvis.executor.macos import MacOSDesktopExecutor
from jarvis.model.base import ModelProvider
from jarvis.orchestrator.loop import ExecutionLoopOrchestrator
from jarvis.orchestrator.models import TaskRunResult
from jarvis.orchestrator.runner import BoundedPlanOrchestrator
from jarvis.planning.models import BoundedPlanOptIn, PlanProvider, PlanRunResult
from jarvis.safety.emergency import EmergencyStopController
from jarvis.safety.policy import PermissionEngine
from jarvis.safety.redaction import SensitiveDataRedactor
from jarvis.schemas import ActionType
from jarvis.storage.base import AuditPersistenceError, AuditStore

_TERMINAL_STATES: frozenset[ApiTaskState] = frozenset(
    {
        ApiTaskState.COMPLETED,
        ApiTaskState.REJECTED,
        ApiTaskState.ABORTED,
        ApiTaskState.FAILED,
        ApiTaskState.MAX_STEPS_REACHED,
    }
)


def _utc_now() -> datetime:
    return datetime.now(UTC)


class TaskManagerError(Exception):
    """Typed HTTP-mappable error raised by `LocalTaskManager`."""

    def __init__(self, message: str, *, status_code: int, error_code: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code


@dataclass
class _TaskEntry:
    task_id: str
    session_id: str
    autonomy_level: int
    state: ApiTaskState
    created_at: datetime
    updated_at: datetime
    pending_approval: PendingApprovalView | None = None
    task_result: TaskRunResult | None = None
    plan_result: PlanRunResult | None = None
    persisted_run_id: str | None = None
    persistence_failed: bool = False
    persistence_error: str | None = None

    def to_response(self) -> TaskStatusResponse:
        return TaskStatusResponse(
            task_id=self.task_id,
            session_id=self.session_id,
            autonomy_level=1 if self.autonomy_level == 1 else 2,
            state=self.state,
            pending_approval=self.pending_approval,
            task_result=self.task_result,
            plan_result=self.plan_result,
            persisted_run_id=self.persisted_run_id,
            persistence_failed=self.persistence_failed,
            persistence_error=self.persistence_error,
            created_at=self.created_at,
            updated_at=self.updated_at,
        )


class LocalTaskManager:
    """Serialized single-active-task manager bridging FastAPI to Level 1 & Level 2 orchestrators."""

    def __init__(
        self,
        *,
        settings: JarvisSettings,
        target_verifier: (
            TargetStateVerifier
            | Callable[[SubmitTaskRequest, EmergencyStopController], TargetStateVerifier]
            | None
        ) = None,
        model_provider: ModelProvider | None = None,
        plan_provider: PlanProvider | None = None,
        desktop_executor_factory: (
            Callable[
                [
                    SubmitTaskRequest,
                    EmergencyStopController,
                    TargetStateVerifier,
                    SensitiveDataRedactor,
                ],
                MacOSDesktopExecutor,
            ]
            | None
        ) = None,
        audit_store: AuditStore | None = None,
        redactor: SensitiveDataRedactor | None = None,
        max_retained_tasks: int = 100,
        approval_timeout_seconds: float | None = None,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        if (
            isinstance(max_retained_tasks, bool)
            or not isinstance(max_retained_tasks, int)
            or max_retained_tasks < 1
        ):
            raise ValueError("max_retained_tasks must be an integer >= 1.")
        if audit_store is not None and not isinstance(audit_store, AuditStore):
            raise TypeError("audit_store must implement the AuditStore protocol.")

        self._settings = settings
        self._target_verifier = target_verifier
        self._model_provider = model_provider
        self._plan_provider = plan_provider
        self._desktop_executor_factory = desktop_executor_factory
        self._audit_store = audit_store
        self._redactor = redactor or SensitiveDataRedactor.from_settings(settings)
        self._max_retained_tasks = max_retained_tasks
        self._approval_timeout_seconds = approval_timeout_seconds
        self._clock = clock

        self._lock = threading.Lock()
        self._tasks: dict[str, _TaskEntry] = {}
        self._sessions: dict[str, EmergencyStopController] = {}
        self._active_task_id: str | None = None
        self._active_thread: threading.Thread | None = None

        self._broker = PendingApprovalBroker(
            clock=clock,
            on_state_change=self._on_approval_state_change,
        )

    @property
    def broker(self) -> PendingApprovalBroker:
        """Pending approval broker backing HTTP approval endpoints."""
        return self._broker

    @property
    def max_retained_tasks(self) -> int:
        return self._max_retained_tasks

    def _on_approval_state_change(
        self, task_id: str, view: PendingApprovalView | None
    ) -> None:
        now = self._clock()
        with self._lock:
            entry = self._tasks.get(task_id)
            if entry is None or entry.state in _TERMINAL_STATES:
                return
            if view is not None:
                entry.state = ApiTaskState.AWAITING_APPROVAL
                entry.pending_approval = view
            else:
                entry.pending_approval = None
                if entry.state == ApiTaskState.AWAITING_APPROVAL:
                    entry.state = ApiTaskState.RUNNING
            entry.updated_at = now

    def _evict_terminal_tasks_locked(self) -> None:
        while len(self._tasks) > self._max_retained_tasks:
            terminal_candidates = [
                entry for entry in self._tasks.values() if entry.state in _TERMINAL_STATES
            ]
            if not terminal_candidates:
                break
            oldest = min(terminal_candidates, key=lambda e: (e.updated_at, e.created_at))
            self._tasks.pop(oldest.task_id, None)

    def _resolve_verifier(
        self,
        request: SubmitTaskRequest,
        stop: EmergencyStopController,
    ) -> TargetStateVerifier:
        if self._target_verifier is None:
            raise TaskManagerError(
                "TargetStateVerifier is not configured on LocalTaskManager.",
                status_code=503,
                error_code="VERIFIER_UNAVAILABLE",
            )
        if callable(self._target_verifier):
            return self._target_verifier(request, stop)
        return self._target_verifier

    def _build_executor(
        self,
        request: SubmitTaskRequest,
        stop: EmergencyStopController,
        verifier: TargetStateVerifier,
    ) -> MacOSDesktopExecutor:
        if self._desktop_executor_factory is not None:
            return self._desktop_executor_factory(request, stop, verifier, self._redactor)
        return MacOSDesktopExecutor(
            settings=self._settings,
            emergency_stop=stop,
            target_verifier=verifier,
            redactor=self._redactor,
            clock=self._clock,
        )

    def submit_task(self, request: SubmitTaskRequest) -> TaskStatusResponse:
        """Validate, register, and start a single supervised Level 1 or Level 2 task."""
        now = self._clock()
        redacted_auth_by = self._redactor.redact_text(request.authorized_by)

        with self._lock:
            if self._active_task_id is not None:
                raise TaskManagerError(
                    f"Another task ('{self._active_task_id}') is currently active; "
                    "only one active task is permitted at a time.",
                    status_code=409,
                    error_code="ACTIVE_TASK_CONFLICT",
                )
            if request.task_id in self._tasks:
                raise TaskManagerError(
                    f"Task '{request.task_id}' already exists.",
                    status_code=409,
                    error_code="DUPLICATE_TASK_ID",
                )

            session_id = request.session_id or f"sess-{uuid.uuid4().hex[:12]}"

            existing_stop = self._sessions.get(session_id)
            if existing_stop is not None:
                if existing_stop.authorized_by != request.authorized_by:
                    raise TaskManagerError(
                        f"Conflicting session_id reuse for '{session_id}': "
                        "bound to a different authorized_by principal.",
                        status_code=409,
                        error_code="SESSION_IDENTITY_CONFLICT",
                    )
                stop = existing_stop
            else:
                if self._audit_store is not None:
                    stored_sess = self._audit_store.get_session(session_id)
                    if stored_sess is not None and stored_sess.authorized_by != redacted_auth_by:
                        raise TaskManagerError(
                            f"Conflicting session_id reuse for '{session_id}': "
                            "persisted session is bound to a different authorized_by principal.",
                            status_code=409,
                            error_code="SESSION_IDENTITY_CONFLICT",
                        )
                stop = EmergencyStopController(
                    session_id=session_id,
                    authorized_by=request.authorized_by,
                    clock=self._clock,
                )

            verifier = self._resolve_verifier(request, stop)
            if request.autonomy_level == 1 and self._model_provider is None:
                raise TaskManagerError(
                    "ModelProvider is not configured for Level 1 execution.",
                    status_code=503,
                    error_code="PROVIDER_UNAVAILABLE",
                )
            if request.autonomy_level == 2 and self._plan_provider is None:
                raise TaskManagerError(
                    "PlanProvider is not configured for Level 2 execution.",
                    status_code=503,
                    error_code="PROVIDER_UNAVAILABLE",
                )

            allowed_action_enums = tuple(ActionType(a) for a in request.allowed_actions)
            try:
                authorization = RealDesktopAuthorization(
                    session_id=session_id,
                    task_id=request.task_id,
                    authorized_app=request.authorized_app,
                    authorized_bundle_id=request.authorized_bundle_id,
                    allowed_actions=allowed_action_enums,
                    authorized_by=request.authorized_by,
                    explicit_human_authorization=True,
                    granted_at=now,
                )
                policy = PermissionEngine(
                    self._settings,
                    emergency_stop=stop,
                    task_allowed_apps=request.allowed_apps,
                )
                gate = self._broker.create_gate(
                    settings=self._settings,
                    emergency_stop=stop,
                    redactor=self._redactor,
                    timeout_seconds=self._approval_timeout_seconds,
                )
                executor = self._build_executor(request, stop, verifier)

                orchestrator: ExecutionLoopOrchestrator | BoundedPlanOrchestrator
                if request.autonomy_level == 1:
                    assert self._model_provider is not None
                    orchestrator = ExecutionLoopOrchestrator(
                        task_id=request.task_id,
                        task_description=request.task_description,
                        settings=self._settings,
                        emergency_stop=stop,
                        target_verifier=verifier,
                        model_provider=self._model_provider,
                        permission_engine=policy,
                        approval_gate=gate,  # type: ignore[arg-type]
                        desktop_executor=executor,
                        authorization=authorization,
                        audit_store=self._audit_store,
                        redactor=self._redactor,
                        max_steps=request.max_steps,
                        clock=self._clock,
                    )
                else:
                    assert self._plan_provider is not None
                    assert request.max_plan_steps is not None
                    opt_in = BoundedPlanOptIn(
                        session_id=session_id,
                        task_id=request.task_id,
                        explicit_level2_opt_in=True,
                        max_plan_steps=request.max_plan_steps,
                        authorized_by=request.authorized_by,
                        granted_at=now,
                    )
                    orchestrator = BoundedPlanOrchestrator(
                        task_id=request.task_id,
                        task_description=request.task_description,
                        settings=self._settings,
                        opt_in=opt_in,
                        emergency_stop=stop,
                        target_verifier=verifier,
                        plan_provider=self._plan_provider,
                        permission_engine=policy,
                        approval_gate=gate,  # type: ignore[arg-type]
                        desktop_executor=executor,
                        authorization=authorization,
                        audit_store=self._audit_store,
                        redactor=self._redactor,
                        max_steps=request.max_steps,
                        clock=self._clock,
                    )
            except (DesktopAuthorizationError, PermissionError) as exc:
                raise TaskManagerError(
                    self._redactor.redact_text(str(exc)),
                    status_code=403,
                    error_code="AUTHORIZATION_DENIED",
                ) from None
            except ValueError as exc:
                raise TaskManagerError(
                    self._redactor.redact_text(str(exc)),
                    status_code=422,
                    error_code="VALIDATION_ERROR",
                ) from None

            self._sessions[session_id] = stop
            entry = _TaskEntry(
                task_id=request.task_id,
                session_id=session_id,
                autonomy_level=request.autonomy_level,
                state=ApiTaskState.QUEUED,
                created_at=now,
                updated_at=now,
            )
            self._tasks[request.task_id] = entry
            self._active_task_id = request.task_id

            worker = threading.Thread(
                target=self._run_worker,
                args=(entry, orchestrator),
                daemon=True,
            )
            self._active_thread = worker
            worker.start()

            return entry.to_response()

    def _run_worker(
        self,
        entry: _TaskEntry,
        orchestrator: ExecutionLoopOrchestrator | BoundedPlanOrchestrator,
    ) -> None:
        with self._lock:
            entry.state = ApiTaskState.RUNNING
            entry.updated_at = self._clock()

        try:
            result = orchestrator.run()
            persisted_id = orchestrator.last_persisted_run_id
            with self._lock:
                entry.pending_approval = None
                entry.state = ApiTaskState(result.terminal_status.value)
                if isinstance(result, PlanRunResult):
                    entry.plan_result = result
                else:
                    entry.task_result = result
                entry.persisted_run_id = persisted_id
                entry.persistence_failed = False
                entry.persistence_error = None
                entry.updated_at = self._clock()
        except AuditPersistenceError as exc:
            preserved = exc.run_result
            redacted_err = self._redactor.redact_text(str(exc))
            with self._lock:
                entry.pending_approval = None
                entry.state = ApiTaskState(preserved.terminal_status.value)
                if isinstance(preserved, PlanRunResult):
                    entry.plan_result = preserved
                else:
                    entry.task_result = preserved
                entry.persisted_run_id = None
                entry.persistence_failed = True
                entry.persistence_error = redacted_err
                entry.updated_at = self._clock()
        except Exception as exc:  # noqa: BLE001
            redacted_err = self._redactor.redact_text(f"{type(exc).__name__}: {exc}")
            with self._lock:
                entry.pending_approval = None
                entry.state = ApiTaskState.FAILED
                entry.persistence_failed = False
                entry.persistence_error = redacted_err
                entry.updated_at = self._clock()
        finally:
            with self._lock:
                entry.pending_approval = None
                if self._active_task_id == entry.task_id:
                    self._active_task_id = None
                    self._active_thread = None
                self._evict_terminal_tasks_locked()

    def get_task_status(self, task_id: str) -> TaskStatusResponse:
        cleaned = task_id.strip()
        with self._lock:
            entry = self._tasks.get(cleaned)
            if entry is None:
                raise TaskManagerError(
                    f"Task '{cleaned}' not found.",
                    status_code=404,
                    error_code="NOT_FOUND",
                )
            return entry.to_response()

    def trigger_emergency_stop(
        self,
        session_id: str,
        *,
        reason: str,
    ) -> EmergencyStopResponse:
        """Latch live emergency stop first, wake approvals, and record in SQLite if present."""
        cleaned = session_id.strip()
        redacted_reason = self._redactor.redact_text(
            reason.strip() or "Emergency stop triggered via local API."
        )

        with self._lock:
            live_controller = self._sessions.get(cleaned)

        if live_controller is not None:
            live_controller.trigger(redacted_reason)
            self._broker.notify_emergency_stop(cleaned)
            triggered_at = live_controller.triggered_at or self._clock()
            effective_reason = self._redactor.redact_text(
                live_controller.reason or redacted_reason
            )

            persisted = False
            persistence_failed = False
            persistence_error: str | None = None

            if self._audit_store is not None:
                try:
                    existing_stored = self._audit_store.get_session(cleaned)
                    if existing_stored is not None:
                        self._audit_store.record_emergency_stop(
                            cleaned,
                            reason=effective_reason,
                            triggered_at=triggered_at,
                        )
                        persisted = True
                except Exception as exc:  # noqa: BLE001
                    persistence_failed = True
                    persistence_error = self._redactor.redact_text(
                        f"{type(exc).__name__}: {exc}"
                    )

            return EmergencyStopResponse(
                session_id=cleaned,
                emergency_stop_triggered=True,
                reason=effective_reason,
                triggered_at=triggered_at,
                persisted=persisted,
                persistence_failed=persistence_failed,
                persistence_error=persistence_error,
            )

        # No live session: check persisted SQLite session.
        if self._audit_store is None:
            raise TaskManagerError(
                f"Session '{cleaned}' not found.",
                status_code=404,
                error_code="NOT_FOUND",
            )
        stored = self._audit_store.get_session(cleaned)
        if stored is None:
            raise TaskManagerError(
                f"Session '{cleaned}' not found.",
                status_code=404,
                error_code="NOT_FOUND",
            )

        now = self._clock()
        self._audit_store.record_emergency_stop(
            cleaned,
            reason=redacted_reason,
            triggered_at=now,
        )
        updated = self._audit_store.get_session(cleaned)
        final_at = (
            updated.emergency_stop_at
            if updated is not None and updated.emergency_stop_at is not None
            else now
        )
        final_reason = (
            updated.emergency_stop_reason
            if updated is not None and updated.emergency_stop_reason is not None
            else redacted_reason
        )
        return EmergencyStopResponse(
            session_id=cleaned,
            emergency_stop_triggered=True,
            reason=self._redactor.redact_text(final_reason),
            triggered_at=final_at,
            persisted=True,
            persistence_failed=False,
            persistence_error=None,
        )

    def shutdown(self, *, timeout_seconds: float = 2.0) -> None:
        """Gracefully latch emergency stops, wake pending approvals, and join active worker."""
        with self._lock:
            session_items = list(self._sessions.items())
            worker = self._active_thread

        for sid, controller in session_items:
            controller.trigger("Local API server shutdown.")
            self._broker.notify_emergency_stop(sid)

        if worker is not None and worker.is_alive():
            worker.join(timeout=timeout_seconds)
