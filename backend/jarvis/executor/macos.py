"""macOS desktop executor for Milestone 5 (Phase 5A: noop, wait, focus_app only).

SAFETY & ARCHITECTURE INVARIANTS:
1. Real `click` and `type_text` are hard-disabled (`REAL_INPUT_ACTIONS_ENABLED = False`)
   and cannot be unlocked via `JarvisSettings`, `.env`, or agent-generated arguments.
   Enabling real input actions requires separate human authorization in a future milestone.
2. Every action requires BOTH a valid, unexpired, single-use M4 5-tuple `ApprovalDecision`
   bound to a `TargetStateSnapshot` AND a separate `RealDesktopAuthorization`.
3. Stable target identity (`app_name`, `bundle_id`, `pid`, `window_id`, `window_title`,
   `screen_state_hash`) is revalidated immediately before execution. Any drift or
   inability to establish identity fails closed and immediately invalidates the approval.
4. `focus_app` semantics:
   - Pre-execution: revalidates the live frontmost *source* state against the approved
     `target_snapshot` (aborting & invalidating approval on unexpected pre-focus drift).
   - Destination authorization: verifies destination `target_app` matches
     `RealDesktopAuthorization.authorized_app` (and is never in `BLOCKED_SENSITIVE_APPS`).
   - Post-activation: re-queries the live frontmost *destination* `(app_name, bundle_id, pid)`
     and aborts (`ABORTED_UNEXPECTED_FOCUS`, `partial=True`, `auto_retry_allowed=False`)
     if focus landed on an unexpected application or could not be verified.
5. Residual TOCTOU timing risk:
   A brief OS-level race window exists between pre-action target revalidation and macOS
   processing an activation or future input event (e.g., an asynchronous notification or
   dialog stealing focus in that millisecond). Mitigations include hard-locking real
   `click`/`type_text` off in M5, post-activation destination verification, inter-chunk
   focus & emergency-stop rechecks, immediate approval invalidation on any abort, zero
   automatic retries, and strict fail-closed behavior whenever target identity is uncertain.
"""

from __future__ import annotations

import math
import subprocess
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime

from jarvis.config import JarvisSettings
from jarvis.executor.base import (
    M5_ALLOWED_DESKTOP_ACTIONS,
    REAL_INPUT_ACTIONS_ENABLED,
    AppIdentity,
    DesktopAuthorizationError,
    DesktopExecutionResult,
    DesktopExecutionStatus,
    InputActionDisabledError,
    RealDesktopAuthorization,
    TargetStateVerifier,
)
from jarvis.safety.emergency import EmergencyStopController
from jarvis.safety.policy import BLOCKED_SENSITIVE_APPS
from jarvis.safety.redaction import SensitiveDataRedactor
from jarvis.schemas import (
    ActionProposal,
    ActionType,
    ApprovalDecision,
    TargetStateSnapshot,
)

MAX_WAIT_SECONDS = 10.0


_LEDGER_REGISTRY_LOCK = threading.Lock()
_SESSION_LEDGERS: dict[str, SessionApprovalLedger] = {}
_GLOBAL_CONSUMED_APPROVALS: set[tuple[str, str]] = set()
_GLOBAL_CONSUMED_PLANS: set[tuple[str, str]] = set()


