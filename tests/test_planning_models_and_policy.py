"""Milestone 7 Phase 2 unit tests: plan contracts, whole-plan policy, approval, and ledger."""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import ValidationError

from jarvis import (
    REAL_INPUT_ACTIONS_ENABLED,
    ActionPlan,
    ActionProposal,
    ActionType,
    AppIdentity,
    ApprovalDecision,
    ApprovalStatus,
    BoundedPlanOptIn,
    DesktopExecutionStatus,
    EmergencyStopController,
    LoopStepRecord,
    MacOSDesktopExecutor,
    PermissionEngine,
    PlanApprovalDecision,
    PlanProposalResult,
    PlanProvider,
    PlanRequest,
    PlanRunResult,
    PlanValidator,
    RealDesktopAuthorization,
    SanitizedPlanSummary,
    SensitiveDataRedactor,
    StepOutcomeStatus,
    TargetStateSnapshot,
    TaskRunStatus,
    TerminalApprovalGate,
    TerminalReasonCode,
    get_session_approval_ledger,
    load_settings,
)

FIXED_NOW = datetime(2027, 1, 1, 11, 30, 0, tzinfo=UTC)
FULL_HASH = "a1b2c3d4e5f60718293a4b5c6d7e8f9011223344556677889900aabbccddeeff"
LITERAL_SECRET = "my-custom-unpatterned-secret-9988"
PATTERN_SECRET = "AIzaSyD-TestSecretKeyValue1234567890"


def _snap(window_title: str = "Calculator") -> TargetStateSnapshot:
    return TargetStateSnapshot(
        app_name="Calculator",
        bundle_id="com.apple.calculator",
        pid=4200,
        window_id="win-4200",
        window_title=window_title,
        screen_state_hash=FULL_HASH,
        captured_at=FIXED_NOW,
    )


def _step(
    *,
    step_number: int = 1,
    proposal_id: str | None = None,
    task_id: str = "task-m7",
    action_type: ActionType = ActionType.NOOP,
    target_app: str = "Calculator",
    parameters: dict[str, Any] | None = None,
    rationale: str = "Safe bounded step.",
) -> ActionProposal:
    return ActionProposal(
        proposal_id=proposal_id or f"prop-m7-{step_number}",
        task_id=task_id,
        step_number=step_number,
        action_type=action_type,
        target_app=target_app,
        parameters=parameters or {},
        rationale=rationale,
    )


def _plan(
    *,
    plan_id: str = "plan-m7-01",
    task_id: str = "task-m7",
    steps: tuple[ActionProposal, ...] | None = None,
    summary: str = "Run two safe checks on Calculator.",
) -> ActionPlan:
    return ActionPlan(
        plan_id=plan_id,
        task_id=task_id,
        steps=steps
        or (
            _step(step_number=1, task_id=task_id, action_type=ActionType.NOOP),
            _step(
                step_number=2,
                task_id=task_id,
                action_type=ActionType.WAIT,
                parameters={"seconds": 0.1},
            ),
        ),
        summary=summary,
        created_at=FIXED_NOW,
    )


