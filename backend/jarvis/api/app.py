"""Local-first FastAPI application factory and Phase 3 health/audit/retention routes (M9).

Phase 3 scope:
- Loopback-only Host header enforcement (`400 INVALID_HOST` on non-loopback).
- Constant-time local API token authentication (`401 UNAUTHORIZED`) on all routes
  except minimal `GET /api/v1/health`.
- Uniform redacted `ApiErrorResponse` for all non-2xx outcomes (`422 VALIDATION_ERROR`
  for all Pydantic body/path/query validation errors; zero raw input values or secrets).
- Read-only audit querying (`sessions`, `runs`, `audit-events`), explicit deletion
  (`runs`, `sessions`), and retention purge (`POST /api/v1/retention/purge`).
- Phase 4 live task intake, approval submission, and emergency-stop routes are not
  wired yet.
"""

from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from jarvis.api.approvals import ApprovalBrokerError
from jarvis.api.auth import (
    LocalApiAuthConfig,
    extract_presented_token,
    is_loopback_host,
    verify_api_token,
)
from jarvis.api.manager import LocalTaskManager, TaskManagerError
from jarvis.api.schemas import (
    ApiErrorResponse,
    ApprovalDecisionAckResponse,
    ApprovalDecisionRequest,
    AuditEventListResponse,
    DeleteResponse,
    EmergencyStopRequest,
    EmergencyStopResponse,
    HealthResponse,
    PendingApprovalsResponse,
    RunListResponse,
    SubmitTaskRequest,
    SubmitVoiceTurnRequest,
    TaskStatusResponse,
    VoiceConsentUpdateRequest,
    VoiceStopRequest,
)
from jarvis.config import JarvisSettings, load_settings
from jarvis.orchestrator.models import LoopStage, TaskRunStatus
from jarvis.safety.consent import ConsentScope
from jarvis.safety.redaction import SensitiveDataRedactor
from jarvis.storage.base import AuditStore, StorageError, StorageSecurityError
from jarvis.storage.models import (
    PurgeResult,
    StoredSessionRecord,
    StoredTaskRunDetail,
)
from jarvis.storage.sqlite import MAX_QUERY_LIMIT
from jarvis.voice.base import VoiceProviderError, VoiceStateError
from jarvis.voice.gemini_live import _build_gemini_live_voice_manager
from jarvis.voice.models import (
    VoiceConsentStatus,
    VoiceReasonCode,
    VoiceSessionSnapshot,
    VoiceTurnResult,
    VoiceTurnStatus,
)
from jarvis.voice.session import VoiceSessionManager


