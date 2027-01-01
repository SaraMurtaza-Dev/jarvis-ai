"""Deterministic, fully mocked integration tests for Milestone 7 Phase 3 BoundedPlanOrchestrator."""

from __future__ import annotations

import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from jarvis import (
    MAX_OUTSTANDING_MODEL_WORKERS,
    REAL_INPUT_ACTIONS_ENABLED,
    ActionPlan,
    ActionProposal,
    ActionType,
    AppIdentity,
    BoundedPlanOptIn,
    BoundedPlanOrchestrator,
    DesktopAuthorizationError,
    EmergencyStopController,
    ExecutionLimiter,
    ExecutionLoopOrchestrator,
    LocalScreenConsentError,
    MacOSDesktopExecutor,
    ModelProposalResult,
    ModelProviderError,
    PermissionEngine,
    PlanApprovalDecision,
    PlanProposalResult,
    PlanRequest,
    ProposalRequest,
    RealDesktopAuthorization,
    SensitiveDataRedactor,
    TargetStateSnapshot,
    TargetVerificationError,
    TaskRunStatus,
    TerminalApprovalGate,
    TerminalReasonCode,
    TokenUsage,
    get_outstanding_model_workers,
    get_session_approval_ledger,
    load_settings,
)

BASE_TIME = datetime(2027, 1, 1, 12, 30, 0, tzinfo=UTC)
HASH_A = "111122223333444455556666777788889999aaaabbbbccccddddeeeeffff0001"
HASH_B = "ffffeeeeddddccccbbbbaaaa9999888877776666555544443333222211110002"
HASH_C = "aaaa1111bbbb2222cccc3333dddd4444eeee5555ffff66667777888899990003"
LITERAL_SECRET = "my-m7-unpatterned-literal-secret-777"


class _MutableClock:
    def __init__(self, start: datetime = BASE_TIME) -> None:
        self.current = start

    def __call__(self) -> datetime:
        return self.current

    def advance(self, seconds: float) -> None:
        self.current = self.current + timedelta(seconds=seconds)


class _FakeMonotonic:
    def __init__(self, step: float = 0.005) -> None:
        self.value = 200.0
        self.step = step

    def __call__(self) -> float:
        self.value += self.step
        return self.value


def _snap(
    *,
    app_name: str = "Calculator",
    bundle_id: str = "com.apple.calculator",
    pid: int = 4200,
    window_id: str = "win-4200",
    window_title: str = "Calculator",
    screen_hash: str = HASH_A,
) -> TargetStateSnapshot:
    return TargetStateSnapshot(
        app_name=app_name,
        bundle_id=bundle_id,
        pid=pid,
        window_id=window_id,
        window_title=window_title,
        screen_state_hash=screen_hash,
        captured_at=BASE_TIME,
    )


def _step(
    *,
    step_number: int = 1,
    proposal_id: str | None = None,
    task_id: str = "task-m7",
    action_type: ActionType = ActionType.NOOP,
    target_app: str = "Calculator",
    parameters: dict[str, Any] | None = None,
    rationale: str = "Safe bounded plan step.",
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
    summary: str = "Execute bounded Calculator plan.",
) -> ActionPlan:
    return ActionPlan(
        plan_id=plan_id,
        task_id=task_id,
        steps=steps
        or (
            _step(step_number=1, proposal_id=f"{plan_id}-s1", task_id=task_id, action_type=ActionType.NOOP),
            _step(
                step_number=2,
                proposal_id=f"{plan_id}-s2",
                task_id=task_id,
                action_type=ActionType.WAIT,
                parameters={"seconds": 0.1},
            ),
        ),
        summary=summary,
        created_at=BASE_TIME,
    )