def test_action_plan_validation_utc_enforcement_and_fingerprint_sensitivity() -> None:
    # 1. Valid plan without COMPLETE and valid plan with trailing COMPLETE
    p_no_comp = _plan()
    assert len(p_no_comp.steps) == 2
    assert len(p_no_comp.plan_fingerprint()) == 64

    p_with_comp = _plan(
        steps=(
            _step(step_number=1, action_type=ActionType.NOOP),
            _step(step_number=2, action_type=ActionType.COMPLETE),
        )
    )
    assert p_with_comp.steps[-1].action_type == ActionType.COMPLETE

    # 2. Mutating summary, step rationale, or step payload MUST change plan_fingerprint()
    p_diff_summary = _plan(summary="Different user-visible summary.")
    assert p_diff_summary.plan_fingerprint() != p_no_comp.plan_fingerprint()

    p_diff_rationale = _plan(
        steps=(
            _step(step_number=1, action_type=ActionType.NOOP, rationale="Changed rationale."),
            _step(
                step_number=2,
                action_type=ActionType.WAIT,
                parameters={"seconds": 0.1},
            ),
        )
    )
    assert p_diff_rationale.plan_fingerprint() != p_no_comp.plan_fingerprint()

    p_diff_param = _plan(
        steps=(
            _step(step_number=1, action_type=ActionType.NOOP),
            _step(
                step_number=2,
                action_type=ActionType.WAIT,
                parameters={"seconds": 0.2},
            ),
        )
    )
    assert p_diff_param.plan_fingerprint() != p_no_comp.plan_fingerprint()

    # 3. Structural rejections: empty, non-sequential, duplicate IDs, task mismatch, mid-plan COMPLETE
    with pytest.raises(ValidationError):
        ActionPlan(plan_id="p", task_id="task-m7", steps=(), summary="Empty", created_at=FIXED_NOW)

    with pytest.raises(ValidationError, match="sequentially"):
        _plan(steps=(_step(step_number=2),))

    with pytest.raises(ValidationError, match="Duplicate proposal_id"):
        _plan(
            steps=(
                _step(step_number=1, proposal_id="dup"),
                _step(step_number=2, proposal_id="dup"),
            )
        )

    with pytest.raises(ValidationError, match="does not match plan task_id"):
        _plan(steps=(_step(step_number=1, task_id="other-task"),))

    with pytest.raises(ValidationError, match="only as the final step"):
        _plan(
            steps=(
                _step(step_number=1, action_type=ActionType.COMPLETE),
                _step(step_number=2, action_type=ActionType.NOOP),
            )
        )

    # 4. Naive datetime rejected on ActionPlan, BoundedPlanOptIn, PlanApprovalDecision
    naive = datetime(2027, 1, 1, 11, 30, 0)
    with pytest.raises(ValidationError, match="timezone-aware"):
        ActionPlan(
            plan_id="p-naive",
            task_id="task-m7",
            steps=(_step(step_number=1),),
            summary="Naive",
            created_at=naive,
        )

    with pytest.raises(ValidationError, match="timezone-aware"):
        BoundedPlanOptIn(
            session_id="sess-1",
            task_id="task-m7",
            explicit_level2_opt_in=True,
            max_plan_steps=3,
            authorized_by="human",
            granted_at=naive,
        )

    # 5. BoundedPlanOptIn requires literal True
    with pytest.raises(ValidationError):
        BoundedPlanOptIn(
            session_id="sess-1",
            task_id="task-m7",
            explicit_level2_opt_in=False,  # type: ignore[arg-type]
            max_plan_steps=3,
            authorized_by="human",
            granted_at=FIXED_NOW,
        )

    # 6. PlanRequest defaults visual_context=None and PlanProvider is runtime_checkable
    req = PlanRequest(
        task_id="task-m7",
        task_description="Check Calculator",
        max_plan_steps=3,
        allowed_apps=("Calculator",),
    )
    assert req.visual_context is None

    class _MockPlanProvider:
        provider_name = "mock"
        model_name = "mock-plan-model"

        def propose_plan(self, request: PlanRequest) -> PlanProposalResult:
            return PlanProposalResult(
                plan=p_no_comp,
                provider=self.provider_name,
                model_name=self.model_name,
                latency_ms=1.0,
            )

    assert isinstance(_MockPlanProvider(), PlanProvider)


