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
from typing import Any

from pydantic import ValidationError

from jarvis.config import JarvisSettings
from jarvis.schemas import (
    ActionProposal,
    ActionType,
    ApprovalDecision,
    ApprovalStatus,
    MockExecutionRecord,
    ScalarParameter,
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
        parameters: dict[str, ScalarParameter] | None = None,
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

    NOTE: This is NOT the Milestone 4 permission engine. It exists solely to test
    mandatory validation and approval-gate wiring in M1 without interactive prompts
    or real desktop side effects.
    """

    def __init__(
        self,
        reviewer: Callable[[ActionProposal], ApprovalStatus | bool] | None = None,
    ) -> None:
        self._scripted_decisions: dict[str, tuple[ApprovalStatus, str]] = {}
        self._reviewer = reviewer
        self.evaluated_proposals: list[ActionProposal] = []

    def set_decision(
        self,
        proposal_id: str,
        status: ApprovalStatus,
        reason: str = "",
    ) -> None:
        """Pre-register an approval, denial, or expiration outcome for `proposal_id`."""
        self._scripted_decisions[proposal_id] = (status, reason)

    def approve(self, proposal_id: str, reason: str = "Mock approval granted in test.") -> None:
        """Convenience helper to pre-approve `proposal_id` in tests."""
        self.set_decision(proposal_id, ApprovalStatus.APPROVED, reason)

    def deny(self, proposal_id: str, reason: str = "Mock approval denied in test.") -> None:
        """Convenience helper to pre-deny `proposal_id` in tests."""
        self.set_decision(proposal_id, ApprovalStatus.DENIED, reason)

    def expire(self, proposal_id: str, reason: str = "Mock approval timed out in test.") -> None:
        """Convenience helper to mark `proposal_id` expired in tests."""
        self.set_decision(proposal_id, ApprovalStatus.EXPIRED, reason)

    def request_approval(self, proposal: ActionProposal) -> ApprovalDecision:
        """Evaluate `proposal` against scripted decisions, defaulting to DENIED."""
        if not isinstance(proposal, ActionProposal):
            raise TypeError("MockApprovalGate requires a validated ActionProposal instance.")

        self.evaluated_proposals.append(proposal)
        fingerprint = proposal.payload_fingerprint()

        if proposal.proposal_id in self._scripted_decisions:
            status, reason = self._scripted_decisions[proposal.proposal_id]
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
            reason="Default deny: no explicit approval configured in MockApprovalGate.",
        )


class MockDesktopExecutor:
    """In-memory mocked executor that enforces approval verification and performs zero OS actions."""

    def __init__(self) -> None:
        self.executed_proposals: list[ActionProposal] = []

    def execute_approved(
        self,
        proposal: ActionProposal,
        decision: ApprovalDecision,
        *,
        emergency_stop: bool = False,
    ) -> MockExecutionRecord:
        """Record a mocked execution only if `proposal` and `decision` are valid and approved."""
        if emergency_stop:
            raise PermissionError("Emergency stop is active; execution is prohibited.")
        if not isinstance(proposal, ActionProposal):
            raise TypeError("Executor requires a Pydantic-validated ActionProposal.")
        if not isinstance(decision, ApprovalDecision):
            raise TypeError("Executor requires an ApprovalDecision.")
        if not decision.is_approved:
            raise PermissionError(
                f"Proposal '{proposal.proposal_id}' is not approved (status={decision.status})."
            )
        if decision.proposal_id != proposal.proposal_id:
            raise PermissionError(
                "ApprovalDecision proposal_id does not match ActionProposal proposal_id."
            )
        if decision.proposal_fingerprint != proposal.payload_fingerprint():
            raise PermissionError(
                "ApprovalDecision fingerprint mismatch; proposal payload was altered after approval."
            )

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
    """Milestone 1 custom loop harness enforcing mandatory validation and mocked approval gating."""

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
        self._emergency_stop = False
        self._steps_attempted = 0

    @property
    def emergency_stop_active(self) -> bool:
        """Return True if emergency stop has been triggered."""
        return self._emergency_stop

    def trigger_emergency_stop(self) -> None:
        """Activate emergency stop, halting all subsequent steps immediately."""
        self._emergency_stop = True

    def run_step(
        self,
        candidate: ActionProposal | Mapping[str, Any],
        *,
        fallback_task_id: str = "unknown-task",
    ) -> MockExecutionRecord:
        """Run one step through mandatory validation, mocked approval gate, and mocked executor."""
        next_step_index = self._steps_attempted + 1

        if self._emergency_stop:
            proposal_id = (
                candidate.proposal_id
                if isinstance(candidate, ActionProposal)
                else str(candidate.get("proposal_id"))
                if isinstance(candidate, Mapping) and candidate.get("proposal_id")
                else None
            )
            task_id = (
                candidate.task_id
                if isinstance(candidate, ActionProposal)
                else str(candidate.get("task_id") or fallback_task_id)
                if isinstance(candidate, Mapping)
                else fallback_task_id
            )
            record = MockExecutionRecord(
                task_id=task_id,
                proposal_id=proposal_id,
                step_number=next_step_index,
                outcome=StepOutcomeStatus.BLOCKED_EMERGENCY_STOP,
                executed=False,
                detail="Step blocked: emergency stop is active.",
            )
            self.audit_log.append(record)
            return record

        if next_step_index > self.settings.jarvis_max_steps:
            proposal_id = (
                candidate.proposal_id
                if isinstance(candidate, ActionProposal)
                else str(candidate.get("proposal_id"))
                if isinstance(candidate, Mapping) and candidate.get("proposal_id")
                else None
            )
            task_id = (
                candidate.task_id
                if isinstance(candidate, ActionProposal)
                else str(candidate.get("task_id") or fallback_task_id)
                if isinstance(candidate, Mapping)
                else fallback_task_id
            )
            record = MockExecutionRecord(
                task_id=task_id,
                proposal_id=proposal_id,
                step_number=next_step_index,
                outcome=StepOutcomeStatus.BLOCKED_STEP_LIMIT,
                executed=False,
                detail=(
                    f"Step blocked: max_steps limit ({self.settings.jarvis_max_steps}) reached."
                ),
            )
            self.audit_log.append(record)
            return record

        self._steps_attempted = next_step_index

        # 1. Mandatory Pydantic validation (ADR-002)
        try:
            proposal = (
                candidate
                if isinstance(candidate, ActionProposal)
                else ActionProposal.model_validate(dict(candidate))
            )
        except (ValidationError, TypeError, ValueError) as exc:
            raw_task_id = (
                str(candidate.get("task_id") or fallback_task_id)
                if isinstance(candidate, Mapping)
                else fallback_task_id
            )
            record = MockExecutionRecord(
                task_id=raw_task_id,
                proposal_id=None,
                step_number=self._steps_attempted,
                outcome=StepOutcomeStatus.BLOCKED_VALIDATION,
                executed=False,
                detail=f"Proposal failed mandatory Pydantic validation: {exc.__class__.__name__}.",
            )
            self.audit_log.append(record)
            return record

        # 2. Mandatory approval gate (MockApprovalGate in M1; full permission engine in M4)
        decision = self.approval_gate.request_approval(proposal)
        if not decision.is_approved:
            record = MockExecutionRecord(
                task_id=proposal.task_id,
                proposal_id=proposal.proposal_id,
                step_number=proposal.step_number,
                outcome=StepOutcomeStatus.BLOCKED_UNAPPROVED,
                executed=False,
                detail=(
                    f"Proposal '{proposal.proposal_id}' blocked by approval gate "
                    f"(status={decision.status.value}): {decision.reason}"
                ),
            )
            self.audit_log.append(record)
            return record

        # 3. Mocked execution only (no real desktop control in M1)
        record = self.executor.execute_approved(
            proposal,
            decision,
            emergency_stop=self._emergency_stop,
        )
        self.audit_log.append(record)
        return record