class _ScriptedVerifier:
    def __init__(
        self,
        items: list[TargetStateSnapshot | Exception | Callable[[], TargetStateSnapshot]],
        *,
        frontmost: AppIdentity | None = None,
    ) -> None:
        self._items = list(items)
        self._frontmost = frontmost or AppIdentity(
            app_name="Calculator",
            bundle_id="com.apple.calculator",
            pid=4200,
            window_id="win-4200",
            window_title="Calculator",
        )
        self.observe_calls = 0

    def observe_target_state(self) -> TargetStateSnapshot:
        self.observe_calls += 1
        item = self._items.pop(0) if len(self._items) > 1 else self._items[0]
        if isinstance(item, Exception):
            raise item
        if callable(item):
            return item()
        return item

    def observe_frontmost_app(self) -> AppIdentity:
        return self._frontmost


class _ScriptedPlanProvider:
    def __init__(
        self,
        outcomes: list[
            PlanProposalResult | Exception | Callable[[PlanRequest], PlanProposalResult]
        ],
        *,
        declared_max_retries: int | None = 0,
    ) -> None:
        self._outcomes = list(outcomes)
        self.requests: list[PlanRequest] = []
        if declared_max_retries is not None:
            self.max_retries = declared_max_retries

    @property
    def provider_name(self) -> str:
        return "mock-plan-provider"

    @property
    def model_name(self) -> str:
        return "mock-plan-model"

    def propose_plan(self, request: PlanRequest) -> PlanProposalResult:
        self.requests.append(request)
        item = self._outcomes.pop(0) if len(self._outcomes) > 1 else self._outcomes[0]
        if isinstance(item, Exception):
            raise item
        if callable(item):
            return item(request)
        return item


def _plan_result(
    plan: ActionPlan,
    *,
    prompt_tokens: int = 120,
    completion_tokens: int = 40,
) -> PlanProposalResult:
    return PlanProposalResult(
        plan=plan,
        provider="mock-plan-provider",
        model_name="mock-plan-model",
        latency_ms=15.0,
        usage=TokenUsage(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=prompt_tokens + completion_tokens,
        ),
    )


def _build_plan_harness(
    *,
    session_id: str,
    task_id: str = "task-m7",
    task_description: str = "Run bounded Calculator plan.",
    verifier_items: list[Any] | None = None,
    frontmost: AppIdentity | None = None,
    provider_outcomes: list[Any] | None = None,
    declared_max_retries: int | None = 0,
    approval_answer: str = "yes",
    allowed_apps: tuple[str, ...] = ("Calculator",),
    authorized_app: str = "Calculator",
    allowed_actions: tuple[ActionType, ...] = (
        ActionType.NOOP,
        ActionType.WAIT,
        ActionType.FOCUS_APP,
    ),
    max_plan_steps: int = 5,
    max_steps: int | None = None,
    max_model_retries: int = 0,
    settings_overrides: dict[str, Any] | None = None,
    clock: _MutableClock | None = None,
    monotonic_clock: Callable[[], float] | None = None,
    thread_factory: Callable[..., threading.Thread] = threading.Thread,
) -> dict[str, Any]:
    clk = clock or _MutableClock()
    mono = monotonic_clock or _FakeMonotonic()
    settings = load_settings(env_file=None, **(settings_overrides or {}))
    stop = EmergencyStopController(session_id=session_id, authorized_by="human-operator", clock=clk)
    redactor = SensitiveDataRedactor.from_settings(settings)
    engine = PermissionEngine(settings, task_allowed_apps=allowed_apps, emergency_stop=stop)
    gate = TerminalApprovalGate(
        settings,
        emergency_stop=stop,
        redactor=redactor,
        input_fn=lambda _: approval_answer,
        output_fn=lambda _: None,
        clock=clk,
    )
    verifier = _ScriptedVerifier(verifier_items or [_snap()], frontmost=frontmost)
    default_plan = _plan(plan_id=f"plan-{session_id}", task_id=task_id)
    provider = _ScriptedPlanProvider(
        provider_outcomes or [_plan_result(default_plan)],
        declared_max_retries=declared_max_retries,
    )
    executor = MacOSDesktopExecutor(
        settings=settings,
        emergency_stop=stop,
        target_verifier=verifier,
        redactor=redactor,
        app_activator=lambda _app, _t: None,
        sleep_fn=lambda _s: None,
        clock=clk,
    )
    auth = RealDesktopAuthorization(
        session_id=session_id,
        task_id=task_id,
        authorized_app=authorized_app,
        authorized_bundle_id="com.apple.calculator",
        allowed_actions=allowed_actions,
        authorized_by="human-operator",
        explicit_human_authorization=True,
        granted_at=clk(),
    )
    opt_in = BoundedPlanOptIn(
        session_id=session_id,
        task_id=task_id,
        explicit_level2_opt_in=True,
        max_plan_steps=max_plan_steps,
        authorized_by="human-operator",
        granted_at=clk(),
    )
    limiter = ExecutionLimiter.from_settings(settings, clock=clk)
    orch = BoundedPlanOrchestrator(
        task_id=task_id,
        task_description=task_description,
        settings=settings,
        opt_in=opt_in,
        emergency_stop=stop,
        target_verifier=verifier,
        plan_provider=provider,
        permission_engine=engine,
        approval_gate=gate,
        desktop_executor=executor,
        authorization=auth,
        limiter=limiter,
        redactor=redactor,
        max_steps=max_steps,
        max_model_retries=max_model_retries,
        clock=clk,
        monotonic_clock=mono,
        thread_factory=thread_factory,
    )
    return {
        "orch": orch,
        "stop": stop,
        "verifier": verifier,
        "provider": provider,
        "executor": executor,
        "engine": engine,
        "gate": gate,
        "limiter": limiter,
        "clock": clk,
        "settings": settings,
        "auth": auth,
        "opt_in": opt_in,
    }


