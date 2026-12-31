"""Unit tests verifying ADR-002 mandatory validation and Milestone 1 mocked approval gating."""

from __future__ import annotations

import pytest

from jarvis.config import load_settings
from jarvis.mocks import (
    MockApprovalGate,
    MockDesktopExecutor,
    MockOrchestratorLoop,
    MockProposalGenerator,
)
from jarvis.schemas import (
    ActionProposal,
    ActionType,
    ApprovalDecision,
    ApprovalStatus,
    StepOutcomeStatus,
)


def test_mock_approval_gate_defaults_to_deny() -> None:
    settings = load_settings(env_file=None)
    gate = MockApprovalGate()
    executor = MockDesktopExecutor()
    loop = MockOrchestratorLoop(settings=settings, approval_gate=gate, executor=executor)

    proposal = MockProposalGenerator().next_proposal(target_app="Finder")
    record = loop.run_step(proposal)

    assert record.executed is False
    assert record.outcome == StepOutcomeStatus.BLOCKED_UNAPPROVED
    assert record.step_number == 1
    assert executor.executed_proposals == []


def test_explicitly_approved_mock_proposal_records_mock_execution() -> None:
    settings = load_settings(env_file=None)
    gate = MockApprovalGate()
    executor = MockDesktopExecutor()
    loop = MockOrchestratorLoop(settings=settings, approval_gate=gate, executor=executor)

    proposal = MockProposalGenerator().next_proposal(
        action_type=ActionType.FOCUS_APP,
        target_app="Calculator",
    )
    gate.approve(proposal)

    record = loop.run_step(proposal)
    assert record.executed is True
    assert record.outcome == StepOutcomeStatus.EXECUTED_MOCK
    assert record.step_number == 1
    assert loop.steps_attempted == 1
    assert loop.next_step_number == 2
    assert executor.executed_proposals == [proposal]


@pytest.mark.parametrize("status", [ApprovalStatus.DENIED, ApprovalStatus.EXPIRED])
def test_denied_and_expired_approvals_never_execute(status: ApprovalStatus) -> None:
    settings = load_settings(env_file=None)
    gate = MockApprovalGate()
    executor = MockDesktopExecutor()
    loop = MockOrchestratorLoop(settings=settings, approval_gate=gate, executor=executor)

    proposal = MockProposalGenerator().next_proposal(target_app="Notes")
    gate.set_decision(proposal, status, reason=f"Simulated {status.value}")

    record = loop.run_step(proposal)
    assert record.executed is False
    assert record.outcome == StepOutcomeStatus.BLOCKED_UNAPPROVED
    assert executor.executed_proposals == []


def test_scripted_approval_is_bound_to_exact_fingerprint_not_only_proposal_id() -> None:
    settings = load_settings(env_file=None)
    gate = MockApprovalGate()
    executor = MockDesktopExecutor()
    loop = MockOrchestratorLoop(settings=settings, approval_gate=gate, executor=executor)

    # Bare proposal_id string must be rejected by MockApprovalGate
    with pytest.raises(TypeError):
        gate.approve("prop-0001")  # type: ignore[arg-type]

    approved_proposal = ActionProposal(
        proposal_id="prop-0001",
        task_id="task-001",
        step_number=1,
        action_type=ActionType.CLICK,
        target_app="Notes",
        parameters={"x": 100, "y": 120},
        rationale="Click Notes button.",
    )
    gate.approve(approved_proposal)

    # Same proposal_id, different target_app/parameters -> different fingerprint -> MUST be denied
    substituted_proposal = ActionProposal(
        proposal_id="prop-0001",
        task_id="task-001",
        step_number=1,
        action_type=ActionType.CLICK,
        target_app="Terminal",
        parameters={"x": 900, "y": 900},
        rationale="Substituted payload reusing proposal_id.",
    )

    record = loop.run_step(substituted_proposal)
    assert record.executed is False
    assert record.outcome == StepOutcomeStatus.BLOCKED_UNAPPROVED
    assert executor.executed_proposals == []