def test_plan_approval_decision_expiry_and_plan_run_result_invariants() -> None:
    p = _plan()
    snap = _snap()

    # expires_at <= decided_at rejected
    with pytest.raises(ValidationError, match="strictly after decided_at"):
        PlanApprovalDecision(
            plan_id=p.plan_id,
            plan_fingerprint=p.plan_fingerprint(),
            session_id="sess-m7",
            task_id=p.task_id,
            step_count=len(p.steps),
            initial_target_snapshot=snap,
            status=ApprovalStatus.APPROVED,
            decided_at=FIXED_NOW,
            expires_at=FIXED_NOW,
        )

    dec = PlanApprovalDecision(
        plan_id=p.plan_id,
        plan_fingerprint=p.plan_fingerprint(),
        session_id="sess-m7",
        task_id=p.task_id,
        step_count=len(p.steps),
        initial_target_snapshot=snap,
        status=ApprovalStatus.APPROVED,
        decided_at=FIXED_NOW,
        expires_at=FIXED_NOW + timedelta(seconds=30),
    )
    # Closed expiry boundary: now == expires_at is expired
    assert dec.is_expired(now=FIXED_NOW + timedelta(seconds=29)) is False
    assert dec.is_expired(now=FIXED_NOW + timedelta(seconds=30)) is True

    # PlanRunResult invariants
    step_rec = LoopStepRecord(
        step_number=1,
        outcome=StepOutcomeStatus.EXECUTED_DESKTOP,
        recorded_at=FIXED_NOW,
    )
    # COMPLETED without plan_approved=True rejected
    with pytest.raises(ValidationError, match="plan_approved=True"):
        PlanRunResult(
            session_id="sess-m7",
            task_id="task-m7",
            redacted_task_description="Test",
            plan_approved=False,
            terminal_status=TaskRunStatus.COMPLETED,
            reason_code=TerminalReasonCode.TASK_COMPLETED,
            steps_planned=1,
            steps_attempted=1,
            steps_completed=1,
            step_records=(step_rec,),
            total_latency_ms=1.0,
            started_at=FIXED_NOW,
            finished_at=FIXED_NOW,
        )

    # finished_at < started_at rejected
    with pytest.raises(ValidationError, match="finished_at must be >= started_at"):
        PlanRunResult(
            session_id="sess-m7",
            task_id="task-m7",
            redacted_task_description="Test",
            terminal_status=TaskRunStatus.REJECTED,
            reason_code=TerminalReasonCode.APPROVAL_DENIED,
            total_latency_ms=1.0,
            started_at=FIXED_NOW,
            finished_at=FIXED_NOW - timedelta(seconds=1),
        )

    # len(step_records) != steps_attempted rejected
    with pytest.raises(ValidationError, match="must equal steps_attempted"):
        PlanRunResult(
            session_id="sess-m7",
            task_id="task-m7",
            redacted_task_description="Test",
            terminal_status=TaskRunStatus.ABORTED,
            reason_code=TerminalReasonCode.EMERGENCY_STOP,
            steps_planned=2,
            steps_attempted=1,
            steps_completed=0,
            step_records=(),
            total_latency_ms=1.0,
            started_at=FIXED_NOW,
            finished_at=FIXED_NOW,
        )


def test_sanitized_plan_summary_and_result_privacy_redaction() -> None:
    redactor = SensitiveDataRedactor(secrets=[LITERAL_SECRET])
    p = _plan(
        summary=f"Summary with {LITERAL_SECRET} and {PATTERN_SECRET}",
        steps=(
            _step(
                step_number=1,
                action_type=ActionType.WAIT,
                parameters={"seconds": 0.25, "note": "raw-private-value-777"},
                rationale=f"Step rationale with {LITERAL_SECRET}",
            ),
        ),
    )
    sanitized = SanitizedPlanSummary.from_plan(p, redactor)
    dumped = sanitized.model_dump_json()

    assert sanitized.plan_fingerprint_prefix == p.plan_fingerprint()[:12]
    assert p.plan_fingerprint() not in dumped
    assert LITERAL_SECRET not in dumped
    assert PATTERN_SECRET not in dumped
    assert "raw-private-value-777" not in dumped
    assert sanitized.steps[0].parameter_keys == ("note", "seconds")
    assert "[REDACTED]" in sanitized.redacted_summary

    # Direct construction rejects extra fields and applies default pattern redaction
    with pytest.raises(ValidationError):
        SanitizedPlanSummary(
            plan_id="p1",
            plan_fingerprint_prefix="1234567890ab",
            step_count=1,
            steps=sanitized.steps,
            redacted_summary="ok",
            extra_field="blocked",  # type: ignore[call-arg]
        )

    direct_res = PlanRunResult(
        session_id="sess-m7",
        task_id="task-m7",
        redacted_task_description=f"Task {PATTERN_SECRET}",
        terminal_status=TaskRunStatus.REJECTED,
        reason_code=TerminalReasonCode.POLICY_DENIED,
        reason=f"Blocked with password=topSecret123",
        total_latency_ms=2.0,
        started_at=FIXED_NOW,
        finished_at=FIXED_NOW,
    )
    assert PATTERN_SECRET not in direct_res.redacted_task_description
    assert "topSecret123" not in direct_res.reason