def test_successful_bounded_plan_without_complete_and_with_trailing_complete() -> None:
    assert REAL_INPUT_ACTIONS_ENABLED is False

    # 1. Plan WITHOUT trailing COMPLETE: [NOOP, WAIT] -> COMPLETED / TASK_COMPLETED
    h_no_comp = _build_plan_harness(
        session_id="sess-m7r-nocomp",
        # 1 initial OBSERVE + 3 for NOOP + 3 for WAIT = 7 observations
        verifier_items=[_snap()] * 7,
    )
    res_nc = h_no_comp["orch"].run()
    assert res_nc.terminal_status == TaskRunStatus.COMPLETED
    assert res_nc.reason_code == TerminalReasonCode.TASK_COMPLETED
    assert res_nc.autonomy_level == 2
    assert res_nc.plan_approved is True
    assert res_nc.steps_planned == 2
    assert res_nc.steps_attempted == 2
    assert res_nc.steps_completed == 2
    assert res_nc.total_prompt_tokens == 120
    assert res_nc.total_completion_tokens == 40
    assert res_nc.total_tokens == 160
    assert h_no_comp["verifier"].observe_calls == 7
    assert len(h_no_comp["executor"].execution_history) == 2
    assert all(req.visual_context is None for req in h_no_comp["provider"].requests)

    # 2. Plan WITH trailing COMPLETE: [NOOP, COMPLETE] -> COMPLETE counts toward budget, 0 executor calls
    plan_comp = _plan(
        plan_id="plan-m7r-comp",
        steps=(
            _step(step_number=1, proposal_id="p-comp-s1", action_type=ActionType.NOOP),
            _step(step_number=2, proposal_id="p-comp-s2", action_type=ActionType.COMPLETE),
        ),
    )
    h_comp = _build_plan_harness(
        session_id="sess-m7r-comp",
        # 1 initial OBSERVE + 3 for NOOP + 2 for COMPLETE = 6 observations
        verifier_items=[_snap()] * 6,
        provider_outcomes=[_plan_result(plan_comp)],
    )
    res_c = h_comp["orch"].run()
    assert res_c.terminal_status == TaskRunStatus.COMPLETED
    assert res_c.reason_code == TerminalReasonCode.TASK_COMPLETED
    assert res_c.steps_planned == 2
    assert res_c.steps_attempted == 2
    assert res_c.steps_completed == 2
    assert h_comp["verifier"].observe_calls == 6
    assert len(h_comp["executor"].execution_history) == 1
    assert h_comp["executor"].execution_history[0].action_type == ActionType.NOOP


