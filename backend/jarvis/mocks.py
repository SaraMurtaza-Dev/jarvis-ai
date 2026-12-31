"""Milestone 1 testing-only mocks for proposals, approval gating, and loop verification.

IMPORTANT SCOPE BOUNDARIES (Blueprint v2.1 / ADR-002 / ADR-005):
- `MockProposalGenerator` replaces live Gemini calls during Milestone 1 (M2 adds Gemini).
- `MockApprovalGate` is a testing-only approval stub for Milestone 1. The full
  default-deny permission engine belongs to Milestone 4 (M4).
- `MockDesktopExecutor` records approved actions in memory only. Real desktop
  control (PyAutoGUI) is strictly prohibited in M1 and must not be enabled
  before M4 safety acceptance tests pass.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime
import threading
from typing import Any

from pydantic import ValidationError

from jarvis.config import JarvisSettings
from jarvis.model.base import (
    ModelProposalResult,
    ModelProvider,
    ModelProviderError,
    ModelResponseValidationError,
    ProposalRequest,
)
from jarvis.schemas import (
    ActionProposal,
    ActionType,
    ApprovalDecision,
    ApprovalStatus,
    MockExecutionRecord,
    StepOutcomeStatus,
)


class MockProposalGenerator:
    """Deterministic proposal generator for Milestone 1 unit testing (no network or LLM calls)."""

    def __init__(self, task_id: str = "task-mock-001") -> None:
        self.task_id = task_id
        self._counter = 0

    def next_proposal(
        self,
        *,
        action_type: ActionType = ActionType.FOCUS_APP,
        target_app: str = "Notes",
        parameters: Mapping[str, Any] | None = None,
        rationale: str = "Mocked low-risk proposal for Milestone 1 verification.",
    ) -> ActionProposal:
        """Create the next sequential validated `ActionProposal`."""
        self._counter += 1
        return ActionProposal(
            proposal_id=f"prop-{self._counter:04d}",
            task_id=self.task_id,
            step_number=self._counter,
            action_type=action_type,
            target_app=target_app,
            parameters=parameters or {},
            rationale=rationale,
        )


class MockApprovalGate:
    """Testing-only mocked approval gate for Milestone 1 (default-deny).

    Scripted decisions are bound to the exact `(proposal_id, proposal_fingerprint)`
    pair and consumed upon approval so approvals cannot be applied to mutated
    payloads or replayed across multiple steps.

    NOTE: This is NOT the Milestone 4 permission engine. It exists solely to test
    mandatory validation and approval-gate wiring in M1 without interactive prompts
    or real desktop side effects.
    """

    def __init__(
        self,
        reviewer: Callable[[ActionProposal], ApprovalStatus | bool] | None = None,
    ) -> None:
        self._scripted_decisions: dict[tuple[str, str], tuple[ApprovalStatus, str]] = {}
        self._reviewer = reviewer
        self.evaluated_proposals: list[ActionProposal] = []

    @staticmethod
    def _decision_key(proposal: ActionProposal) -> tuple[str, str]:
        if not isinstance(proposal, ActionProposal):
            raise TypeError("Scripted mock approvals must be bound to an ActionProposal.")
        return (proposal.proposal_id, proposal.payload_fingerprint())

    def set_decision(
        self,
        proposal: ActionProposal,
        status: ApprovalStatus,
        reason: str = "",
    ) -> None:
        """Pre-register a fingerprint-bound decision for the exact `proposal`."""
        self._scripted_decisions[self._decision_key(proposal)] = (status, reason)

    def approve(
        self,
        proposal: ActionProposal,
        reason: str = "Mock approval granted in test.",
    ) -> None:
        """Convenience helper to pre-approve the exact `proposal` fingerprint in tests."""
        self.set_decision(proposal, ApprovalStatus.APPROVED, reason)

    def deny(
        self,
        proposal: ActionProposal,
        reason: str = "Mock approval denied in test.",
    ) -> None:
        """Convenience helper to pre-deny the exact `proposal` fingerprint in tests."""
        self.set_decision(proposal, ApprovalStatus.DENIED, reason)

    def expire(
        self,
        proposal: ActionProposal,
        reason: str = "Mock approval timed out in test.",
    ) -> None:
        """Convenience helper to mark the exact `proposal` expired in tests."""
        self.set_decision(proposal, ApprovalStatus.EXPIRED, reason)

    def request_approval(self, proposal: ActionProposal) -> ApprovalDecision:
        """Evaluate `proposal` against fingerprint-bound scripted decisions, defaulting to DENIED."""
        if not isinstance(proposal, ActionProposal):
            raise TypeError("MockApprovalGate requires a validated ActionProposal instance.")

        self.evaluated_proposals.append(proposal)
        fingerprint = proposal.payload_fingerprint()
        key = (proposal.proposal_id, fingerprint)

        if key in self._scripted_decisions:
            status, reason = self._scripted_decisions[key]
            # Single-use approval: consume approved scripted decision to prevent reuse.
            if status == ApprovalStatus.APPROVED:
                del self._scripted_decisions[key]
            return ApprovalDecision(
                proposal_id=proposal.proposal_id,
                proposal_fingerprint=fingerprint,
                status=status,
                reason=reason or f"Scripted {status.value} decision.",
            )

        if self._reviewer is not None:
            verdict = self._reviewer(proposal)
            if isinstance(verdict, ApprovalStatus):
                status = verdict
            elif isinstance(verdict, bool):
                status = ApprovalStatus.APPROVED if verdict else ApprovalStatus.DENIED
            else:
                status = ApprovalStatus.DENIED
            return ApprovalDecision(
                proposal_id=proposal.proposal_id,
                proposal_fingerprint=fingerprint,
                status=status,
                reason=f"Reviewer callback returned {status.value}.",
            )

        return ApprovalDecision(
            proposal_id=proposal.proposal_id,
            proposal_fingerprint=fingerprint,
            status=ApprovalStatus.DENIED,
            reason=(
                "Default deny: no explicit fingerprint-matched approval configured "
                "in MockApprovalGate."
            ),
        )


class MockDesktopExecutor:
    """Thread-safe in-memory mocked executor enforcing single-use approval verification and zero OS actions."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.executed_proposals: list[ActionProposal] = []
        self._consumed_approvals: set[tuple[str, str]] = set()
        self._consumed_full_bindings: set[tuple[str | None, str | None, str, int | None, str]] = (
            set()
        )

    def execute_approved(
        self,
        proposal: ActionProposal,
        decision: ApprovalDecision,
        *,
        emergency_stop: bool = False,
        emergency_stop_check: Callable[[], bool] | None = None,
        session_id: str | None = None,
        now: datetime | None = None,
        require_full_binding: bool = False,
    ) -> MockExecutionRecord:
        """Record a mocked execution only if `proposal` and `decision` are valid, approved, unexpired, and unused."""
        if emergency_stop or (emergency_stop_check is not None and emergency_stop_check()):
            raise PermissionError("Emergency stop is active; execution is prohibited.")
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
        if decision.proposal_id != proposal.proposal_id:
            raise PermissionError(
                "ApprovalDecision proposal_id does not match ActionProposal proposal_id."
            )
        expected_fingerprint = proposal.payload_fingerprint()
        if decision.proposal_fingerprint != expected_fingerprint:
            raise PermissionError(
                "ApprovalDecision fingerprint mismatch; proposal payload does not match approval."
            )

        if require_full_binding:
            if not session_id or not decision.session_id:
                raise PermissionError("ApprovalDecision must be bound to an active session_id.")
            if not decision.task_id:
                raise PermissionError("ApprovalDecision must be bound to a task_id.")
            if decision.step_number is None:
                raise PermissionError("ApprovalDecision must be bound to a step_number.")

        if decision.task_id is not None and decision.task_id != proposal.task_id:
            raise PermissionError(
                "ApprovalDecision task_id does not match ActionProposal task_id; "
                "cross-task approval reuse is prohibited."
            )
        if decision.step_number is not None and decision.step_number != proposal.step_number:
            raise PermissionError(
                "ApprovalDecision step_number does not match ActionProposal step_number."
            )
        if session_id is not None and decision.session_id is not None:
            if decision.session_id != session_id:
                raise PermissionError(
                    "ApprovalDecision session_id does not match active session; "
                    "cross-session approval reuse is prohibited."
                )
        elif session_id is not None and decision.session_id is None and require_full_binding:
            raise PermissionError("ApprovalDecision is missing session_id binding.")

        approval_key = (decision.proposal_id, decision.proposal_fingerprint)
        full_key = decision.binding_key()

        with self._lock:
            # Final immediate emergency-stop check inside the critical section before execution.
            if emergency_stop or (emergency_stop_check is not None and emergency_stop_check()):
                raise PermissionError("Emergency stop is active; execution is prohibited.")
            if approval_key in self._consumed_approvals or full_key in self._consumed_full_bindings:
                raise PermissionError(
                    f"Approval for proposal '{proposal.proposal_id}' has already been consumed; "
                    "approval reuse is prohibited."
                )
            self._consumed_approvals.add(approval_key)
            self._consumed_full_bindings.add(full_key)
            self.executed_proposals.append(proposal)

        return MockExecutionRecord(
            task_id=proposal.task_id,
            proposal_id=proposal.proposal_id,
            step_number=proposal.step_number,
            outcome=StepOutcomeStatus.EXECUTED_MOCK,
            executed=True,
            detail=(
                f"Mock-executed {proposal.action_type.value} targeting '{proposal.target_app}' "
                "(no real desktop action performed)."
            ),
        )