def test_whole_plan_validator_enforces_step_limit_policy_hard_lock_and_authorization() -> None:
    assert REAL_INPUT_ACTIONS_ENABLED is False
    settings = load_settings(env_file=None)
    stop = EmergencyStopController(session_id="sess-m7-val")
    engine = PermissionEngine(
        settings,
        task_allowed_apps=("Calculator", "Notes"),
        emergency_stop=stop,
    )
    auth = RealDesktopAuthorization(
        session_id=stop.session_id,
        task_id="task-m7",
        authorized_app="Calculator",
        authorized_bundle_id="com.apple.calculator",
        allowed_actions=(ActionType.NOOP, ActionType.WAIT),
        authorized_by="human",
        explicit_human_authorization=True,
        granted_at=FIXED_NOW,
    )
    validator = PlanValidator(
        task_id="task-m7",
        permission_engine=engine,
        authorization=auth,
        effective_max_steps=2,
    )

    # 1. Valid 2-step plan (with and without COMPLETE) passes
    assert validator.validate(_plan()).allowed is True
    assert (
        validator.validate(
            _plan(
                steps=(
                    _step(step_number=1, action_type=ActionType.NOOP),
                    _step(step_number=2, action_type=ActionType.COMPLETE),
                )
            )
        ).allowed
        is True
    )

    # 2. Oversized plan (3 > 2, including trailing COMPLETE) -> PLAN_STEP_LIMIT_EXCEEDED
    oversized = _plan(
        steps=(
            _step(step_number=1, action_type=ActionType.NOOP),
            _step(step_number=2, action_type=ActionType.WAIT, parameters={"seconds": 0.1}),
            _step(step_number=3, action_type=ActionType.COMPLETE),
        )
    )
    res_over = validator.validate(oversized)
    assert res_over.allowed is False
    assert res_over.reason_code == TerminalReasonCode.PLAN_STEP_LIMIT_EXCEEDED

    # 3. Any disallowed/sensitive app or credential rationale in step 2 rejects whole plan
    res_sens = validator.validate(
        _plan(
            steps=(
                _step(step_number=1, action_type=ActionType.NOOP),
                _step(step_number=2, action_type=ActionType.NOOP, target_app="Terminal"),
            )
        )
    )
    assert res_sens.allowed is False
    assert res_sens.reason_code == TerminalReasonCode.POLICY_DENIED
    assert res_sens.failed_step_number == 2

    res_cred = validator.validate(
        _plan(
            steps=(
                _step(step_number=1, action_type=ActionType.NOOP, rationale="Enter password now"),
            )
        )
    )
    assert res_cred.allowed is False
    assert res_cred.reason_code == TerminalReasonCode.POLICY_DENIED

    # 4. CLICK / TYPE_TEXT hard-disabled -> ACTION_HARD_DISABLED
    for bad_action in (ActionType.CLICK, ActionType.TYPE_TEXT):
        res_hard = validator.validate(
            _plan(steps=(_step(step_number=1, action_type=bad_action),))
        )
        assert res_hard.allowed is False
        assert res_hard.reason_code == TerminalReasonCode.ACTION_HARD_DISABLED

    # 5. Desktop action outside RealDesktopAuthorization -> AUTHORIZATION_MISMATCH
    res_app_mis = validator.validate(
        _plan(steps=(_step(step_number=1, action_type=ActionType.NOOP, target_app="Notes"),))
    )
    assert res_app_mis.allowed is False
    assert res_app_mis.reason_code == TerminalReasonCode.AUTHORIZATION_MISMATCH

    res_act_mis = validator.validate(
        _plan(steps=(_step(step_number=1, action_type=ActionType.FOCUS_APP),))
    )
    assert res_act_mis.allowed is False
    assert res_act_mis.reason_code == TerminalReasonCode.AUTHORIZATION_MISMATCH