def test_missing_opt_in_denied_approval_and_changed_plan_after_approval_fail_closed() -> None:
    # 1. Invalid opt-in rejected at constructor with DesktopAuthorizationError
    h_base = _build_plan_harness(session_id="sess-m7r-optin-bad")
    with pytest.raises(DesktopAuthorizationError, match="BoundedPlanOptIn"):
        BoundedPlanOrchestrator(
            task_id="task-m7",
            task_description="Test",
            settings=h_base["settings"],
            opt_in=None,  # type: ignore[arg-type]
            emergency_stop=h_base["stop"],
            target_verifier=h_base["verifier"],
            plan_provider=h_base["provider"],
            permission_engine=h_base["engine"],
            approval_gate=h_base["gate"],
            desktop_executor=h_base["executor"],
            authorization=h_base["auth"],
        )

    # 2. Denied plan approval ('y' is insufficient; requires explicit 'yes')
    h_deny = _build_plan_harness(session_id="sess-m7r-deny", approval_answer="y")
    res_deny = h_deny["orch"].run()
    assert res_deny.terminal_status == TaskRunStatus.REJECTED
    assert res_deny.reason_code == TerminalReasonCode.APPROVAL_DENIED
    assert res_deny.plan_approved is False
    assert res_deny.steps_attempted == 0
    assert len(h_deny["executor"].execution_history) == 0

    # 3. Tampered plan summary / fingerprint after approval -> ABORTED / APPROVAL_REPLAY_BLOCKED
    h_tamper = _build_plan_harness(session_id="sess-m7r-tamper")
    orig_req = h_tamper["gate"].request_plan_approval

    def _tampered_approval(plan: ActionPlan, validation: Any, **kwargs: Any) -> PlanApprovalDecision:
        dec = orig_req(plan, validation, **kwargs)
        # Return approval bound to a mutated summary fingerprint
        mutated = _plan(plan_id=plan.plan_id, summary="Mutated summary after approval")
        return dec.model_copy(update={"plan_fingerprint": mutated.plan_fingerprint()})

    h_tamper["gate"].request_plan_approval = _tampered_approval  # type: ignore[method-assign]
    res_tamper = h_tamper["orch"].run()
    assert res_tamper.terminal_status == TaskRunStatus.ABORTED
    assert res_tamper.reason_code == TerminalReasonCode.APPROVAL_REPLAY_BLOCKED
    assert len(h_tamper["executor"].execution_history) == 0


def test_approval_replay_prevention_and_no_partial_resumption_after_interruption() -> None:
    plan = _plan(plan_id="plan-m7r-noresume")
    # Step 1 fails with target drift inside executor -> plan consumed & invalidated permanently
    h1 = _build_plan_harness(
        session_id="sess-m7r-noresume",
        verifier_items=[_snap(screen_hash=HASH_A), _snap(screen_hash=HASH_A), _snap(screen_hash=HASH_B)],
        provider_outcomes=[_plan_result(plan)],
    )
    res1 = h1["orch"].run()
    assert res1.terminal_status == TaskRunStatus.ABORTED
    assert res1.reason_code == TerminalReasonCode.TARGET_STATE_CHANGED
    assert res1.plan_approved is True
    assert res1.steps_attempted == 1
    assert res1.steps_completed == 0
    # Never retried or replanned
    assert len(h1["provider"].requests) == 1

    # Attempting to run the same plan_id + fingerprint again is blocked by process-wide ledger
    h2 = _build_plan_harness(
        session_id="sess-m7r-noresume-2",
        verifier_items=[_snap(screen_hash=HASH_A)] * 7,
        provider_outcomes=[_plan_result(plan)],
    )
    res2 = h2["orch"].run()
    assert res2.terminal_status == TaskRunStatus.ABORTED
    assert res2.reason_code == TerminalReasonCode.APPROVAL_REPLAY_BLOCKED
    assert res2.steps_attempted == 0
    assert len(h2["executor"].execution_history) == 0