class MockOrchestratorLoop:
    """Milestone 1 custom loop harness enforcing consistent step numbers, validation, and gating.

    Step-number contract:
    - The loop maintains a strict 1-based step counter (`steps_attempted`, `next_step_number`).
    - Every `run_step` call expects `proposal.step_number == next_step_number`.
    - Every recorded `MockExecutionRecord.step_number` matches that exact step index.
    - Out-of-sequence or duplicate step numbers are blocked prior to approval gating.
    - Emergency stop is checked both before approval and immediately after approval returns.
    """

    def __init__(
        self,
        settings: JarvisSettings,
        approval_gate: MockApprovalGate,
        executor: MockDesktopExecutor | None = None,
    ) -> None:
        self.settings = settings
        self.approval_gate = approval_gate
        self.executor = executor or MockDesktopExecutor()
        self.audit_log: list[MockExecutionRecord] = []
        self.model_results: list[ModelProposalResult] = []
        self._emergency_stop = False
        self._steps_attempted = 0

    @property
    def emergency_stop_active(self) -> bool:
        """Return True if emergency stop has been triggered."""
        return self._emergency_stop

    @property
    def steps_attempted(self) -> int:
        """Number of steps processed by the loop so far."""
        return self._steps_attempted

    @property
    def next_step_number(self) -> int:
        """The exact 1-based step number expected by the next `run_step` call."""
        return self._steps_attempted + 1

    def trigger_emergency_stop(self) -> None:
        """Activate emergency stop, halting all subsequent steps immediately."""
        self._emergency_stop = True

    @staticmethod
    def _extract_ids(
        candidate: ActionProposal | Mapping[str, Any],
        fallback_task_id: str,
    ) -> tuple[str, str | None]:
        if isinstance(candidate, ActionProposal):
            return candidate.task_id, candidate.proposal_id
        if isinstance(candidate, Mapping):
            raw_task = candidate.get("task_id")
            raw_prop = candidate.get("proposal_id")
            task_id = str(raw_task).strip() if raw_task and str(raw_task).strip() else fallback_task_id
            prop_id = str(raw_prop).strip() if raw_prop and str(raw_prop).strip() else None
            return task_id, prop_id
        return fallback_task_id, None

    def run_step(
        self,
        candidate: ActionProposal | Mapping[str, Any],
        *,
        fallback_task_id: str = "unknown-task",
    ) -> MockExecutionRecord:
        """Run one step through step-tracking, mandatory validation, mocked approval, and mocked execution."""
        expected_step = self.next_step_number
        task_id_hint, proposal_id_hint = self._extract_ids(candidate, fallback_task_id)

        if self._emergency_stop:
            record = MockExecutionRecord(
                task_id=task_id_hint,
                proposal_id=proposal_id_hint,
                step_number=expected_step,
                outcome=StepOutcomeStatus.BLOCKED_EMERGENCY_STOP,
                executed=False,
                detail="Step blocked: emergency stop is active.",
            )
            self.audit_log.append(record)
            return record

        if expected_step > self.settings.jarvis_max_steps:
            record = MockExecutionRecord(
                task_id=task_id_hint,
                proposal_id=proposal_id_hint,
                step_number=expected_step,
                outcome=StepOutcomeStatus.BLOCKED_STEP_LIMIT,
                executed=False,
                detail=(
                    f"Step blocked: max_steps limit ({self.settings.jarvis_max_steps}) reached."
                ),
            )
            self.audit_log.append(record)
            return record

        # Consume this step slot so max_steps bounds malformed/misnumbered retries as well.
        self._steps_attempted = expected_step

        # 1. Mandatory Pydantic validation (ADR-002)
        try:
            proposal = (
                candidate
                if isinstance(candidate, ActionProposal)
                else ActionProposal.model_validate(dict(candidate))
            )
        except (ValidationError, TypeError, ValueError) as exc:
            record = MockExecutionRecord(
                task_id=task_id_hint,
                proposal_id=None,
                step_number=expected_step,
                outcome=StepOutcomeStatus.BLOCKED_VALIDATION,
                executed=False,
                detail=f"Proposal failed mandatory Pydantic validation: {exc.__class__.__name__}.",
            )
            self.audit_log.append(record)
            return record

        # 2. Enforce consistent sequential step-number tracking
        if proposal.step_number != expected_step:
            record = MockExecutionRecord(
                task_id=proposal.task_id,
                proposal_id=proposal.proposal_id,
                step_number=expected_step,
                outcome=StepOutcomeStatus.BLOCKED_STEP_MISMATCH,
                executed=False,
                detail=(
                    f"Proposal step_number mismatch: expected step {expected_step}, "
                    f"received step {proposal.step_number}."
                ),
            )
            self.audit_log.append(record)
            return record

        # 3. Mandatory approval gate (MockApprovalGate in M1; full permission engine in M4)
        decision = self.approval_gate.request_approval(proposal)

        # Re-check emergency stop immediately after approval returns (handles stop during approval).
        if self._emergency_stop:
            record = MockExecutionRecord(
                task_id=proposal.task_id,
                proposal_id=proposal.proposal_id,
                step_number=expected_step,
                outcome=StepOutcomeStatus.BLOCKED_EMERGENCY_STOP,
                executed=False,
                detail="Step blocked: emergency stop was triggered during approval.",
            )
            self.audit_log.append(record)
            return record

        if not decision.is_approved:
            record = MockExecutionRecord(
                task_id=proposal.task_id,
                proposal_id=proposal.proposal_id,
                step_number=expected_step,
                outcome=StepOutcomeStatus.BLOCKED_UNAPPROVED,
                executed=False,
                detail=(
                    f"Proposal '{proposal.proposal_id}' blocked by approval gate "
                    f"(status={decision.status.value}): {decision.reason}"
                ),
            )
            self.audit_log.append(record)
            return record

        # 4. Mocked execution only (no real desktop control in M1/M2)
        record = self.executor.execute_approved(
            proposal,
            decision,
            emergency_stop=self._emergency_stop,
        )
        self.audit_log.append(record)
        return record

    def run_provider_step(
        self,
        provider: ModelProvider,
        request: ProposalRequest,
    ) -> MockExecutionRecord:
        """Request a proposal from `provider` and enforce mandatory validation, approval, and mocked execution."""
        if not isinstance(request, ProposalRequest):
            raise TypeError("run_provider_step requires a validated ProposalRequest.")

        expected_step = self.next_step_number

        if self._emergency_stop:
            record = MockExecutionRecord(
                task_id=request.task_id,
                proposal_id=None,
                step_number=expected_step,
                outcome=StepOutcomeStatus.BLOCKED_EMERGENCY_STOP,
                executed=False,
                detail="Step blocked before model call: emergency stop is active.",
            )
            self.audit_log.append(record)
            return record

        if expected_step > self.settings.jarvis_max_steps:
            record = MockExecutionRecord(
                task_id=request.task_id,
                proposal_id=None,
                step_number=expected_step,
                outcome=StepOutcomeStatus.BLOCKED_STEP_LIMIT,
                executed=False,
                detail=(
                    f"Step blocked before model call: max_steps limit "
                    f"({self.settings.jarvis_max_steps}) reached."
                ),
            )
            self.audit_log.append(record)
            return record

        if request.step_number != expected_step:
            self._steps_attempted = expected_step
            record = MockExecutionRecord(
                task_id=request.task_id,
                proposal_id=None,
                step_number=expected_step,
                outcome=StepOutcomeStatus.BLOCKED_STEP_MISMATCH,
                executed=False,
                detail=(
                    f"ProposalRequest step_number mismatch before model call: "
                    f"expected step {expected_step}, received step {request.step_number}."
                ),
            )
            self.audit_log.append(record)
            return record

        try:
            model_result = provider.propose_action(request)
        except ModelResponseValidationError as exc:
            self._steps_attempted = expected_step
            record = MockExecutionRecord(
                task_id=request.task_id,
                proposal_id=None,
                step_number=expected_step,
                outcome=StepOutcomeStatus.BLOCKED_VALIDATION,
                executed=False,
                detail=f"Model response failed mandatory validation: {exc}",
            )
            self.audit_log.append(record)
            return record
        except ModelProviderError as exc:
            self._steps_attempted = expected_step
            record = MockExecutionRecord(
                task_id=request.task_id,
                proposal_id=None,
                step_number=expected_step,
                outcome=StepOutcomeStatus.BLOCKED_MODEL_ERROR,
                executed=False,
                detail=f"Model provider error: {exc}",
            )
            self.audit_log.append(record)
            return record

        self.model_results.append(model_result)
        return self.run_step(model_result.proposal)