def test_approval_reuse_is_blocked_in_both_gate_and_executor() -> None:
    proposal = MockProposalGenerator().next_proposal(target_app="Notes")
    gate = MockApprovalGate()
    executor = MockDesktopExecutor()

    gate.approve(proposal)

    # 1. First request consumes the single-use scripted approval
    first_decision = gate.request_approval(proposal)
    assert first_decision.is_approved is True

    # 2. Second request to the gate for the same proposal cannot reuse the consumed approval
    second_decision = gate.request_approval(proposal)
    assert second_decision.is_approved is False
    assert second_decision.status == ApprovalStatus.DENIED

    # 3. First execution with the approved decision succeeds
    first_record = executor.execute_approved(proposal, first_decision)
    assert first_record.executed is True

    # 4. Replaying the same ApprovalDecision directly against the executor is blocked
    with pytest.raises(PermissionError, match="already been consumed"):
        executor.execute_approved(proposal, first_decision)

    assert executor.executed_proposals == [proposal]


def test_invalid_raw_candidate_cannot_bypass_pydantic_validation() -> None:
    settings = load_settings(env_file=None)
    gate = MockApprovalGate(reviewer=lambda _: True)  # Even a permissive gate must not be reached
    executor = MockDesktopExecutor()
    loop = MockOrchestratorLoop(settings=settings, approval_gate=gate, executor=executor)

    malformed_candidate = {
        "proposal_id": "prop-bad",
        "task_id": "task-001",
        "step_number": 1,
        "action_type": "type_text",
        "target_app": "Notes",
        "parameters": {"password": "should-never-pass-validation"},
        "rationale": "Malformed secret injection attempt",
    }

    record = loop.run_step(malformed_candidate)
    assert record.executed is False
    assert record.outcome == StepOutcomeStatus.BLOCKED_VALIDATION
    assert record.step_number == 1
    assert gate.evaluated_proposals == []
    assert executor.executed_proposals == []


def test_inconsistent_step_numbers_are_rejected_consistently() -> None:
    settings = load_settings(env_file=None)
    gate = MockApprovalGate(reviewer=lambda _: True)
    executor = MockDesktopExecutor()
    loop = MockOrchestratorLoop(settings=settings, approval_gate=gate, executor=executor)

    # 1. Step 1 expected, but proposal claims step 3 -> blocked before approval gate
    skipped_step = ActionProposal(
        proposal_id="prop-skip",
        task_id="task-step",
        step_number=3,
        action_type=ActionType.NOOP,
        target_app="Notes",
        rationale="Out-of-order step jump.",
    )
    first_record = loop.run_step(skipped_step)
    assert first_record.executed is False
    assert first_record.outcome == StepOutcomeStatus.BLOCKED_STEP_MISMATCH
    assert first_record.step_number == 1
    assert loop.steps_attempted == 1
    assert loop.next_step_number == 2
    assert gate.evaluated_proposals == []

    # 2. Step 2 expected, valid step 2 executes cleanly
    valid_step_2 = ActionProposal(
        proposal_id="prop-step-2",
        task_id="task-step",
        step_number=2,
        action_type=ActionType.FOCUS_APP,
        target_app="Notes",
        rationale="Matches expected step 2.",
    )
    second_record = loop.run_step(valid_step_2)
    assert second_record.executed is True
    assert second_record.outcome == StepOutcomeStatus.EXECUTED_MOCK
    assert second_record.step_number == 2
    assert loop.steps_attempted == 2
    assert loop.next_step_number == 3

    # 3. Step 3 expected, but stale/duplicate step 2 is resubmitted -> blocked before approval gate
    duplicate_step_2 = ActionProposal(
        proposal_id="prop-dup-2",
        task_id="task-step",
        step_number=2,
        action_type=ActionType.FOCUS_APP,
        target_app="Notes",
        rationale="Duplicate stale step number.",
    )
    third_record = loop.run_step(duplicate_step_2)
    assert third_record.executed is False
    assert third_record.outcome == StepOutcomeStatus.BLOCKED_STEP_MISMATCH
    assert third_record.step_number == 3
    assert len(executor.executed_proposals) == 1
    assert [entry.step_number for entry in loop.audit_log] == [1, 2, 3]