def test_expiry_before_execution_and_mid_plan_before_step2_act() -> None:
    # 1. Approval expires before Step 1
    clk1 = _MutableClock()
    h1 = _build_plan_harness(session_id="sess-m7r-exp1", clock=clk1)
    orig1 = h1["gate"].request_plan_approval

    def _exp_before_step1(*args: Any, **kwargs: Any) -> PlanApprovalDecision:
        dec = orig1(*args, **kwargs)
        clk1.advance(120)
        return dec

    h1["gate"].request_plan_approval = _exp_before_step1  # type: ignore[method-assign]
    res1 = h1["orch"].run()
    assert res1.terminal_status == TaskRunStatus.REJECTED
    assert res1.reason_code == TerminalReasonCode.APPROVAL_EXPIRED
    assert res1.steps_attempted == 0

    # 2. Approval valid for Step 1, expires during Step 2 OBSERVE (immediately before Step 2 ACT)
    clk2 = _MutableClock()
    obs_count = 0

    def _advance_on_step2_observe() -> TargetStateSnapshot:
        nonlocal obs_count
        obs_count += 1
        if obs_count == 5:  # 1 initial + 3 Step 1 + 1 Step 2 OBSERVE
            clk2.advance(120)
        return _snap()

    h2 = _build_plan_harness(
        session_id="sess-m7r-exp2",
        clock=clk2,
        verifier_items=[_advance_on_step2_observe],
    )
    res2 = h2["orch"].run()
    assert res2.terminal_status == TaskRunStatus.REJECTED
    assert res2.reason_code == TerminalReasonCode.APPROVAL_EXPIRED
    assert res2.steps_attempted == 2
    assert res2.steps_completed == 1
    assert len(h2["executor"].execution_history) == 1  # Step 2 never executed


def test_focus_app_verified_destination_unauthorized_window_and_process_restart() -> None:
    dest_ok = AppIdentity(
        app_name="Calculator",
        bundle_id="com.apple.calculator",
        pid=5555,
        window_id="win-5555",
        window_title="Calculator",
    )
    snap_src = _snap(app_name="Finder", bundle_id="com.apple.finder", pid=1111, window_id="win-1111", screen_hash=HASH_A)
    snap_dest = _snap(app_name="Calculator", bundle_id="com.apple.calculator", pid=5555, window_id="win-5555", screen_hash=HASH_B)

    focus_plan = _plan(
        plan_id="plan-m7r-focus-ok",
        steps=(
            _step(step_number=1, proposal_id="pf-s1", action_type=ActionType.FOCUS_APP),
            _step(step_number=2, proposal_id="pf-s2", action_type=ActionType.NOOP),
        ),
    )

    # 1. Valid FOCUS_APP -> NOOP: verified_destination matches VERIFY (app, bundle, pid, window_id)
    h_ok = _build_plan_harness(
        session_id="sess-m7r-focus-ok",
        frontmost=dest_ok,
        verifier_items=[
            snap_src,  # initial OBSERVE
            snap_src,  # Step 1 OBSERVE
            snap_src,  # Step 1 executor pre-ACT revalidation
            snap_dest,  # Step 1 VERIFY (matches dest_ok!)
            snap_dest,  # Step 2 OBSERVE (matches Step 1 VERIFY!)
            snap_dest,  # Step 2 executor pre-ACT revalidation
            snap_dest,  # Step 2 VERIFY
        ],
        provider_outcomes=[_plan_result(focus_plan)],
    )
    res_ok = h_ok["orch"].run()
    assert res_ok.terminal_status == TaskRunStatus.COMPLETED
    assert res_ok.steps_completed == 2

    # 2. Unauthorized window (different window_id) appears during post-FOCUS_APP VERIFY -> ABORTED
    snap_wrong_win = _snap(
        app_name="Calculator",
        bundle_id="com.apple.calculator",
        pid=5555,
        window_id="win-9999",
        screen_hash=HASH_C,
    )
    badwin_plan = _plan(
        plan_id="plan-m7r-focus-badwin",
        steps=(
            _step(step_number=1, proposal_id="pf-badwin-s1", action_type=ActionType.FOCUS_APP),
            _step(step_number=2, proposal_id="pf-badwin-s2", action_type=ActionType.NOOP),
        ),
    )
    h_wrong_win = _build_plan_harness(
        session_id="sess-m7r-focus-badwin",
        frontmost=dest_ok,
        verifier_items=[snap_src, snap_src, snap_src, snap_wrong_win],
        provider_outcomes=[_plan_result(badwin_plan)],
    )
    res_ww = h_wrong_win["orch"].run()
    assert res_ww.terminal_status == TaskRunStatus.ABORTED
    assert res_ww.reason_code == TerminalReasonCode.TARGET_STATE_CHANGED
    assert res_ww.steps_completed == 0

    # 3. Process restart (different PID) during post-FOCUS_APP VERIFY -> ABORTED
    snap_restarted = _snap(
        app_name="Calculator",
        bundle_id="com.apple.calculator",
        pid=7777,
        window_id="win-5555",
        screen_hash=HASH_B,
    )
    restart_plan = _plan(
        plan_id="plan-m7r-focus-restart",
        steps=(
            _step(step_number=1, proposal_id="pf-restart-s1", action_type=ActionType.FOCUS_APP),
            _step(step_number=2, proposal_id="pf-restart-s2", action_type=ActionType.NOOP),
        ),
    )
    h_restart = _build_plan_harness(
        session_id="sess-m7r-focus-restart",
        frontmost=dest_ok,
        verifier_items=[snap_src, snap_src, snap_src, snap_restarted],
        provider_outcomes=[_plan_result(restart_plan)],
    )
    res_rs = h_restart["orch"].run()
    assert res_rs.terminal_status == TaskRunStatus.ABORTED
    assert res_rs.reason_code == TerminalReasonCode.TARGET_STATE_CHANGED


