"""Deterministic, fully mocked unit & integration tests for Milestone 6 ExecutionLoopOrchestrator."""

from __future__ import annotations

import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from jarvis import (
    MAX_OUTSTANDING_MODEL_WORKERS,
    REAL_INPUT_ACTIONS_ENABLED,
    ActionProposal,
    ActionType,
    AppIdentity,
    ConsentedModelProvider,
    ConsentManager,
    DesktopAuthorizationError,
    EmergencyStopController,
    ExecutionLimiter,
    ExecutionLoopOrchestrator,
    GeminiModelProvider,
    LocalScreenConsentError,
    LoopStage,
    MacOSDesktopExecutor,
    ModelProposalResult,
    ModelProviderError,
    ModelResponseValidationError,
    ModelTimeoutError,
    PermissionEngine,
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

BASE_TIME = datetime(2027, 1, 1, 0, 30, 0, tzinfo=UTC)
HASH_A = "111122223333444455556666777788889999aaaabbbbccccddddeeeeffff0001"
HASH_B = "ffffeeeeddddccccbbbbaaaa9999888877776666555544443333222211110002"
CUSTOM_LITERAL_SECRET = "my-unpatterned-literal-gemini-secret-xyz"


class _MutableClock:
    def __init__(self, start: datetime = BASE_TIME) -> None:
        self.current = start

    def __call__(self) -> datetime:
        return self.current

    def advance(self, seconds: float) -> None:
        self.current = self.current + timedelta(seconds=seconds)


class _FakeMonotonic:
    def __init__(self, step: float = 0.005) -> None:
        self.value = 100.0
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


class _ScriptedVerifier:
    """Deterministic TargetStateVerifier recording exact observation counts."""

    def __init__(
        self,
        items: list[TargetStateSnapshot | Exception | Callable[[], TargetStateSnapshot]],
    ) -> None:
        self._items = list(items)
        self.observe_calls = 0
        self.frontmost_calls = 0

    def observe_target_state(self) -> TargetStateSnapshot:
        self.observe_calls += 1
        item = self._items.pop(0) if len(self._items) > 1 else self._items[0]
        if isinstance(item, Exception):
            raise item
        if callable(item):
            return item()
        return item

    def observe_frontmost_app(self) -> AppIdentity:
        self.frontmost_calls += 1
        return AppIdentity(
            app_name="Calculator",
            bundle_id="com.apple.calculator",
            pid=4200,
            window_id="win-4200",
            window_title="Calculator",
        )


class _ScriptedProvider:
    """Deterministic ModelProvider returning scripted proposals or raising scripted errors."""

    def __init__(
        self,
        outcomes: list[
            ModelProposalResult | Exception | Callable[[ProposalRequest], ModelProposalResult]
        ],
        *,
        declared_max_retries: int | None = 0,
    ) -> None:
        self._outcomes = list(outcomes)
        self.requests: list[ProposalRequest] = []
        if declared_max_retries is not None:
            self.max_retries = declared_max_retries

    @property
    def provider_name(self) -> str:
        return "mock-gemini"

    @property
    def model_name(self) -> str:
        return "gemini-3.5-flash-lite"

    def propose_action(self, request: ProposalRequest) -> ModelProposalResult:
        self.requests.append(request)
        item = self._outcomes.pop(0) if len(self._outcomes) > 1 else self._outcomes[0]
        if isinstance(item, Exception):
            raise item
        if callable(item):
            return item(request)
        return item


def _model_result(
    *,
    proposal_id: str,
    task_id: str = "task-m6",
    step_number: int = 1,
    action_type: ActionType = ActionType.NOOP,
    target_app: str = "Calculator",
    parameters: dict[str, Any] | None = None,
    rationale: str = "Safe mocked step.",
    prompt_tokens: int = 100,
    completion_tokens: int = 25,
) -> ModelProposalResult:
    return ModelProposalResult(
        proposal=ActionProposal(
            proposal_id=proposal_id,
            task_id=task_id,
            step_number=step_number,
            action_type=action_type,
            target_app=target_app,
            parameters=parameters or {},
            rationale=rationale,
        ),
        provider="mock-gemini",
        model_name="gemini-3.5-flash-lite",
        latency_ms=12.5,
        usage=TokenUsage(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=prompt_tokens + completion_tokens,
        ),
    )


def _build_harness(
    *,
    session_id: str,
    task_id: str = "task-m6",
    task_description: str = "Inspect Calculator safely.",
    verifier_items: list[Any] | None = None,
    provider_outcomes: list[Any] | None = None,
    approval_answers: list[str] | None = None,
    allowed_apps: tuple[str, ...] = ("Calculator",),
    authorized_app: str = "Calculator",
    allowed_actions: tuple[ActionType, ...] = (
        ActionType.NOOP,
        ActionType.WAIT,
        ActionType.FOCUS_APP,
    ),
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
    answers = list(approval_answers if approval_answers is not None else ["y"])

    def _input_fn(_prompt: str) -> str:
        return answers.pop(0) if len(answers) > 1 else answers[0]

    gate = TerminalApprovalGate(
        settings,
        emergency_stop=stop,
        redactor=redactor,
        input_fn=_input_fn,
        output_fn=lambda _: None,
        clock=clk,
    )
    verifier = _ScriptedVerifier(verifier_items or [_snap()])
    provider = _ScriptedProvider(
        provider_outcomes
        or [
            _model_result(
                proposal_id=f"p-{session_id}-1",
                task_id=task_id,
                step_number=1,
                action_type=ActionType.COMPLETE,
            )
        ]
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
    limiter = ExecutionLimiter.from_settings(settings, clock=clk)
    orch = ExecutionLoopOrchestrator(
        task_id=task_id,
        task_description=task_description,
        settings=settings,
        emergency_stop=stop,
        target_verifier=verifier,
        model_provider=provider,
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
    }


def test_successful_noop_then_complete_lifecycle_and_exact_observation_counts() -> None:
    assert REAL_INPUT_ACTIONS_ENABLED is False
    # Step 1 (NOOP): 3 observations (OBSERVE, executor pre-ACT revalidation, post-ACT VERIFY)
    # Step 2 (COMPLETE): 2 observations (OBSERVE, post-COMPLETE VERIFY) and 0 executor calls
    h = _build_harness(
        session_id="sess-m6-happy",
        verifier_items=[_snap(), _snap(), _snap(), _snap(), _snap()],
        provider_outcomes=[
            _model_result(
                proposal_id="p-happy-1",
                step_number=1,
                action_type=ActionType.NOOP,
                prompt_tokens=100,
                completion_tokens=20,
            ),
            _model_result(
                proposal_id="p-happy-2",
                step_number=2,
                action_type=ActionType.COMPLETE,
                prompt_tokens=80,
                completion_tokens=15,
            ),
        ],
        approval_answers=["y", "y"],
    )

    result = h["orch"].run()
    assert result.terminal_status == TaskRunStatus.COMPLETED
    assert result.reason_code == TerminalReasonCode.TASK_COMPLETED
    assert result.steps_attempted == 2
    assert result.steps_completed == 2
    assert result.total_prompt_tokens == 180
    assert result.total_completion_tokens == 35
    assert result.total_tokens == 215
    assert result.total_latency_ms > 0.0

    # Exact observation counts: 3 (NOOP) + 2 (COMPLETE) = 5
    assert h["verifier"].observe_calls == 5
    # Only NOOP reached desktop executor; COMPLETE never invoked executor
    assert len(h["executor"].execution_history) == 1
    assert h["executor"].execution_history[0].action_type == ActionType.NOOP
    # Visual context defaults to None
    assert all(req.visual_context is None for req in h["provider"].requests)
    # Stage sequence includes all 6 stages plus TERMINATE
    stages = [e.stage for e in result.audit_events]
    assert LoopStage.OBSERVE in stages
    assert LoopStage.PROPOSE in stages
    assert LoopStage.VALIDATE in stages
    assert LoopStage.APPROVE in stages
    assert LoopStage.ACT in stages
    assert LoopStage.VERIFY in stages
    assert stages[-1] == LoopStage.TERMINATE


def test_complete_only_lifecycle_never_invokes_desktop_executor() -> None:
    h = _build_harness(
        session_id="sess-m6-complete-only",
        verifier_items=[_snap(), _snap()],
        provider_outcomes=[
            _model_result(
                proposal_id="p-comp-1",
                step_number=1,
                action_type=ActionType.COMPLETE,
            )
        ],
        approval_answers=["y"],
    )
    result = h["orch"].run()
    assert result.terminal_status == TaskRunStatus.COMPLETED
    assert result.reason_code == TerminalReasonCode.TASK_COMPLETED
    assert h["verifier"].observe_calls == 2
    assert len(h["executor"].execution_history) == 0


def test_rejected_and_expired_approval_never_execute() -> None:
    h_deny = _build_harness(
        session_id="sess-m6-deny",
        provider_outcomes=[_model_result(proposal_id="p-deny-1", action_type=ActionType.NOOP)],
        approval_answers=["n"],
    )
    res_deny = h_deny["orch"].run()
    assert res_deny.terminal_status == TaskRunStatus.REJECTED
    assert res_deny.reason_code == TerminalReasonCode.APPROVAL_DENIED
    assert res_deny.steps_attempted == 1
    assert res_deny.steps_completed == 0
    assert len(h_deny["executor"].execution_history) == 0

    # Approval expires when clock advances past approval timeout during prompt
    clk = _MutableClock()
    h_exp = _build_harness(
        session_id="sess-m6-exp",
        clock=clk,
        provider_outcomes=[_model_result(proposal_id="p-exp-1", action_type=ActionType.NOOP)],
    )
    # Replace approval gate with one that advances clock beyond expires_at before returning
    orig_gate = h_exp["gate"]
    orig_req = orig_gate.request_approval

    def _expiring_approval(*args: Any, **kwargs: Any) -> Any:
        dec = orig_req(*args, **kwargs)
        clk.advance(120)
        return dec

    orig_gate.request_approval = _expiring_approval  # type: ignore[method-assign]
    res_exp = h_exp["orch"].run()
    assert res_exp.terminal_status == TaskRunStatus.REJECTED
    assert res_exp.reason_code == TerminalReasonCode.APPROVAL_EXPIRED
    assert len(h_exp["executor"].execution_history) == 0


def test_click_type_text_invalid_proposal_and_runtime_authorization_mismatch() -> None:
    # 1. CLICK hard-disabled
    h_click = _build_harness(
        session_id="sess-m6-click",
        provider_outcomes=[
            _model_result(
                proposal_id="p-click-1",
                action_type=ActionType.CLICK,
                parameters={"x": 10, "y": 20},
            )
        ],
    )
    res_click = h_click["orch"].run()
    assert res_click.terminal_status == TaskRunStatus.REJECTED
    assert res_click.reason_code == TerminalReasonCode.ACTION_HARD_DISABLED
    assert len(h_click["executor"].execution_history) == 0

    # 2. TYPE_TEXT hard-disabled
    h_type = _build_harness(
        session_id="sess-m6-type",
        provider_outcomes=[
            _model_result(
                proposal_id="p-type-1",
                action_type=ActionType.TYPE_TEXT,
                parameters={"text": "123"},
            )
        ],
    )
    res_type = h_type["orch"].run()
    assert res_type.terminal_status == TaskRunStatus.REJECTED
    assert res_type.reason_code == TerminalReasonCode.ACTION_HARD_DISABLED
    assert len(h_type["executor"].execution_history) == 0

    # 3. Policy-denied disallowed app
    h_pol = _build_harness(
        session_id="sess-m6-pol",
        provider_outcomes=[
            _model_result(
                proposal_id="p-pol-1",
                action_type=ActionType.NOOP,
                target_app="Terminal",
            )
        ],
    )
    res_pol = h_pol["orch"].run()
    assert res_pol.terminal_status == TaskRunStatus.REJECTED
    assert res_pol.reason_code == TerminalReasonCode.POLICY_DENIED

    # 4. Invalid proposal step_number mismatch
    h_step = _build_harness(
        session_id="sess-m6-stepbad",
        provider_outcomes=[
            _model_result(proposal_id="p-stepbad-1", step_number=9, action_type=ActionType.NOOP)
        ],
    )
    res_step = h_step["orch"].run()
    assert res_step.terminal_status == TaskRunStatus.FAILED
    assert res_step.reason_code == TerminalReasonCode.MODEL_VALIDATION_FAILED

    # 5. Runtime authorization mismatch (WAIT not in authorization.allowed_actions)
    h_auth = _build_harness(
        session_id="sess-m6-authmis",
        allowed_actions=(ActionType.NOOP,),
        provider_outcomes=[
            _model_result(
                proposal_id="p-authmis-1",
                action_type=ActionType.WAIT,
                parameters={"seconds": 0.1},
            )
        ],
    )
    res_auth = h_auth["orch"].run()
    assert res_auth.terminal_status == TaskRunStatus.REJECTED
    assert res_auth.reason_code == TerminalReasonCode.AUTHORIZATION_MISMATCH


def test_stale_target_before_execution_and_target_change_during_verify() -> None:
    # 1. Target drifts between OBSERVE (HASH_A) and executor live pre-ACT revalidation (HASH_B)
    h_stale = _build_harness(
        session_id="sess-m6-stale",
        verifier_items=[_snap(screen_hash=HASH_A), _snap(screen_hash=HASH_B)],
        provider_outcomes=[_model_result(proposal_id="p-stale-1", action_type=ActionType.NOOP)],
    )
    res_stale = h_stale["orch"].run()
    assert res_stale.terminal_status == TaskRunStatus.ABORTED
    assert res_stale.reason_code == TerminalReasonCode.TARGET_STATE_CHANGED
    assert res_stale.steps_completed == 0
    assert h_stale["executor"].execution_history[0].executed is False
    assert h_stale["executor"].execution_history[0].approval_invalidated is True
    # Zero retries after ACT abort
    assert len(h_stale["provider"].requests) == 1

    # 2. COMPLETE rejected fail-closed when target drifts during VERIFY
    h_comp_drift = _build_harness(
        session_id="sess-m6-comp-drift",
        verifier_items=[_snap(screen_hash=HASH_A), _snap(screen_hash=HASH_B)],
        provider_outcomes=[
            _model_result(proposal_id="p-comp-drift-1", action_type=ActionType.COMPLETE)
        ],
    )
    res_comp_drift = h_comp_drift["orch"].run()
    assert res_comp_drift.terminal_status == TaskRunStatus.ABORTED
    assert res_comp_drift.reason_code == TerminalReasonCode.TARGET_STATE_CHANGED
    assert res_comp_drift.steps_completed == 0
    assert len(h_comp_drift["executor"].execution_history) == 0

    # 3. Post-ACT VERIFY raises TargetVerificationError -> FAILED / VERIFY_FAILED
    h_ver_err = _build_harness(
        session_id="sess-m6-vererr",
        verifier_items=[
            _snap(screen_hash=HASH_A),
            _snap(screen_hash=HASH_A),
            TargetVerificationError("Post-act overlay appeared"),
        ],
        provider_outcomes=[_model_result(proposal_id="p-vererr-1", action_type=ActionType.NOOP)],
    )
    res_ver_err = h_ver_err["orch"].run()
    assert res_ver_err.terminal_status == TaskRunStatus.FAILED
    assert res_ver_err.reason_code == TerminalReasonCode.VERIFY_FAILED


def test_approval_replay_prevention_for_complete_and_desktop_actions() -> None:
    # Pre-consume COMPLETE proposal in SessionApprovalLedger -> ABORTED / APPROVAL_REPLAY_BLOCKED
    h = _build_harness(
        session_id="sess-m6-replay",
        verifier_items=[_snap(), _snap()],
        provider_outcomes=[
            _model_result(proposal_id="p-replay-comp", action_type=ActionType.COMPLETE)
        ],
    )
    proposal = _model_result(proposal_id="p-replay-comp", action_type=ActionType.COMPLETE).proposal
    ledger = get_session_approval_ledger("sess-m6-replay")
    from jarvis.schemas import ApprovalDecision, ApprovalStatus

    pre_dec = ApprovalDecision(
        proposal_id=proposal.proposal_id,
        proposal_fingerprint=proposal.payload_fingerprint(),
        status=ApprovalStatus.APPROVED,
        task_id="task-m6",
        session_id="sess-m6-replay",
        step_number=1,
        target_snapshot=_snap(),
    )
    assert ledger.try_consume(pre_dec) is True

    res = h["orch"].run()
    assert res.terminal_status == TaskRunStatus.ABORTED
    assert res.reason_code == TerminalReasonCode.APPROVAL_REPLAY_BLOCKED


def test_emergency_stop_at_every_stage_and_late_model_result_discarded() -> None:
    # 1. Pre-step emergency stop
    h_pre = _build_harness(session_id="sess-m6-stop-pre")
    h_pre["stop"].trigger("pre-step stop")
    r_pre = h_pre["orch"].run()
    assert r_pre.terminal_status == TaskRunStatus.ABORTED
    assert r_pre.reason_code == TerminalReasonCode.EMERGENCY_STOP
    assert r_pre.steps_attempted == 0

    # 2. Emergency stop during blocking model worker -> immediate abort & late result discarded
    worker_started = threading.Event()
    release_worker = threading.Event()

    def _blocking_propose(_req: ProposalRequest) -> ModelProposalResult:
        worker_started.set()
        release_worker.wait(timeout=2.0)
        return _model_result(proposal_id="p-late-1", action_type=ActionType.NOOP)

    h_prop = _build_harness(
        session_id="sess-m6-stop-propose",
        provider_outcomes=[_blocking_propose],
    )

    def _trigger_after_start() -> None:
        worker_started.wait(timeout=1.0)
        h_prop["stop"].trigger("mid-model stop")

    stopper = threading.Thread(target=_trigger_after_start, daemon=True)
    stopper.start()
    try:
        r_prop = h_prop["orch"].run()
    finally:
        release_worker.set()
        stopper.join(timeout=1.0)

    assert r_prop.terminal_status == TaskRunStatus.ABORTED
    assert r_prop.reason_code == TerminalReasonCode.EMERGENCY_STOP
    assert len(h_prop["executor"].execution_history) == 0
    assert r_prop.step_records[0].approval is None  # Late result never reached VALIDATE/APPROVE/ACT

    # 3. Emergency stop during VERIFY
    stop_ref: list[EmergencyStopController] = []

    def _stop_in_verify() -> TargetStateSnapshot:
        stop_ref[0].trigger("stop in verify")
        return _snap()

    h_ver = _build_harness(
        session_id="sess-m6-stop-verify",
        verifier_items=[_snap(), _snap(), _stop_in_verify],
        provider_outcomes=[_model_result(proposal_id="p-stop-ver", action_type=ActionType.NOOP)],
    )
    stop_ref.append(h_ver["stop"])
    r_ver = h_ver["orch"].run()
    assert r_ver.terminal_status == TaskRunStatus.ABORTED
    assert r_ver.reason_code == TerminalReasonCode.EMERGENCY_STOP


def test_overall_task_timeout_while_waiting_for_model_worker() -> None:
    clk = _MutableClock()
    worker_started = threading.Event()
    release_worker = threading.Event()

    def _slow_model(_req: ProposalRequest) -> ModelProposalResult:
        worker_started.set()
        release_worker.wait(timeout=2.0)
        return _model_result(proposal_id="p-task-to", action_type=ActionType.NOOP)

    h = _build_harness(
        session_id="sess-m6-task-timeout",
        clock=clk,
        settings_overrides={"jarvis_task_timeout_seconds": 5, "jarvis_step_timeout_seconds": 30},
        provider_outcomes=[_slow_model],
    )

    def _advance_past_task_timeout() -> None:
        worker_started.wait(timeout=1.0)
        clk.advance(10)

    advancer = threading.Thread(target=_advance_past_task_timeout, daemon=True)
    advancer.start()
    try:
        res = h["orch"].run()
    finally:
        release_worker.set()
        advancer.join(timeout=1.0)

    assert res.terminal_status == TaskRunStatus.ABORTED
    assert res.reason_code == TerminalReasonCode.TASK_TIMEOUT
    assert len(h["executor"].execution_history) == 0


def test_worker_saturation_release_and_startup_failure_rollback() -> None:
    assert get_outstanding_model_workers() == 0

    # 1. Startup failure rolls back reservation cleanly
    class _FailingThread(threading.Thread):
        def start(self) -> None:
            raise RuntimeError("OS thread limit reached")

    h_fail_start = _build_harness(
        session_id="sess-m6-start-fail",
        thread_factory=_FailingThread,
    )
    res_fail = h_fail_start["orch"].run()
    assert res_fail.terminal_status == TaskRunStatus.FAILED
    assert res_fail.reason_code == TerminalReasonCode.MODEL_PROVIDER_ERROR
    assert get_outstanding_model_workers() == 0

    # 2. Worker saturation when MAX_OUTSTANDING_MODEL_WORKERS (2) are occupied
    release_all = threading.Event()
    started_count = 0
    started_lock = threading.Lock()
    both_started = threading.Event()

    def _hold_worker(_req: ProposalRequest) -> ModelProposalResult:
        nonlocal started_count
        with started_lock:
            started_count += 1
            if started_count >= MAX_OUTSTANDING_MODEL_WORKERS:
                both_started.set()
        release_all.wait(timeout=3.0)
        return _model_result(proposal_id="p-sat", action_type=ActionType.NOOP)

    # Launch two orchestrators that abort via emergency stop while their workers stay alive
    holders: list[threading.Thread] = []
    for idx in range(MAX_OUTSTANDING_MODEL_WORKERS):
        h_hold = _build_harness(
            session_id=f"sess-m6-hold-{idx}",
            task_id=f"task-hold-{idx}",
            provider_outcomes=[_hold_worker],
        )

        def _run_and_stop(harness: dict[str, Any] = h_hold) -> None:
            t = threading.Thread(target=harness["orch"].run, daemon=True)
            t.start()
            holders.append(t)

        _run_and_stop()

    assert both_started.wait(timeout=2.0)
    assert get_outstanding_model_workers() == MAX_OUTSTANDING_MODEL_WORKERS

    # Third orchestrator MUST fail closed with MODEL_WORKER_SATURATED
    h_sat = _build_harness(session_id="sess-m6-saturated", task_id="task-sat")
    res_sat = h_sat["orch"].run()
    assert res_sat.terminal_status == TaskRunStatus.FAILED
    assert res_sat.reason_code == TerminalReasonCode.MODEL_WORKER_SATURATED

    # Precedence check: emergency stop supersedes worker saturation
    h_stop_over_sat = _build_harness(session_id="sess-m6-stop-over-sat", task_id="task-sos")
    h_stop_over_sat["stop"].trigger("stop beats saturation")
    res_sos = h_stop_over_sat["orch"].run()
    assert res_sos.terminal_status == TaskRunStatus.ABORTED
    assert res_sos.reason_code == TerminalReasonCode.EMERGENCY_STOP

    # Release blocked workers and confirm counter drains back to 0
    release_all.set()
    for t in holders:
        t.join(timeout=2.0)
    # Give daemon workers a brief moment to execute finally release
    deadline = threading.Event()
    for _ in range(50):
        if get_outstanding_model_workers() == 0:
            break
        deadline.wait(timeout=0.01)
    assert get_outstanding_model_workers() == 0


def test_model_retry_limits_rate_limit_step_limit_and_max_steps_validation() -> None:
    # 1. Transient ModelTimeoutError recovers when max_model_retries=1 (same step_number)
    h_retry_ok = _build_harness(
        session_id="sess-m6-retry-ok",
        max_model_retries=1,
        verifier_items=[_snap(), _snap()],
        provider_outcomes=[
            ModelTimeoutError("transient timeout"),
            _model_result(proposal_id="p-retry-ok", step_number=1, action_type=ActionType.COMPLETE),
        ],
    )
    r_ok = h_retry_ok["orch"].run()
    assert r_ok.terminal_status == TaskRunStatus.COMPLETED
    assert r_ok.steps_attempted == 1
    assert len(h_retry_ok["provider"].requests) == 2
    assert [req.step_number for req in h_retry_ok["provider"].requests] == [1, 1]

    # 2. Default max_model_retries=0 fails immediately on ModelResponseValidationError
    h_no_retry = _build_harness(
        session_id="sess-m6-no-retry",
        provider_outcomes=[ModelResponseValidationError("bad json")],
    )
    r_nr = h_no_retry["orch"].run()
    assert r_nr.terminal_status == TaskRunStatus.FAILED
    assert r_nr.reason_code == TerminalReasonCode.MODEL_VALIDATION_FAILED
    assert len(h_no_retry["provider"].requests) == 1

    # 3. Rate limit -> ABORTED / RATE_LIMIT_EXCEEDED (not MAX_STEPS_REACHED)
    h_rate = _build_harness(
        session_id="sess-m6-rate",
        settings_overrides={"jarvis_max_actions_per_minute": 1, "jarvis_max_steps": 5},
        verifier_items=[_snap(), _snap(), _snap()],
        provider_outcomes=[
            _model_result(proposal_id="p-rate-1", step_number=1, action_type=ActionType.NOOP),
            _model_result(proposal_id="p-rate-2", step_number=2, action_type=ActionType.NOOP),
        ],
        approval_answers=["y", "y"],
    )
    r_rate = h_rate["orch"].run()
    assert r_rate.terminal_status == TaskRunStatus.ABORTED
    assert r_rate.reason_code == TerminalReasonCode.RATE_LIMIT_EXCEEDED

    # 4. Step limit -> MAX_STEPS_REACHED / MAX_STEPS_REACHED
    h_steps = _build_harness(
        session_id="sess-m6-steps",
        max_steps=1,
        verifier_items=[_snap(), _snap(), _snap()],
        provider_outcomes=[
            _model_result(proposal_id="p-steps-1", step_number=1, action_type=ActionType.NOOP),
        ],
        approval_answers=["y"],
    )
    r_steps = h_steps["orch"].run()
    assert r_steps.terminal_status == TaskRunStatus.MAX_STEPS_REACHED
    assert r_steps.reason_code == TerminalReasonCode.MAX_STEPS_REACHED
    assert r_steps.steps_attempted == 1
    assert r_steps.steps_completed == 1

    # 5. max_steps strict validation & clamping
    for bad in (0, -1, False, True):
        with pytest.raises(ValueError, match="max_steps"):
            _build_harness(session_id=f"sess-m6-badms-{bad}", max_steps=bad)  # type: ignore[arg-type]

    h_clamped = _build_harness(
        session_id="sess-m6-clamp",
        settings_overrides={"jarvis_max_steps": 4},
        max_steps=99,
    )
    assert h_clamped["orch"].effective_max_steps == 4


def test_constructor_authorization_validation_concurrency_and_consent_denial() -> None:
    # 1. Construction-time mismatched authorization raises DesktopAuthorizationError
    settings = load_settings(env_file=None)
    stop = EmergencyStopController(session_id="sess-m6-ctor")
    engine = PermissionEngine(settings, task_allowed_apps=("Calculator",), emergency_stop=stop)
    gate = TerminalApprovalGate(settings, emergency_stop=stop, input_fn=lambda _: "y")
    verifier = _ScriptedVerifier([_snap()])
    executor = MacOSDesktopExecutor(settings=settings, emergency_stop=stop, target_verifier=verifier)
    bad_auth = RealDesktopAuthorization(
        session_id="sess-wrong",
        task_id="task-m6",
        authorized_app="Calculator",
        authorized_bundle_id="com.apple.calculator",
        allowed_actions=(ActionType.NOOP,),
        authorized_by="human",
        explicit_human_authorization=True,
    )
    with pytest.raises(DesktopAuthorizationError, match="session_id"):
        ExecutionLoopOrchestrator(
            task_id="task-m6",
            task_description="Test",
            settings=settings,
            emergency_stop=stop,
            target_verifier=verifier,
            model_provider=_ScriptedProvider([]),
            permission_engine=engine,
            approval_gate=gate,
            desktop_executor=executor,
            authorization=bad_auth,
        )

    # 2. Single-run guard prevents re-running the same orchestrator instance
    h_once = _build_harness(
        session_id="sess-m6-once",
        verifier_items=[_snap(), _snap()],
        provider_outcomes=[
            _model_result(proposal_id="p-once-1", action_type=ActionType.COMPLETE)
        ],
    )
    assert h_once["orch"].run().terminal_status == TaskRunStatus.COMPLETED
    with pytest.raises(RuntimeError, match="already executed"):
        h_once["orch"].run()

    # 3. LocalScreenConsentError during OBSERVE -> ABORTED / CONSENT_DENIED
    h_noconsent = _build_harness(
        session_id="sess-m6-noconsent",
        verifier_items=[LocalScreenConsentError("LOCAL_SCREEN_CAPTURE not granted")],
    )
    r_nc = h_noconsent["orch"].run()
    assert r_nc.terminal_status == TaskRunStatus.ABORTED
    assert r_nc.reason_code == TerminalReasonCode.CONSENT_DENIED


def test_registered_literal_secret_redaction_and_no_full_hashes_or_parameter_values() -> None:
    h = _build_harness(
        session_id="sess-m6-privacy",
        task_description=f"Inspect Calculator using {CUSTOM_LITERAL_SECRET}",
        settings_overrides={"gemini_api_key": CUSTOM_LITERAL_SECRET},
        verifier_items=[
            _snap(window_title=f"Calc {CUSTOM_LITERAL_SECRET}", screen_hash=HASH_A),
            _snap(window_title=f"Calc {CUSTOM_LITERAL_SECRET}", screen_hash=HASH_A),
            _snap(window_title=f"Calc {CUSTOM_LITERAL_SECRET}", screen_hash=HASH_A),
            _snap(window_title=f"Calc {CUSTOM_LITERAL_SECRET}", screen_hash=HASH_A),
            _snap(window_title=f"Calc {CUSTOM_LITERAL_SECRET}", screen_hash=HASH_A),
        ],
        provider_outcomes=[
            _model_result(
                proposal_id="p-priv-1",
                step_number=1,
                action_type=ActionType.NOOP,
                parameters={"note_field": "sensitive-param-value-445566"},
                rationale=f"Rationale referencing {CUSTOM_LITERAL_SECRET}",
            ),
            _model_result(
                proposal_id="p-priv-2",
                step_number=2,
                action_type=ActionType.COMPLETE,
                rationale=f"Done with {CUSTOM_LITERAL_SECRET}",
            ),
        ],
        approval_answers=["y", "y"],
    )
    res = h["orch"].run()
    assert res.terminal_status == TaskRunStatus.COMPLETED
    dumped = res.model_dump_json()

    # Registered literal secret NEVER appears anywhere in TaskRunResult, step records, or audit events
    assert CUSTOM_LITERAL_SECRET not in dumped
    assert "[REDACTED]" in res.redacted_task_description
    # Full 64-char hash NEVER appears anywhere in returned records
    assert HASH_A not in dumped
    assert HASH_A[:12] in dumped
    # Raw parameter value NEVER appears anywhere in returned records
    assert "sensitive-param-value-445566" not in dumped
    assert res.step_records[0].proposal is not None
    assert res.step_records[0].proposal.parameter_keys == ("note_field",)


def test_thread_factory_construction_failure_rolls_back_worker_reservation() -> None:
    before = get_outstanding_model_workers()

    def _exploding_factory(*_args: Any, **_kwargs: Any) -> threading.Thread:
        raise RuntimeError("thread factory construction failed")

    h = _build_harness(
        session_id="sess-m6-factory-fail",
        thread_factory=_exploding_factory,
    )
    res = h["orch"].run()
    assert res.terminal_status == TaskRunStatus.FAILED
    assert res.reason_code == TerminalReasonCode.MODEL_PROVIDER_ERROR
    assert get_outstanding_model_workers() == before


def test_overlapping_orchestrator_and_provider_retries_rejected() -> None:
    settings = load_settings(env_file=None)
    stop = EmergencyStopController(session_id="sess-m6-retry-overlap")
    engine = PermissionEngine(settings, task_allowed_apps=("Calculator",), emergency_stop=stop)
    gate = TerminalApprovalGate(settings, emergency_stop=stop, input_fn=lambda _: "y")
    verifier = _ScriptedVerifier([_snap()])
    executor = MacOSDesktopExecutor(settings=settings, emergency_stop=stop, target_verifier=verifier)
    auth = RealDesktopAuthorization(
        session_id=stop.session_id,
        task_id="task-m6",
        authorized_app="Calculator",
        authorized_bundle_id="com.apple.calculator",
        allowed_actions=(ActionType.NOOP,),
        authorized_by="human",
        explicit_human_authorization=True,
    )

    # Default GeminiModelProvider has max_retries=1 -> combining with max_model_retries=1 MUST fail
    retrying_provider = GeminiModelProvider(settings=settings, max_retries=1)
    assert retrying_provider.max_retries == 1
    with pytest.raises(ValueError, match="Overlapping retry configurations"):
        ExecutionLoopOrchestrator(
            task_id="task-m6",
            task_description="Test overlap",
            settings=settings,
            emergency_stop=stop,
            target_verifier=verifier,
            model_provider=retrying_provider,
            permission_engine=engine,
            approval_gate=gate,
            desktop_executor=executor,
            authorization=auth,
            max_model_retries=1,
        )

    # Default max_model_retries=0 with retrying provider is allowed
    orch_default = ExecutionLoopOrchestrator(
        task_id="task-m6",
        task_description="Test default ok",
        settings=settings,
        emergency_stop=stop,
        target_verifier=verifier,
        model_provider=retrying_provider,
        permission_engine=engine,
        approval_gate=gate,
        desktop_executor=executor,
        authorization=auth,
    )
    assert orch_default.effective_max_steps == settings.jarvis_max_steps

    # Provider with max_retries=0 allows orchestrator max_model_retries=1
    no_retry_provider = GeminiModelProvider(settings=settings, max_retries=0)
    orch_single = ExecutionLoopOrchestrator(
        task_id="task-m6",
        task_description="Test single retry layer",
        settings=settings,
        emergency_stop=stop,
        target_verifier=verifier,
        model_provider=no_retry_provider,
        permission_engine=engine,
        approval_gate=gate,
        desktop_executor=executor,
        authorization=auth,
        max_model_retries=1,
    )
    assert orch_single.effective_max_steps == settings.jarvis_max_steps


def test_simultaneous_two_thread_concurrency_same_orchestrator_and_same_session_task() -> None:
    entered = threading.Event()
    release = threading.Event()

    def _gated_observe() -> TargetStateSnapshot:
        entered.set()
        release.wait(timeout=2.0)
        return _snap()

    # 1. Two threads calling run() simultaneously on the SAME orchestrator
    h1 = _build_harness(
        session_id="sess-m6-conc-same",
        task_id="task-conc-1",
        verifier_items=[_gated_observe, _snap()],
        provider_outcomes=[
            _model_result(
                proposal_id="p-conc-1",
                task_id="task-conc-1",
                action_type=ActionType.COMPLETE,
            )
        ],
    )
    t1 = threading.Thread(target=h1["orch"].run, daemon=True)
    t1.start()
    assert entered.wait(timeout=1.5)
    try:
        with pytest.raises(RuntimeError, match="already running"):
            h1["orch"].run()

        # 2. Second orchestrator instance sharing the exact same (session_id, task_id)
        orch_dup = ExecutionLoopOrchestrator(
            task_id="task-conc-1",
            task_description="Duplicate concurrent task",
            settings=h1["settings"],
            emergency_stop=h1["stop"],
            target_verifier=_ScriptedVerifier([_snap()]),
            model_provider=_ScriptedProvider([]),
            permission_engine=h1["engine"],
            approval_gate=h1["gate"],
            desktop_executor=h1["executor"],
            authorization=h1["auth"],
        )
        with pytest.raises(RuntimeError, match="already active"):
            orch_dup.run()
    finally:
        release.set()
        t1.join(timeout=2.0)


def test_emergency_stop_during_observe_approve_and_interruptible_wait() -> None:
    # 1. Emergency stop during OBSERVE
    stop_obs: list[EmergencyStopController] = []

    def _stop_in_observe() -> TargetStateSnapshot:
        stop_obs[0].trigger("stop in observe")
        return _snap()

    h_obs = _build_harness(
        session_id="sess-m6-stop-obs",
        verifier_items=[_stop_in_observe],
    )
    stop_obs.append(h_obs["stop"])
    r_obs = h_obs["orch"].run()
    assert r_obs.terminal_status == TaskRunStatus.ABORTED
    assert r_obs.reason_code == TerminalReasonCode.EMERGENCY_STOP
    assert len(h_obs["provider"].requests) == 0

    # 2. Emergency stop during APPROVE
    h_app = _build_harness(
        session_id="sess-m6-stop-app",
        provider_outcomes=[_model_result(proposal_id="p-stop-app", action_type=ActionType.NOOP)],
    )
    orig_input = h_app["gate"]._input_fn

    def _stop_during_prompt(_prompt: str) -> str:
        h_app["stop"].trigger("stop in approve")
        return "y"

    h_app["gate"]._input_fn = _stop_during_prompt
    assert orig_input is not None
    r_app = h_app["orch"].run()
    assert r_app.terminal_status == TaskRunStatus.ABORTED
    assert r_app.reason_code == TerminalReasonCode.EMERGENCY_STOP
    assert len(h_app["executor"].execution_history) == 0

    # 3. Emergency stop during interruptible WAIT (triggers after 1st slice -> PARTIAL_EXECUTION)
    h_wait = _build_harness(
        session_id="sess-m6-stop-wait",
        verifier_items=[_snap(), _snap(), _snap()],
        provider_outcomes=[
            _model_result(
                proposal_id="p-stop-wait",
                action_type=ActionType.WAIT,
                parameters={"seconds": 0.2},
            )
        ],
    )
    slices_seen = 0

    def _stop_on_first_slice(_seconds: float) -> None:
        nonlocal slices_seen
        slices_seen += 1
        if slices_seen == 1:
            h_wait["stop"].trigger("stop mid-wait")

    h_wait["executor"]._sleep_fn = _stop_on_first_slice
    r_wait = h_wait["orch"].run()
    assert r_wait.terminal_status == TaskRunStatus.ABORTED
    assert r_wait.reason_code == TerminalReasonCode.PARTIAL_EXECUTION
    assert h_wait["executor"].execution_history[0].approval_invalidated is True
    assert slices_seen == 1


def test_task_timeout_takes_precedence_over_worker_saturation() -> None:
    release_all = threading.Event()
    both_started = threading.Event()
    started = 0
    lock = threading.Lock()

    def _hold(_req: ProposalRequest) -> ModelProposalResult:
        nonlocal started
        with lock:
            started += 1
            if started >= MAX_OUTSTANDING_MODEL_WORKERS:
                both_started.set()
        release_all.wait(timeout=3.0)
        return _model_result(proposal_id="p-hold-to", action_type=ActionType.NOOP)

    holders: list[threading.Thread] = []
    for idx in range(MAX_OUTSTANDING_MODEL_WORKERS):
        hh = _build_harness(
            session_id=f"sess-m6-to-hold-{idx}",
            task_id=f"task-to-hold-{idx}",
            provider_outcomes=[_hold],
        )
        t = threading.Thread(target=hh["orch"].run, daemon=True)
        t.start()
        holders.append(t)

    assert both_started.wait(timeout=2.0)
    assert get_outstanding_model_workers() == MAX_OUTSTANDING_MODEL_WORKERS

    try:
        # Clock expires during OBSERVE, so by PROPOSE both task_timeout AND saturation hold:
        # Precedence #2 (TASK_TIMEOUT) MUST beat Precedence #3 (MODEL_WORKER_SATURATED).
        clk = _MutableClock()

        def _slow_observe() -> TargetStateSnapshot:
            clk.advance(10)
            return _snap()

        h_to = _build_harness(
            session_id="sess-m6-to-beats-sat",
            task_id="task-to-beats-sat",
            clock=clk,
            settings_overrides={"jarvis_task_timeout_seconds": 5},
            verifier_items=[_slow_observe],
        )
        res_to = h_to["orch"].run()
        assert res_to.terminal_status == TaskRunStatus.ABORTED
        assert res_to.reason_code == TerminalReasonCode.TASK_TIMEOUT
    finally:
        release_all.set()
        for t in holders:
            t.join(timeout=2.0)
        wait_evt = threading.Event()
        for _ in range(50):
            if get_outstanding_model_workers() == 0:
                break
            wait_evt.wait(timeout=0.01)
    assert get_outstanding_model_workers() == 0


def test_registered_literal_secret_in_provider_and_verifier_exceptions_is_redacted() -> None:
    # 1. Provider exception carrying registered literal secret
    h_prov = _build_harness(
        session_id="sess-m6-exc-prov",
        settings_overrides={"gemini_api_key": CUSTOM_LITERAL_SECRET},
        provider_outcomes=[ModelProviderError(f"Upstream error key={CUSTOM_LITERAL_SECRET}")],
    )
    r_prov = h_prov["orch"].run()
    assert r_prov.terminal_status == TaskRunStatus.FAILED
    assert r_prov.reason_code == TerminalReasonCode.MODEL_PROVIDER_ERROR
    dumped_prov = r_prov.model_dump_json()
    assert CUSTOM_LITERAL_SECRET not in dumped_prov
    assert "[REDACTED]" in r_prov.reason

    # 2. Verifier exception carrying registered literal secret
    h_ver = _build_harness(
        session_id="sess-m6-exc-ver",
        settings_overrides={"gemini_api_key": CUSTOM_LITERAL_SECRET},
        verifier_items=[TargetVerificationError(f"Window leak {CUSTOM_LITERAL_SECRET}")],
    )
    r_ver = h_ver["orch"].run()
    assert r_ver.terminal_status == TaskRunStatus.FAILED
    assert r_ver.reason_code == TerminalReasonCode.OBSERVE_VERIFICATION_FAILED
    dumped_ver = r_ver.model_dump_json()
    assert CUSTOM_LITERAL_SECRET not in dumped_ver
    assert "[REDACTED]" in r_ver.reason


def test_retry_capability_unknown_invalid_wrapped_and_cycle_handling() -> None:
    settings = load_settings(env_file=None)
    stop = EmergencyStopController(session_id="sess-m6-retry-cap")
    consent = ConsentManager(emergency_stop=stop)
    engine = PermissionEngine(settings, task_allowed_apps=("Calculator",), emergency_stop=stop)
    gate = TerminalApprovalGate(settings, emergency_stop=stop, input_fn=lambda _: "y")
    verifier = _ScriptedVerifier([_snap(), _snap()])
    executor = MacOSDesktopExecutor(settings=settings, emergency_stop=stop, target_verifier=verifier)
    auth = RealDesktopAuthorization(
        session_id=stop.session_id,
        task_id="task-m6",
        authorized_app="Calculator",
        authorized_bundle_id="com.apple.calculator",
        allowed_actions=(ActionType.NOOP,),
        authorized_by="human",
        explicit_human_authorization=True,
    )

    def _make_orch(provider: Any, *, max_model_retries: int = 0) -> ExecutionLoopOrchestrator:
        return ExecutionLoopOrchestrator(
            task_id="task-m6",
            task_description="Retry capability test",
            settings=settings,
            emergency_stop=stop,
            target_verifier=verifier,
            model_provider=provider,
            permission_engine=engine,
            approval_gate=gate,
            desktop_executor=executor,
            authorization=auth,
            max_model_retries=max_model_retries,
        )

    # 1. Unknown retry capability with orchestrator retries enabled -> rejected
    unknown_provider = _ScriptedProvider([], declared_max_retries=None)
    assert not hasattr(unknown_provider, "max_retries")
    with pytest.raises(ValueError, match="retry capability is unknown"):
        _make_orch(unknown_provider, max_model_retries=1)

    # 2. Unknown retry capability with orchestrator retries disabled (0) -> permitted
    orch_unknown_ok = _make_orch(unknown_provider, max_model_retries=0)
    assert orch_unknown_ok.effective_max_steps == settings.jarvis_max_steps

    # 3. Invalid capability values rejected even when max_model_retries=0
    for bad_val in (-1, True, False, "1", None):

        class _BadCapProvider(_ScriptedProvider):
            max_retries = bad_val  # type: ignore[assignment]

        with pytest.raises(ValueError, match="invalid max_retries capability"):
            _make_orch(_BadCapProvider([], declared_max_retries=None), max_model_retries=0)

    # 4. Wrapped ConsentedModelProvider with inner retries enabled -> rejected when max_model_retries > 0
    wrapped_retrying = ConsentedModelProvider(
        GeminiModelProvider(settings=settings, max_retries=1),
        consent,
    )
    with pytest.raises(ValueError, match="Overlapping retry configurations"):
        _make_orch(wrapped_retrying, max_model_retries=1)

    # 5. Wrapped ConsentedModelProvider with inner max_retries=0 -> allowed with max_model_retries=1
    wrapped_zero = ConsentedModelProvider(
        GeminiModelProvider(settings=settings, max_retries=0),
        consent,
    )
    orch_wrapped_ok = _make_orch(wrapped_zero, max_model_retries=1)
    assert orch_wrapped_ok.effective_max_steps == settings.jarvis_max_steps

    # 6. Wrapper cycle terminates safely without infinite recursion
    class _CyclicWrapper:
        provider_name = "cyclic"
        model_name = "cyclic-model"

        def __init__(self) -> None:
            self._provider: Any = None

        def propose_action(self, request: ProposalRequest) -> ModelProposalResult:
            raise AssertionError("Not invoked in constructor test")

    w1 = _CyclicWrapper()
    w2 = _CyclicWrapper()
    w1._provider = w2
    w2._provider = w1

    # Cycle yields unknown (None): rejected when max_model_retries=1, permitted when 0
    with pytest.raises(ValueError, match="retry capability is unknown"):
        _make_orch(w1, max_model_retries=1)
    orch_cycle_ok = _make_orch(w1, max_model_retries=0)
    assert orch_cycle_ok.effective_max_steps == settings.jarvis_max_steps