class SessionApprovalLedger:
    """Append-only, thread-safe approval consumption ledger shared across executor instances.

    Cannot be cleared or reset prematurely; also records `(proposal_id, fingerprint)`
    and `(plan_id, plan_fingerprint)` in process-wide append-only sets so reusing a
    session ID or spawning concurrent executor instances cannot bypass approval
    consumption.

    Scope limitation: process-wide in-memory only; does not survive a process restart
    (persistent SQLite storage is deferred to Milestone 8).
    """

    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        self._lock = threading.Lock()
        self._consumed_approvals: set[tuple[str, str]] = set()
        self._consumed_full_bindings: set[tuple[str | None, str | None, str, int | None, str]] = (
            set()
        )
        self._consumed_plans: set[tuple[str, str]] = set()
        self._consumed_plan_bindings: set[tuple[str, str, str, str]] = set()

    def try_consume(self, decision: ApprovalDecision) -> bool:
        """Atomically record `decision` as consumed; return False if already consumed."""
        approval_key = (decision.proposal_id, decision.proposal_fingerprint)
        full_key = decision.binding_key()
        with _LEDGER_REGISTRY_LOCK:
            with self._lock:
                if (
                    approval_key in self._consumed_approvals
                    or full_key in self._consumed_full_bindings
                    or approval_key in _GLOBAL_CONSUMED_APPROVALS
                ):
                    return False
                self._consumed_approvals.add(approval_key)
                self._consumed_full_bindings.add(full_key)
                _GLOBAL_CONSUMED_APPROVALS.add(approval_key)
                return True

    def invalidate(self, decision: ApprovalDecision) -> None:
        """Idempotently mark `decision` as permanently consumed/invalidated."""
        approval_key = (decision.proposal_id, decision.proposal_fingerprint)
        full_key = decision.binding_key()
        with _LEDGER_REGISTRY_LOCK:
            with self._lock:
                self._consumed_approvals.add(approval_key)
                self._consumed_full_bindings.add(full_key)
                _GLOBAL_CONSUMED_APPROVALS.add(approval_key)

    def try_consume_plan(self, decision: object) -> bool:
        """Atomically consume a `PlanApprovalDecision`; return False if already consumed."""
        from jarvis.planning.models import PlanApprovalDecision

        if not isinstance(decision, PlanApprovalDecision):
            raise TypeError("try_consume_plan requires a genuine PlanApprovalDecision.")
        plan_key = (decision.plan_id, decision.plan_fingerprint)
        full_key = decision.binding_key()
        with _LEDGER_REGISTRY_LOCK:
            with self._lock:
                if (
                    plan_key in self._consumed_plans
                    or full_key in self._consumed_plan_bindings
                    or plan_key in _GLOBAL_CONSUMED_PLANS
                ):
                    return False
                self._consumed_plans.add(plan_key)
                self._consumed_plan_bindings.add(full_key)
                _GLOBAL_CONSUMED_PLANS.add(plan_key)
                return True

    def invalidate_plan(self, decision: object) -> None:
        """Idempotently mark a `PlanApprovalDecision` as permanently consumed/invalidated."""
        from jarvis.planning.models import PlanApprovalDecision

        if not isinstance(decision, PlanApprovalDecision):
            raise TypeError("invalidate_plan requires a genuine PlanApprovalDecision.")
        plan_key = (decision.plan_id, decision.plan_fingerprint)
        full_key = decision.binding_key()
        with _LEDGER_REGISTRY_LOCK:
            with self._lock:
                self._consumed_plans.add(plan_key)
                self._consumed_plan_bindings.add(full_key)
                _GLOBAL_CONSUMED_PLANS.add(plan_key)


def get_session_approval_ledger(session_id: str) -> SessionApprovalLedger:
    """Return the permanent, thread-safe `SessionApprovalLedger` for `session_id`."""
    with _LEDGER_REGISTRY_LOCK:
        ledger = _SESSION_LEDGERS.get(session_id)
        if ledger is None:
            ledger = SessionApprovalLedger(session_id)
            _SESSION_LEDGERS[session_id] = ledger
        return ledger


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _default_macos_activate_app(app_name: str, timeout_seconds: float) -> None:
    """Activate an allowlisted macOS application using `open -a` with `shell=False`."""
    subprocess.run(
        ["open", "-a", app_name],
        check=True,
        shell=False,
        capture_output=True,
        text=True,
        timeout=timeout_seconds,
    )