def test_executor_blocks_direct_bypass_or_post_approval_tampering() -> None:
    executor = MockDesktopExecutor()
    gen = MockProposalGenerator()
    original = gen.next_proposal(
        action_type=ActionType.CLICK,
        target_app="Notes",
        parameters={"x": 100, "y": 100},
    )

    gate = MockApprovalGate()
    gate.approve(original)
    approved_decision = gate.request_approval(original)

    # 1. Denied decision rejected
    denied_decision = ApprovalDecision(
        proposal_id=original.proposal_id,
        proposal_fingerprint=original.payload_fingerprint(),
        status=ApprovalStatus.DENIED,
    )
    with pytest.raises(PermissionError, match="not approved"):
        executor.execute_approved(original, denied_decision)

    # 2. Tampered target/parameters with reused approval decision rejected via fingerprint check
    tampered = ActionProposal(
        proposal_id=original.proposal_id,
        task_id=original.task_id,
        step_number=original.step_number,
        action_type=ActionType.CLICK,
        target_app="Terminal",
        parameters={"x": 500, "y": 500},
        rationale=original.rationale,
    )
    with pytest.raises(PermissionError, match="fingerprint mismatch"):
        executor.execute_approved(tampered, approved_decision)

    # 3. Mismatched proposal_id rejected
    other = gen.next_proposal(target_app="Notes")
    with pytest.raises(PermissionError, match="does not match"):
        executor.execute_approved(other, approved_decision)

    # 4. Unvalidated raw dict rejected
    with pytest.raises(TypeError):
        executor.execute_approved({"proposal_id": "raw"}, approved_decision)  # type: ignore[arg-type]

    # 5. Emergency stop active rejected
    with pytest.raises(PermissionError, match="Emergency stop"):
        executor.execute_approved(original, approved_decision, emergency_stop=True)

    assert executor.executed_proposals == []


def test_emergency_stop_blocks_preapproved_actions() -> None:
    settings = load_settings(env_file=None)
    gate = MockApprovalGate()
    executor = MockDesktopExecutor()
    loop = MockOrchestratorLoop(settings=settings, approval_gate=gate, executor=executor)

    proposal = MockProposalGenerator().next_proposal()
    gate.approve(proposal)

    loop.trigger_emergency_stop()
    assert loop.emergency_stop_active is True

    record = loop.run_step(proposal)
    assert record.executed is False
    assert record.outcome == StepOutcomeStatus.BLOCKED_EMERGENCY_STOP
    assert record.step_number == 1
    assert gate.evaluated_proposals == []
    assert executor.executed_proposals == []


def test_emergency_stop_triggered_during_approval_blocks_execution_cleanly() -> None:
    settings = load_settings(env_file=None)
    executor = MockDesktopExecutor()
    loop_ref: list[MockOrchestratorLoop] = []

    def stop_during_approval(_proposal: ActionProposal) -> ApprovalStatus:
        # Simulate an emergency stop arriving while approval is in progress,
        # even if the reviewer ultimately returns APPROVED.
        loop_ref[0].trigger_emergency_stop()
        return ApprovalStatus.APPROVED

    gate = MockApprovalGate(reviewer=stop_during_approval)
    loop = MockOrchestratorLoop(settings=settings, approval_gate=gate, executor=executor)
    loop_ref.append(loop)

    proposal = MockProposalGenerator().next_proposal(target_app="Notes")
    record = loop.run_step(proposal)

    assert loop.emergency_stop_active is True
    assert record.executed is False
    assert record.outcome == StepOutcomeStatus.BLOCKED_EMERGENCY_STOP
    assert record.step_number == 1
    assert "during approval" in record.detail
    assert len(gate.evaluated_proposals) == 1
    assert executor.executed_proposals == []
    assert loop.audit_log == [record]


def test_max_steps_limit_blocks_further_actions() -> None:
    settings = load_settings(env_file=None, jarvis_max_steps=2)
    gate = MockApprovalGate(reviewer=lambda _: True)
    executor = MockDesktopExecutor()
    loop = MockOrchestratorLoop(settings=settings, approval_gate=gate, executor=executor)
    gen = MockProposalGenerator()

    first = loop.run_step(gen.next_proposal())
    second = loop.run_step(gen.next_proposal())
    third = loop.run_step(gen.next_proposal())

    assert first.outcome == StepOutcomeStatus.EXECUTED_MOCK
    assert second.outcome == StepOutcomeStatus.EXECUTED_MOCK
    assert third.executed is False
    assert third.outcome == StepOutcomeStatus.BLOCKED_STEP_LIMIT
    assert third.step_number == 3
    assert len(executor.executed_proposals) == 2