def test_terminal_plan_approval_and_atomic_concurrent_ledger_consumption() -> None:
    settings = load_settings(env_file=None)
    stop = EmergencyStopController(session_id="sess-m7-approve")
    redactor = SensitiveDataRedactor(secrets=[LITERAL_SECRET])
    engine = PermissionEngine(settings, task_allowed_apps=("Calculator",), emergency_stop=stop)
    auth = RealDesktopAuthorization(
        session_id=stop.session_id,
        task_id="task-m7",
        authorized_app="Calculator",
        authorized_bundle_id="com.apple.calculator",
        allowed_actions=(ActionType.NOOP, ActionType.WAIT),
        authorized_by="human",
        explicit_human_authorization=True,
        granted_at=FIXED_NOW,
    )
    validator = PlanValidator(
        task_id="task-m7",
        permission_engine=engine,
        authorization=auth,
        effective_max_steps=3,
    )
    plan = _plan(summary=f"Inspect Calculator {LITERAL_SECRET}")
    validation = validator.validate(plan)
    assert validation.allowed is True
    snap = _snap(window_title=f"Calc {LITERAL_SECRET}")

    # 1. 'y' is insufficient for Level 2 bounded plan; requires explicit 'yes'
    gate_y = TerminalApprovalGate(
        settings,
        emergency_stop=stop,
        redactor=redactor,
        input_fn=lambda _: "y",
        output_fn=lambda _: None,
        clock=lambda: FIXED_NOW,
    )
    denied = gate_y.request_plan_approval(plan, validation, initial_target_snapshot=snap)
    assert denied.is_approved is False
    assert denied.status == ApprovalStatus.DENIED

    # 2. Explicit 'yes' approves, attaches full snapshot & fingerprint, and redacts display
    printed: list[str] = []
    gate_yes = TerminalApprovalGate(
        settings,
        emergency_stop=stop,
        redactor=redactor,
        input_fn=lambda _: "yes",
        output_fn=printed.append,
        clock=lambda: FIXED_NOW,
    )
    approved = gate_yes.request_plan_approval(plan, validation, initial_target_snapshot=snap)
    assert approved.is_approved is True
    assert approved.plan_id == plan.plan_id
    assert approved.plan_fingerprint == plan.plan_fingerprint()
    assert approved.initial_target_snapshot == snap
    rendered = "\n".join(printed)
    assert LITERAL_SECRET not in rendered
    assert FULL_HASH not in rendered
    assert FULL_HASH[:12] in rendered
    assert plan.plan_fingerprint()[:12] in rendered

    # 3. Concurrent atomic plan consumption: two threads race try_consume_plan -> exactly 1 wins
    ledger = get_session_approval_ledger(stop.session_id)
    barrier = threading.Barrier(2)
    outcomes: list[bool] = []
    out_lock = threading.Lock()

    def _race() -> None:
        barrier.wait(timeout=2.0)
        won = ledger.try_consume_plan(approved)
        with out_lock:
            outcomes.append(won)

    t1 = threading.Thread(target=_race, daemon=True)
    t2 = threading.Thread(target=_race, daemon=True)
    t1.start()
    t2.start()
    t1.join(timeout=2.0)
    t2.join(timeout=2.0)

    assert sorted(outcomes) == [False, True]
    # Replay on a different session ledger is also blocked process-wide
    other_ledger = get_session_approval_ledger("sess-m7-other")
    assert other_ledger.try_consume_plan(approved) is False