class MacOSDesktopExecutor:
    """Gated macOS desktop executor enforcing M4+M5 target binding, focus, and stop invariants."""

    def __init__(
        self,
        settings: JarvisSettings,
        *,
        emergency_stop: EmergencyStopController,
        target_verifier: TargetStateVerifier,
        redactor: SensitiveDataRedactor | None = None,
        app_activator: Callable[[str, float], None] | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock: Callable[[], datetime] = _utc_now,
        wait_slice_seconds: float = 0.05,
    ) -> None:
        if wait_slice_seconds <= 0:
            raise ValueError("wait_slice_seconds must be > 0.")

        self._settings = settings
        self._emergency_stop = emergency_stop
        self._target_verifier = target_verifier
        self._redactor = redactor or SensitiveDataRedactor.from_settings(settings)
        self._app_activator = app_activator or _default_macos_activate_app
        self._sleep_fn = sleep_fn
        self._clock = clock
        self._wait_slice_seconds = wait_slice_seconds

        self._lock = threading.Lock()
        self._approval_ledger = get_session_approval_ledger(self._emergency_stop.session_id)
        self.execution_history: list[DesktopExecutionResult] = []

    @property
    def session_id(self) -> str:
        return self._emergency_stop.session_id

    def _record_result(self, result: DesktopExecutionResult) -> DesktopExecutionResult:
        redacted = result.model_copy(
            update={"detail": self._redactor.redact_text(result.detail)}
        )
        self.execution_history.append(redacted)
        return redacted

    def _validate_authorization(
        self,
        proposal: ActionProposal,
        authorization: RealDesktopAuthorization,
    ) -> None:
        if not isinstance(authorization, RealDesktopAuthorization):
            raise DesktopAuthorizationError(
                "A valid RealDesktopAuthorization is required for desktop execution."
            )
        if self._emergency_stop.is_triggered:
            raise PermissionError(
                f"Emergency stop is latched for session '{self.session_id}'; "
                "desktop authorization is invalidated."
            )
        if authorization.session_id != self.session_id:
            raise DesktopAuthorizationError(
                "RealDesktopAuthorization session_id does not match active session."
            )
        if authorization.task_id != proposal.task_id:
            raise DesktopAuthorizationError(
                "RealDesktopAuthorization task_id does not match proposal task_id."
            )
        if proposal.target_app.strip().lower() in BLOCKED_SENSITIVE_APPS:
            raise DesktopAuthorizationError(
                f"Target app '{proposal.target_app}' is prohibited by MVP safety policy."
            )
        if authorization.authorized_app.strip().lower() != proposal.target_app.strip().lower():
            raise DesktopAuthorizationError(
                f"Proposal target_app '{proposal.target_app}' does not match "
                f"authorized_app '{authorization.authorized_app}'."
            )
        if proposal.action_type not in authorization.allowed_actions:
            raise DesktopAuthorizationError(
                f"Action '{proposal.action_type.value}' is not included in "
                "RealDesktopAuthorization.allowed_actions."
            )

    def _validate_and_consume_approval_locked(
        self,
        proposal: ActionProposal,
        decision: ApprovalDecision,
        *,
        now: datetime,
    ) -> TargetStateSnapshot:
        if self._emergency_stop.is_triggered:
            raise PermissionError("Emergency stop is latched; execution is prohibited.")
        if not isinstance(proposal, ActionProposal):
            raise TypeError("Executor requires a Pydantic-validated ActionProposal.")
        if not isinstance(decision, ApprovalDecision):
            raise TypeError("Executor requires an ApprovalDecision.")
        if not decision.is_approved:
            raise PermissionError(
                f"Proposal '{proposal.proposal_id}' is not approved (status={decision.status})."
            )
        if decision.is_expired(now=now):
            raise PermissionError(
                f"Approval for proposal '{proposal.proposal_id}' has expired."
            )
        if decision.session_id != self.session_id:
            raise PermissionError("ApprovalDecision session_id mismatch; cross-session reuse blocked.")
        if decision.task_id != proposal.task_id:
            raise PermissionError("ApprovalDecision task_id mismatch; cross-task reuse blocked.")
        if decision.proposal_id != proposal.proposal_id:
            raise PermissionError("ApprovalDecision proposal_id mismatch.")
        if decision.step_number != proposal.step_number:
            raise PermissionError("ApprovalDecision step_number mismatch.")
        if decision.proposal_fingerprint != proposal.payload_fingerprint():
            raise PermissionError("ApprovalDecision payload fingerprint mismatch.")
        if decision.target_snapshot is None:
            raise PermissionError(
                "ApprovalDecision must include a TargetStateSnapshot for desktop execution."
            )

        # Immediately consume approval in the session-shared ledger BEFORE live revalidation
        # or execution so any drift, verification failure, or cross-executor replay is blocked.
        if not self._approval_ledger.try_consume(decision):
            raise PermissionError(
                f"Approval for proposal '{proposal.proposal_id}' has already been consumed or "
                "invalidated in this session; fresh approval is required."
            )
        return decision.target_snapshot

    def _revalidate_live_target(
        self,
        expected: TargetStateSnapshot,
        proposal: ActionProposal,
        now: datetime,
    ) -> DesktopExecutionResult | None:
        """Re-observe live stable app/window/screen identity immediately before execution."""
        try:
            live = self._target_verifier.observe_target_state()
        except Exception as exc:  # noqa: BLE001 - fail closed on any OS/verifier error
            return self._record_result(
                DesktopExecutionResult(
                    task_id=proposal.task_id,
                    proposal_id=proposal.proposal_id,
                    step_number=proposal.step_number,
                    action_type=proposal.action_type,
                    status=DesktopExecutionStatus.ABORTED_VERIFICATION_FAILED,
                    executed=False,
                    partial=False,
                    approval_invalidated=True,
                    detail=(
                        f"Aborted fail-closed: could not reliably establish target identity "
                        f"({type(exc).__name__}: {exc}). Fresh approval required."
                    ),
                    recorded_at=now,
                )
            )

        if not isinstance(live, TargetStateSnapshot):
            return self._record_result(
                DesktopExecutionResult(
                    task_id=proposal.task_id,
                    proposal_id=proposal.proposal_id,
                    step_number=proposal.step_number,
                    action_type=proposal.action_type,
                    status=DesktopExecutionStatus.ABORTED_VERIFICATION_FAILED,
                    executed=False,
                    partial=False,
                    approval_invalidated=True,
                    detail=(
                        "Aborted fail-closed: TargetStateVerifier returned invalid snapshot. "
                        "Fresh approval required."
                    ),
                    recorded_at=now,
                )
            )

        if live.identity_tuple() != expected.identity_tuple():
            return self._record_result(
                DesktopExecutionResult(
                    task_id=proposal.task_id,
                    proposal_id=proposal.proposal_id,
                    step_number=proposal.step_number,
                    action_type=proposal.action_type,
                    status=DesktopExecutionStatus.ABORTED_TARGET_CHANGED,
                    executed=False,
                    partial=False,
                    approval_invalidated=True,
                    detail=(
                        "Aborted fail-closed: target application, window, or observed screen "
                        "state changed since approval. Approval invalidated; fresh approval required."
                    ),
                    recorded_at=now,
                )
            )

        return None

    def _execute_wait(
        self,
        proposal: ActionProposal,
        now: datetime,
    ) -> DesktopExecutionResult:
        raw_seconds = proposal.parameters.get("seconds", 0.1)
        if isinstance(raw_seconds, bool) or not isinstance(raw_seconds, (int, float)):
            raise ValueError("wait action requires numeric 'seconds' parameter.")
        seconds = float(raw_seconds)
        max_allowed = min(MAX_WAIT_SECONDS, float(self._settings.jarvis_step_timeout_seconds))
        if not math.isfinite(seconds) or seconds <= 0.0 or seconds > max_allowed:
            raise ValueError(
                f"wait 'seconds' must be > 0 and <= {max_allowed:.1f}s (received {seconds})."
            )

        total_slices = max(1, math.ceil(seconds / self._wait_slice_seconds))
        remaining = seconds
        completed_slices = 0

        for _ in range(total_slices):
            if self._emergency_stop.is_triggered:
                return self._record_result(
                    DesktopExecutionResult(
                        task_id=proposal.task_id,
                        proposal_id=proposal.proposal_id,
                        step_number=proposal.step_number,
                        action_type=proposal.action_type,
                        status=(
                            DesktopExecutionStatus.PARTIAL
                            if completed_slices > 0
                            else DesktopExecutionStatus.ABORTED_EMERGENCY_STOP
                        ),
                        executed=completed_slices > 0,
                        partial=completed_slices > 0,
                        completed_chunks=completed_slices,
                        total_chunks=total_slices,
                        approval_invalidated=True,
                        detail=(
                            f"Wait interrupted by emergency stop after "
                            f"{completed_slices}/{total_slices} slices (no automatic retry)."
                        ),
                        recorded_at=self._clock(),
                    )
                )
            step_sleep = min(self._wait_slice_seconds, remaining)
            try:
                self._sleep_fn(step_sleep)
            except KeyboardInterrupt:
                self._emergency_stop.trigger("KeyboardInterrupt during wait action.")
                return self._record_result(
                    DesktopExecutionResult(
                        task_id=proposal.task_id,
                        proposal_id=proposal.proposal_id,
                        step_number=proposal.step_number,
                        action_type=proposal.action_type,
                        status=(
                            DesktopExecutionStatus.PARTIAL
                            if completed_slices > 0
                            else DesktopExecutionStatus.ABORTED_EMERGENCY_STOP
                        ),
                        executed=completed_slices > 0,
                        partial=completed_slices > 0,
                        completed_chunks=completed_slices,
                        total_chunks=total_slices,
                        approval_invalidated=True,
                        detail=(
                            "Wait interrupted by KeyboardInterrupt; emergency stop latched "
                            "(no automatic retry)."
                        ),
                        recorded_at=self._clock(),
                    )
                )
            completed_slices += 1
            remaining = max(0.0, remaining - step_sleep)

        return self._record_result(
            DesktopExecutionResult(
                task_id=proposal.task_id,
                proposal_id=proposal.proposal_id,
                step_number=proposal.step_number,
                action_type=proposal.action_type,
                status=DesktopExecutionStatus.EXECUTED,
                executed=True,
                partial=False,
                completed_chunks=completed_slices,
                total_chunks=total_slices,
                detail=f"Completed bounded wait ({seconds:.2f}s).",
                recorded_at=self._clock(),
            )
        )

    def _execute_focus_app(
        self,
        proposal: ActionProposal,
        authorization: RealDesktopAuthorization,
    ) -> DesktopExecutionResult:
        """Activate destination app and verify post-activation frontmost destination identity."""
        timeout = float(self._settings.jarvis_step_timeout_seconds)
        try:
            self._app_activator(proposal.target_app, timeout)
        except KeyboardInterrupt:
            self._emergency_stop.trigger("KeyboardInterrupt during focus_app activation.")
            return self._record_result(
                DesktopExecutionResult(
                    task_id=proposal.task_id,
                    proposal_id=proposal.proposal_id,
                    step_number=proposal.step_number,
                    action_type=proposal.action_type,
                    status=DesktopExecutionStatus.ABORTED_EMERGENCY_STOP,
                    executed=True,
                    partial=True,
                    approval_invalidated=True,
                    detail="focus_app interrupted by KeyboardInterrupt; emergency stop latched.",
                    recorded_at=self._clock(),
                )
            )
        except Exception as exc:  # noqa: BLE001 - fail closed on activation failure
            return self._record_result(
                DesktopExecutionResult(
                    task_id=proposal.task_id,
                    proposal_id=proposal.proposal_id,
                    step_number=proposal.step_number,
                    action_type=proposal.action_type,
                    status=DesktopExecutionStatus.ABORTED_VERIFICATION_FAILED,
                    executed=False,
                    partial=False,
                    approval_invalidated=True,
                    detail=f"focus_app failed ({type(exc).__name__}: {exc}); approval invalidated.",
                    recorded_at=self._clock(),
                )
            )

        # Post-activation destination verification: confirm focus landed on intended destination.
        try:
            frontmost = self._target_verifier.observe_frontmost_app()
        except Exception as exc:  # noqa: BLE001
            return self._record_result(
                DesktopExecutionResult(
                    task_id=proposal.task_id,
                    proposal_id=proposal.proposal_id,
                    step_number=proposal.step_number,
                    action_type=proposal.action_type,
                    status=DesktopExecutionStatus.ABORTED_VERIFICATION_FAILED,
                    executed=True,
                    partial=True,
                    approval_invalidated=True,
                    detail=(
                        f"focus_app destination identity could not be verified after activation "
                        f"({type(exc).__name__}: {exc}); approval invalidated, no auto-retry."
                    ),
                    recorded_at=self._clock(),
                )
            )

        if not isinstance(frontmost, AppIdentity):
            return self._record_result(
                DesktopExecutionResult(
                    task_id=proposal.task_id,
                    proposal_id=proposal.proposal_id,
                    step_number=proposal.step_number,
                    action_type=proposal.action_type,
                    status=DesktopExecutionStatus.ABORTED_VERIFICATION_FAILED,
                    executed=True,
                    partial=True,
                    approval_invalidated=True,
                    detail=(
                        "focus_app verifier returned invalid destination identity; "
                        "approval invalidated, no auto-retry."
                    ),
                    recorded_at=self._clock(),
                )
            )

        if not authorization.authorized_bundle_id:
            raise DesktopAuthorizationError(
                "focus_app requires an explicit authorized_bundle_id; "
                "do not rely solely on application names."
            )

        dest_name_ok = frontmost.app_name.lower() == proposal.target_app.lower()
        dest_bundle_ok = frontmost.bundle_id.lower() == authorization.authorized_bundle_id
        dest_not_blocked = frontmost.app_name.lower() not in BLOCKED_SENSITIVE_APPS

        if not (dest_name_ok and dest_bundle_ok and dest_not_blocked):
            return self._record_result(
                DesktopExecutionResult(
                    task_id=proposal.task_id,
                    proposal_id=proposal.proposal_id,
                    step_number=proposal.step_number,
                    action_type=proposal.action_type,
                    status=DesktopExecutionStatus.ABORTED_UNEXPECTED_FOCUS,
                    executed=True,
                    partial=True,
                    approval_invalidated=True,
                    detail=(
                        f"Unexpected focus after focus_app: expected '{proposal.target_app}' "
                        f"(bundle={authorization.authorized_bundle_id or 'any'}), "
                        f"observed '{frontmost.app_name}' (bundle={frontmost.bundle_id}, "
                        f"pid={frontmost.pid}). Approval invalidated; no automatic retry."
                    ),
                    recorded_at=self._clock(),
                )
            )

        return self._record_result(
            DesktopExecutionResult(
                task_id=proposal.task_id,
                proposal_id=proposal.proposal_id,
                step_number=proposal.step_number,
                action_type=proposal.action_type,
                status=DesktopExecutionStatus.EXECUTED,
                executed=True,
                partial=False,
                verified_destination=frontmost,
                detail=(
                    f"Focused '{frontmost.app_name}' (bundle={frontmost.bundle_id}, "
                    f"pid={frontmost.pid}, window_id={frontmost.window_id})."
                ),
                recorded_at=self._clock(),
            )
        )

    def execute_approved(
        self,
        proposal: ActionProposal,
        decision: ApprovalDecision,
        *,
        authorization: RealDesktopAuthorization,
        now: datetime | None = None,
    ) -> DesktopExecutionResult:
        """Execute one approved M5 action (`noop`, `wait`, `focus_app`) after full verification."""
        current = now or self._clock()

        # Hard capability lock: real click & type_text cannot be unlocked in Milestone 5.
        if proposal.action_type not in M5_ALLOWED_DESKTOP_ACTIONS or (
            proposal.action_type in (ActionType.CLICK, ActionType.TYPE_TEXT)
            and not REAL_INPUT_ACTIONS_ENABLED
        ):
            self._approval_ledger.invalidate(decision)
            raise InputActionDisabledError(
                f"Real '{proposal.action_type.value}' execution is hard-disabled in Milestone 5 "
                "and requires separate human authorization in a future milestone."
            )

        with self._lock:
            self._validate_authorization(proposal, authorization)
            expected_snapshot = self._validate_and_consume_approval_locked(
                proposal,
                decision,
                now=current,
            )

            # Revalidate live target identity immediately before execution.
            abort_result = self._revalidate_live_target(expected_snapshot, proposal, current)
            if abort_result is not None:
                return abort_result

            # Final immediate emergency-stop check before dispatching action.
            if self._emergency_stop.is_triggered:
                return self._record_result(
                    DesktopExecutionResult(
                        task_id=proposal.task_id,
                        proposal_id=proposal.proposal_id,
                        step_number=proposal.step_number,
                        action_type=proposal.action_type,
                        status=DesktopExecutionStatus.ABORTED_EMERGENCY_STOP,
                        executed=False,
                        partial=False,
                        approval_invalidated=True,
                        detail="Aborted immediately before execution: emergency stop latched.",
                        recorded_at=self._clock(),
                    )
                )

            if proposal.action_type == ActionType.NOOP:
                return self._record_result(
                    DesktopExecutionResult(
                        task_id=proposal.task_id,
                        proposal_id=proposal.proposal_id,
                        step_number=proposal.step_number,
                        action_type=proposal.action_type,
                        status=DesktopExecutionStatus.EXECUTED,
                        executed=True,
                        partial=False,
                        detail=f"Executed noop on verified target '{expected_snapshot.app_name}'.",
                        recorded_at=self._clock(),
                    )
                )

            if proposal.action_type == ActionType.WAIT:
                return self._execute_wait(proposal, current)

            if proposal.action_type == ActionType.FOCUS_APP:
                return self._execute_focus_app(proposal, authorization)

        raise InputActionDisabledError(
            f"Action '{proposal.action_type.value}' is not enabled in Milestone 5."
        )


