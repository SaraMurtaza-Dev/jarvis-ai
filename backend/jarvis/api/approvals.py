"""Stop-aware, timeout-bounded HTTP approval broker and HttpApprovalGate (M9 Phase 3).

`HttpApprovalGate` implements the exact `request_approval` and `request_plan_approval`
methods expected by `ExecutionLoopOrchestrator` (Level 1) and `BoundedPlanOrchestrator`
(Level 2) while preserving every M4–M7 binding, expiry, and fail-closed invariant.
"""

from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

from jarvis.api.schemas import (
    ApprovalDecisionAckResponse,
    ApprovalDecisionRequest,
    PendingApprovalView,
)
from jarvis.config import JarvisSettings
from jarvis.planning.models import ActionPlan, PlanApprovalDecision
from jarvis.planning.validator import PlanValidationResult
from jarvis.safety.emergency import EmergencyStopController
from jarvis.safety.policy import ActionRiskTier, PolicyEvaluation
from jarvis.safety.redaction import SensitiveDataRedactor
from jarvis.schemas import (
    ActionProposal,
    ApprovalDecision,
    ApprovalStatus,
    TargetStateSnapshot,
)


def _utc_now() -> datetime:
    return datetime.now(UTC)


class ApprovalBrokerError(Exception):
    """Typed HTTP-mappable error raised by `PendingApprovalBroker`."""

    def __init__(self, message: str, *, status_code: int, error_code: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code


@dataclass
class _PendingEntry:
    view: PendingApprovalView
    emergency_stop: EmergencyStopController
    condition: threading.Condition
    resolved: bool = False
    resolved_status: ApprovalStatus | None = None
    resolved_reason: str = ""
    decided_at: datetime | None = None


class PendingApprovalBroker:
    """Thread-safe broker mediating pending human approvals between orchestrators and HTTP."""

    def __init__(
        self,
        *,
        clock: Callable[[], datetime] = _utc_now,
        monotonic_clock: Callable[[], float] = time.monotonic,
        on_state_change: Callable[[str, PendingApprovalView | None], None] | None = None,
    ) -> None:
        self._clock = clock
        self._monotonic = monotonic_clock
        self._on_state_change = on_state_change
        self._lock = threading.Lock()
        self._entries: dict[str, _PendingEntry] = {}

    def create_gate(
        self,
        *,
        settings: JarvisSettings,
        emergency_stop: EmergencyStopController,
        redactor: SensitiveDataRedactor | None = None,
        timeout_seconds: float | None = None,
        poll_interval_seconds: float = 0.01,
    ) -> HttpApprovalGate:
        """Create a session-bound `HttpApprovalGate` backed by this broker."""
        return HttpApprovalGate(
            broker=self,
            settings=settings,
            emergency_stop=emergency_stop,
            redactor=redactor,
            clock=self._clock,
            monotonic_clock=self._monotonic,
            timeout_seconds=timeout_seconds,
            poll_interval_seconds=poll_interval_seconds,
        )

    def _register(
        self,
        view: PendingApprovalView,
        emergency_stop: EmergencyStopController,
    ) -> _PendingEntry:
        entry = _PendingEntry(
            view=view,
            emergency_stop=emergency_stop,
            condition=threading.Condition(self._lock),
        )
        with self._lock:
            self._entries[view.approval_id] = entry
        if self._on_state_change is not None:
            self._on_state_change(view.task_id, view)
        return entry

    def _finalize(self, approval_id: str, task_id: str) -> None:
        with self._lock:
            entry = self._entries.get(approval_id)
            if entry is not None:
                entry.resolved = True
        if self._on_state_change is not None:
            self._on_state_change(task_id, None)

    def list_pending(self) -> tuple[PendingApprovalView, ...]:
        """Return all currently unresolved, non-expired pending approval views."""
        now = self._clock()
        with self._lock:
            active: list[PendingApprovalView] = []
            for entry in self._entries.values():
                if entry.resolved:
                    continue
                if entry.emergency_stop.is_triggered or now >= entry.view.expires_at:
                    continue
                active.append(entry.view)
            return tuple(active)

    def notify_emergency_stop(self, session_id: str) -> int:
        """Wake and deny all pending approvals belonging to `session_id` immediately."""
        cleaned = session_id.strip()
        woken = 0
        now = self._clock()
        with self._lock:
            for entry in self._entries.values():
                if entry.view.session_id == cleaned and not entry.resolved:
                    entry.resolved = True
                    entry.resolved_status = ApprovalStatus.DENIED
                    entry.resolved_reason = "Emergency stop triggered during HTTP approval wait."
                    entry.decided_at = now
                    entry.condition.notify_all()
                    woken += 1
        return woken

    def submit_decision(
        self,
        approval_id: str,
        request: ApprovalDecisionRequest,
        *,
        redactor: SensitiveDataRedactor | None = None,
    ) -> ApprovalDecisionAckResponse:
        """Atomically resolve a pending approval after verifying exact binding and freshness."""
        cleaned_id = approval_id.strip()
        scrub = redactor or SensitiveDataRedactor()
        now = self._clock()

        with self._lock:
            entry = self._entries.get(cleaned_id)
            if entry is None:
                raise ApprovalBrokerError(
                    f"Approval '{cleaned_id}' was not found.",
                    status_code=404,
                    error_code="NOT_FOUND",
                )
            if entry.resolved:
                raise ApprovalBrokerError(
                    f"Approval '{cleaned_id}' has already been resolved.",
                    status_code=409,
                    error_code="APPROVAL_CONFLICT",
                )
            if entry.emergency_stop.is_triggered:
                entry.resolved = True
                entry.resolved_status = ApprovalStatus.DENIED
                entry.resolved_reason = "Emergency stop latched; approval denied."
                entry.decided_at = now
                entry.condition.notify_all()
                raise ApprovalBrokerError(
                    f"Emergency stop is latched for session '{entry.view.session_id}'.",
                    status_code=409,
                    error_code="APPROVAL_CONFLICT",
                )
            if now >= entry.view.expires_at:
                entry.resolved = True
                entry.resolved_status = ApprovalStatus.EXPIRED
                entry.resolved_reason = "Approval expired before human decision."
                entry.decided_at = now
                entry.condition.notify_all()
                raise ApprovalBrokerError(
                    f"Approval '{cleaned_id}' has expired.",
                    status_code=409,
                    error_code="APPROVAL_CONFLICT",
                )
            if request.fingerprint_prefix != entry.view.fingerprint_prefix:
                raise ApprovalBrokerError(
                    "fingerprint_prefix does not match pending approval.",
                    status_code=409,
                    error_code="APPROVAL_CONFLICT",
                )
            if request.target_hash_prefix != entry.view.target_hash_prefix:
                raise ApprovalBrokerError(
                    "target_hash_prefix does not match pending approval.",
                    status_code=409,
                    error_code="APPROVAL_CONFLICT",
                )
            if request.decision == "approve" and entry.view.requires_explicit_yes:
                if (request.confirm_text or "").strip().lower() != "yes":
                    raise ApprovalBrokerError(
                        "Explicit confirm_text='yes' is required to approve this request.",
                        status_code=409,
                        error_code="APPROVAL_CONFLICT",
                    )

            status = (
                ApprovalStatus.APPROVED if request.decision == "approve" else ApprovalStatus.DENIED
            )
            default_reason = (
                "Explicit human approval granted via local API."
                if status == ApprovalStatus.APPROVED
                else "Human operator denied approval via local API."
            )
            final_reason = scrub.redact_text(request.reason.strip() or default_reason)

            entry.resolved = True
            entry.resolved_status = status
            entry.resolved_reason = final_reason
            entry.decided_at = now
            entry.condition.notify_all()

            return ApprovalDecisionAckResponse(
                approval_id=cleaned_id,
                status=status,
                decided_at=now,
            )


class HttpApprovalGate:
    """Orchestrator-compatible approval gate backed by `PendingApprovalBroker`."""

    def __init__(
        self,
        *,
        broker: PendingApprovalBroker,
        settings: JarvisSettings,
        emergency_stop: EmergencyStopController,
        redactor: SensitiveDataRedactor | None = None,
        clock: Callable[[], datetime] = _utc_now,
        monotonic_clock: Callable[[], float] = time.monotonic,
        timeout_seconds: float | None = None,
        poll_interval_seconds: float = 0.01,
    ) -> None:
        self._broker = broker
        self._settings = settings
        self._emergency_stop = emergency_stop
        self._redactor = redactor or SensitiveDataRedactor.from_settings(settings)
        self._clock = clock
        self._monotonic = monotonic_clock
        self._timeout_seconds = (
            float(timeout_seconds)
            if timeout_seconds is not None
            else float(settings.jarvis_approval_timeout_seconds)
        )
        if self._timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be > 0.")
        self._poll_interval_seconds = max(0.002, float(poll_interval_seconds))
        self._gate_lock = threading.Lock()

    def _wait_for_entry(self, entry: _PendingEntry) -> tuple[ApprovalStatus, str]:
        deadline_mono = self._monotonic() + self._timeout_seconds
        try:
            with entry.condition:
                while not entry.resolved:
                    if self._emergency_stop.is_triggered:
                        entry.resolved = True
                        entry.resolved_status = ApprovalStatus.DENIED
                        entry.resolved_reason = (
                            "Emergency stop triggered during HTTP approval wait."
                        )
                        entry.decided_at = self._clock()
                        break
                    now = self._clock()
                    remaining = deadline_mono - self._monotonic()
                    if remaining <= 0 or now >= entry.view.expires_at:
                        entry.resolved = True
                        entry.resolved_status = ApprovalStatus.EXPIRED
                        entry.resolved_reason = (
                            f"Approval timed out after {self._timeout_seconds:.1f}s."
                        )
                        entry.decided_at = now
                        break
                    entry.condition.wait(timeout=min(self._poll_interval_seconds, remaining))

                if self._emergency_stop.is_triggered:
                    return (
                        ApprovalStatus.DENIED,
                        "Emergency stop triggered during HTTP approval wait.",
                    )
                return (
                    entry.resolved_status or ApprovalStatus.DENIED,
                    entry.resolved_reason or "Approval denied.",
                )
        finally:
            self._broker._finalize(entry.view.approval_id, entry.view.task_id)

    def _build_action_decision(
        self,
        proposal: ActionProposal,
        policy_eval: PolicyEvaluation,
        status: ApprovalStatus,
        reason: str,
        *,
        target_snapshot: TargetStateSnapshot | None = None,
    ) -> ApprovalDecision:
        decided_at = self._clock()
        expires_at = decided_at + timedelta(seconds=self._timeout_seconds)
        return ApprovalDecision(
            proposal_id=proposal.proposal_id,
            proposal_fingerprint=proposal.payload_fingerprint(),
            status=status,
            reason=self._redactor.redact_text(reason),
            decided_at=decided_at,
            task_id=proposal.task_id,
            session_id=self._emergency_stop.session_id,
            step_number=proposal.step_number,
            expires_at=expires_at,
            risk_tier=policy_eval.risk_tier.value,
            target_snapshot=target_snapshot,
        )

    def _build_plan_decision(
        self,
        plan: ActionPlan,
        initial_target_snapshot: TargetStateSnapshot,
        status: ApprovalStatus,
        reason: str,
    ) -> PlanApprovalDecision:
        decided_at = self._clock()
        expires_at = decided_at + timedelta(seconds=self._timeout_seconds)
        return PlanApprovalDecision(
            plan_id=plan.plan_id,
            task_id=plan.task_id,
            session_id=self._emergency_stop.session_id,
            plan_fingerprint=plan.plan_fingerprint(),
            step_count=len(plan.steps),
            initial_target_snapshot=initial_target_snapshot,
            status=status,
            reason=self._redactor.redact_text(reason),
            decided_at=decided_at,
            expires_at=expires_at,
        )

    def request_approval(
        self,
        proposal: ActionProposal,
        policy_eval: PolicyEvaluation,
        *,
        target_snapshot: TargetStateSnapshot | None = None,
    ) -> ApprovalDecision:
        """Register a pending Level 1 approval and wait boundedly for HTTP decision."""
        if not isinstance(proposal, ActionProposal):
            raise TypeError("HttpApprovalGate requires a validated ActionProposal.")
        if not isinstance(policy_eval, PolicyEvaluation):
            raise TypeError("HttpApprovalGate requires a PolicyEvaluation.")
        if target_snapshot is not None and not isinstance(target_snapshot, TargetStateSnapshot):
            raise TypeError("target_snapshot must be a TargetStateSnapshot or None.")

        with self._gate_lock:
            if not policy_eval.allowed:
                return self._build_action_decision(
                    proposal,
                    policy_eval,
                    ApprovalStatus.DENIED,
                    f"Blocked by PermissionEngine: {policy_eval.reason}",
                    target_snapshot=target_snapshot,
                )
            if self._emergency_stop.is_triggered:
                return self._build_action_decision(
                    proposal,
                    policy_eval,
                    ApprovalStatus.DENIED,
                    "Emergency stop is latched before HTTP approval wait.",
                    target_snapshot=target_snapshot,
                )

            now = self._clock()
            expires_at = now + timedelta(seconds=self._timeout_seconds)
            target_hash_prefix = (
                target_snapshot.screen_state_hash[:12]
                if target_snapshot is not None
                else "000000000000"
            )
            window_id = target_snapshot.window_id if target_snapshot is not None else "unbound"
            redacted_rationale = self._redactor.redact_text(proposal.rationale)
            summary = (
                f"Step {proposal.step_number}: {proposal.action_type.value} on "
                f"{proposal.target_app} ({redacted_rationale})"
            )
            view = PendingApprovalView(
                approval_id=f"appr-{uuid.uuid4().hex[:12]}",
                kind="action",
                session_id=self._emergency_stop.session_id,
                task_id=proposal.task_id,
                step_number=proposal.step_number,
                proposal_or_plan_id=proposal.proposal_id,
                fingerprint_prefix=proposal.payload_fingerprint()[:12],
                target_app=self._redactor.redact_text(proposal.target_app),
                window_id=self._redactor.redact_text(window_id),
                target_hash_prefix=target_hash_prefix,
                risk_tier=policy_eval.risk_tier.value,
                requires_explicit_yes=policy_eval.risk_tier == ActionRiskTier.ELEVATED,
                redacted_summary=self._redactor.redact_text(summary),
                created_at=now,
                expires_at=expires_at,
            )
            entry = self._broker._register(view, self._emergency_stop)
            status, reason = self._wait_for_entry(entry)
            return self._build_action_decision(
                proposal,
                policy_eval,
                status,
                reason,
                target_snapshot=target_snapshot,
            )

    def request_plan_approval(
        self,
        plan: ActionPlan,
        validation: PlanValidationResult,
        *,
        initial_target_snapshot: TargetStateSnapshot,
    ) -> PlanApprovalDecision:
        """Register a pending Level 2 upfront plan approval requiring explicit 'yes'."""
        if not isinstance(plan, ActionPlan):
            raise TypeError("HttpApprovalGate.request_plan_approval requires an ActionPlan.")
        if not isinstance(validation, PlanValidationResult):
            raise TypeError(
                "HttpApprovalGate.request_plan_approval requires a PlanValidationResult."
            )
        if not isinstance(initial_target_snapshot, TargetStateSnapshot):
            raise TypeError(
                "initial_target_snapshot must be a TargetStateSnapshot for plan approval."
            )

        with self._gate_lock:
            if not validation.allowed:
                return self._build_plan_decision(
                    plan,
                    initial_target_snapshot,
                    ApprovalStatus.DENIED,
                    f"Blocked by PlanValidator: {validation.reason}",
                )
            if self._emergency_stop.is_triggered:
                return self._build_plan_decision(
                    plan,
                    initial_target_snapshot,
                    ApprovalStatus.DENIED,
                    "Emergency stop is latched before HTTP plan approval wait.",
                )

            now = self._clock()
            expires_at = now + timedelta(seconds=self._timeout_seconds)
            redacted_plan_summary = self._redactor.redact_text(plan.summary)
            summary = (
                f"Bounded plan '{plan.plan_id}' ({len(plan.steps)} steps): {redacted_plan_summary}"
            )
            view = PendingApprovalView(
                approval_id=f"appr-{uuid.uuid4().hex[:12]}",
                kind="plan",
                session_id=self._emergency_stop.session_id,
                task_id=plan.task_id,
                step_number=0,
                proposal_or_plan_id=plan.plan_id,
                fingerprint_prefix=plan.plan_fingerprint()[:12],
                target_app=self._redactor.redact_text(initial_target_snapshot.app_name),
                window_id=self._redactor.redact_text(initial_target_snapshot.window_id),
                target_hash_prefix=initial_target_snapshot.screen_state_hash[:12],
                risk_tier="level2_plan",
                requires_explicit_yes=True,
                redacted_summary=self._redactor.redact_text(summary),
                created_at=now,
                expires_at=expires_at,
            )
            entry = self._broker._register(view, self._emergency_stop)
            status, reason = self._wait_for_entry(entry)
            return self._build_plan_decision(
                plan,
                initial_target_snapshot,
                status,
                reason,
            )