def test_shared_worker_cap_across_level1_and_level2_and_emergency_stop() -> None:
    assert get_outstanding_model_workers() == 0
    release_all = threading.Event()
    both_started = threading.Event()
    started = 0
    lock = threading.Lock()

    def _hold_l1(_req: ProposalRequest) -> ModelProposalResult:
        nonlocal started
        with lock:
            started += 1
            if started >= MAX_OUTSTANDING_MODEL_WORKERS:
                both_started.set()
        release_all.wait(timeout=3.0)
        return ModelProposalResult(
            proposal=_step(step_number=1, proposal_id="p-l1-hold"),
            provider="mock",
            model_name="mock",
            latency_ms=1.0,
        )

    class _L1Provider:
        provider_name = "mock"
        model_name = "mock"
        max_retries = 0

        def propose_action(self, request: ProposalRequest) -> ModelProposalResult:
            return _hold_l1(request)

    l1_threads: list[threading.Thread] = []
    settings = load_settings(env_file=None)
    for idx in range(MAX_OUTSTANDING_MODEL_WORKERS):
        s_id = f"sess-l1-share-{idx}"
        t_id = f"task-l1-share-{idx}"
        stop = EmergencyStopController(session_id=s_id)
        v = _ScriptedVerifier([_snap()])
        orch_l1 = ExecutionLoopOrchestrator(
            task_id=t_id,
            task_description="Hold worker",
            settings=settings,
            emergency_stop=stop,
            target_verifier=v,
            model_provider=_L1Provider(),
            permission_engine=PermissionEngine(settings, task_allowed_apps=("Calculator",), emergency_stop=stop),
            approval_gate=TerminalApprovalGate(settings, emergency_stop=stop, input_fn=lambda _: "y"),
            desktop_executor=MacOSDesktopExecutor(settings=settings, emergency_stop=stop, target_verifier=v),
            authorization=RealDesktopAuthorization(
                session_id=s_id,
                task_id=t_id,
                authorized_app="Calculator",
                authorized_bundle_id="com.apple.calculator",
                allowed_actions=(ActionType.NOOP,),
                authorized_by="human",
                explicit_human_authorization=True,
            ),
        )
        t = threading.Thread(target=orch_l1.run, daemon=True)
        t.start()
        l1_threads.append(t)

    assert both_started.wait(timeout=2.0)
    assert get_outstanding_model_workers() == MAX_OUTSTANDING_MODEL_WORKERS

    try:
        # Level 2 BoundedPlanOrchestrator MUST see saturation from Level 1 workers!
        h_l2 = _build_plan_harness(session_id="sess-l2-sat", task_id="task-l2-sat")
        res_sat = h_l2["orch"].run()
        assert res_sat.terminal_status == TaskRunStatus.FAILED
        assert res_sat.reason_code == TerminalReasonCode.MODEL_WORKER_SATURATED

        # Emergency stop still supersedes saturation in Level 2
        h_l2_stop = _build_plan_harness(session_id="sess-l2-stop-sat", task_id="task-l2-ss")
        h_l2_stop["stop"].trigger("stop beats saturation")
        res_stop = h_l2_stop["orch"].run()
        assert res_stop.terminal_status == TaskRunStatus.ABORTED
        assert res_stop.reason_code == TerminalReasonCode.EMERGENCY_STOP
    finally:
        release_all.set()
        for t in l1_threads:
            t.join(timeout=2.0)
        evt = threading.Event()
        for _ in range(50):
            if get_outstanding_model_workers() == 0:
                break
            evt.wait(timeout=0.01)
    assert get_outstanding_model_workers() == 0


