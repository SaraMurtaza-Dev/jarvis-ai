"""Milestone 4 safe orchestrator wiring the full Safety Engine to MockDesktopExecutor ONLY.

No real desktop control (`PyAutoGUI`) is permitted in Milestone 4. Every execution
path runs strictly against `MockDesktopExecutor` with full 5-tuple approval binding,
thread-safe serialization, redaction, consent enforcement, and latched emergency stop.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any

from pydantic import ValidationError

from jarvis.config import JarvisSettings
from jarvis.mocks import MockDesktopExecutor
from jarvis.model.base import (
    ModelProposalResult,
    ModelProvider,
    ModelProviderError,
    ModelResponseValidationError,
    ProposalRequest,
)
from jarvis.safety.approval import TerminalApprovalGate
from jarvis.safety.consent import (
    ConsentError,
    ConsentManager,
    ConsentScope,
)
from jarvis.safety.emergency import EmergencyStopController
from jarvis.safety.limits import ExecutionLimiter
from jarvis.safety.policy import PermissionEngine
from jarvis.safety.redaction import SensitiveDataRedactor
from jarvis.schemas import (
    ActionProposal,
    MockExecutionRecord,
    StepOutcomeStatus,
)


def _utc_now() -> datetime:
    return datetime.now(UTC)


class SafeMockOrchestrator:
    """Thread-safe M4 orchestrator enforcing full safety checks with `MockDesktopExecutor` only."""

    def __init__(
        self,
        *,
        task_id: str,
        settings: JarvisSettings,
        emergency_stop: EmergencyStopController,
        permission_engine: PermissionEngine,
        approval_gate: TerminalApprovalGate,
        limiter: ExecutionLimiter | None = None,
        redactor: SensitiveDataRedactor | None = None,
        consent_manager: ConsentManager | None = None,
        executor: MockDesktopExecutor | None = None,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        cleaned_task = task_id.strip()
        if not cleaned_task:
            raise ValueError("task_id must not be blank.")

        self.task_id = cleaned_task
        self.settings = settings
        self.emergency_stop = emergency_stop
        self.permission_engine = permission_engine
        self.approval_gate = approval_gate
        self.limiter = limiter or ExecutionLimiter.from_settings(settings, clock=clock)
        self.redactor = redactor or SensitiveDataRedactor.from_settings(settings)
        self.consent_manager = consent_manager
        self.executor = executor or MockDesktopExecutor()
        self._clock = clock

        self._lock = threading.Lock()
        self._steps_attempted = 0
        self.audit_log: list[MockExecutionRecord] = []
        self.model_results: list[ModelProposalResult] = []

    @property
    def session_id(self) -> str:
        return self.emergency_stop.session_id

    @property
    def next_step_number(self) -> int:
        with self._lock:
            return self._steps_attempted + 1

    def _record(
        self,
        *,
        proposal_id: str | None,
        step_number: int,
        outcome: StepOutcomeStatus,
        executed: bool,
        detail: str,
    ) -> MockExecutionRecord:
        record = MockExecutionRecord(
            task_id=self.task_id,
            proposal_id=proposal_id,
            step_number=step_number,
            outcome=outcome,
            executed=executed,
            detail=self.redactor.redact_text(detail),
            recorded_at=self._clock(),
        )
        self.audit_log.append(record)
        return record

    def run_step(
        self,
        candidate: ActionProposal | Mapping[str, Any],
    ) -> MockExecutionRecord:
        """Validate, policy-check, approve, and mock-execute one step atomically."""
        with self._lock:
            now = self._clock()
            expected_step = self._steps_attempted + 1
            prop_id_hint = (
                candidate.proposal_id
                if isinstance(candidate, ActionProposal)
                else str(candidate.get("proposal_id"))
                if isinstance(candidate, Mapping) and candidate.get("proposal_id")
                else None
            )

            # 1. Emergency stop check
            if self.emergency_stop.is_triggered:
                return self._record(
                    proposal_id=prop_id_hint,
                    step_number=expected_step,
                    outcome=StepOutcomeStatus.BLOCKED_EMERGENCY_STOP,
                    executed=False,
                    detail=f"Step blocked: emergency stop latched ({self.emergency_stop.reason}).",
                )

            # 2. Step, task-time, and rate limits
            limit_check = self.limiter.check_limits(now=now)
            if not limit_check.allowed:
                outcome = (
                    StepOutcomeStatus.BLOCKED_STEP_LIMIT
                    if limit_check.limit_type == "step_limit"
                    else StepOutcomeStatus.BLOCKED_RATE_OR_TIME_LIMIT
                )
                return self._record(
                    proposal_id=prop_id_hint,
                    step_number=expected_step,
                    outcome=outcome,
                    executed=False,
                    detail=f"Step blocked by ExecutionLimiter: {limit_check.reason}",
                )

            self._steps_attempted = expected_step
            self.limiter.record_step()

            # 3. Mandatory Pydantic schema validation
            try:
                proposal = (
                    candidate
                    if isinstance(candidate, ActionProposal)
                    else ActionProposal.model_validate(dict(candidate))
                )
            except (ValidationError, ValueError, TypeError) as exc:
                return self._record(
                    proposal_id=None,
                    step_number=expected_step,
                    outcome=StepOutcomeStatus.BLOCKED_VALIDATION,
                    executed=False,
                    detail=f"Proposal failed mandatory Pydantic validation: {exc}",
                )

            # 4. Task-binding check (prevents cross-task confusion / task switching)
            if proposal.task_id != self.task_id:
                return self._record(
                    proposal_id=proposal.proposal_id,
                    step_number=expected_step,
                    outcome=StepOutcomeStatus.BLOCKED_POLICY,
                    executed=False,
                    detail=(
                        f"Task mismatch: orchestrator is bound to '{self.task_id}', "
                        f"received proposal for '{proposal.task_id}'."
                    ),
                )

            # 5. Consistent step-number enforcement
            if proposal.step_number != expected_step:
                return self._record(
                    proposal_id=proposal.proposal_id,
                    step_number=expected_step,
                    outcome=StepOutcomeStatus.BLOCKED_STEP_MISMATCH,
                    executed=False,
                    detail=(
                        f"Step mismatch: expected step {expected_step}, "
                        f"received step {proposal.step_number}."
                    ),
                )

            # 6. Independent default-deny PermissionEngine evaluation
            policy_eval = self.permission_engine.evaluate(proposal)
            if not policy_eval.allowed:
                return self._record(
                    proposal_id=proposal.proposal_id,
                    step_number=expected_step,
                    outcome=StepOutcomeStatus.BLOCKED_POLICY,
                    executed=False,
                    detail=(
                        f"Blocked by PermissionEngine ({policy_eval.denial_code}): "
                        f"{policy_eval.reason}"
                    ),
                )

            # 7. Terminal approval prompt (5-tuple bound + timeout + emergency-stop polling)
            decision = self.approval_gate.request_approval(proposal, policy_eval)

            # 8. Post-approval emergency stop check
            if self.emergency_stop.is_triggered:
                return self._record(
                    proposal_id=proposal.proposal_id,
                    step_number=expected_step,
                    outcome=StepOutcomeStatus.BLOCKED_EMERGENCY_STOP,
                    executed=False,
                    detail="Step blocked: emergency stop latched during approval.",
                )

            # 9. Verify approval status and expiration prior to execution
            exec_now = self._clock()
            if not decision.is_approved or decision.is_expired(now=exec_now):
                return self._record(
                    proposal_id=proposal.proposal_id,
                    step_number=expected_step,
                    outcome=StepOutcomeStatus.BLOCKED_UNAPPROVED,
                    executed=False,
                    detail=(
                        f"Blocked by approval gate (status={decision.status.value}, "
                        f"expired={decision.is_expired(now=exec_now)}): {decision.reason}"
                    ),
                )

            # 10. Immediate pre-execution emergency-stop check & MockDesktopExecutor ONLY
            if self.emergency_stop.is_triggered:
                return self._record(
                    proposal_id=proposal.proposal_id,
                    step_number=expected_step,
                    outcome=StepOutcomeStatus.BLOCKED_EMERGENCY_STOP,
                    executed=False,
                    detail="Step blocked immediately before mock execution: emergency stop latched.",
                )

            try:
                exec_record = self.executor.execute_approved(
                    proposal,
                    decision,
                    emergency_stop=self.emergency_stop.is_triggered,
                    emergency_stop_check=lambda: self.emergency_stop.is_triggered,
                    session_id=self.session_id,
                    now=exec_now,
                    require_full_binding=True,
                )
            except PermissionError as exc:
                outcome = (
                    StepOutcomeStatus.BLOCKED_EMERGENCY_STOP
                    if self.emergency_stop.is_triggered
                    else StepOutcomeStatus.BLOCKED_UNAPPROVED
                )
                return self._record(
                    proposal_id=proposal.proposal_id,
                    step_number=expected_step,
                    outcome=outcome,
                    executed=False,
                    detail=f"Executor rejected execution: {exc}",
                )

            self.limiter.record_action(now=exec_now)
            redacted_record = MockExecutionRecord(
                task_id=exec_record.task_id,
                proposal_id=exec_record.proposal_id,
                step_number=expected_step,
                outcome=exec_record.outcome,
                executed=exec_record.executed,
                detail=self.redactor.redact_text(exec_record.detail),
                recorded_at=exec_now,
            )
            self.audit_log.append(redacted_record)
            return redacted_record

    def run_provider_step(
        self,
        provider: ModelProvider,
        request: ProposalRequest,
    ) -> MockExecutionRecord:
        """Enforce consent, stop, limits, and task binding before calling `provider`, then run step."""
        if not isinstance(request, ProposalRequest):
            raise TypeError("run_provider_step requires a validated ProposalRequest.")

        with self._lock:
            expected_step = self._steps_attempted + 1
            if self.emergency_stop.is_triggered:
                return self._record(
                    proposal_id=None,
                    step_number=expected_step,
                    outcome=StepOutcomeStatus.BLOCKED_EMERGENCY_STOP,
                    executed=False,
                    detail="Blocked before model call: emergency stop is latched.",
                )

            if request.task_id != self.task_id:
                return self._record(
                    proposal_id=None,
                    step_number=expected_step,
                    outcome=StepOutcomeStatus.BLOCKED_POLICY,
                    executed=False,
                    detail=(
                        f"Blocked before model call: request task_id '{request.task_id}' "
                        f"does not match orchestrator task_id '{self.task_id}'."
                    ),
                )

            limit_check = self.limiter.check_limits(now=self._clock())
            if not limit_check.allowed:
                outcome = (
                    StepOutcomeStatus.BLOCKED_STEP_LIMIT
                    if limit_check.limit_type == "step_limit"
                    else StepOutcomeStatus.BLOCKED_RATE_OR_TIME_LIMIT
                )
                return self._record(
                    proposal_id=None,
                    step_number=expected_step,
                    outcome=outcome,
                    executed=False,
                    detail=f"Blocked before model call: {limit_check.reason}",
                )

            if request.step_number != expected_step:
                self._steps_attempted = expected_step
                self.limiter.record_step()
                return self._record(
                    proposal_id=None,
                    step_number=expected_step,
                    outcome=StepOutcomeStatus.BLOCKED_STEP_MISMATCH,
                    executed=False,
                    detail=(
                        f"Request step_number mismatch before model call: "
                        f"expected {expected_step}, got {request.step_number}."
                    ),
                )

            # Enforce separate SEND_VISUAL_TO_GEMINI consent whenever visual_context is attached.
            if request.visual_context is not None:
                if self.consent_manager is None:
                    return self._record(
                        proposal_id=None,
                        step_number=expected_step,
                        outcome=StepOutcomeStatus.BLOCKED_CONSENT,
                        executed=False,
                        detail=(
                            "Blocked before model call: ConsentManager is required to authorize "
                            "sending visual context to Gemini."
                        ),
                    )
                try:
                    self.consent_manager.require_consent(
                        request.task_id,
                        ConsentScope.SEND_VISUAL_TO_GEMINI,
                    )
                except ConsentError as exc:
                    return self._record(
                        proposal_id=None,
                        step_number=expected_step,
                        outcome=StepOutcomeStatus.BLOCKED_CONSENT,
                        executed=False,
                        detail=str(exc),
                    )

            try:
                model_result = provider.propose_action(request)
            except ModelResponseValidationError as exc:
                self._steps_attempted = expected_step
                self.limiter.record_step()
                return self._record(
                    proposal_id=None,
                    step_number=expected_step,
                    outcome=StepOutcomeStatus.BLOCKED_VALIDATION,
                    executed=False,
                    detail=f"Model output failed mandatory validation: {exc}",
                )
            except ModelProviderError as exc:
                self._steps_attempted = expected_step
                self.limiter.record_step()
                return self._record(
                    proposal_id=None,
                    step_number=expected_step,
                    outcome=StepOutcomeStatus.BLOCKED_MODEL_ERROR,
                    executed=False,
                    detail=f"Model provider error: {exc}",
                )

            self.model_results.append(model_result)

        # Route validated proposal through the full policy + terminal approval + mock execution gate.
        return self.run_step(model_result.proposal)
