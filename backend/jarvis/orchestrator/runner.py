"""Milestone 7 Phase 3: Deterministic, human-supervised Level 2 Bounded Plan Orchestrator.

Executes explicitly opted-in, upfront-approved bounded multi-step `ActionPlan`
sequences while preserving every Level 1 safety invariant:
- Level 1 (`ExecutionLoopOrchestrator`) remains the default; Level 2 requires an
  explicit `BoundedPlanOptIn(explicit_level2_opt_in=True)` bound to `(session_id, task_id)`.
- Single-agent architecture only; zero silent replanning, zero partial-plan resumption,
  zero automatic retries after `ACT` begins.
- Shares the process-wide `MAX_OUTSTANDING_MODEL_WORKERS = 2` worker cap,
  `_ACTIVE_TASK_KEYS` concurrency lock, and fail-closed `_get_provider_max_retries()`
  validation with `ExecutionLoopOrchestrator`.
- Enforces `REAL_INPUT_ACTIONS_ENABLED = False`: only `noop`, `wait`, and `focus_app`
  can reach `MacOSDesktopExecutor`; `complete` is an optional trailing control-flow
  step that counts toward the step budget and never invokes `MacOSDesktopExecutor`.
- Enforces exact `(app_name, bundle_id, pid, window_id)` continuity across steps and
  requires structured `DesktopExecutionResult.verified_destination` verification after
  `focus_app`.
- Keeps `PlanRequest.visual_context = None` and redacts all stored audit/result text
  via the configured `SensitiveDataRedactor.from_settings(settings)`.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from pydantic import ValidationError

from jarvis.config import JarvisSettings
from jarvis.executor.base import (
    M5_ALLOWED_DESKTOP_ACTIONS,
    REAL_INPUT_ACTIONS_ENABLED,
    AppIdentity,
    DesktopAuthorizationError,
    DesktopExecutionStatus,
    InputActionDisabledError,
    RealDesktopAuthorization,
    TargetStateVerifier,
    TargetVerificationError,
)
from jarvis.executor.macos import MacOSDesktopExecutor, get_session_approval_ledger
from jarvis.model.base import (
    ModelConfigurationError,
    ModelProviderError,
    ModelResponseValidationError,
    ModelTimeoutError,
)
from jarvis.orchestrator.loop import (
    _ACTIVE_TASK_KEYS,
    _ACTIVE_TASK_LOCK,
    MAX_ALLOWED_MODEL_RETRIES,
    MAX_OUTSTANDING_MODEL_WORKERS,
    _get_provider_max_retries,
    _release_model_worker,
    _try_reserve_model_worker,
)
from jarvis.orchestrator.models import (
    LoopAuditEvent,
    LoopStage,
    LoopStepRecord,
    SanitizedApprovalSummary,
    SanitizedExecutionSummary,
    SanitizedProposalSummary,
    SanitizedTargetSummary,
    TaskRunStatus,
    TerminalReasonCode,
)
from jarvis.planning.models import (
    ActionPlan,
    BoundedPlanOptIn,
    PlanApprovalDecision,
    PlanProposalResult,
    PlanProvider,
    PlanRequest,
    PlanRunResult,
    SanitizedPlanSummary,
)
from jarvis.planning.validator import PlanValidator
from jarvis.safety.approval import TerminalApprovalGate
from jarvis.safety.consent import ConsentError
from jarvis.safety.emergency import EmergencyStopController
from jarvis.safety.limits import ExecutionLimiter
from jarvis.safety.policy import PermissionEngine
from jarvis.safety.redaction import SensitiveDataRedactor
from jarvis.schemas import (
    ActionType,
    ApprovalDecision,
    ApprovalStatus,
    StepOutcomeStatus,
    TargetStateSnapshot,
)
from jarvis.storage.base import AuditPersistenceError, AuditStore


def _utc_now() -> datetime:
    return datetime.now(UTC)


class _PlanTerminalOutcome(Exception):
    """Internal control-flow signal carrying a terminal status and machine-readable reason."""

    def __init__(
        self,
        *,
        status: TaskRunStatus,
        reason_code: TerminalReasonCode,
        reason: str,
        step_outcome: StepOutcomeStatus | None = None,
    ) -> None:
        super().__init__(reason)
        self.status = status
        self.reason_code = reason_code
        self.reason = reason
        self.step_outcome = step_outcome


def _identity_quad(snapshot: TargetStateSnapshot) -> tuple[str, str, int, str]:
    return (
        snapshot.app_name.lower(),
        snapshot.bundle_id.lower(),
        snapshot.pid,
        snapshot.window_id,
    )


def _app_identity_quad(identity: AppIdentity) -> tuple[str, str, int, str]:
    return (
        identity.app_name.lower(),
        identity.bundle_id.lower(),
        identity.pid,
        identity.window_id,
    )


class BoundedPlanOrchestrator:
    """Deterministic, single-agent Level 2 bounded multi-step plan orchestrator (Milestone 7)."""

    def __init__(
        self,
        *,
        task_id: str,
        task_description: str,
        settings: JarvisSettings,
        opt_in: BoundedPlanOptIn,
        emergency_stop: EmergencyStopController,
        target_verifier: TargetStateVerifier,
        plan_provider: PlanProvider,
        permission_engine: PermissionEngine,
        approval_gate: TerminalApprovalGate,
        desktop_executor: MacOSDesktopExecutor,
        authorization: RealDesktopAuthorization,
        audit_store: AuditStore | None = None,
        limiter: ExecutionLimiter | None = None,
        redactor: SensitiveDataRedactor | None = None,
        max_steps: int | None = None,
        max_model_retries: int = 0,
        poll_interval_seconds: float = 0.01,
        clock: Callable[[], datetime] = _utc_now,
        monotonic_clock: Callable[[], float] = time.monotonic,
        thread_factory: Callable[..., threading.Thread] = threading.Thread,
    ) -> None:
        cleaned_task_id = task_id.strip() if isinstance(task_id, str) else ""
        if not cleaned_task_id:
            raise ValueError("task_id must not be blank.")
        cleaned_desc = task_description.strip() if isinstance(task_description, str) else ""
        if not cleaned_desc:
            raise ValueError("task_description must not be blank.")

        if not isinstance(opt_in, BoundedPlanOptIn):
            raise DesktopAuthorizationError(
                "A valid BoundedPlanOptIn(explicit_level2_opt_in=True) is required for Level 2."
            )
        if opt_in.session_id != emergency_stop.session_id:
            raise DesktopAuthorizationError(
                "BoundedPlanOptIn session_id does not match EmergencyStopController."
            )
        if opt_in.task_id != cleaned_task_id:
            raise DesktopAuthorizationError(
                "BoundedPlanOptIn task_id does not match orchestrator task_id."
            )

        if not isinstance(authorization, RealDesktopAuthorization):
            raise DesktopAuthorizationError(
                "A valid RealDesktopAuthorization is required for BoundedPlanOrchestrator."
            )
        if authorization.session_id != emergency_stop.session_id:
            raise DesktopAuthorizationError(
                "RealDesktopAuthorization session_id does not match EmergencyStopController."
            )
        if authorization.task_id != cleaned_task_id:
            raise DesktopAuthorizationError(
                "RealDesktopAuthorization task_id does not match orchestrator task_id."
            )
        if desktop_executor.session_id != emergency_stop.session_id:
            raise ValueError(
                "MacOSDesktopExecutor session_id does not match EmergencyStopController."
            )
        if not permission_engine.effective_allowed_apps:
            raise ValueError(
                "PermissionEngine effective_allowed_apps must contain at least one allowed app."
            )

        base_cap = min(opt_in.max_plan_steps, settings.jarvis_max_steps)
        if max_steps is None:
            effective_max_steps = base_cap
        elif isinstance(max_steps, bool) or not isinstance(max_steps, int) or max_steps < 1:
            raise ValueError("max_steps must be None or a positive integer >= 1.")
        else:
            effective_max_steps = min(max_steps, base_cap)

        if (
            isinstance(max_model_retries, bool)
            or not isinstance(max_model_retries, int)
            or not (0 <= max_model_retries <= MAX_ALLOWED_MODEL_RETRIES)
        ):
            raise ValueError(
                f"max_model_retries must be an integer between 0 and {MAX_ALLOWED_MODEL_RETRIES}."
            )

        provider_retries = _get_provider_max_retries(plan_provider)  # type: ignore[arg-type]
        if max_model_retries > 0:
            if provider_retries is None:
                raise ValueError(
                    "Cannot enable orchestrator max_model_retries > 0 when provider retry "
                    "capability is unknown; provider must explicitly declare max_retries=0."
                )
            if provider_retries > 0:
                raise ValueError(
                    "Overlapping retry configurations are prohibited: orchestrator "
                    f"max_model_retries={max_model_retries} cannot be combined with provider "
                    f"max_retries={provider_retries}."
                )

        if (
            isinstance(poll_interval_seconds, bool)
            or not isinstance(poll_interval_seconds, (int, float))
            or poll_interval_seconds <= 0
        ):
            raise ValueError("poll_interval_seconds must be > 0.")
        if audit_store is not None and not isinstance(audit_store, AuditStore):
            raise TypeError("audit_store must implement the AuditStore protocol.")

        self._task_id = cleaned_task_id
        self._settings = settings
        self._opt_in = opt_in
        self._emergency_stop = emergency_stop
        self._target_verifier = target_verifier
        self._plan_provider = plan_provider
        self._permission_engine = permission_engine
        self._approval_gate = approval_gate
        self._desktop_executor = desktop_executor
        self._authorization = authorization
        self._audit_store = audit_store
        self._last_persisted_run_id: str | None = None
        self._redactor = redactor or SensitiveDataRedactor.from_settings(settings)
        self._redacted_task_description = self._redactor.redact_text(cleaned_desc)
        self._limiter = limiter or ExecutionLimiter.from_settings(settings, clock=clock)
        self._effective_max_steps = effective_max_steps
        self._max_model_retries = max_model_retries
        self._poll_interval_seconds = float(poll_interval_seconds)
        self._clock = clock
        self._monotonic = monotonic_clock
        self._thread_factory = thread_factory
        self._approval_ledger = get_session_approval_ledger(emergency_stop.session_id)
        self._plan_validator = PlanValidator(
            task_id=cleaned_task_id,
            permission_engine=permission_engine,
            authorization=authorization,
            effective_max_steps=effective_max_steps,
        )

        self._run_lock = threading.Lock()
        self._has_run = False

    @property
    def session_id(self) -> str:
        """Session identifier bound to this orchestrator."""
        return self._emergency_stop.session_id

    @property
    def task_id(self) -> str:
        """Task identifier bound to this orchestrator."""
        return self._task_id

    @property
    def effective_max_steps(self) -> int:
        """Effective step cap clamped across opt-in, caller override, and settings."""
        return self._effective_max_steps

    @property
    def last_persisted_run_id(self) -> str | None:
        """Persisted SQLite run_id from the most recent completed plan run, or None."""
        return self._last_persisted_run_id

    def _emit_event(
        self,
        events: list[LoopAuditEvent],
        *,
        step_number: int,
        stage: LoopStage,
        status: str,
        detail: str = "",
        reason_code: TerminalReasonCode | None = None,
        proposal_id: str | None = None,
        action_type: ActionType | None = None,
        target_app: str | None = None,
        window_id: str | None = None,
        screen_state_hash_prefix: str | None = None,
        latency_ms: float = 0.0,
    ) -> None:
        events.append(
            LoopAuditEvent(
                session_id=self.session_id,
                task_id=self._task_id,
                step_number=step_number,
                stage=stage,
                status=status,
                reason_code=reason_code,
                proposal_id=proposal_id,
                action_type=action_type,
                target_app=target_app,
                window_id=window_id,
                screen_state_hash_prefix=screen_state_hash_prefix,
                latency_ms=round(max(0.0, latency_ms), 3),
                detail=self._redactor.redact_text(detail),
                recorded_at=self._clock(),
            )
        )

    def _check_emergency_stop(self) -> None:
        if self._emergency_stop.is_triggered:
            raise _PlanTerminalOutcome(
                status=TaskRunStatus.ABORTED,
                reason_code=TerminalReasonCode.EMERGENCY_STOP,
                reason=(
                    "Plan execution aborted: emergency stop latched "
                    f"({self._emergency_stop.reason or 'triggered'})."
                ),
                step_outcome=StepOutcomeStatus.BLOCKED_EMERGENCY_STOP,
            )

    def _check_task_timeout_only(self) -> None:
        limit = self._limiter.check_limits(now=self._clock())
        if not limit.allowed and limit.limit_type == "task_timeout":
            raise _PlanTerminalOutcome(
                status=TaskRunStatus.ABORTED,
                reason_code=TerminalReasonCode.TASK_TIMEOUT,
                reason=limit.reason,
                step_outcome=StepOutcomeStatus.BLOCKED_RATE_OR_TIME_LIMIT,
            )

    def _observe_target(
        self,
        *,
        stage: LoopStage,
        step_number: int,
        events: list[LoopAuditEvent],
    ) -> TargetStateSnapshot:
        t0 = self._monotonic()
        try:
            snapshot = self._target_verifier.observe_target_state()
        except ConsentError as exc:
            self._emit_event(
                events,
                step_number=step_number,
                stage=stage,
                status="consent_denied",
                reason_code=TerminalReasonCode.CONSENT_DENIED,
                latency_ms=(self._monotonic() - t0) * 1000.0,
                detail=f"{type(exc).__name__}: {exc}",
            )
            raise _PlanTerminalOutcome(
                status=TaskRunStatus.ABORTED,
                reason_code=TerminalReasonCode.CONSENT_DENIED,
                reason=f"Screen capture consent denied during {stage.value}: {exc}",
                step_outcome=StepOutcomeStatus.BLOCKED_CONSENT,
            ) from exc
        except PermissionError as exc:
            if self._emergency_stop.is_triggered:
                self._check_emergency_stop()
            self._emit_event(
                events,
                step_number=step_number,
                stage=stage,
                status="permission_denied",
                reason_code=TerminalReasonCode.CONSENT_DENIED,
                latency_ms=(self._monotonic() - t0) * 1000.0,
                detail=f"{type(exc).__name__}: {exc}",
            )
            raise _PlanTerminalOutcome(
                status=TaskRunStatus.ABORTED,
                reason_code=TerminalReasonCode.CONSENT_DENIED,
                reason=f"Permission denied during {stage.value}: {exc}",
                step_outcome=StepOutcomeStatus.BLOCKED_CONSENT,
            ) from exc
        except TargetVerificationError as exc:
            code = (
                TerminalReasonCode.OBSERVE_VERIFICATION_FAILED
                if stage == LoopStage.OBSERVE
                else TerminalReasonCode.VERIFY_FAILED
            )
            self._emit_event(
                events,
                step_number=step_number,
                stage=stage,
                status="verification_failed",
                reason_code=code,
                latency_ms=(self._monotonic() - t0) * 1000.0,
                detail=f"{type(exc).__name__}: {exc}",
            )
            raise _PlanTerminalOutcome(
                status=TaskRunStatus.FAILED,
                reason_code=code,
                reason=f"Target verification failed during {stage.value}: {exc}",
                step_outcome=StepOutcomeStatus.BLOCKED_TARGET_CHANGED,
            ) from exc
        except Exception as exc:  # noqa: BLE001
            self._emit_event(
                events,
                step_number=step_number,
                stage=stage,
                status="error",
                reason_code=TerminalReasonCode.UNEXPECTED_ERROR,
                latency_ms=(self._monotonic() - t0) * 1000.0,
                detail=f"{type(exc).__name__}: {exc}",
            )
            raise _PlanTerminalOutcome(
                status=TaskRunStatus.FAILED,
                reason_code=TerminalReasonCode.UNEXPECTED_ERROR,
                reason=f"Unexpected error during {stage.value} ({type(exc).__name__}): {exc}",
                step_outcome=StepOutcomeStatus.BLOCKED_TARGET_CHANGED,
            ) from exc

        if not isinstance(snapshot, TargetStateSnapshot):
            code = (
                TerminalReasonCode.OBSERVE_VERIFICATION_FAILED
                if stage == LoopStage.OBSERVE
                else TerminalReasonCode.VERIFY_FAILED
            )
            raise _PlanTerminalOutcome(
                status=TaskRunStatus.FAILED,
                reason_code=code,
                reason=f"TargetStateVerifier returned invalid snapshot during {stage.value}.",
                step_outcome=StepOutcomeStatus.BLOCKED_TARGET_CHANGED,
            )

        self._emit_event(
            events,
            step_number=step_number,
            stage=stage,
            status="ok",
            target_app=snapshot.app_name,
            window_id=snapshot.window_id,
            screen_state_hash_prefix=snapshot.screen_state_hash[:12],
            latency_ms=(self._monotonic() - t0) * 1000.0,
            detail=f"Observed {snapshot.app_name} (win={snapshot.window_id}).",
        )
        return snapshot

    def _propose_plan_with_bounded_worker(
        self,
        request: PlanRequest,
        *,
        events: list[LoopAuditEvent],
    ) -> PlanProposalResult:
        """Invoke `plan_provider.propose_plan` sharing the process-wide Level 1/2 worker cap."""
        last_timeout_reason = ""
        last_validation_reason = ""

        for attempt in range(self._max_model_retries + 1):
            self._check_emergency_stop()
            self._check_task_timeout_only()

            if not _try_reserve_model_worker():
                raise _PlanTerminalOutcome(
                    status=TaskRunStatus.FAILED,
                    reason_code=TerminalReasonCode.MODEL_WORKER_SATURATED,
                    reason=(
                        "Refused to spawn plan worker: maximum outstanding workers "
                        f"({MAX_OUTSTANDING_MODEL_WORKERS}) reached."
                    ),
                    step_outcome=StepOutcomeStatus.BLOCKED_MODEL_ERROR,
                )

            done_event = threading.Event()
            cancelled = threading.Event()
            result_box: dict[str, Any] = {}

            def _run_worker(
                _req: PlanRequest = request,
                _done: threading.Event = done_event,
                _cancel: threading.Event = cancelled,
                _box: dict[str, Any] = result_box,
            ) -> None:
                try:
                    res = self._plan_provider.propose_plan(_req)
                    if not _cancel.is_set():
                        _box["result"] = res
                except BaseException as exc:  # noqa: BLE001
                    if not _cancel.is_set():
                        _box["error"] = exc
                finally:
                    _done.set()
                    _release_model_worker()

            attempt_start = self._monotonic()
            try:
                worker = self._thread_factory(target=_run_worker, daemon=True)
                worker.start()
            except Exception as exc:  # noqa: BLE001
                _release_model_worker()
                raise _PlanTerminalOutcome(
                    status=TaskRunStatus.FAILED,
                    reason_code=TerminalReasonCode.MODEL_PROVIDER_ERROR,
                    reason=(
                        f"Plan worker thread failed to initialize or start ({type(exc).__name__}: "
                        f"{self._redactor.redact_text(str(exc))})."
                    ),
                    step_outcome=StepOutcomeStatus.BLOCKED_MODEL_ERROR,
                ) from exc

            step_deadline = attempt_start + float(self._settings.jarvis_step_timeout_seconds)
            timed_out_locally = False

            while not done_event.is_set():
                if self._emergency_stop.is_triggered:
                    cancelled.set()
                    self._check_emergency_stop()
                limit = self._limiter.check_limits(now=self._clock())
                if not limit.allowed and limit.limit_type == "task_timeout":
                    cancelled.set()
                    raise _PlanTerminalOutcome(
                        status=TaskRunStatus.ABORTED,
                        reason_code=TerminalReasonCode.TASK_TIMEOUT,
                        reason=limit.reason,
                        step_outcome=StepOutcomeStatus.BLOCKED_RATE_OR_TIME_LIMIT,
                    )
                remaining = step_deadline - self._monotonic()
                if remaining <= 0:
                    cancelled.set()
                    timed_out_locally = True
                    break
                done_event.wait(timeout=min(self._poll_interval_seconds, remaining))

            attempt_ms = (self._monotonic() - attempt_start) * 1000.0

            if self._emergency_stop.is_triggered:
                cancelled.set()
                self._check_emergency_stop()
            self._check_task_timeout_only()

            if timed_out_locally:
                last_timeout_reason = (
                    f"Plan model call timed out after {self._settings.jarvis_step_timeout_seconds}s "
                    f"(attempt {attempt + 1}/{self._max_model_retries + 1})."
                )
                self._emit_event(
                    events,
                    step_number=0,
                    stage=LoopStage.PROPOSE,
                    status="timeout",
                    reason_code=TerminalReasonCode.MODEL_TIMEOUT,
                    latency_ms=attempt_ms,
                    detail=last_timeout_reason,
                )
                if attempt < self._max_model_retries:
                    continue
                raise _PlanTerminalOutcome(
                    status=TaskRunStatus.FAILED,
                    reason_code=TerminalReasonCode.MODEL_TIMEOUT,
                    reason=last_timeout_reason,
                    step_outcome=StepOutcomeStatus.BLOCKED_MODEL_ERROR,
                )

            if "error" in result_box:
                err = result_box["error"]
                if isinstance(err, KeyboardInterrupt):
                    self._emergency_stop.trigger("KeyboardInterrupt during plan proposal.")
                    self._check_emergency_stop()
                if isinstance(err, ConsentError):
                    raise _PlanTerminalOutcome(
                        status=TaskRunStatus.ABORTED,
                        reason_code=TerminalReasonCode.CONSENT_DENIED,
                        reason=f"Consent denied before plan call: {err}",
                        step_outcome=StepOutcomeStatus.BLOCKED_CONSENT,
                    )
                if isinstance(err, ModelTimeoutError):
                    last_timeout_reason = f"Plan provider timeout ({type(err).__name__}): {err}"
                    self._emit_event(
                        events,
                        step_number=0,
                        stage=LoopStage.PROPOSE,
                        status="timeout",
                        reason_code=TerminalReasonCode.MODEL_TIMEOUT,
                        latency_ms=attempt_ms,
                        detail=last_timeout_reason,
                    )
                    if attempt < self._max_model_retries:
                        continue
                    raise _PlanTerminalOutcome(
                        status=TaskRunStatus.FAILED,
                        reason_code=TerminalReasonCode.MODEL_TIMEOUT,
                        reason=last_timeout_reason,
                        step_outcome=StepOutcomeStatus.BLOCKED_MODEL_ERROR,
                    )
                if isinstance(err, (ModelResponseValidationError, ValidationError)):
                    last_validation_reason = (
                        f"Plan output failed validation ({type(err).__name__}): {err}"
                    )
                    self._emit_event(
                        events,
                        step_number=0,
                        stage=LoopStage.PROPOSE,
                        status="validation_error",
                        reason_code=TerminalReasonCode.MODEL_VALIDATION_FAILED,
                        latency_ms=attempt_ms,
                        detail=last_validation_reason,
                    )
                    if attempt < self._max_model_retries:
                        continue
                    raise _PlanTerminalOutcome(
                        status=TaskRunStatus.FAILED,
                        reason_code=TerminalReasonCode.MODEL_VALIDATION_FAILED,
                        reason=last_validation_reason,
                        step_outcome=StepOutcomeStatus.BLOCKED_VALIDATION,
                    )
                if isinstance(err, (ModelConfigurationError, ModelProviderError)):
                    raise _PlanTerminalOutcome(
                        status=TaskRunStatus.FAILED,
                        reason_code=TerminalReasonCode.MODEL_PROVIDER_ERROR,
                        reason=f"Plan provider error ({type(err).__name__}): {err}",
                        step_outcome=StepOutcomeStatus.BLOCKED_MODEL_ERROR,
                    )
                raise _PlanTerminalOutcome(
                    status=TaskRunStatus.FAILED,
                    reason_code=TerminalReasonCode.UNEXPECTED_ERROR,
                    reason=f"Unexpected error during plan call ({type(err).__name__}): {err}",
                    step_outcome=StepOutcomeStatus.BLOCKED_MODEL_ERROR,
                )

            if "result" not in result_box or not isinstance(
                result_box["result"], PlanProposalResult
            ):
                raise _PlanTerminalOutcome(
                    status=TaskRunStatus.FAILED,
                    reason_code=TerminalReasonCode.MODEL_VALIDATION_FAILED,
                    reason="PlanProvider returned invalid or missing PlanProposalResult.",
                    step_outcome=StepOutcomeStatus.BLOCKED_VALIDATION,
                )

            return result_box["result"]

        raise _PlanTerminalOutcome(
            status=TaskRunStatus.FAILED,
            reason_code=TerminalReasonCode.MODEL_TIMEOUT
            if last_timeout_reason
            else TerminalReasonCode.MODEL_VALIDATION_FAILED,
            reason=last_timeout_reason or last_validation_reason or "Plan proposal exhausted.",
            step_outcome=StepOutcomeStatus.BLOCKED_MODEL_ERROR,
        )

    def run(self) -> PlanRunResult:
        """Execute one bounded Level 2 plan lifecycle and return `PlanRunResult`."""
        if not self._run_lock.acquire(blocking=False):
            raise RuntimeError(
                f"BoundedPlanOrchestrator for task '{self._task_id}' is already running."
            )

        active_key = (self.session_id, self._task_id)
        acquired_global = False
        try:
            if self._has_run:
                raise RuntimeError(
                    f"BoundedPlanOrchestrator for task '{self._task_id}' has already executed; "
                    "create a new orchestrator instance for a new run."
                )
            with _ACTIVE_TASK_LOCK:
                if active_key in _ACTIVE_TASK_KEYS:
                    raise RuntimeError(
                        f"Task '{self._task_id}' in session '{self.session_id}' is already active."
                    )
                _ACTIVE_TASK_KEYS.add(active_key)
                acquired_global = True
            self._has_run = True

            return self._execute_plan_lifecycle()
        finally:
            if acquired_global:
                with _ACTIVE_TASK_LOCK:
                    _ACTIVE_TASK_KEYS.discard(active_key)
            self._run_lock.release()

    def _execute_plan_lifecycle(self) -> PlanRunResult:
        self._last_persisted_run_id = None
        started_at = self._clock()
        run_t0 = self._monotonic()

        events: list[LoopAuditEvent] = []
        step_records: list[LoopStepRecord] = []

        plan_summary: SanitizedPlanSummary | None = None
        plan_approved = False
        steps_planned = 0
        steps_attempted = 0
        steps_completed = 0
        total_prompt_tokens = 0
        total_completion_tokens = 0
        total_tokens = 0

        terminal_status = TaskRunStatus.FAILED
        terminal_code = TerminalReasonCode.UNEXPECTED_ERROR
        terminal_reason = "Plan execution did not complete."

        try:
            # --- PRE-PLAN GUARDS ---
            self._check_emergency_stop()
            pre_limit = self._limiter.check_limits(now=self._clock())
            if not pre_limit.allowed:
                if pre_limit.limit_type == "task_timeout":
                    raise _PlanTerminalOutcome(
                        status=TaskRunStatus.ABORTED,
                        reason_code=TerminalReasonCode.TASK_TIMEOUT,
                        reason=pre_limit.reason,
                    )
                if pre_limit.limit_type == "rate_limit":
                    raise _PlanTerminalOutcome(
                        status=TaskRunStatus.ABORTED,
                        reason_code=TerminalReasonCode.RATE_LIMIT_EXCEEDED,
                        reason=pre_limit.reason,
                    )
                raise _PlanTerminalOutcome(
                    status=TaskRunStatus.MAX_STEPS_REACHED,
                    reason_code=TerminalReasonCode.MAX_STEPS_REACHED,
                    reason=pre_limit.reason,
                )

            # --- INITIAL OBSERVE ---
            initial_snapshot = self._observe_target(
                stage=LoopStage.OBSERVE,
                step_number=0,
                events=events,
            )
            self._check_emergency_stop()

            # --- PROPOSE BOUNDED PLAN (visual_context strictly None) ---
            plan_request = PlanRequest(
                task_id=self._task_id,
                task_description=self._redacted_task_description,
                max_plan_steps=self._effective_max_steps,
                allowed_apps=tuple(sorted(self._permission_engine.effective_allowed_apps)),
                visual_context=None,
                prior_outcomes=(),
            )
            plan_result = self._propose_plan_with_bounded_worker(plan_request, events=events)
            if plan_result.usage.prompt_tokens is not None:
                total_prompt_tokens += plan_result.usage.prompt_tokens
            if plan_result.usage.completion_tokens is not None:
                total_completion_tokens += plan_result.usage.completion_tokens
            if plan_result.usage.total_tokens is not None:
                total_tokens += plan_result.usage.total_tokens

            plan = plan_result.plan
            if not isinstance(plan, ActionPlan):
                raise _PlanTerminalOutcome(
                    status=TaskRunStatus.FAILED,
                    reason_code=TerminalReasonCode.MODEL_VALIDATION_FAILED,
                    reason="PlanProvider returned non-ActionPlan payload.",
                )

            plan_summary = SanitizedPlanSummary.from_plan(plan, self._redactor)
            steps_planned = len(plan.steps)
            self._emit_event(
                events,
                step_number=0,
                stage=LoopStage.PROPOSE,
                status="ok",
                latency_ms=plan_result.latency_ms,
                detail=f"Proposed bounded plan '{plan.plan_id}' ({steps_planned} steps).",
            )
            self._check_emergency_stop()

            # --- VALIDATE WHOLE PLAN ---
            val_t0 = self._monotonic()
            validation = self._plan_validator.validate(plan)
            if not validation.allowed:
                code = validation.reason_code or TerminalReasonCode.POLICY_DENIED
                if code == TerminalReasonCode.EMERGENCY_STOP:
                    status = TaskRunStatus.ABORTED
                elif code == TerminalReasonCode.MODEL_VALIDATION_FAILED:
                    status = TaskRunStatus.FAILED
                else:
                    status = TaskRunStatus.REJECTED
                self._emit_event(
                    events,
                    step_number=validation.failed_step_number or 0,
                    stage=LoopStage.VALIDATE,
                    status="denied",
                    reason_code=code,
                    latency_ms=(self._monotonic() - val_t0) * 1000.0,
                    detail=validation.reason,
                )
                raise _PlanTerminalOutcome(
                    status=status,
                    reason_code=code,
                    reason=validation.reason,
                )

            self._emit_event(
                events,
                step_number=0,
                stage=LoopStage.VALIDATE,
                status="ok",
                latency_ms=(self._monotonic() - val_t0) * 1000.0,
                detail=f"All {steps_planned} plan steps passed validation.",
            )
            self._check_emergency_stop()

            # --- UPFRONT HUMAN PLAN APPROVAL ---
            app_t0 = self._monotonic()
            plan_decision = self._approval_gate.request_plan_approval(
                plan,
                validation,
                initial_target_snapshot=initial_snapshot,
            )
            self._check_emergency_stop()

            if not isinstance(plan_decision, PlanApprovalDecision):
                raise _PlanTerminalOutcome(
                    status=TaskRunStatus.REJECTED,
                    reason_code=TerminalReasonCode.APPROVAL_DENIED,
                    reason="Approval gate returned invalid PlanApprovalDecision.",
                )

            if plan_decision.is_expired(now=self._clock()):
                self._approval_ledger.invalidate_plan(plan_decision)
                self._emit_event(
                    events,
                    step_number=0,
                    stage=LoopStage.APPROVE,
                    status="expired",
                    reason_code=TerminalReasonCode.APPROVAL_EXPIRED,
                    latency_ms=(self._monotonic() - app_t0) * 1000.0,
                    detail=plan_decision.reason or "Plan approval expired.",
                )
                raise _PlanTerminalOutcome(
                    status=TaskRunStatus.REJECTED,
                    reason_code=TerminalReasonCode.APPROVAL_EXPIRED,
                    reason=plan_decision.reason or "Plan approval timed out or expired.",
                )

            if not plan_decision.is_approved:
                self._approval_ledger.invalidate_plan(plan_decision)
                self._emit_event(
                    events,
                    step_number=0,
                    stage=LoopStage.APPROVE,
                    status="denied",
                    reason_code=TerminalReasonCode.APPROVAL_DENIED,
                    latency_ms=(self._monotonic() - app_t0) * 1000.0,
                    detail=plan_decision.reason or "Plan approval denied.",
                )
                raise _PlanTerminalOutcome(
                    status=TaskRunStatus.REJECTED,
                    reason_code=TerminalReasonCode.APPROVAL_DENIED,
                    reason=plan_decision.reason or "User denied bounded plan approval.",
                )

            # Structural verification of all 6 plan approval bindings.
            if (
                plan_decision.plan_id != plan.plan_id
                or plan_decision.plan_fingerprint != plan.plan_fingerprint()
                or plan_decision.step_count != len(plan.steps)
                or plan_decision.session_id != self.session_id
                or plan_decision.task_id != self._task_id
            ):
                self._approval_ledger.invalidate_plan(plan_decision)
                raise _PlanTerminalOutcome(
                    status=TaskRunStatus.ABORTED,
                    reason_code=TerminalReasonCode.APPROVAL_REPLAY_BLOCKED,
                    reason="PlanApprovalDecision binding mismatch (id/fingerprint/count/session/task).",
                )

            if (
                plan_decision.initial_target_snapshot.identity_tuple()
                != initial_snapshot.identity_tuple()
            ):
                self._approval_ledger.invalidate_plan(plan_decision)
                raise _PlanTerminalOutcome(
                    status=TaskRunStatus.ABORTED,
                    reason_code=TerminalReasonCode.TARGET_STATE_CHANGED,
                    reason="PlanApprovalDecision initial_target_snapshot mismatch.",
                )

            # Atomic single-use plan consumption BEFORE Step 1.
            if not self._approval_ledger.try_consume_plan(plan_decision):
                raise _PlanTerminalOutcome(
                    status=TaskRunStatus.ABORTED,
                    reason_code=TerminalReasonCode.APPROVAL_REPLAY_BLOCKED,
                    reason=(
                        f"Plan approval for '{plan.plan_id}' has already been consumed "
                        "or invalidated; partial-plan resumption is prohibited."
                    ),
                )

            plan_approved = True
            self._emit_event(
                events,
                step_number=0,
                stage=LoopStage.APPROVE,
                status="approved",
                window_id=initial_snapshot.window_id,
                screen_state_hash_prefix=initial_snapshot.screen_state_hash[:12],
                latency_ms=(self._monotonic() - app_t0) * 1000.0,
                detail=f"Plan '{plan.plan_id}' approved and consumed atomically.",
            )

            # --- SEQUENTIAL BOUNDED STEP EXECUTION (no retries, no silent replanning) ---
            expected_prev_snapshot = initial_snapshot

            for step in plan.steps:
                step_number = step.step_number

                # Pre-step guards (strict precedence)
                self._check_emergency_stop()
                if plan_decision.is_expired(now=self._clock()):
                    raise _PlanTerminalOutcome(
                        status=TaskRunStatus.REJECTED,
                        reason_code=TerminalReasonCode.APPROVAL_EXPIRED,
                        reason=(
                            f"Plan approval expired before step {step_number}; "
                            "aborting remaining steps."
                        ),
                    )
                limit = self._limiter.check_limits(now=self._clock())
                if not limit.allowed:
                    if limit.limit_type == "task_timeout":
                        raise _PlanTerminalOutcome(
                            status=TaskRunStatus.ABORTED,
                            reason_code=TerminalReasonCode.TASK_TIMEOUT,
                            reason=limit.reason,
                        )
                    if limit.limit_type == "rate_limit":
                        raise _PlanTerminalOutcome(
                            status=TaskRunStatus.ABORTED,
                            reason_code=TerminalReasonCode.RATE_LIMIT_EXCEEDED,
                            reason=limit.reason,
                        )
                    raise _PlanTerminalOutcome(
                        status=TaskRunStatus.MAX_STEPS_REACHED,
                        reason_code=TerminalReasonCode.MAX_STEPS_REACHED,
                        reason=limit.reason,
                    )

                steps_attempted += 1
                self._limiter.record_step()
                step_t0 = self._monotonic()

                pre_target: SanitizedTargetSummary | None = None
                prop_summary = SanitizedProposalSummary.from_proposal(step, self._redactor)
                policy_allowed: bool | None = None
                policy_denial_code: str | None = None
                approval_summary: SanitizedApprovalSummary | None = None
                exec_summary: SanitizedExecutionSummary | None = None
                post_target: SanitizedTargetSummary | None = None
                state_changed: bool | None = None

                try:
                    # 1. Fresh OBSERVE & strict inter-step continuity check
                    pre_snapshot = self._observe_target(
                        stage=LoopStage.OBSERVE,
                        step_number=step_number,
                        events=events,
                    )
                    pre_target = SanitizedTargetSummary.from_snapshot(pre_snapshot, self._redactor)
                    self._check_emergency_stop()

                    if pre_snapshot.identity_tuple() != expected_prev_snapshot.identity_tuple():
                        raise _PlanTerminalOutcome(
                            status=TaskRunStatus.ABORTED,
                            reason_code=TerminalReasonCode.TARGET_STATE_CHANGED,
                            reason=(
                                f"Target state drifted before step {step_number}; "
                                "aborting remaining plan steps."
                            ),
                            step_outcome=StepOutcomeStatus.BLOCKED_TARGET_CHANGED,
                        )

                    # 2. Re-validate policy, capability lock, and expiry immediately before ACT
                    policy_eval = self._permission_engine.evaluate(step)
                    policy_allowed = policy_eval.allowed
                    policy_denial_code = policy_eval.denial_code
                    if not policy_eval.allowed:
                        if (
                            self._emergency_stop.is_triggered
                            or policy_eval.denial_code == "emergency_stop"
                        ):
                            self._check_emergency_stop()
                        raise _PlanTerminalOutcome(
                            status=TaskRunStatus.REJECTED,
                            reason_code=TerminalReasonCode.POLICY_DENIED,
                            reason=f"Step {step_number} denied by policy: {policy_eval.reason}",
                            step_outcome=StepOutcomeStatus.BLOCKED_POLICY,
                        )

                    if (
                        step.action_type in (ActionType.CLICK, ActionType.TYPE_TEXT)
                        and not REAL_INPUT_ACTIONS_ENABLED
                    ) or (
                        step.action_type != ActionType.COMPLETE
                        and step.action_type not in M5_ALLOWED_DESKTOP_ACTIONS
                    ):
                        raise _PlanTerminalOutcome(
                            status=TaskRunStatus.REJECTED,
                            reason_code=TerminalReasonCode.ACTION_HARD_DISABLED,
                            reason=f"Step {step_number} action '{step.action_type.value}' is hard-disabled.",
                            step_outcome=StepOutcomeStatus.BLOCKED_POLICY,
                        )

                    self._check_emergency_stop()
                    act_now = self._clock()
                    if plan_decision.is_expired(now=act_now):
                        raise _PlanTerminalOutcome(
                            status=TaskRunStatus.REJECTED,
                            reason_code=TerminalReasonCode.APPROVAL_EXPIRED,
                            reason=(
                                f"Plan approval expired immediately before step {step_number} ACT."
                            ),
                            step_outcome=StepOutcomeStatus.BLOCKED_UNAPPROVED,
                        )

                    # Derive step-scoped ApprovalDecision bound to original plan expires_at.
                    step_decision = ApprovalDecision(
                        proposal_id=step.proposal_id,
                        proposal_fingerprint=step.payload_fingerprint(),
                        status=ApprovalStatus.APPROVED,
                        reason=f"Authorized by approved bounded plan '{plan.plan_id}'.",
                        decided_at=plan_decision.decided_at,
                        task_id=self._task_id,
                        session_id=self.session_id,
                        step_number=step_number,
                        expires_at=plan_decision.expires_at,
                        risk_tier=policy_eval.risk_tier.value,
                        target_snapshot=pre_snapshot,
                    )
                    approval_summary = SanitizedApprovalSummary.from_decision(
                        step_decision, self._redactor
                    )

                    # 3. ACT
                    act_t0 = self._monotonic()
                    verified_dest: AppIdentity | None = None

                    if step.action_type == ActionType.COMPLETE:
                        if not self._approval_ledger.try_consume(step_decision):
                            raise _PlanTerminalOutcome(
                                status=TaskRunStatus.ABORTED,
                                reason_code=TerminalReasonCode.APPROVAL_REPLAY_BLOCKED,
                                reason="COMPLETE step approval already consumed or invalidated.",
                                step_outcome=StepOutcomeStatus.BLOCKED_UNAPPROVED,
                            )
                        self._emit_event(
                            events,
                            step_number=step_number,
                            stage=LoopStage.ACT,
                            status="complete_control_flow",
                            proposal_id=step.proposal_id,
                            action_type=step.action_type,
                            target_app=step.target_app,
                            latency_ms=(self._monotonic() - act_t0) * 1000.0,
                            detail="COMPLETE control-flow step; desktop executor not invoked.",
                        )
                    else:
                        try:
                            exec_result = self._desktop_executor.execute_approved(
                                step,
                                step_decision,
                                authorization=self._authorization,
                                now=act_now,
                            )
                        except InputActionDisabledError as exc:
                            raise _PlanTerminalOutcome(
                                status=TaskRunStatus.REJECTED,
                                reason_code=TerminalReasonCode.ACTION_HARD_DISABLED,
                                reason=str(exc),
                                step_outcome=StepOutcomeStatus.BLOCKED_POLICY,
                            ) from exc
                        except DesktopAuthorizationError as exc:
                            raise _PlanTerminalOutcome(
                                status=TaskRunStatus.REJECTED,
                                reason_code=TerminalReasonCode.AUTHORIZATION_MISMATCH,
                                reason=str(exc),
                                step_outcome=StepOutcomeStatus.BLOCKED_POLICY,
                            ) from exc
                        except PermissionError as exc:
                            if self._emergency_stop.is_triggered:
                                self._check_emergency_stop()
                            raise _PlanTerminalOutcome(
                                status=TaskRunStatus.ABORTED,
                                reason_code=TerminalReasonCode.APPROVAL_REPLAY_BLOCKED,
                                reason=str(exc),
                                step_outcome=StepOutcomeStatus.BLOCKED_UNAPPROVED,
                            ) from exc

                        exec_summary = SanitizedExecutionSummary.from_result(
                            exec_result, self._redactor
                        )
                        act_ms = (self._monotonic() - act_t0) * 1000.0

                        if exec_result.status != DesktopExecutionStatus.EXECUTED:
                            status_map: dict[
                                DesktopExecutionStatus,
                                tuple[TaskRunStatus, TerminalReasonCode, StepOutcomeStatus],
                            ] = {
                                DesktopExecutionStatus.ABORTED_EMERGENCY_STOP: (
                                    TaskRunStatus.ABORTED,
                                    TerminalReasonCode.EMERGENCY_STOP,
                                    StepOutcomeStatus.BLOCKED_EMERGENCY_STOP,
                                ),
                                DesktopExecutionStatus.ABORTED_TARGET_CHANGED: (
                                    TaskRunStatus.ABORTED,
                                    TerminalReasonCode.TARGET_STATE_CHANGED,
                                    StepOutcomeStatus.BLOCKED_TARGET_CHANGED,
                                ),
                                DesktopExecutionStatus.ABORTED_VERIFICATION_FAILED: (
                                    TaskRunStatus.FAILED,
                                    TerminalReasonCode.VERIFY_FAILED,
                                    StepOutcomeStatus.BLOCKED_TARGET_CHANGED,
                                ),
                                DesktopExecutionStatus.ABORTED_UNEXPECTED_FOCUS: (
                                    TaskRunStatus.ABORTED,
                                    TerminalReasonCode.UNEXPECTED_FOCUS,
                                    StepOutcomeStatus.BLOCKED_TARGET_CHANGED,
                                ),
                                DesktopExecutionStatus.PARTIAL: (
                                    TaskRunStatus.ABORTED,
                                    TerminalReasonCode.PARTIAL_EXECUTION,
                                    StepOutcomeStatus.PARTIAL_EXECUTION,
                                ),
                            }
                            t_status, t_code, s_outcome = status_map.get(
                                exec_result.status,
                                (
                                    TaskRunStatus.ABORTED,
                                    TerminalReasonCode.UNEXPECTED_ERROR,
                                    StepOutcomeStatus.BLOCKED_TARGET_CHANGED,
                                ),
                            )
                            self._emit_event(
                                events,
                                step_number=step_number,
                                stage=LoopStage.ACT,
                                status=exec_result.status.value,
                                reason_code=t_code,
                                proposal_id=step.proposal_id,
                                action_type=step.action_type,
                                target_app=step.target_app,
                                latency_ms=act_ms,
                                detail=exec_result.detail,
                            )
                            raise _PlanTerminalOutcome(
                                status=t_status,
                                reason_code=t_code,
                                reason=exec_result.detail,
                                step_outcome=s_outcome,
                            )

                        self._limiter.record_action(now=self._clock())
                        verified_dest = exec_result.verified_destination

                        if step.action_type == ActionType.FOCUS_APP:
                            if verified_dest is None:
                                raise _PlanTerminalOutcome(
                                    status=TaskRunStatus.FAILED,
                                    reason_code=TerminalReasonCode.VERIFY_FAILED,
                                    reason=(
                                        "FOCUS_APP completed without structured "
                                        "verified_destination identity; failing closed."
                                    ),
                                    step_outcome=StepOutcomeStatus.BLOCKED_TARGET_CHANGED,
                                )
                            if (
                                verified_dest.app_name.lower()
                                != self._authorization.authorized_app.lower()
                                or (
                                    self._authorization.authorized_bundle_id is not None
                                    and verified_dest.bundle_id.lower()
                                    != self._authorization.authorized_bundle_id.lower()
                                )
                            ):
                                raise _PlanTerminalOutcome(
                                    status=TaskRunStatus.ABORTED,
                                    reason_code=TerminalReasonCode.UNEXPECTED_FOCUS,
                                    reason=(
                                        "FOCUS_APP verified_destination does not match "
                                        "authorized_app/authorized_bundle_id."
                                    ),
                                    step_outcome=StepOutcomeStatus.BLOCKED_TARGET_CHANGED,
                                )

                        self._emit_event(
                            events,
                            step_number=step_number,
                            stage=LoopStage.ACT,
                            status="executed",
                            proposal_id=step.proposal_id,
                            action_type=step.action_type,
                            target_app=step.target_app,
                            latency_ms=act_ms,
                            detail=exec_result.detail,
                        )

                    # 4. Fresh VERIFY & strict post-step target identity validation
                    self._check_emergency_stop()
                    post_snapshot = self._observe_target(
                        stage=LoopStage.VERIFY,
                        step_number=step_number,
                        events=events,
                    )
                    post_target = SanitizedTargetSummary.from_snapshot(
                        post_snapshot, self._redactor
                    )
                    self._check_emergency_stop()

                    state_changed = (
                        post_snapshot.identity_tuple() != pre_snapshot.identity_tuple()
                    )

                    if step.action_type == ActionType.COMPLETE:
                        if state_changed:
                            raise _PlanTerminalOutcome(
                                status=TaskRunStatus.ABORTED,
                                reason_code=TerminalReasonCode.TARGET_STATE_CHANGED,
                                reason=(
                                    "Rejected COMPLETE fail-closed: target state changed "
                                    "during completion verification."
                                ),
                                step_outcome=StepOutcomeStatus.BLOCKED_TARGET_CHANGED,
                            )
                    elif step.action_type == ActionType.FOCUS_APP:
                        assert verified_dest is not None
                        if _identity_quad(post_snapshot) != _app_identity_quad(verified_dest):
                            raise _PlanTerminalOutcome(
                                status=TaskRunStatus.ABORTED,
                                reason_code=TerminalReasonCode.TARGET_STATE_CHANGED,
                                reason=(
                                    "Post-FOCUS_APP VERIFY target (app/bundle/pid/window_id) "
                                    "does not match verified_destination; aborting plan."
                                ),
                                step_outcome=StepOutcomeStatus.BLOCKED_TARGET_CHANGED,
                            )
                    else:
                        # NOOP / WAIT may not switch app, bundle, pid, or window_id.
                        if _identity_quad(post_snapshot) != _identity_quad(pre_snapshot):
                            raise _PlanTerminalOutcome(
                                status=TaskRunStatus.ABORTED,
                                reason_code=TerminalReasonCode.TARGET_STATE_CHANGED,
                                reason=(
                                    f"Target identity changed unexpectedly during "
                                    f"{step.action_type.value}; aborting plan."
                                ),
                                step_outcome=StepOutcomeStatus.BLOCKED_TARGET_CHANGED,
                            )

                    expected_prev_snapshot = post_snapshot
                    steps_completed += 1
                    step_detail = (
                        f"Step {step_number}/{steps_planned}: {step.action_type.value} on "
                        f"{step.target_app} verified (state_changed={state_changed}, "
                        f"post_hash={post_snapshot.screen_state_hash[:12]})."
                    )
                    step_records.append(
                        LoopStepRecord(
                            step_number=step_number,
                            pre_target=pre_target,
                            proposal=prop_summary,
                            policy_allowed=policy_allowed,
                            policy_denial_code=policy_denial_code,
                            approval=approval_summary,
                            execution=exec_summary,
                            post_target=post_target,
                            state_changed=state_changed,
                            outcome=StepOutcomeStatus.EXECUTED_DESKTOP,
                            reason_code=(
                                TerminalReasonCode.TASK_COMPLETED
                                if step_number == steps_planned
                                else None
                            ),
                            detail=self._redactor.redact_text(step_detail),
                            duration_ms=round((self._monotonic() - step_t0) * 1000.0, 3),
                            recorded_at=self._clock(),
                        )
                    )

                except _PlanTerminalOutcome as step_term:
                    redacted_step_reason = self._redactor.redact_text(step_term.reason)
                    step_records.append(
                        LoopStepRecord(
                            step_number=step_number,
                            pre_target=pre_target,
                            proposal=prop_summary,
                            policy_allowed=policy_allowed,
                            policy_denial_code=policy_denial_code,
                            approval=approval_summary,
                            execution=exec_summary,
                            post_target=post_target,
                            state_changed=state_changed,
                            outcome=step_term.step_outcome or StepOutcomeStatus.BLOCKED_POLICY,
                            reason_code=step_term.reason_code,
                            detail=redacted_step_reason,
                            duration_ms=round((self._monotonic() - step_t0) * 1000.0, 3),
                            recorded_at=self._clock(),
                        )
                    )
                    raise
                except Exception as step_exc:  # noqa: BLE001 - preserve step_records == steps_attempted
                    redacted_exc_reason = self._redactor.redact_text(
                        f"Unexpected step {step_number} error ({type(step_exc).__name__}): "
                        f"{step_exc}"
                    )
                    step_records.append(
                        LoopStepRecord(
                            step_number=step_number,
                            pre_target=pre_target,
                            proposal=prop_summary,
                            policy_allowed=policy_allowed,
                            policy_denial_code=policy_denial_code,
                            approval=approval_summary,
                            execution=exec_summary,
                            post_target=post_target,
                            state_changed=state_changed,
                            outcome=StepOutcomeStatus.BLOCKED_POLICY,
                            reason_code=TerminalReasonCode.UNEXPECTED_ERROR,
                            detail=redacted_exc_reason,
                            duration_ms=round((self._monotonic() - step_t0) * 1000.0, 3),
                            recorded_at=self._clock(),
                        )
                    )
                    raise _PlanTerminalOutcome(
                        status=TaskRunStatus.FAILED,
                        reason_code=TerminalReasonCode.UNEXPECTED_ERROR,
                        reason=redacted_exc_reason,
                        step_outcome=StepOutcomeStatus.BLOCKED_POLICY,
                    ) from step_exc

            # Final emergency-stop check before reporting COMPLETED.
            self._check_emergency_stop()
            terminal_status = TaskRunStatus.COMPLETED
            terminal_code = TerminalReasonCode.TASK_COMPLETED
            terminal_reason = (
                f"Bounded plan '{plan.plan_id}' completed all {steps_planned} approved steps."
            )

        except _PlanTerminalOutcome as term:
            terminal_status = term.status
            terminal_code = term.reason_code
            terminal_reason = self._redactor.redact_text(term.reason)
        except Exception as exc:  # noqa: BLE001
            terminal_status = TaskRunStatus.FAILED
            terminal_code = TerminalReasonCode.UNEXPECTED_ERROR
            terminal_reason = self._redactor.redact_text(
                f"Unexpected plan orchestration error ({type(exc).__name__}): {exc}"
            )

        finished_at = self._clock()
        total_latency_ms = round(max(0.0, (self._monotonic() - run_t0) * 1000.0), 3)
        redacted_reason = self._redactor.redact_text(terminal_reason)
        self._emit_event(
            events,
            step_number=steps_attempted,
            stage=LoopStage.TERMINATE,
            status=terminal_status.value,
            reason_code=terminal_code,
            latency_ms=total_latency_ms,
            detail=redacted_reason,
        )

        result = PlanRunResult(
            session_id=self.session_id,
            task_id=self._task_id,
            redacted_task_description=self._redacted_task_description,
            autonomy_level=2,
            plan_summary=plan_summary,
            plan_approved=plan_approved,
            terminal_status=terminal_status,
            reason_code=terminal_code,
            reason=redacted_reason,
            steps_planned=steps_planned,
            steps_attempted=steps_attempted,
            steps_completed=steps_completed,
            step_records=tuple(step_records),
            audit_events=tuple(events),
            total_latency_ms=total_latency_ms,
            total_prompt_tokens=total_prompt_tokens,
            total_completion_tokens=total_completion_tokens,
            total_tokens=total_tokens,
            started_at=started_at,
            finished_at=finished_at,
        )

        if self._audit_store is not None:
            persistence_error: AuditPersistenceError | None = None
            persisted_id: Any = None
            try:
                persisted_id = self._audit_store.save_plan_run(
                    result,
                    authorized_by=self._emergency_stop.authorized_by,
                    emergency_stop_triggered=self._emergency_stop.is_triggered,
                    emergency_stop_reason=self._emergency_stop.reason,
                    emergency_stop_at=self._emergency_stop.triggered_at,
                )
            except Exception as exc:  # noqa: BLE001
                redacted_err = self._redactor.redact_text(str(exc))
                persistence_error = AuditPersistenceError(
                    f"Failed to persist Level 2 plan run '{self._task_id}' "
                    f"({type(exc).__name__}: {redacted_err}).",
                    run_result=result,
                )
            if persistence_error is not None:
                raise persistence_error
            if not isinstance(persisted_id, str) or not persisted_id.strip():
                raise AuditPersistenceError(
                    f"Failed to persist Level 2 plan run '{self._task_id}': "
                    "audit_store.save_plan_run returned an invalid run_id.",
                    run_result=result,
                )
            self._last_persisted_run_id = persisted_id

        return result