def test_oversized_plan_hard_disabled_actions_failures_concurrency_and_redaction() -> None:
    # 1. Oversized plan -> REJECTED / PLAN_STEP_LIMIT_EXCEEDED
    big_plan = _plan(
        plan_id="plan-m7r-big",
        steps=(
            _step(step_number=1, proposal_id="pb-1", action_type=ActionType.NOOP),
            _step(step_number=2, proposal_id="pb-2", action_type=ActionType.NOOP),
            _step(step_number=3, proposal_id="pb-3", action_type=ActionType.COMPLETE),
        ),
    )
    h_big = _build_plan_harness(
        session_id="sess-m7r-big",
        max_plan_steps=2,
        provider_outcomes=[_plan_result(big_plan)],
    )
    res_big = h_big["orch"].run()
    assert res_big.terminal_status == TaskRunStatus.REJECTED
    assert res_big.reason_code == TerminalReasonCode.PLAN_STEP_LIMIT_EXCEEDED
    assert len(h_big["executor"].execution_history) == 0

    # 2. Hard-disabled CLICK -> REJECTED / ACTION_HARD_DISABLED
    click_plan = _plan(
        plan_id="plan-m7r-click",
        steps=(_step(step_number=1, proposal_id="pc-1", action_type=ActionType.CLICK),),
    )
    h_click = _build_plan_harness(
        session_id="sess-m7r-click",
        provider_outcomes=[_plan_result(click_plan)],
    )
    res_click = h_click["orch"].run()
    assert res_click.terminal_status == TaskRunStatus.REJECTED
    assert res_click.reason_code == TerminalReasonCode.ACTION_HARD_DISABLED

    # 3. Consent denied during initial OBSERVE -> ABORTED / CONSENT_DENIED
    h_nc = _build_plan_harness(
        session_id="sess-m7r-noconsent",
        verifier_items=[LocalScreenConsentError("no local consent")],
    )
    res_nc = h_nc["orch"].run()
    assert res_nc.terminal_status == TaskRunStatus.ABORTED
    assert res_nc.reason_code == TerminalReasonCode.CONSENT_DENIED

    # 4. Execution VERIFY failure -> FAILED / VERIFY_FAILED
    h_vf = _build_plan_harness(
        session_id="sess-m7r-verfail",
        verifier_items=[_snap(), _snap(), _snap(), TargetVerificationError("overlay during verify")],
    )
    res_vf = h_vf["orch"].run()
    assert res_vf.terminal_status == TaskRunStatus.FAILED
    assert res_vf.reason_code == TerminalReasonCode.VERIFY_FAILED

    # 5. Registered literal-secret redaction, zero raw parameter values, zero full 64-char hashes
    secret_plan = _plan(
        plan_id="plan-m7r-priv",
        summary=f"Inspect {LITERAL_SECRET}",
        steps=(
            _step(
                step_number=1,
                proposal_id="pp-1",
                action_type=ActionType.NOOP,
                parameters={"note_text": "private-param-value-112233"},
                rationale=f"Step using {LITERAL_SECRET}",
            ),
        ),
    )
    h_priv = _build_plan_harness(
        session_id="sess-m7r-priv",
        task_description=f"Task {LITERAL_SECRET}",
        settings_overrides={"gemini_api_key": LITERAL_SECRET},
        verifier_items=[_snap(window_title=f"Calc {LITERAL_SECRET}")] * 4,
        provider_outcomes=[_plan_result(secret_plan)],
    )
    res_priv = h_priv["orch"].run()
    assert res_priv.terminal_status == TaskRunStatus.COMPLETED
    dumped = res_priv.model_dump_json()
    assert LITERAL_SECRET not in dumped
    assert HASH_A not in dumped
    assert secret_plan.plan_fingerprint() not in dumped
    assert "private-param-value-112233" not in dumped

    # 6. Provider exception literal-secret redaction
    h_exc = _build_plan_harness(
        session_id="sess-m7r-exc",
        settings_overrides={"gemini_api_key": LITERAL_SECRET},
        provider_outcomes=[ModelProviderError(f"Failure with {LITERAL_SECRET}")],
    )
    res_exc = h_exc["orch"].run()
    assert res_exc.terminal_status == TaskRunStatus.FAILED
    assert LITERAL_SECRET not in res_exc.model_dump_json()

    # 7. Simultaneous 2-thread concurrency rejected
    entered = threading.Event()
    release = threading.Event()

    def _gated() -> TargetStateSnapshot:
        entered.set()
        release.wait(timeout=2.0)
        return _snap()

    h_conc = _build_plan_harness(
        session_id="sess-m7r-conc",
        task_id="task-m7-conc",
        verifier_items=[_gated, _snap(), _snap(), _snap(), _snap(), _snap(), _snap()],
    )
    t1 = threading.Thread(target=h_conc["orch"].run, daemon=True)
    t1.start()
    assert entered.wait(timeout=1.5)
    try:
        with pytest.raises(RuntimeError, match="already running"):
            h_conc["orch"].run()
    finally:
        release.set()
        t1.join(timeout=2.0)