class MockChunkedTextGuard:
    """Mock-only verifier for inter-chunk focus, emergency-stop, and partial-execution logic.

    Used strictly in automated tests to verify M5 Safeguards #4 and #5 (rechecking
    focus and emergency stop between text chunks, accurate partial reporting, and
    zero automatic retry) while keeping real `type_text` hard-disabled in M5.
    """

    def __init__(
        self,
        *,
        emergency_stop: EmergencyStopController,
        target_verifier: TargetStateVerifier,
        chunk_writer: Callable[[str], None],
        chunk_size: int = 8,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        if chunk_size < 1:
            raise ValueError("chunk_size must be >= 1.")
        self._emergency_stop = emergency_stop
        self._target_verifier = target_verifier
        self._chunk_writer = chunk_writer
        self._chunk_size = chunk_size
        self._clock = clock

    def run_mock_chunked_text(
        self,
        proposal: ActionProposal,
        expected_target: AppIdentity,
        text: str,
    ) -> DesktopExecutionResult:
        """Send text chunks to an injected mock writer, rechecking stop & focus before every chunk."""
        chunks = [
            text[i : i + self._chunk_size] for i in range(0, len(text), self._chunk_size)
        ] or [""]
        total_chunks = len(chunks)
        completed = 0

        for chunk in chunks:
            if self._emergency_stop.is_triggered:
                return DesktopExecutionResult(
                    task_id=proposal.task_id,
                    proposal_id=proposal.proposal_id,
                    step_number=proposal.step_number,
                    action_type=proposal.action_type,
                    status=(
                        DesktopExecutionStatus.PARTIAL
                        if completed > 0
                        else DesktopExecutionStatus.ABORTED_EMERGENCY_STOP
                    ),
                    executed=completed > 0,
                    partial=completed > 0,
                    completed_chunks=completed,
                    total_chunks=total_chunks,
                    approval_invalidated=True,
                    detail=(
                        f"Chunked text halted by emergency stop after "
                        f"{completed}/{total_chunks} chunks (no automatic retry)."
                    ),
                    recorded_at=self._clock(),
                )

            try:
                live = self._target_verifier.observe_frontmost_app()
            except Exception as exc:  # noqa: BLE001
                return DesktopExecutionResult(
                    task_id=proposal.task_id,
                    proposal_id=proposal.proposal_id,
                    step_number=proposal.step_number,
                    action_type=proposal.action_type,
                    status=(
                        DesktopExecutionStatus.PARTIAL
                        if completed > 0
                        else DesktopExecutionStatus.ABORTED_VERIFICATION_FAILED
                    ),
                    executed=completed > 0,
                    partial=completed > 0,
                    completed_chunks=completed,
                    total_chunks=total_chunks,
                    approval_invalidated=True,
                    detail=(
                        f"Chunked text halted: focus identity unavailable "
                        f"({type(exc).__name__}) after {completed}/{total_chunks} chunks "
                        "(no automatic retry)."
                    ),
                    recorded_at=self._clock(),
                )

            if (
                live.app_name.lower() != expected_target.app_name.lower()
                or live.bundle_id.lower() != expected_target.bundle_id.lower()
                or live.pid != expected_target.pid
                or live.window_id != expected_target.window_id
                or live.window_title != expected_target.window_title
            ):
                return DesktopExecutionResult(
                    task_id=proposal.task_id,
                    proposal_id=proposal.proposal_id,
                    step_number=proposal.step_number,
                    action_type=proposal.action_type,
                    status=(
                        DesktopExecutionStatus.PARTIAL
                        if completed > 0
                        else DesktopExecutionStatus.ABORTED_UNEXPECTED_FOCUS
                    ),
                    executed=completed > 0,
                    partial=completed > 0,
                    completed_chunks=completed,
                    total_chunks=total_chunks,
                    approval_invalidated=True,
                    detail=(
                        f"Chunked text halted due to focus/window change after "
                        f"{completed}/{total_chunks} chunks (no automatic retry)."
                    ),
                    recorded_at=self._clock(),
                )

            try:
                self._chunk_writer(chunk)
            except KeyboardInterrupt:
                self._emergency_stop.trigger("KeyboardInterrupt during chunked text entry.")
                return DesktopExecutionResult(
                    task_id=proposal.task_id,
                    proposal_id=proposal.proposal_id,
                    step_number=proposal.step_number,
                    action_type=proposal.action_type,
                    status=(
                        DesktopExecutionStatus.PARTIAL
                        if completed > 0
                        else DesktopExecutionStatus.ABORTED_EMERGENCY_STOP
                    ),
                    executed=completed > 0,
                    partial=completed > 0,
                    completed_chunks=completed,
                    total_chunks=total_chunks,
                    approval_invalidated=True,
                    detail=(
                        f"Chunked text interrupted by KeyboardInterrupt after "
                        f"{completed}/{total_chunks} chunks; emergency stop latched."
                    ),
                    recorded_at=self._clock(),
                )
            completed += 1

        return DesktopExecutionResult(
            task_id=proposal.task_id,
            proposal_id=proposal.proposal_id,
            step_number=proposal.step_number,
            action_type=proposal.action_type,
            status=DesktopExecutionStatus.EXECUTED,
            executed=True,
            partial=False,
            completed_chunks=completed,
            total_chunks=total_chunks,
            detail=f"Mock chunked text completed ({completed}/{total_chunks} chunks).",
            recorded_at=self._clock(),
        )