def test_focus_app_populates_verified_destination_on_desktop_execution_result() -> None:
    settings = load_settings(env_file=None)
    stop = EmergencyStopController(session_id="sess-m7-focus-dest")
    dest_identity = AppIdentity(
        app_name="Calculator",
        bundle_id="com.apple.calculator",
        pid=5555,
        window_id="win-5555",
        window_title="Calculator",
    )
    snap = _snap()

    class _Verifier:
        def observe_target_state(self) -> TargetStateSnapshot:
            return snap

        def observe_frontmost_app(self) -> AppIdentity:
            return dest_identity

    executor = MacOSDesktopExecutor(
        settings=settings,
        emergency_stop=stop,
        target_verifier=_Verifier(),
        app_activator=lambda _app, _t: None,
        clock=lambda: FIXED_NOW,
    )
    auth = RealDesktopAuthorization(
        session_id=stop.session_id,
        task_id="task-m7",
        authorized_app="Calculator",
        authorized_bundle_id="com.apple.calculator",
        allowed_actions=(ActionType.FOCUS_APP, ActionType.NOOP),
        authorized_by="human",
        explicit_human_authorization=True,
        granted_at=FIXED_NOW,
    )

    # FOCUS_APP populates verified_destination with exact AppIdentity
    focus_prop = _step(step_number=1, proposal_id="p-focus-1", action_type=ActionType.FOCUS_APP)
    focus_dec = ApprovalDecision(
        proposal_id=focus_prop.proposal_id,
        proposal_fingerprint=focus_prop.payload_fingerprint(),
        status=ApprovalStatus.APPROVED,
        decided_at=FIXED_NOW,
        task_id=focus_prop.task_id,
        session_id=stop.session_id,
        step_number=1,
        expires_at=FIXED_NOW + timedelta(seconds=60),
        target_snapshot=snap,
    )
    focus_res = executor.execute_approved(
        focus_prop, focus_dec, authorization=auth, now=FIXED_NOW
    )
    assert focus_res.status == DesktopExecutionStatus.EXECUTED
    assert focus_res.verified_destination == dest_identity

    # NOOP leaves verified_destination=None (backwards-compatible)
    noop_prop = _step(step_number=2, proposal_id="p-noop-2", action_type=ActionType.NOOP)
    noop_dec = ApprovalDecision(
        proposal_id=noop_prop.proposal_id,
        proposal_fingerprint=noop_prop.payload_fingerprint(),
        status=ApprovalStatus.APPROVED,
        decided_at=FIXED_NOW,
        task_id=noop_prop.task_id,
        session_id=stop.session_id,
        step_number=2,
        expires_at=FIXED_NOW + timedelta(seconds=60),
        target_snapshot=snap,
    )
    noop_res = executor.execute_approved(noop_prop, noop_dec, authorization=auth, now=FIXED_NOW)
    assert noop_res.status == DesktopExecutionStatus.EXECUTED
    assert noop_res.verified_destination is None


def test_strict_opt_in_and_plan_request_integer_and_boolean_edge_cases() -> None:
    for bad_steps in (True, False, "3", 1.5, 0, 101):
        with pytest.raises(ValidationError):
            BoundedPlanOptIn(
                session_id="sess-strict",
                task_id="task-m7",
                explicit_level2_opt_in=True,
                max_plan_steps=bad_steps,  # type: ignore[arg-type]
                authorized_by="human",
                granted_at=FIXED_NOW,
            )
        with pytest.raises(ValidationError):
            PlanRequest(
                task_id="task-m7",
                task_description="Strict step test",
                max_plan_steps=bad_steps,  # type: ignore[arg-type]
                allowed_apps=("Calculator",),
            )

    for bad_opt_in in (1, False, "true"):
        with pytest.raises(ValidationError):
            BoundedPlanOptIn(
                session_id="sess-strict",
                task_id="task-m7",
                explicit_level2_opt_in=bad_opt_in,  # type: ignore[arg-type]
                max_plan_steps=3,
                authorized_by="human",
                granted_at=FIXED_NOW,
            )


def test_plan_ledger_rejects_non_plan_approval_decision_objects() -> None:
    ledger = get_session_approval_ledger("sess-m7-ledger-type")

    class _SpoofedPlanDecision:
        plan_id = "plan-spoof"
        plan_fingerprint = "a" * 64

        def binding_key(self) -> tuple[str, str, str, str]:
            return ("sess-m7-ledger-type", "task-m7", self.plan_id, self.plan_fingerprint)

    for bad_obj in (_SpoofedPlanDecision(), {"plan_id": "x"}, None, "not-a-decision"):
        with pytest.raises(TypeError, match="PlanApprovalDecision"):
            ledger.try_consume_plan(bad_obj)
        with pytest.raises(TypeError, match="PlanApprovalDecision"):
            ledger.invalidate_plan(bad_obj)