class ApiHttpError(Exception):
    """Structured HTTP error serialized as `ApiErrorResponse`."""

    def __init__(
        self,
        *,
        status_code: int,
        error_code: str,
        message: str,
        detail: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code
        self.message = message
        self.detail = detail


def _error_response(
    *,
    status_code: int,
    error_code: str,
    message: str,
    redactor: SensitiveDataRedactor,
    detail: dict[str, Any] | None = None,
) -> JSONResponse:
    scrubbed_msg = redactor.redact_text(message)
    scrubbed_detail = redactor.redact_mapping(detail) if detail is not None else None
    payload = ApiErrorResponse(
        error_code=error_code,
        message=scrubbed_msg,
        detail=scrubbed_detail,
    )
    return JSONResponse(status_code=status_code, content=payload.model_dump(mode="json"))


def create_app(
    *,
    settings: JarvisSettings | None = None,
    audit_store: AuditStore | None = None,
    task_manager: LocalTaskManager | None = None,
    voice_manager: VoiceSessionManager | None = None,
    voice_session_factory: Callable[[str, Any], AbstractAsyncContextManager[Any]] | None = None,
    redactor: SensitiveDataRedactor | None = None,
    api_token: str | None = None,
    allow_test_host: bool = False,
) -> FastAPI:
    """Create the local-first JARVIS FastAPI application (Milestones 9 & 11)."""
    resolved_settings = settings or load_settings(env_file=None)
    if audit_store is not None and not isinstance(audit_store, AuditStore):
        raise TypeError("audit_store must implement the AuditStore protocol.")
    if task_manager is not None and not isinstance(task_manager, LocalTaskManager):
        raise TypeError("task_manager must implement LocalTaskManager.")
    if voice_manager is not None and not isinstance(voice_manager, VoiceSessionManager):
        raise TypeError("voice_manager must be a VoiceSessionManager instance.")

    auth_config = LocalApiAuthConfig.resolve(
        settings=resolved_settings,
        api_token=api_token,
        allow_test_host=allow_test_host,
    )
    resolved_redactor = redactor or SensitiveDataRedactor.from_settings(
        resolved_settings,
        extra_secrets=(auth_config.token,),
    )
    # Always register the resolved API token so it can never leak in error responses.
    resolved_redactor.register_secret(auth_config.token)

    resolved_voice_manager = voice_manager
    if resolved_voice_manager is None and resolved_settings.jarvis_voice_live_enabled:
        resolved_voice_manager = _build_gemini_live_voice_manager(
            settings=resolved_settings,
            redactor=resolved_redactor,
            session_factory=voice_session_factory,
        )

    @asynccontextmanager
    async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            mgr: LocalTaskManager | None = _app.state.task_manager
            if mgr is not None:
                mgr.shutdown()
            vmgr: VoiceSessionManager | None = _app.state.voice_manager
            if vmgr is not None:
                vmgr.shutdown()

    app = FastAPI(
        title="JARVIS AI Local Control Plane",
        version="0.6.0",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=_lifespan,
    )
    app.state.settings = resolved_settings
    app.state.audit_store = audit_store
    app.state.task_manager = task_manager
    app.state.voice_manager = resolved_voice_manager
    app.state.redactor = resolved_redactor
    app.state.auth_config = auth_config

    @app.middleware("http")
    async def _enforce_loopback_host(request: Request, call_next: Any) -> Any:
        host_header = request.headers.get("host")
        if not is_loopback_host(host_header, allow_test_host=auth_config.allow_test_host):
            return _error_response(
                status_code=400,
                error_code="INVALID_HOST",
                message="Non-loopback Host header rejected.",
                redactor=resolved_redactor,
            )
        return await call_next(request)

    @app.exception_handler(ApiHttpError)
    async def _handle_api_http_error(_request: Request, exc: ApiHttpError) -> JSONResponse:
        return _error_response(
            status_code=exc.status_code,
            error_code=exc.error_code,
            message=exc.message,
            redactor=resolved_redactor,
            detail=exc.detail,
        )

    @app.exception_handler(TaskManagerError)
    async def _handle_task_manager_error(
        _request: Request, exc: TaskManagerError
    ) -> JSONResponse:
        return _error_response(
            status_code=exc.status_code,
            error_code=exc.error_code,
            message=str(exc),
            redactor=resolved_redactor,
        )

    @app.exception_handler(ApprovalBrokerError)
    async def _handle_approval_broker_error(
        _request: Request, exc: ApprovalBrokerError
    ) -> JSONResponse:
        return _error_response(
            status_code=exc.status_code,
            error_code=exc.error_code,
            message=str(exc),
            redactor=resolved_redactor,
        )

    @app.exception_handler(VoiceStateError)
    async def _handle_voice_state_error(
        _request: Request, exc: VoiceStateError
    ) -> JSONResponse:
        code_map = {
            VoiceReasonCode.EMERGENCY_STOP: "EMERGENCY_STOP_ACTIVE",
            VoiceReasonCode.ACTIVE_SESSION_CONFLICT: "ACTIVE_VOICE_SESSION_CONFLICT",
            VoiceReasonCode.INVALID_STATE_TRANSITION: "INVALID_STATE_TRANSITION",
        }
        return _error_response(
            status_code=409,
            error_code=code_map.get(exc.reason_code, "VOICE_STATE_CONFLICT"),
            message=str(exc),
            redactor=resolved_redactor,
        )

    @app.exception_handler(VoiceProviderError)
    async def _handle_voice_provider_error(
        _request: Request, exc: VoiceProviderError
    ) -> JSONResponse:
        return _error_response(
            status_code=502,
            error_code="VOICE_PROVIDER_ERROR",
            message=str(exc),
            redactor=resolved_redactor,
        )

    @app.exception_handler(RequestValidationError)
    async def _handle_validation_error(
        _request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        # Expose only field locations and error types — never raw input values or secrets.
        fields = [
            {
                "loc": [str(part) for part in err.get("loc", ())],
                "type": str(err.get("type", "validation_error")),
            }
            for err in exc.errors()
        ]
        return _error_response(
            status_code=422,
            error_code="VALIDATION_ERROR",
            message="Request parameters failed schema validation.",
            redactor=resolved_redactor,
            detail={"fields": fields},
        )

    @app.exception_handler(StorageSecurityError)
    async def _handle_storage_security_error(
        _request: Request, exc: StorageSecurityError
    ) -> JSONResponse:
        return _error_response(
            status_code=409,
            error_code="SESSION_IDENTITY_CONFLICT",
            message=f"Storage security constraint failed: {exc}",
            redactor=resolved_redactor,
        )

    @app.exception_handler(StorageError)
    async def _handle_storage_error(_request: Request, exc: StorageError) -> JSONResponse:
        return _error_response(
            status_code=500,
            error_code="INTERNAL_ERROR",
            message=f"Local audit storage error ({type(exc).__name__}): {exc}",
            redactor=resolved_redactor,
        )

    @app.exception_handler(Exception)
    async def _handle_unexpected_error(_request: Request, exc: Exception) -> JSONResponse:
        return _error_response(
            status_code=500,
            error_code="INTERNAL_ERROR",
            message=f"Internal server error ({type(exc).__name__}): {exc}",
            redactor=resolved_redactor,
        )

    def _require_token(
        x_jarvis_token: Annotated[str | None, Header(alias="X-Jarvis-Token")] = None,
        authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    ) -> None:
        presented = extract_presented_token(x_jarvis_token, authorization)
        if not verify_api_token(presented, auth_config.token):
            raise ApiHttpError(
                status_code=401,
                error_code="UNAUTHORIZED",
                message="Missing or invalid local API token.",
            )

    def _require_audit_store() -> AuditStore:
        store: AuditStore | None = app.state.audit_store
        if store is None:
            raise ApiHttpError(
                status_code=503,
                error_code="AUDIT_STORE_UNAVAILABLE",
                message="Local SQLite audit store is not configured.",
            )
        return store

    def _require_task_manager() -> LocalTaskManager:
        mgr: LocalTaskManager | None = app.state.task_manager
        if mgr is None:
            raise ApiHttpError(
                status_code=503,
                error_code="TASK_MANAGER_UNAVAILABLE",
                message="Local task manager is not configured.",
            )
        return mgr

    @app.get("/api/v1/health", response_model=HealthResponse)
    def get_health() -> HealthResponse:
        return HealthResponse()

    @app.post(
        "/api/v1/tasks",
        response_model=TaskStatusResponse,
        status_code=202,
        dependencies=[Depends(_require_token)],
    )
    def submit_task(
        body: SubmitTaskRequest,
        manager: Annotated[LocalTaskManager, Depends(_require_task_manager)],
    ) -> TaskStatusResponse:
        return manager.submit_task(body)

    @app.get(
        "/api/v1/tasks/{task_id}",
        response_model=TaskStatusResponse,
        dependencies=[Depends(_require_token)],
    )
    def get_task_status(
        task_id: str,
        manager: Annotated[LocalTaskManager, Depends(_require_task_manager)],
    ) -> TaskStatusResponse:
        return manager.get_task_status(task_id)

    @app.get(
        "/api/v1/approvals/pending",
        response_model=PendingApprovalsResponse,
        dependencies=[Depends(_require_token)],
    )
    def list_pending_approvals(
        manager: Annotated[LocalTaskManager, Depends(_require_task_manager)],
    ) -> PendingApprovalsResponse:
        items = manager.broker.list_pending()
        return PendingApprovalsResponse(items=items, count=len(items))

    @app.post(
        "/api/v1/approvals/{approval_id}",
        response_model=ApprovalDecisionAckResponse,
        dependencies=[Depends(_require_token)],
    )
    def submit_approval_decision(
        approval_id: str,
        body: ApprovalDecisionRequest,
        manager: Annotated[LocalTaskManager, Depends(_require_task_manager)],
    ) -> ApprovalDecisionAckResponse:
        return manager.broker.submit_decision(
            approval_id,
            body,
            redactor=resolved_redactor,
        )

    @app.post(
        "/api/v1/sessions/{session_id}/emergency-stop",
        response_model=EmergencyStopResponse,
        dependencies=[Depends(_require_token)],
    )
    def trigger_emergency_stop(
        session_id: str,
        body: EmergencyStopRequest,
    ) -> EmergencyStopResponse:
        tmgr: LocalTaskManager | None = app.state.task_manager
        vmgr: VoiceSessionManager | None = app.state.voice_manager
        if tmgr is not None:
            try:
                response = tmgr.trigger_emergency_stop(session_id, reason=body.reason)
            except TaskManagerError as exc:
                if not (
                    exc.status_code == 404
                    and vmgr is not None
                    and vmgr.session_id == session_id
                ):
                    raise
            else:
                if vmgr is not None and vmgr.session_id == session_id:
                    vmgr.trigger_emergency_stop(reason=body.reason)
                return response

        if vmgr is not None and vmgr.session_id == session_id:
            scrubbed_reason = resolved_redactor.redact_text(body.reason)
            vmgr.trigger_emergency_stop(reason=scrubbed_reason)
            triggered_at = datetime.now(UTC)
            persisted = False
            persistence_failed = False
            persistence_error: str | None = None
            store: AuditStore | None = app.state.audit_store
            if store is not None:
                try:
                    store.record_emergency_stop(
                        session_id,
                        reason=scrubbed_reason,
                        triggered_at=triggered_at,
                    )
                    persisted = True
                except Exception as exc:  # noqa: BLE001
                    persistence_failed = True
                    persistence_error = resolved_redactor.redact_text(
                        f"Emergency stop persistence failed: {exc}"
                    )
            return EmergencyStopResponse(
                session_id=session_id,
                emergency_stop_triggered=True,
                reason=scrubbed_reason,
                triggered_at=triggered_at,
                persisted=persisted,
                persistence_failed=persistence_failed,
                persistence_error=persistence_error,
            )

        raise ApiHttpError(
            status_code=503,
            error_code="TASK_MANAGER_UNAVAILABLE",
            message="Local task execution manager is not configured.",
        )

    def _require_voice_manager() -> VoiceSessionManager:
        vmgr: VoiceSessionManager | None = app.state.voice_manager
        if vmgr is None:
            raise ApiHttpError(
                status_code=503,
                error_code="VOICE_DISABLED",
                message="Voice control plane is not enabled.",
            )
        return vmgr

    @app.get(
        "/api/v1/voice/status",
        response_model=VoiceSessionSnapshot,
        dependencies=[Depends(_require_token)],
    )
    def get_voice_status(
        vmgr: Annotated[VoiceSessionManager, Depends(_require_voice_manager)],
        task_id: str | None = None,
    ) -> VoiceSessionSnapshot:
        cleaned_task_id: str | None = None
        if task_id is not None:
            cleaned_task_id = task_id.strip()
            if not cleaned_task_id:
                raise ApiHttpError(
                    status_code=422,
                    error_code="VALIDATION_ERROR",
                    message="task_id query parameter must not be blank.",
                )
        return vmgr.snapshot(task_id=cleaned_task_id)

    @app.post(
        "/api/v1/voice/consent",
        response_model=VoiceConsentStatus,
        dependencies=[Depends(_require_token)],
    )
    def update_voice_consent(
        body: VoiceConsentUpdateRequest,
        vmgr: Annotated[VoiceSessionManager, Depends(_require_voice_manager)],
    ) -> VoiceConsentStatus:
        scope = ConsentScope(body.scope)
        try:
            if body.granted:
                vmgr.grant_consent(body.task_id, scope, granted_by=body.actor)
            else:
                vmgr.revoke_consent(body.task_id, scope, revoked_by=body.actor)
        except PermissionError as exc:
            raise ApiHttpError(
                status_code=409,
                error_code="EMERGENCY_STOP_ACTIVE",
                message=str(exc),
            ) from None
        return vmgr.get_consent_status(body.task_id)

    @app.post(
        "/api/v1/voice/turns",
        response_model=VoiceTurnResult,
        dependencies=[Depends(_require_token)],
    )
    def submit_voice_turn(
        body: SubmitVoiceTurnRequest,
        vmgr: Annotated[VoiceSessionManager, Depends(_require_voice_manager)],
    ) -> VoiceTurnResult:
        turn_request = body.to_voice_turn_request(session_id=vmgr.session_id)
        result = vmgr.submit_turn(turn_request)
        status = result.metadata.status
        code = result.metadata.reason_code
        if status in (VoiceTurnStatus.COMPLETED, VoiceTurnStatus.CANCELLED):
            return result
        if status == VoiceTurnStatus.CONSENT_DENIED:
            raise ApiHttpError(
                status_code=403,
                error_code="CONSENT_REQUIRED",
                message=result.metadata.error_message or "Explicit voice consent is required.",
            )
        if status == VoiceTurnStatus.EMERGENCY_STOPPED:
            raise ApiHttpError(
                status_code=409,
                error_code="EMERGENCY_STOP_ACTIVE",
                message=result.metadata.error_message or "Emergency stop is active.",
            )
        if status == VoiceTurnStatus.TIMED_OUT:
            raise ApiHttpError(
                status_code=504,
                error_code="VOICE_TIMEOUT",
                message=result.metadata.error_message or "Voice turn timed out.",
            )
        if code == VoiceReasonCode.ACTIVE_SESSION_CONFLICT:
            raise ApiHttpError(
                status_code=409,
                error_code="ACTIVE_VOICE_SESSION_CONFLICT",
                message=result.metadata.error_message or "Another voice turn is already active.",
            )
        if code == VoiceReasonCode.INVALID_STATE_TRANSITION:
            raise ApiHttpError(
                status_code=409,
                error_code="INVALID_STATE_TRANSITION",
                message=result.metadata.error_message or "Invalid voice session state transition.",
            )
        if code == VoiceReasonCode.PROVIDER_UNAVAILABLE:
            raise ApiHttpError(
                status_code=503,
                error_code="VOICE_PROVIDER_UNAVAILABLE",
                message=result.metadata.error_message or "Voice provider is unavailable.",
            )
        raise ApiHttpError(
            status_code=502,
            error_code="VOICE_PROVIDER_ERROR",
            message=result.metadata.error_message or "Voice provider failed.",
        )

    @app.post(
        "/api/v1/voice/stop",
        response_model=VoiceSessionSnapshot,
        dependencies=[Depends(_require_token)],
    )
    def stop_voice_session(
        body: VoiceStopRequest,
        vmgr: Annotated[VoiceSessionManager, Depends(_require_voice_manager)],
    ) -> VoiceSessionSnapshot:
        return vmgr.stop(reason=body.reason)

    @app.post(
        "/api/v1/voice/reset",
        response_model=VoiceSessionSnapshot,
        dependencies=[Depends(_require_token)],
    )
    def reset_voice_session(
        vmgr: Annotated[VoiceSessionManager, Depends(_require_voice_manager)],
    ) -> VoiceSessionSnapshot:
        return vmgr.reset()

    @app.get(
        "/api/v1/sessions/{session_id}",
        response_model=StoredSessionRecord,
        dependencies=[Depends(_require_token)],
    )
    def get_session(
        session_id: str,
        store: Annotated[AuditStore, Depends(_require_audit_store)],
    ) -> StoredSessionRecord:
        record = store.get_session(session_id)
        if record is None:
            raise ApiHttpError(
                status_code=404,
                error_code="NOT_FOUND",
                message=f"Session '{session_id}' not found.",
            )
        return record

    @app.get(
        "/api/v1/runs",
        response_model=RunListResponse,
        dependencies=[Depends(_require_token)],
    )
    def list_runs(
        store: Annotated[AuditStore, Depends(_require_audit_store)],
        session_id: str | None = None,
        task_id: str | None = None,
        terminal_status: TaskRunStatus | None = None,
        limit: Annotated[int, Query(ge=1, le=MAX_QUERY_LIMIT)] = 50,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> RunListResponse:
        items = store.list_runs(
            session_id=session_id,
            task_id=task_id,
            terminal_status=terminal_status,
            limit=limit,
            offset=offset,
        )
        return RunListResponse(items=items, count=len(items), limit=limit, offset=offset)

    @app.get(
        "/api/v1/runs/{run_id}",
        response_model=StoredTaskRunDetail,
        dependencies=[Depends(_require_token)],
    )
    def get_run(
        run_id: str,
        store: Annotated[AuditStore, Depends(_require_audit_store)],
    ) -> StoredTaskRunDetail:
        detail = store.get_run(run_id)
        if detail is None:
            raise ApiHttpError(
                status_code=404,
                error_code="NOT_FOUND",
                message=f"Task run '{run_id}' not found.",
            )
        return detail

    @app.get(
        "/api/v1/audit-events",
        response_model=AuditEventListResponse,
        dependencies=[Depends(_require_token)],
    )
    def list_audit_events(
        store: Annotated[AuditStore, Depends(_require_audit_store)],
        run_id: str | None = None,
        session_id: str | None = None,
        task_id: str | None = None,
        stage: LoopStage | None = None,
        limit: Annotated[int, Query(ge=1, le=MAX_QUERY_LIMIT)] = 100,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> AuditEventListResponse:
        items = store.list_audit_events(
            run_id=run_id,
            session_id=session_id,
            task_id=task_id,
            stage=stage,
            limit=limit,
            offset=offset,
        )
        return AuditEventListResponse(items=items, count=len(items), limit=limit, offset=offset)

    @app.delete(
        "/api/v1/runs/{run_id}",
        response_model=DeleteResponse,
        dependencies=[Depends(_require_token)],
    )
    def delete_run(
        run_id: str,
        store: Annotated[AuditStore, Depends(_require_audit_store)],
    ) -> DeleteResponse:
        deleted = store.delete_run(run_id)
        if not deleted:
            raise ApiHttpError(
                status_code=404,
                error_code="NOT_FOUND",
                message=f"Task run '{run_id}' not found.",
            )
        return DeleteResponse(resource_type="run", resource_id=run_id, deleted=True)

    @app.delete(
        "/api/v1/sessions/{session_id}",
        response_model=DeleteResponse,
        dependencies=[Depends(_require_token)],
    )
    def delete_session(
        session_id: str,
        store: Annotated[AuditStore, Depends(_require_audit_store)],
    ) -> DeleteResponse:
        deleted = store.delete_session(session_id)
        if not deleted:
            raise ApiHttpError(
                status_code=404,
                error_code="NOT_FOUND",
                message=f"Session '{session_id}' not found.",
            )
        return DeleteResponse(resource_type="session", resource_id=session_id, deleted=True)

    @app.post(
        "/api/v1/retention/purge",
        response_model=PurgeResult,
        dependencies=[Depends(_require_token)],
    )
    def purge_retention(
        store: Annotated[AuditStore, Depends(_require_audit_store)],
    ) -> PurgeResult:
        return store.purge_expired_records()

    return app
