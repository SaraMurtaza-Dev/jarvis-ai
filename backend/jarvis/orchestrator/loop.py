"""Milestone 6 deterministic, human-supervised single-agent execution loop.

Lifecycle:
    PRE_STEP -> OBSERVE -> PROPOSE -> VALIDATE -> APPROVE -> ACT -> VERIFY

Safety invariants:
- Single-agent, deterministic orchestration (`ADR-002`, `ADR-006`).
- `REAL_INPUT_ACTIONS_ENABLED = False`: only `noop`, `wait`, and `focus_app`
  may reach `MacOSDesktopExecutor`; `click` and `type_text` are hard-blocked.
- `ActionType.COMPLETE` is strictly a control-flow transition (policy-checked,
  human-approved, consumed in `SessionApprovalLedger`, freshly verified, and
  stop-checked) and is never dispatched to `MacOSDesktopExecutor`.
- Every actionable proposal is bound to `(session_id, task_id, proposal_id,
  step_number, proposal_fingerprint, target_snapshot)` via `TerminalApprovalGate`
  and consumed once via `SessionApprovalLedger`.
- Bounded model-worker reservation (`MAX_OUTSTANDING_MODEL_WORKERS = 2`) with
  exact-once release and startup-failure rollback. Cancelling orchestration
  discards late results immediately but does not claim to forcibly kill an
  underlying synchronous SDK socket.
- All stored audit/result text passes through the configured
  `SensitiveDataRedactor.from_settings(settings)`; full hashes, fingerprints,
  raw parameter values, and raw pixels are never returned or stored.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Final

from pydantic import ValidationError

from jarvis.config import JarvisSettings
from jarvis.executor.base import (
    M5_ALLOWED_DESKTOP_ACTIONS,
    REAL_INPUT_ACTIONS_ENABLED,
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
    ModelProposalResult,
    ModelProvider,
    ModelProviderError,
    ModelResponseValidationError,
    ModelTimeoutError,
    ProposalRequest,
)
from jarvis.orchestrator.models import (
    LoopAuditEvent,
    LoopStage,
    LoopStepRecord,
    SanitizedApprovalSummary,
    SanitizedExecutionSummary,
    SanitizedProposalSummary,
    SanitizedTargetSummary,
    TaskRunResult,
    TaskRunStatus,
    TerminalReasonCode,
)
from jarvis.safety.approval import TerminalApprovalGate
from jarvis.safety.consent import ConsentError, ConsentManager
from jarvis.safety.emergency import EmergencyStopController
from jarvis.safety.limits import ExecutionLimiter
from jarvis.safety.policy import PermissionEngine
from jarvis.safety.redaction import SensitiveDataRedactor
from jarvis.schemas import (
    ActionProposal,
    ActionType,
    StepOutcomeStatus,
    TargetStateSnapshot,
)
from jarvis.storage.base import AuditPersistenceError, AuditStore

MAX_OUTSTANDING_MODEL_WORKERS: Final[int] = 2
MAX_ALLOWED_MODEL_RETRIES: Final[int] = 2

_MODEL_WORKER_LOCK = threading.Lock()
_OUTSTANDING_MODEL_WORKERS: int = 0

_ACTIVE_TASK_LOCK = threading.Lock()
_ACTIVE_TASK_KEYS: set[tuple[str, str]] = set()


def _utc_now() -> datetime:
    return datetime.now(UTC)


def get_outstanding_model_workers() -> int:
    """Return the current count of reserved/active model worker threads."""
    with _MODEL_WORKER_LOCK:
        return _OUTSTANDING_MODEL_WORKERS


def _try_reserve_model_worker() -> bool:
    """Atomically reserve one model-worker slot if below `MAX_OUTSTANDING_MODEL_WORKERS`."""
    global _OUTSTANDING_MODEL_WORKERS
    with _MODEL_WORKER_LOCK:
        if _OUTSTANDING_MODEL_WORKERS >= MAX_OUTSTANDING_MODEL_WORKERS:
            return False
        _OUTSTANDING_MODEL_WORKERS += 1
        return True


def _release_model_worker() -> None:
    """Release exactly one reserved model-worker slot (never masks underflow bugs)."""
    global _OUTSTANDING_MODEL_WORKERS
    with _MODEL_WORKER_LOCK:
        if _OUTSTANDING_MODEL_WORKERS <= 0:
            raise RuntimeError("Model worker reservation accounting underflow.")
        _OUTSTANDING_MODEL_WORKERS -= 1


def _get_provider_max_retries(provider: ModelProvider) -> int | None:
    """Inspect a provider's declared retry count (including wrapped ConsentedModelProvider).

    Returns a non-negative `int` if explicitly declared, or `None` if unknown.
    Raises `ValueError` if a declared capability value is invalid (negative, bool, str, None).
    """
    target: Any = provider
    seen: set[int] = set()
    while target is not None and id(target) not in seen:
        seen.add(id(target))
        for attr in ("max_retries", "_max_retries"):
            if hasattr(target, attr):
                val = getattr(target, attr)
                if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                    raise ValueError(
                        f"Provider declared invalid {attr} capability value "
                        f"({type(val).__name__}: {val!r}); expected non-negative int."
                    )
                return val
        target = getattr(target, "_provider", None)
    return None


class _TerminalOutcome(Exception):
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


class ExecutionLoopOrchestrator:
    """Deterministic, human-supervised single-agent execution loop (Milestone 6)."""

    def __init__(
        self,
        *,
        task_id: str,
        task_description: str,
        settings: JarvisSettings,
        emergency_stop: EmergencyStopController,
        target_verifier: TargetStateVerifier,
        model_provider: ModelProvider,
        permission_engine: PermissionEngine,
        approval_gate: TerminalApprovalGate,
        desktop_executor: MacOSDesktopExecutor,
        authorization: RealDesktopAuthorization,
        consent_manager: ConsentManager | None = None,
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

        if max_steps is None:
            effective_max_steps = settings.jarvis_max_steps
        elif isinstance(max_steps, bool) or not isinstance(max_steps, int) or max_steps < 1:
            raise ValueError("max_steps must be None or a positive integer >= 1.")
        else:
            effective_max_steps = min(max_steps, settings.jarvis_max_steps)

        if (
            isinstance(max_model_retries, bool)
            or not isinstance(max_model_retries, int)
            or not (0 <= max_model_retries <= MAX_ALLOWED_MODEL_RETRIES)
        ):
            raise ValueError(
                f"max_model_retries must be an integer between 0 and {MAX_ALLOWED_MODEL_RETRIES}."
            )

        provider_retries = _get_provider_max_retries(model_provider)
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

        if not isinstance(authorization, RealDesktopAuthorization):
            raise DesktopAuthorizationError(
                "A valid RealDesktopAuthorization is required for ExecutionLoopOrchestrator."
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
        if audit_store is not None and not isinstance(audit_store, AuditStore):
            raise TypeError("audit_store must implement the AuditStore protocol.")

        self._task_id = cleaned_task_id
        self._settings = settings
        self._emergency_stop = emergency_stop
        self._target_verifier = target_verifier
        self._model_provider = model_provider
        self._permission_engine = permission_engine
        self._approval_gate = approval_gate
        self._desktop_executor = desktop_executor
        self._authorization = authorization
        self._consent_manager = consent_manager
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
        """Effective step limit after clamping to `settings.jarvis_max_steps`."""
        return self._effective_max_steps

    @property
    def last_persisted_run_id(self) -> str | None:
        """Persisted SQLite run_id from the most recent completed run, or None."""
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
            raise _TerminalOutcome(
                status=TaskRunStatus.ABORTED,
                reason_code=TerminalReasonCode.EMERGENCY_STOP,
                reason=(
                    "Execution aborted: emergency stop latched "
                    f"({self._emergency_stop.reason or 'triggered'})."
                ),
                step_outcome=StepOutcomeStatus.BLOCKED_EMERGENCY_STOP,
            )

    def _check_task_timeout_only(self) -> None:
        limit = self._limiter.check_limits(now=self._clock())
        if not limit.allowed and limit.limit_type == "task_timeout":
            raise _TerminalOutcome(
                status=TaskRunStatus.ABORTED,
                reason_code=TerminalReasonCode.TASK_TIMEOUT,
                reason=limit.reason,
                step_outcome=StepOutcomeStatus.BLOCKED_RATE_OR_TIME_LIMIT,
            )

    def _propose_with_bounded_worker(
        self,
        request: ProposalRequest,
        *,
        step_number: int,
        events: list[LoopAuditEvent],
    ) -> ModelProposalResult:
        """Invoke `model_provider.propose_action` under bounded worker & precedence rules.

        Precedence:
        1. Emergency stop -> ABORTED / EMERGENCY_STOP
        2. Overall task timeout -> ABORTED / TASK_TIMEOUT
        3. Worker saturation -> FAILED / MODEL_WORKER_SATURATED
        4. Individual model timeout (after permitted retries) -> FAILED / MODEL_TIMEOUT
        """
        last_timeout_reason = ""
        last_validation_reason = ""

        for attempt in range(self._max_model_retries + 1):
            # Precedence 1 & 2 before reserving any worker slot.
            self._check_emergency_stop()
            self._check_task_timeout_only()

            # Precedence 3: evaluate worker saturation only when a new worker is required.
            if not _try_reserve_model_worker():
                raise _TerminalOutcome(
                    status=TaskRunStatus.FAILED,
                    reason_code=TerminalReasonCode.MODEL_WORKER_SATURATED,
                    reason=(
                        "Refused to spawn model worker: maximum outstanding workers "
                        f"({MAX_OUTSTANDING_MODEL_WORKERS}) reached."
                    ),
                    step_outcome=StepOutcomeStatus.BLOCKED_MODEL_ERROR,
                )

            done_event = threading.Event()
            cancelled = threading.Event()
            result_box: dict[str, Any] = {}

            def _run_worker(
                _req: ProposalRequest = request,
                _done: threading.Event = done_event,
                _cancel: threading.Event = cancelled,
                _box: dict[str, Any] = result_box,
            ) -> None:
                try:
                    res = self._model_provider.propose_action(_req)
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
            except Exception as exc:  # noqa: BLE001 - roll back reservation on creation or startup failure
                _release_model_worker()
                raise _TerminalOutcome(
                    status=TaskRunStatus.FAILED,
                    reason_code=TerminalReasonCode.MODEL_PROVIDER_ERROR,
                    reason=(
                        f"Model worker thread failed to initialize or start ({type(exc).__name__}: "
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
                    raise _TerminalOutcome(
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

            # Re-verify precedence 1 & 2 even if done_event fired concurrently with abort/timeout.
            if self._emergency_stop.is_triggered:
                cancelled.set()
                self._check_emergency_stop()
            self._check_task_timeout_only()

            if timed_out_locally:
                last_timeout_reason = (
                    f"Model call timed out after {self._settings.jarvis_step_timeout_seconds}s "
                    f"(attempt {attempt + 1}/{self._max_model_retries + 1})."
                )
                self._emit_event(
                    events,
                    step_number=step_number,
                    stage=LoopStage.PROPOSE,
                    status="timeout",
                    reason_code=TerminalReasonCode.MODEL_TIMEOUT,
                    latency_ms=attempt_ms,
                    detail=last_timeout_reason,
                )
                if attempt < self._max_model_retries:
                    continue
                raise _TerminalOutcome(
                    status=TaskRunStatus.FAILED,
                    reason_code=TerminalReasonCode.MODEL_TIMEOUT,
                    reason=last_timeout_reason,
                    step_outcome=StepOutcomeStatus.BLOCKED_MODEL_ERROR,
                )

            if "error" in result_box:
                err = result_box["error"]
                if isinstance(err, KeyboardInterrupt):
                    self._emergency_stop.trigger("KeyboardInterrupt during model proposal.")
                    self._check_emergency_stop()
                if isinstance(err, ConsentError):
                    raise _TerminalOutcome(
                        status=TaskRunStatus.ABORTED,
                        reason_code=TerminalReasonCode.CONSENT_DENIED,
                        reason=f"Consent denied before model call: {err}",
                        step_outcome=StepOutcomeStatus.BLOCKED_CONSENT,
                    )
                if isinstance(err, ModelTimeoutError):
                    last_timeout_reason = (
                        f"Model provider timeout ({type(err).__name__}): {err}"
                    )
                    self._emit_event(
                        events,
                        step_number=step_number,
                        stage=LoopStage.PROPOSE,
                        status="timeout",
                        reason_code=TerminalReasonCode.MODEL_TIMEOUT,
                        latency_ms=attempt_ms,
                        detail=last_timeout_reason,
                    )
                    if attempt < self._max_model_retries:
                        continue
                    raise _TerminalOutcome(
                        status=TaskRunStatus.FAILED,
                        reason_code=TerminalReasonCode.MODEL_TIMEOUT,
                        reason=last_timeout_reason,
                        step_outcome=StepOutcomeStatus.BLOCKED_MODEL_ERROR,
                    )
                if isinstance(err, (ModelResponseValidationError, ValidationError)):
                    last_validation_reason = (
                        f"Model output failed validation ({type(err).__name__}): {err}"
                    )
                    self._emit_event(
                        events,
                        step_number=step_number,
                        stage=LoopStage.PROPOSE,
                        status="validation_error",
                        reason_code=TerminalReasonCode.MODEL_VALIDATION_FAILED,
                        latency_ms=attempt_ms,
                        detail=last_validation_reason,
                    )
                    if attempt < self._max_model_retries:
                        continue
                    raise _TerminalOutcome(
                        status=TaskRunStatus.FAILED,
                        reason_code=TerminalReasonCode.MODEL_VALIDATION_FAILED,
                        reason=last_validation_reason,
                        step_outcome=StepOutcomeStatus.BLOCKED_VALIDATION,
                    )
                if isinstance(err, (ModelConfigurationError, ModelProviderError)):
                    raise _TerminalOutcome(
                        status=TaskRunStatus.FAILED,
                        reason_code=TerminalReasonCode.MODEL_PROVIDER_ERROR,
                        reason=f"Model provider error ({type(err).__name__}): {err}",
                        step_outcome=StepOutcomeStatus.BLOCKED_MODEL_ERROR,
                    )
                raise _TerminalOutcome(
                    status=TaskRunStatus.FAILED,
                    reason_code=TerminalReasonCode.UNEXPECTED_ERROR,
                    reason=f"Unexpected error during model call ({type(err).__name__}): {err}",
                    step_outcome=StepOutcomeStatus.BLOCKED_MODEL_ERROR,
                )

            if "result" not in result_box or not isinstance(
                result_box["result"], ModelProposalResult
            ):
                raise _TerminalOutcome(
                    status=TaskRunStatus.FAILED,
                    reason_code=TerminalReasonCode.MODEL_VALIDATION_FAILED,
                    reason="Model provider returned invalid or missing ModelProposalResult.",
                    step_outcome=StepOutcomeStatus.BLOCKED_VALIDATION,
                )

            return result_box["result"]

        # Defensive fallback (unreachable with loop bounds above)
        raise _TerminalOutcome(
            status=TaskRunStatus.FAILED,
            reason_code=TerminalReasonCode.MODEL_TIMEOUT
            if last_timeout_reason
            else TerminalReasonCode.MODEL_VALIDATION_FAILED,
            reason=last_timeout_reason or last_validation_reason or "Model proposal exhausted.",
            step_outcome=StepOutcomeStatus.BLOCKED_MODEL_ERROR,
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
            raise _TerminalOutcome(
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
            raise _TerminalOutcome(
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
            raise _TerminalOutcome(
                status=TaskRunStatus.FAILED,
                reason_code=code,
                reason=f"Target verification failed during {stage.value}: {exc}",
                step_outcome=StepOutcomeStatus.BLOCKED_TARGET_CHANGED,
            ) from exc
        except Exception as exc:  # noqa: BLE001 - fail closed on unexpected verifier error
            self._emit_event(
                events,
                step_number=step_number,
                stage=stage,
                status="error",
                reason_code=TerminalReasonCode.UNEXPECTED_ERROR,
                latency_ms=(self._monotonic() - t0) * 1000.0,
                detail=f"{type(exc).__name__}: {exc}",
            )
            raise _TerminalOutcome(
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
            raise _TerminalOutcome(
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

    def run(self) -> TaskRunResult:
        """Execute the bounded, single-agent supervised loop once and return `TaskRunResult`."""
        if not self._run_lock.acquire(blocking=False):
            raise RuntimeError(
                f"ExecutionLoopOrchestrator for task '{self._task_id}' is already running."
            )

        active_key = (self.session_id, self._task_id)
        acquired_global = False
        try:
            if self._has_run:
                raise RuntimeError(
                    f"ExecutionLoopOrchestrator for task '{self._task_id}' has already executed; "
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

            return self._execute_loop()
        finally:
            if acquired_global:
                with _ACTIVE_TASK_LOCK:
                    _ACTIVE_TASK_KEYS.discard(active_key)
            self._run_lock.release()

    def _execute_loop(self) -> TaskRunResult:
        self._last_persisted_run_id = None
        started_at = self._clock()
        run_t0 = self._monotonic()

        events: list[LoopAuditEvent] = []
        step_records: list[LoopStepRecord] = []
        prior_outcomes: list[str] = []

        steps_attempted = 0
        steps_completed = 0
        total_prompt_tokens = 0
        total_completion_tokens = 0
        total_tokens = 0

        terminal_status = TaskRunStatus.MAX_STEPS_REACHED
        terminal_code = TerminalReasonCode.MAX_STEPS_REACHED
        terminal_reason = f"Maximum step budget ({self._effective_max_steps}) reached."

        while True:
            # --- PRE_STEP GUARDS (strict precedence) ---
            if self._emergency_stop.is_triggered:
                terminal_status = TaskRunStatus.ABORTED
                terminal_code = TerminalReasonCode.EMERGENCY_STOP
                terminal_reason = (
                    "Execution aborted before step: emergency stop latched "
                    f"({self._emergency_stop.reason or 'triggered'})."
                )
                self._emit_event(
                    events,
                    step_number=steps_attempted,
                    stage=LoopStage.PRE_STEP,
                    status="aborted",
                    reason_code=terminal_code,
                    detail=terminal_reason,
                )
                break

            limit = self._limiter.check_limits(now=self._clock())
            if not limit.allowed:
                if limit.limit_type == "task_timeout":
                    terminal_status = TaskRunStatus.ABORTED
                    terminal_code = TerminalReasonCode.TASK_TIMEOUT
                elif limit.limit_type == "rate_limit":
                    terminal_status = TaskRunStatus.ABORTED
                    terminal_code = TerminalReasonCode.RATE_LIMIT_EXCEEDED
                else:
                    terminal_status = TaskRunStatus.MAX_STEPS_REACHED
                    terminal_code = TerminalReasonCode.MAX_STEPS_REACHED
                terminal_reason = limit.reason
                self._emit_event(
                    events,
                    step_number=steps_attempted,
                    stage=LoopStage.PRE_STEP,
                    status="limit_reached",
                    reason_code=terminal_code,
                    detail=terminal_reason,
                )
                break

            if steps_attempted >= self._effective_max_steps:
                terminal_status = TaskRunStatus.MAX_STEPS_REACHED
                terminal_code = TerminalReasonCode.MAX_STEPS_REACHED
                terminal_reason = f"Maximum step budget ({self._effective_max_steps}) reached."
                self._emit_event(
                    events,
                    step_number=steps_attempted,
                    stage=LoopStage.PRE_STEP,
                    status="max_steps_reached",
                    reason_code=terminal_code,
                    detail=terminal_reason,
                )
                break

            # Step becomes attempted once it passes pre-step guards.
            steps_attempted += 1
            step_number = steps_attempted
            self._limiter.record_step()
            step_t0 = self._monotonic()

            pre_target: SanitizedTargetSummary | None = None
            prop_summary: SanitizedProposalSummary | None = None
            policy_allowed: bool | None = None
            policy_denial_code: str | None = None
            approval_summary: SanitizedApprovalSummary | None = None
            exec_summary: SanitizedExecutionSummary | None = None
            post_target: SanitizedTargetSummary | None = None
            state_changed: bool | None = None

            try:
                # --- STAGE 1: OBSERVE ---
                pre_snapshot = self._observe_target(
                    stage=LoopStage.OBSERVE,
                    step_number=step_number,
                    events=events,
                )
                pre_target = SanitizedTargetSummary.from_snapshot(pre_snapshot, self._redactor)
                self._check_emergency_stop()

                # --- STAGE 2: PROPOSE ---
                request = ProposalRequest(
                    task_id=self._task_id,
                    task_description=self._redacted_task_description,
                    step_number=step_number,
                    allowed_apps=tuple(sorted(self._permission_engine.effective_allowed_apps)),
                    visual_context=None,
                    prior_outcomes=tuple(prior_outcomes[-5:]),
                )
                model_result = self._propose_with_bounded_worker(
                    request,
                    step_number=step_number,
                    events=events,
                )
                if model_result.usage.prompt_tokens is not None:
                    total_prompt_tokens += model_result.usage.prompt_tokens
                if model_result.usage.completion_tokens is not None:
                    total_completion_tokens += model_result.usage.completion_tokens
                if model_result.usage.total_tokens is not None:
                    total_tokens += model_result.usage.total_tokens

                proposal = model_result.proposal
                if not isinstance(proposal, ActionProposal):
                    raise _TerminalOutcome(
                        status=TaskRunStatus.FAILED,
                        reason_code=TerminalReasonCode.MODEL_VALIDATION_FAILED,
                        reason="Model provider returned non-ActionProposal payload.",
                        step_outcome=StepOutcomeStatus.BLOCKED_VALIDATION,
                    )

                prop_summary = SanitizedProposalSummary.from_proposal(proposal, self._redactor)
                self._emit_event(
                    events,
                    step_number=step_number,
                    stage=LoopStage.PROPOSE,
                    status="ok",
                    proposal_id=proposal.proposal_id,
                    action_type=proposal.action_type,
                    target_app=proposal.target_app,
                    latency_ms=model_result.latency_ms,
                    detail=f"Proposed {proposal.action_type.value} on {proposal.target_app}.",
                )
                self._check_emergency_stop()

                # --- STAGE 3: VALIDATE ---
                val_t0 = self._monotonic()
                if proposal.task_id != self._task_id:
                    raise _TerminalOutcome(
                        status=TaskRunStatus.FAILED,
                        reason_code=TerminalReasonCode.MODEL_VALIDATION_FAILED,
                        reason=(
                            f"Proposal task_id mismatch: expected '{self._task_id}', "
                            f"got '{proposal.task_id}'."
                        ),
                        step_outcome=StepOutcomeStatus.BLOCKED_VALIDATION,
                    )
                if proposal.step_number != step_number:
                    raise _TerminalOutcome(
                        status=TaskRunStatus.FAILED,
                        reason_code=TerminalReasonCode.MODEL_VALIDATION_FAILED,
                        reason=(
                            f"Proposal step_number mismatch: expected {step_number}, "
                            f"got {proposal.step_number}."
                        ),
                        step_outcome=StepOutcomeStatus.BLOCKED_STEP_MISMATCH,
                    )

                policy_eval = self._permission_engine.evaluate(proposal)
                policy_allowed = policy_eval.allowed
                policy_denial_code = policy_eval.denial_code
                if not policy_eval.allowed:
                    if (
                        self._emergency_stop.is_triggered
                        or policy_eval.denial_code == "emergency_stop"
                    ):
                        self._check_emergency_stop()
                    self._emit_event(
                        events,
                        step_number=step_number,
                        stage=LoopStage.VALIDATE,
                        status="denied",
                        reason_code=TerminalReasonCode.POLICY_DENIED,
                        proposal_id=proposal.proposal_id,
                        action_type=proposal.action_type,
                        target_app=proposal.target_app,
                        latency_ms=(self._monotonic() - val_t0) * 1000.0,
                        detail=f"Policy denied ({policy_eval.denial_code}): {policy_eval.reason}",
                    )
                    raise _TerminalOutcome(
                        status=TaskRunStatus.REJECTED,
                        reason_code=TerminalReasonCode.POLICY_DENIED,
                        reason=f"Blocked by PermissionEngine ({policy_eval.denial_code}): {policy_eval.reason}",
                        step_outcome=StepOutcomeStatus.BLOCKED_POLICY,
                    )

                # Hard capability lock: real click & type_text are permanently prohibited in M5/M6.
                if (
                    proposal.action_type in (ActionType.CLICK, ActionType.TYPE_TEXT)
                    and not REAL_INPUT_ACTIONS_ENABLED
                ) or (
                    proposal.action_type != ActionType.COMPLETE
                    and proposal.action_type not in M5_ALLOWED_DESKTOP_ACTIONS
                ):
                    self._emit_event(
                        events,
                        step_number=step_number,
                        stage=LoopStage.VALIDATE,
                        status="hard_disabled",
                        reason_code=TerminalReasonCode.ACTION_HARD_DISABLED,
                        proposal_id=proposal.proposal_id,
                        action_type=proposal.action_type,
                        target_app=proposal.target_app,
                        latency_ms=(self._monotonic() - val_t0) * 1000.0,
                        detail=f"Action '{proposal.action_type.value}' is hard-disabled.",
                    )
                    raise _TerminalOutcome(
                        status=TaskRunStatus.REJECTED,
                        reason_code=TerminalReasonCode.ACTION_HARD_DISABLED,
                        reason=(
                            f"Action '{proposal.action_type.value}' is hard-disabled "
                            "(REAL_INPUT_ACTIONS_ENABLED=False)."
                        ),
                        step_outcome=StepOutcomeStatus.BLOCKED_POLICY,
                    )

                self._emit_event(
                    events,
                    step_number=step_number,
                    stage=LoopStage.VALIDATE,
                    status="ok",
                    proposal_id=proposal.proposal_id,
                    action_type=proposal.action_type,
                    target_app=proposal.target_app,
                    latency_ms=(self._monotonic() - val_t0) * 1000.0,
                    detail="Proposal passed schema, policy, and capability checks.",
                )
                self._check_emergency_stop()

                # --- STAGE 4: APPROVE ---
                app_t0 = self._monotonic()
                decision = self._approval_gate.request_approval(
                    proposal,
                    policy_eval,
                    target_snapshot=pre_snapshot,
                )
                approval_summary = SanitizedApprovalSummary.from_decision(decision, self._redactor)
                self._check_emergency_stop()

                now_after_approval = self._clock()
                if decision.is_expired(now=now_after_approval):
                    self._emit_event(
                        events,
                        step_number=step_number,
                        stage=LoopStage.APPROVE,
                        status="expired",
                        reason_code=TerminalReasonCode.APPROVAL_EXPIRED,
                        proposal_id=proposal.proposal_id,
                        action_type=proposal.action_type,
                        target_app=proposal.target_app,
                        latency_ms=(self._monotonic() - app_t0) * 1000.0,
                        detail=decision.reason or "Approval expired.",
                    )
                    raise _TerminalOutcome(
                        status=TaskRunStatus.REJECTED,
                        reason_code=TerminalReasonCode.APPROVAL_EXPIRED,
                        reason=decision.reason or "Approval prompt timed out or expired.",
                        step_outcome=StepOutcomeStatus.BLOCKED_UNAPPROVED,
                    )

                if not decision.is_approved:
                    self._emit_event(
                        events,
                        step_number=step_number,
                        stage=LoopStage.APPROVE,
                        status="denied",
                        reason_code=TerminalReasonCode.APPROVAL_DENIED,
                        proposal_id=proposal.proposal_id,
                        action_type=proposal.action_type,
                        target_app=proposal.target_app,
                        latency_ms=(self._monotonic() - app_t0) * 1000.0,
                        detail=decision.reason or "Approval denied by user.",
                    )
                    raise _TerminalOutcome(
                        status=TaskRunStatus.REJECTED,
                        reason_code=TerminalReasonCode.APPROVAL_DENIED,
                        reason=decision.reason or "User denied action approval.",
                        step_outcome=StepOutcomeStatus.BLOCKED_UNAPPROVED,
                    )

                if decision.target_snapshot != pre_snapshot:
                    self._approval_ledger.invalidate(decision)
                    raise _TerminalOutcome(
                        status=TaskRunStatus.ABORTED,
                        reason_code=TerminalReasonCode.TARGET_STATE_CHANGED,
                        reason="Approval decision target_snapshot does not match observed snapshot.",
                        step_outcome=StepOutcomeStatus.BLOCKED_TARGET_CHANGED,
                    )

                self._emit_event(
                    events,
                    step_number=step_number,
                    stage=LoopStage.APPROVE,
                    status="approved",
                    proposal_id=proposal.proposal_id,
                    action_type=proposal.action_type,
                    target_app=proposal.target_app,
                    window_id=pre_snapshot.window_id,
                    screen_state_hash_prefix=pre_snapshot.screen_state_hash[:12],
                    latency_ms=(self._monotonic() - app_t0) * 1000.0,
                    detail="Target-bound human approval granted.",
                )

                # --- STAGE 5: ACT ---
                self._check_emergency_stop()
                act_t0 = self._monotonic()

                if proposal.action_type == ActionType.COMPLETE:
                    # Control-flow transition only: consume approval in ledger, NEVER call executor.
                    if not self._approval_ledger.try_consume(decision):
                        raise _TerminalOutcome(
                            status=TaskRunStatus.ABORTED,
                            reason_code=TerminalReasonCode.APPROVAL_REPLAY_BLOCKED,
                            reason="COMPLETE approval was already consumed or invalidated.",
                            step_outcome=StepOutcomeStatus.BLOCKED_UNAPPROVED,
                        )
                    self._emit_event(
                        events,
                        step_number=step_number,
                        stage=LoopStage.ACT,
                        status="complete_control_flow",
                        proposal_id=proposal.proposal_id,
                        action_type=proposal.action_type,
                        target_app=proposal.target_app,
                        latency_ms=(self._monotonic() - act_t0) * 1000.0,
                        detail="COMPLETE control-flow transition; desktop executor not invoked.",
                    )
                else:
                    try:
                        exec_result = self._desktop_executor.execute_approved(
                            proposal,
                            decision,
                            authorization=self._authorization,
                            now=self._clock(),
                        )
                    except InputActionDisabledError as exc:
                        raise _TerminalOutcome(
                            status=TaskRunStatus.REJECTED,
                            reason_code=TerminalReasonCode.ACTION_HARD_DISABLED,
                            reason=str(exc),
                            step_outcome=StepOutcomeStatus.BLOCKED_POLICY,
                        ) from exc
                    except DesktopAuthorizationError as exc:
                        raise _TerminalOutcome(
                            status=TaskRunStatus.REJECTED,
                            reason_code=TerminalReasonCode.AUTHORIZATION_MISMATCH,
                            reason=str(exc),
                            step_outcome=StepOutcomeStatus.BLOCKED_POLICY,
                        ) from exc
                    except PermissionError as exc:
                        if self._emergency_stop.is_triggered:
                            self._check_emergency_stop()
                        raise _TerminalOutcome(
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
                            proposal_id=proposal.proposal_id,
                            action_type=proposal.action_type,
                            target_app=proposal.target_app,
                            latency_ms=act_ms,
                            detail=exec_result.detail,
                        )
                        raise _TerminalOutcome(
                            status=t_status,
                            reason_code=t_code,
                            reason=exec_result.detail,
                            step_outcome=s_outcome,
                        )

                    self._limiter.record_action(now=self._clock())
                    self._emit_event(
                        events,
                        step_number=step_number,
                        stage=LoopStage.ACT,
                        status="executed",
                        proposal_id=proposal.proposal_id,
                        action_type=proposal.action_type,
                        target_app=proposal.target_app,
                        latency_ms=act_ms,
                        detail=exec_result.detail,
                    )

                # --- STAGE 6: VERIFY ---
                self._check_emergency_stop()
                post_snapshot = self._observe_target(
                    stage=LoopStage.VERIFY,
                    step_number=step_number,
                    events=events,
                )
                post_target = SanitizedTargetSummary.from_snapshot(post_snapshot, self._redactor)
                self._check_emergency_stop()

                state_changed = post_snapshot.identity_tuple() != pre_snapshot.identity_tuple()

                if proposal.action_type == ActionType.COMPLETE:
                    if state_changed:
                        raise _TerminalOutcome(
                            status=TaskRunStatus.ABORTED,
                            reason_code=TerminalReasonCode.TARGET_STATE_CHANGED,
                            reason=(
                                "Rejected COMPLETE fail-closed: target state changed between "
                                "approval and completion verification."
                            ),
                            step_outcome=StepOutcomeStatus.BLOCKED_TARGET_CHANGED,
                        )
                    self._check_emergency_stop()
                    steps_completed += 1
                    step_records.append(
                        LoopStepRecord(
                            step_number=step_number,
                            pre_target=pre_target,
                            proposal=prop_summary,
                            policy_allowed=policy_allowed,
                            policy_denial_code=policy_denial_code,
                            approval=approval_summary,
                            execution=None,
                            post_target=post_target,
                            state_changed=False,
                            outcome=StepOutcomeStatus.EXECUTED_DESKTOP,
                            reason_code=TerminalReasonCode.TASK_COMPLETED,
                            detail="Task completed after human approval and fresh verification.",
                            duration_ms=round((self._monotonic() - step_t0) * 1000.0, 3),
                            recorded_at=self._clock(),
                        )
                    )
                    terminal_status = TaskRunStatus.COMPLETED
                    terminal_code = TerminalReasonCode.TASK_COMPLETED
                    terminal_reason = "Task completed after human approval and fresh verification."
                    break

                steps_completed += 1
                step_detail = (
                    f"Step {step_number}: {proposal.action_type.value} on {proposal.target_app} "
                    f"executed (state_changed={state_changed}, "
                    f"post_hash={post_snapshot.screen_state_hash[:12]})."
                )
                prior_outcomes.append(self._redactor.redact_text(step_detail))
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
                        reason_code=None,
                        detail=self._redactor.redact_text(step_detail),
                        duration_ms=round((self._monotonic() - step_t0) * 1000.0, 3),
                        recorded_at=self._clock(),
                    )
                )

            except _TerminalOutcome as term:
                terminal_status = term.status
                terminal_code = term.reason_code
                terminal_reason = self._redactor.redact_text(term.reason)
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
                        outcome=term.step_outcome or StepOutcomeStatus.BLOCKED_POLICY,
                        reason_code=term.reason_code,
                        detail=terminal_reason,
                        duration_ms=round((self._monotonic() - step_t0) * 1000.0, 3),
                        recorded_at=self._clock(),
                    )
                )
                break
            except Exception as exc:  # noqa: BLE001 - fail closed on unexpected loop failure
                terminal_status = TaskRunStatus.FAILED
                terminal_code = TerminalReasonCode.UNEXPECTED_ERROR
                terminal_reason = self._redactor.redact_text(
                    f"Unexpected orchestration error ({type(exc).__name__}): {exc}"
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
                        reason_code=terminal_code,
                        detail=terminal_reason,
                        duration_ms=round((self._monotonic() - step_t0) * 1000.0, 3),
                        recorded_at=self._clock(),
                    )
                )
                break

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

        result = TaskRunResult(
            session_id=self.session_id,
            task_id=self._task_id,
            redacted_task_description=self._redacted_task_description,
            terminal_status=terminal_status,
            reason_code=terminal_code,
            reason=redacted_reason,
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
                persisted_id = self._audit_store.save_task_run(
                    result,
                    authorized_by=self._emergency_stop.authorized_by,
                    emergency_stop_triggered=self._emergency_stop.is_triggered,
                    emergency_stop_reason=self._emergency_stop.reason,
                    emergency_stop_at=self._emergency_stop.triggered_at,
                )
            except Exception as exc:  # noqa: BLE001
                redacted_err = self._redactor.redact_text(str(exc))
                persistence_error = AuditPersistenceError(
                    f"Failed to persist Level 1 task run '{self._task_id}' "
                    f"({type(exc).__name__}: {redacted_err}).",
                    run_result=result,
                )
            if persistence_error is not None:
                raise persistence_error
            if not isinstance(persisted_id, str) or not persisted_id.strip():
                raise AuditPersistenceError(
                    f"Failed to persist Level 1 task run '{self._task_id}': "
                    "audit_store.save_task_run returned an invalid run_id.",
                    run_result=result,
                )
            self._last_persisted_run_id = persisted_id

        return result