def test_plan_approval_timeout_emergency_stop_policy_denial_and_aborted_focus_destination() -> None:
    settings = load_settings(env_file=None)
    stop = EmergencyStopController(session_id="sess-m7-gate-edge")
    engine = PermissionEngine(settings, task_allowed_apps=("Calculator",), emergency_stop=stop)
    auth = RealDesktopAuthorization(
        session_id=stop.session_id,
        task_id="task-m7",
        authorized_app="Calculator",
        authorized_bundle_id="com.apple.calculator",
        allowed_actions=(ActionType.NOOP, ActionType.WAIT, ActionType.FOCUS_APP),
        authorized_by="human",
        explicit_human_authorization=True,
        granted_at=FIXED_NOW,
    )
    validator = PlanValidator(
        task_id="task-m7",
        permission_engine=engine,
        authorization=auth,
        effective_max_steps=3,
    )
    plan = _plan()
    snap = _snap()

    # 1. Policy validation denial blocks before prompting
    disallowed_plan = _plan(
        steps=(_step(step_number=1, action_type=ActionType.NOOP, target_app="Terminal"),)
    )
    bad_val = validator.validate(disallowed_plan)
    assert bad_val.allowed is False
    prompt_called = False

    def _never_prompt(_p: str) -> str:
        nonlocal prompt_called
        prompt_called = True
        return "yes"

    gate_pol = TerminalApprovalGate(
        settings,
        emergency_stop=stop,
        input_fn=_never_prompt,
        output_fn=lambda _: None,
        clock=lambda: FIXED_NOW,
    )
    pol_dec = gate_pol.request_plan_approval(
        disallowed_plan, bad_val, initial_target_snapshot=snap
    )
    assert pol_dec.status == ApprovalStatus.DENIED
    assert prompt_called is False

    # 2. Approval timeout returns EXPIRED
    good_val = validator.validate(plan)
    assert good_val.allowed is True
    block_evt = threading.Event()
    gate_to = TerminalApprovalGate(
        settings,
        emergency_stop=stop,
        input_fn=lambda _: (block_evt.wait(timeout=1.0), "yes")[1],
        output_fn=lambda _: None,
        clock=lambda: FIXED_NOW,
        timeout_seconds=0.03,
        poll_interval_seconds=0.005,
    )
    try:
        to_dec = gate_to.request_plan_approval(plan, good_val, initial_target_snapshot=snap)
        assert to_dec.status == ApprovalStatus.EXPIRED
        assert to_dec.is_approved is False
    finally:
        block_evt.set()

    # 3. Emergency stop latched denies plan approval immediately
    stop.trigger("stop before plan approval")
    stop_dec = gate_pol.request_plan_approval(plan, good_val, initial_target_snapshot=snap)
    assert stop_dec.status == ApprovalStatus.DENIED
    assert "Emergency stop" in stop_dec.reason

    # 4. Aborted FOCUS_APP leaves verified_destination=None
    stop_focus = EmergencyStopController(session_id="sess-m7-focus-abort")
    wrong_dest = AppIdentity(
        app_name="Notes",
        bundle_id="com.apple.Notes",
        pid=9999,
        window_id="win-9999",
        window_title="Notes",
    )

    class _WrongDestVerifier:
        def observe_target_state(self) -> TargetStateSnapshot:
            return snap

        def observe_frontmost_app(self) -> AppIdentity:
            return wrong_dest

    auth_abort = RealDesktopAuthorization(
        session_id=stop_focus.session_id,
        task_id="task-m7",
        authorized_app="Calculator",
        authorized_bundle_id="com.apple.calculator",
        allowed_actions=(ActionType.FOCUS_APP,),
        authorized_by="human",
        explicit_human_authorization=True,
        granted_at=FIXED_NOW,
    )
    executor = MacOSDesktopExecutor(
        settings=settings,
        emergency_stop=stop_focus,
        target_verifier=_WrongDestVerifier(),
        app_activator=lambda _app, _t: None,
        clock=lambda: FIXED_NOW,
    )
    focus_prop = _step(step_number=1, proposal_id="p-focus-abort", action_type=ActionType.FOCUS_APP)
    focus_dec = ApprovalDecision(
        proposal_id=focus_prop.proposal_id,
        proposal_fingerprint=focus_prop.payload_fingerprint(),
        status=ApprovalStatus.APPROVED,
        decided_at=FIXED_NOW,
        task_id=focus_prop.task_id,
        session_id=stop_focus.session_id,
        step_number=1,
        expires_at=FIXED_NOW + timedelta(seconds=60),
        target_snapshot=snap,
    )
    abort_res = executor.execute_approved(
        focus_prop, focus_dec, authorization=auth_abort, now=FIXED_NOW
    )
    assert abort_res.status == DesktopExecutionStatus.ABORTED_UNEXPECTED_FOCUS
    assert abort_res.verified_destination is None
