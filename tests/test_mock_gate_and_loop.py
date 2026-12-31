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
    gate.approve(proposal.proposal_id)

    record = loop.run_step(proposal)
    assert record.executed is True
    assert record.outcome == StepOutcomeStatus.EXECUTED_MOCK
    assert executor.executed_proposals == [proposal]


@pytest.mark.parametrize("status", [ApprovalStatus.DENIED, ApprovalStatus.EXPIRED])
def test_denied_and_expired_approvals_never_execute(status: ApprovalStatus) -> None:
    settings = load_settings(env_file=None)
    gate = MockApprovalGate()
    executor = MockDesktopExecutor()
    loop = MockOrchestratorLoop(settings=settings, approval_gate=gate, executor=executor)

    proposal = MockProposalGenerator().next_proposal(target_app="Notes")
    gate.set_decision(proposal.proposal_id, status, reason=f"Simulated {status.value}")

    record = loop.run_step(proposal)
    assert record.executed is False
    assert record.outcome == StepOutcomeStatus.BLOCKED_UNAPPROVED
    assert executor.executed_proposals == []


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
    assert gate.evaluated_proposals == []
    assert executor.executed_proposals == []


def test_executor_blocks_direct_bypass_or_post_approval_tampering() -> None:
    executor = MockDesktopExecutor()
    gen = MockProposalGenerator()
    original = gen.next_proposal(
        action_type=ActionType.CLICK,
        target_app="Notes",
        parameters={"x": 100, "y": 100},
    )

    gate = MockApprovalGate()
    gate.approve(original.proposal_id)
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
    gate.approve(proposal.proposal_id)

    loop.trigger_emergency_stop()
    assert loop.emergency_stop_active is True

    record = loop.run_step(proposal)
    assert record.executed is False
    assert record.outcome == StepOutcomeStatus.BLOCKED_EMERGENCY_STOP
    assert gate.evaluated_proposals == []
    assert executor.executed_proposals == []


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
    assert len(executor.executed_proposals) == 2