def test_unexpected_in_step_executor_exception_returns_valid_redacted_plan_run_result() -> None:
    plan = _plan(
        plan_id="plan-m7r-in-step-exc",
        steps=(
            _step(step_number=1, proposal_id="p-ise-1", action_type=ActionType.NOOP),
            _step(step_number=2, proposal_id="p-ise-2", action_type=ActionType.NOOP),
        ),
    )
    h = _build_plan_harness(
        session_id="sess-m7r-in-step-exc",
        settings_overrides={"gemini_api_key": LITERAL_SECRET},
        verifier_items=[_snap(), _snap()],
        provider_outcomes=[_plan_result(plan)],
    )

    executor_calls = 0

    def _exploding_execute(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal executor_calls
        executor_calls += 1
        raise RuntimeError(f"Unexpected executor crash leaking {LITERAL_SECRET}")

    h["executor"].execute_approved = _exploding_execute  # type: ignore[method-assign]

    res = h["orch"].run()
    assert res.terminal_status == TaskRunStatus.FAILED
    assert res.reason_code == TerminalReasonCode.UNEXPECTED_ERROR
    assert res.steps_attempted == 1
    assert res.steps_completed == 0
    assert len(res.step_records) == res.steps_attempted == 1
    assert res.step_records[0].reason_code == TerminalReasonCode.UNEXPECTED_ERROR
    # Step 2 never executed and no automatic retry occurred
    assert executor_calls == 1
    assert len(h["provider"].requests) == 1
    # Registered sensitive literal is completely absent from returned result
    dumped = res.model_dump_json()
    assert LITERAL_SECRET not in dumped
    assert "[REDACTED]" in res.reason
    assert "[REDACTED]" in res.step_records[0].detail
