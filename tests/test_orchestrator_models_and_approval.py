"""Unit tests for Milestone 6 Phase 3 foundational models and target-bound approval binding."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import ValidationError

from jarvis import (
    REAL_INPUT_ACTIONS_ENABLED,
    ActionProposal,
    ActionType,
    ApprovalDecision,
    ApprovalStatus,
    DesktopExecutionResult,
    DesktopExecutionStatus,
    EmergencyStopController,
    LoopAuditEvent,
    LoopStage,
    LoopStepRecord,
    MacOSDesktopExecutor,
    PermissionEngine,
    RealDesktopAuthorization,
    SanitizedApprovalSummary,
    SanitizedExecutionSummary,
    SanitizedProposalSummary,
    SanitizedTargetSummary,
    SensitiveDataRedactor,
    StepOutcomeStatus,
    TargetStateSnapshot,
    TaskRunResult,
    TaskRunStatus,
    TerminalApprovalGate,
    TerminalReasonCode,
    load_settings,
)
from jarvis.executor.base import AppIdentity

FIXED_NOW = datetime(2027, 1, 1, 0, 15, 0, tzinfo=UTC)
FULL_HASH = "a1b2c3d4e5f60718293a4b5c6d7e8f9011223344556677889900aabbccddeeff"
FAKE_SECRET = "AIzaSyD-TestSecretKeyValue1234567890"


def _make_snapshot(window_title: str = "Calculator") -> TargetStateSnapshot:
    return TargetStateSnapshot(
        app_name="Calculator",
        bundle_id="com.apple.calculator",
        pid=4200,
        window_id="win-4200",
        window_title=window_title,
        screen_state_hash=FULL_HASH,
        captured_at=FIXED_NOW,
    )


def _make_proposal(
    *,
    proposal_id: str = "prop-m6-01",
    action_type: ActionType = ActionType.NOOP,
    target_app: str = "Calculator",
    parameters: dict[str, Any] | None = None,
    rationale: str = "Verify calculator target state.",
) -> ActionProposal:
    return ActionProposal(
        proposal_id=proposal_id,
        task_id="task-m6",
        step_number=1,
        action_type=action_type,
        target_app=target_app,
        parameters=parameters or {},
        rationale=rationale,
    )


def test_sanitized_models_are_frozen_and_reject_unexpected_fields() -> None:
    target = SanitizedTargetSummary(
        app_name="Calculator",
        bundle_id="com.apple.calculator",
        pid=4200,
        window_id="win-4200",
        redacted_window_title="Calculator",
        screen_state_hash_prefix=FULL_HASH[:12],
        captured_at=FIXED_NOW,
    )
    with pytest.raises(ValidationError):
        target.app_name = "Other"  # type: ignore[misc]

    with pytest.raises(ValidationError):
        SanitizedTargetSummary(
            app_name="Calculator",
            bundle_id="com.apple.calculator",
            pid=4200,
            window_id="win-4200",
            redacted_window_title="Calculator",
            screen_state_hash_prefix=FULL_HASH[:12],
            captured_at=FIXED_NOW,
            extra_field="disallowed",  # type: ignore[call-arg]
        )

    with pytest.raises(ValidationError):
        SanitizedProposalSummary(
            proposal_id="p1",
            action_type=ActionType.NOOP,
            target_app="Calculator",
            proposal_fingerprint_prefix="1234567890ab",
            unexpected="nope",  # type: ignore[call-arg]
        )

    with pytest.raises(ValidationError):
        SanitizedApprovalSummary(
            status=ApprovalStatus.APPROVED,
            target_bound=True,
            decided_at=FIXED_NOW,
            unexpected="nope",  # type: ignore[call-arg]
        )

    with pytest.raises(ValidationError):
        SanitizedExecutionSummary(
            status=DesktopExecutionStatus.EXECUTED,
            executed=True,
            partial=False,
            approval_invalidated=False,
            recorded_at=FIXED_NOW,
            unexpected="nope",  # type: ignore[call-arg]
        )

    with pytest.raises(ValidationError):
        LoopAuditEvent(
            session_id="sess-1",
            task_id="task-1",
            step_number=1,
            stage=LoopStage.OBSERVE,
            status="ok",
            recorded_at=FIXED_NOW,
            unexpected="nope",  # type: ignore[call-arg]
        )

    with pytest.raises(ValidationError):
        LoopStepRecord(
            step_number=1,
            outcome=StepOutcomeStatus.EXECUTED_DESKTOP,
            recorded_at=FIXED_NOW,
            unexpected="nope",  # type: ignore[call-arg]
        )

    with pytest.raises(ValidationError):
        TaskRunResult(
            session_id="sess-1",
            task_id="task-1",
            redacted_task_description="Inspect Calculator",
            terminal_status=TaskRunStatus.COMPLETED,
            reason_code=TerminalReasonCode.TASK_COMPLETED,
            steps_attempted=1,
            steps_completed=1,
            total_latency_ms=12.5,
            started_at=FIXED_NOW,
            finished_at=FIXED_NOW,
            unexpected="nope",  # type: ignore[call-arg]
        )


def test_sanitized_summaries_never_expose_full_hashes_parameter_values_or_secrets() -> None:
    redactor = SensitiveDataRedactor(secrets=[FAKE_SECRET])

    snap = _make_snapshot(window_title=f"Notes - Bearer supersecrettoken123 - {FAKE_SECRET}")
    target_summary = SanitizedTargetSummary.from_snapshot(snap, redactor)
    assert target_summary.screen_state_hash_prefix == FULL_HASH[:12]
    assert FULL_HASH not in target_summary.model_dump_json()
    assert FAKE_SECRET not in target_summary.redacted_window_title
    assert "supersecrettoken123" not in target_summary.redacted_window_title
    assert "[REDACTED]" in target_summary.redacted_window_title

    # Full 64-char hash rejected directly by max_length=12
    with pytest.raises(ValidationError):
        SanitizedTargetSummary(
            app_name="Calculator",
            bundle_id="com.apple.calculator",
            pid=4200,
            window_id="win-4200",
            redacted_window_title="Calculator",
            screen_state_hash_prefix=FULL_HASH,
            captured_at=FIXED_NOW,
        )

    proposal = _make_proposal(
        parameters={"note_body": "private-user-value-998877", "seconds": 0.5},
        rationale=f"Run step with key {FAKE_SECRET}",
    )
    prop_summary = SanitizedProposalSummary.from_proposal(proposal, redactor)
    prop_json = prop_summary.model_dump_json()
    assert prop_summary.proposal_fingerprint_prefix == proposal.payload_fingerprint()[:12]
    assert proposal.payload_fingerprint() not in prop_json
    assert prop_summary.parameter_keys == ("note_body", "seconds")
    assert "private-user-value-998877" not in prop_json
    assert "0.5" not in prop_json
    assert FAKE_SECRET not in prop_summary.redacted_rationale
    assert "[REDACTED]" in prop_summary.redacted_rationale

    decision = ApprovalDecision(
        proposal_id=proposal.proposal_id,
        proposal_fingerprint=proposal.payload_fingerprint(),
        status=ApprovalStatus.APPROVED,
        reason=f"Approved with ref {FAKE_SECRET}",
        decided_at=FIXED_NOW,
        task_id=proposal.task_id,
        session_id="sess-m6-p3",
        step_number=1,
        expires_at=FIXED_NOW + timedelta(seconds=60),
        risk_tier="low",
        target_snapshot=snap,
    )
    approval_summary = SanitizedApprovalSummary.from_decision(decision, redactor)
    assert approval_summary.target_bound is True
    assert FAKE_SECRET not in approval_summary.redacted_reason
    assert FULL_HASH not in approval_summary.model_dump_json()

    exec_res = DesktopExecutionResult(
        task_id=proposal.task_id,
        proposal_id=proposal.proposal_id,
        step_number=1,
        action_type=ActionType.NOOP,
        status=DesktopExecutionStatus.EXECUTED,
        executed=True,
        partial=False,
        detail=f"Executed noop with {FAKE_SECRET}",
        recorded_at=FIXED_NOW,
    )
    exec_summary = SanitizedExecutionSummary.from_result(exec_res, redactor)
    assert FAKE_SECRET not in exec_summary.redacted_detail
    assert "[REDACTED]" in exec_summary.redacted_detail


def test_terminal_approval_gate_attaches_target_snapshot_redacts_title_and_binds_executor() -> None:
    assert REAL_INPUT_ACTIONS_ENABLED is False
    settings = load_settings(env_file=None)
    stop = EmergencyStopController(session_id="sess-m6-p3-bind")
    redactor = SensitiveDataRedactor(secrets=[FAKE_SECRET])
    engine = PermissionEngine(settings, task_allowed_apps=("Calculator",), emergency_stop=stop)

    snap = _make_snapshot(window_title=f"Calculator {FAKE_SECRET}")
    proposal = _make_proposal(proposal_id="prop-m6-bind-1")
    policy_eval = engine.evaluate(proposal)
    assert policy_eval.allowed is True

    printed: list[str] = []
    gate = TerminalApprovalGate(
        settings,
        emergency_stop=stop,
        redactor=redactor,
        input_fn=lambda _: "y",
        output_fn=printed.append,
        clock=lambda: FIXED_NOW,
    )
    decision = gate.request_approval(proposal, policy_eval, target_snapshot=snap)

    # Complete immutable snapshot attached to ApprovalDecision
    assert decision.is_approved is True
    assert decision.target_snapshot == snap
    assert decision.target_snapshot is not None
    assert decision.target_snapshot.screen_state_hash == FULL_HASH
    assert decision.proposal_fingerprint == proposal.payload_fingerprint()
    assert decision.session_id == stop.session_id
    assert decision.task_id == proposal.task_id
    assert decision.step_number == proposal.step_number

    # Displayed summary identifies target, shows 12-char hash prefix, and redacts window title
    rendered = "\n".join(printed)
    assert "Target:" in rendered
    assert "com.apple.calculator" in rendered
    assert FULL_HASH[:12] in rendered
    assert FULL_HASH not in rendered
    assert FAKE_SECRET not in rendered
    assert "[REDACTED]" in rendered

    # Bound decision is accepted by MacOSDesktopExecutor (and cannot be replayed)
    class _StaticVerifier:
        def observe_target_state(self) -> TargetStateSnapshot:
            return snap

        def observe_frontmost_app(self) -> AppIdentity:
            return AppIdentity(
                app_name=snap.app_name,
                bundle_id=snap.bundle_id,
                pid=snap.pid,
                window_id=snap.window_id,
                window_title=snap.window_title,
            )

    auth = RealDesktopAuthorization(
        session_id=stop.session_id,
        task_id=proposal.task_id,
        authorized_app="Calculator",
        authorized_bundle_id="com.apple.calculator",
        allowed_actions=(ActionType.NOOP,),
        authorized_by="human-operator",
        explicit_human_authorization=True,
        granted_at=FIXED_NOW,
    )
    executor = MacOSDesktopExecutor(
        settings=settings,
        emergency_stop=stop,
        target_verifier=_StaticVerifier(),
        clock=lambda: FIXED_NOW,
    )
    res = executor.execute_approved(proposal, decision, authorization=auth, now=FIXED_NOW)
    assert res.status == DesktopExecutionStatus.EXECUTED
    assert res.executed is True

    with pytest.raises(PermissionError, match="already been consumed or invalidated"):
        executor.execute_approved(proposal, decision, authorization=auth, now=FIXED_NOW)


def test_terminal_approval_gate_preserves_m4_backwards_compatibility_and_rejects_bad_snapshot() -> (
    None
):
    settings = load_settings(env_file=None)
    stop = EmergencyStopController(session_id="sess-m6-p3-compat")
    engine = PermissionEngine(settings, task_allowed_apps=("Calculator",), emergency_stop=stop)
    proposal = _make_proposal(proposal_id="prop-m6-compat-1")
    policy_eval = engine.evaluate(proposal)

    printed: list[str] = []
    gate = TerminalApprovalGate(
        settings,
        emergency_stop=stop,
        input_fn=lambda _: "y",
        output_fn=printed.append,
        clock=lambda: FIXED_NOW,
    )
    # Omitting target_snapshot preserves exact M4 behavior
    decision = gate.request_approval(proposal, policy_eval)
    assert decision.is_approved is True
    assert decision.target_snapshot is None
    assert "Target:" not in "\n".join(printed)

    # Non-TargetStateSnapshot fails closed with TypeError
    with pytest.raises(TypeError, match="TargetStateSnapshot"):
        gate.request_approval(
            proposal,
            policy_eval,
            target_snapshot={"app_name": "Calculator"},  # type: ignore[arg-type]
        )


def test_direct_construction_applies_default_pattern_redaction_across_all_free_text_fields() -> (
    None
):
    bearer = "Bearer secret_token_xyz987"
    inline_pw = "password=superSecret99"

    target = SanitizedTargetSummary(
        app_name="Notes",
        bundle_id="com.apple.Notes",
        pid=1001,
        window_id="win-1",
        redacted_window_title=f"Doc {FAKE_SECRET}",
        screen_state_hash_prefix=FULL_HASH[:12],
        captured_at=FIXED_NOW,
    )
    assert FAKE_SECRET not in target.redacted_window_title
    assert "[REDACTED]" in target.redacted_window_title

    pattern_only_key = "k AIzaSyD-TestValue12345678901234"
    prop = SanitizedProposalSummary(
        proposal_id="p-direct",
        action_type=ActionType.NOOP,
        target_app="Notes",
        proposal_fingerprint_prefix="1234567890ab",
        parameter_keys=("api_key", f"k_{FAKE_SECRET}", pattern_only_key, "safe_key"),
        redacted_rationale=f"Use {bearer} and {inline_pw}",
    )
    assert prop.parameter_keys == ("[REDACTED]", "[REDACTED]", "k [REDACTED]", "safe_key")
    assert "secret_token_xyz987" not in prop.redacted_rationale
    assert "superSecret99" not in prop.redacted_rationale

    approval = SanitizedApprovalSummary(
        status=ApprovalStatus.DENIED,
        target_bound=False,
        decided_at=FIXED_NOW,
        redacted_reason=f"Denied due to {inline_pw}",
    )
    assert "superSecret99" not in approval.redacted_reason

    execution = SanitizedExecutionSummary(
        status=DesktopExecutionStatus.EXECUTED,
        executed=True,
        partial=False,
        approval_invalidated=False,
        redacted_detail=f"Detail with {bearer}",
        recorded_at=FIXED_NOW,
    )
    assert "secret_token_xyz987" not in execution.redacted_detail

    event = LoopAuditEvent(
        session_id="sess-direct",
        task_id="task-direct",
        step_number=1,
        stage=LoopStage.PROPOSE,
        status="error",
        detail=f"Provider error {FAKE_SECRET} {inline_pw}",
        recorded_at=FIXED_NOW,
    )
    assert FAKE_SECRET not in event.detail
    assert "superSecret99" not in event.detail

    step = LoopStepRecord(
        step_number=1,
        outcome=StepOutcomeStatus.BLOCKED_MODEL_ERROR,
        detail=f"Failed with {bearer}",
        recorded_at=FIXED_NOW,
    )
    assert "secret_token_xyz987" not in step.detail

    result = TaskRunResult(
        session_id="sess-direct",
        task_id="task-direct",
        redacted_task_description=f"Open doc with {inline_pw}",
        terminal_status=TaskRunStatus.FAILED,
        reason_code=TerminalReasonCode.MODEL_PROVIDER_ERROR,
        reason=f"Aborted due to {FAKE_SECRET}",
        steps_attempted=1,
        steps_completed=0,
        step_records=(step,),
        audit_events=(event,),
        total_latency_ms=5.0,
        started_at=FIXED_NOW,
        finished_at=FIXED_NOW,
    )
    dumped = result.model_dump_json()
    assert FAKE_SECRET not in dumped
    assert "secret_token_xyz987" not in dumped
    assert "superSecret99" not in dumped
    assert "[REDACTED]" in result.redacted_task_description
    assert "[REDACTED]" in result.reason
