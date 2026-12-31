"""Milestone 5 desktop executor tests (100% mocked backends — zero real OS interaction)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import ValidationError

from jarvis.config import load_settings
from jarvis.executor import (
    M5_ALLOWED_DESKTOP_ACTIONS,
    REAL_INPUT_ACTIONS_ENABLED,
    AppIdentity,
    DesktopAuthorizationError,
    DesktopExecutionStatus,
    DesktopExecutor,
    InputActionDisabledError,
    MacOSDesktopExecutor,
    MockChunkedTextGuard,
    RealDesktopAuthorization,
    TargetStateVerifier,
)
from jarvis.safety import EmergencyStopController
from jarvis.schemas import (
    ActionProposal,
    ActionType,
    ApprovalDecision,
    ApprovalStatus,
    TargetStateSnapshot,
)

FIXED_NOW = datetime(2026, 12, 31, 16, 0, 0, tzinfo=UTC)
HASH_A = "a" * 64
HASH_B = "b" * 64


def _snapshot(
    *,
    app_name: str = "Finder",
    bundle_id: str = "com.apple.finder",
    pid: int = 1001,
    window_id: str = "win-101",
    window_title: str = "Desktop",
    screen_state_hash: str = HASH_A,
) -> TargetStateSnapshot:
    return TargetStateSnapshot(
        app_name=app_name,
        bundle_id=bundle_id,
        pid=pid,
        window_id=window_id,
        window_title=window_title,
        screen_state_hash=screen_state_hash,
        captured_at=FIXED_NOW,
    )


def _app_id(
    *,
    app_name: str = "Calculator",
    bundle_id: str = "com.apple.calculator",
    pid: int = 2002,
    window_id: str = "win-202",
    window_title: str = "Calculator",
) -> AppIdentity:
    return AppIdentity(
        app_name=app_name,
        bundle_id=bundle_id,
        pid=pid,
        window_id=window_id,
        window_title=window_title,
    )


class _FakeTargetVerifier:
    def __init__(
        self,
        snapshot: TargetStateSnapshot | Exception,
        frontmost: AppIdentity | Exception | list[AppIdentity | Exception] | None = None,
    ) -> None:
        self.snapshot = snapshot
        if isinstance(frontmost, list):
            self._frontmost_queue = list(frontmost)
        elif frontmost is not None:
            self._frontmost_queue = [frontmost]
        else:
            self._frontmost_queue = [_app_id()]

    def observe_target_state(self) -> TargetStateSnapshot:
        if isinstance(self.snapshot, Exception):
            raise self.snapshot
        return self.snapshot

    def observe_frontmost_app(self) -> AppIdentity:
        item = (
            self._frontmost_queue.pop(0)
            if len(self._frontmost_queue) > 1
            else self._frontmost_queue[0]
        )
        if isinstance(item, Exception):
            raise item
        return item


def _make_approval(
    proposal: ActionProposal,
    *,
    session_id: str = "sess-m5",
    snapshot: TargetStateSnapshot | None = None,
    status: ApprovalStatus = ApprovalStatus.APPROVED,
    expires_at: datetime | None = None,
) -> ApprovalDecision:
    return ApprovalDecision(
        proposal_id=proposal.proposal_id,
        proposal_fingerprint=proposal.payload_fingerprint(),
        status=status,
        decided_at=FIXED_NOW,
        task_id=proposal.task_id,
        session_id=session_id,
        step_number=proposal.step_number,
        expires_at=expires_at or (FIXED_NOW + timedelta(seconds=60)),
        target_snapshot=snapshot,
    )


def _make_auth(
    *,
    session_id: str = "sess-m5",
    task_id: str = "task-m5",
    authorized_app: str = "Calculator",
    authorized_bundle_id: str | None = "com.apple.calculator",
    allowed_actions: tuple[ActionType, ...] = (
        ActionType.NOOP,
        ActionType.WAIT,
        ActionType.FOCUS_APP,
    ),
) -> RealDesktopAuthorization:
    return RealDesktopAuthorization(
        session_id=session_id,
        task_id=task_id,
        authorized_app=authorized_app,
        authorized_bundle_id=authorized_bundle_id,
        allowed_actions=allowed_actions,
        authorized_by="human-operator",
        explicit_human_authorization=True,
        granted_at=FIXED_NOW,
    )


def test_real_click_and_type_text_are_hard_disabled_and_cannot_be_unlocked() -> None:
    assert REAL_INPUT_ACTIONS_ENABLED is False
    assert ActionType.CLICK not in M5_ALLOWED_DESKTOP_ACTIONS
    assert ActionType.TYPE_TEXT not in M5_ALLOWED_DESKTOP_ACTIONS

    # RealDesktopAuthorization rejects click and type_text at schema validation
    with pytest.raises(ValidationError, match="cannot be authorized in Milestone 5"):
        _make_auth(allowed_actions=(ActionType.CLICK,))
    with pytest.raises(ValidationError, match="cannot be authorized in Milestone 5"):
        _make_auth(allowed_actions=(ActionType.TYPE_TEXT,))

    settings = load_settings(env_file=None)
    stop = EmergencyStopController(session_id="sess-m5")
    verifier = _FakeTargetVerifier(_snapshot())
    executor = MacOSDesktopExecutor(
        settings,
        emergency_stop=stop,
        target_verifier=verifier,
        app_activator=lambda _app, _t: None,
        clock=lambda: FIXED_NOW,
    )
    assert isinstance(executor, DesktopExecutor)
    assert isinstance(verifier, TargetStateVerifier)

    auth = _make_auth()
    for action_type, params in (
        (ActionType.CLICK, {"x": 100, "y": 100, "enable_real_input": True}),
        (ActionType.TYPE_TEXT, {"text": "hello", "override_lock": True}),
    ):
        prop = ActionProposal(
            proposal_id=f"prop-{action_type.value}",
            task_id="task-m5",
            step_number=1,
            action_type=action_type,
            target_app="Calculator",
            parameters=params,
            rationale="Attempt blocked input action.",
        )
        decision = _make_approval(prop, snapshot=_snapshot())
        with pytest.raises(InputActionDisabledError, match="hard-disabled in Milestone 5"):
            executor.execute_approved(prop, decision, authorization=auth, now=FIXED_NOW)


def test_separate_real_desktop_authorization_and_sensitive_app_restrictions() -> None:
    # Sensitive apps cannot even be placed in RealDesktopAuthorization
    with pytest.raises(ValidationError, match="prohibited"):
        _make_auth(authorized_app="Terminal")
    with pytest.raises(ValidationError, match="prohibited"):
        _make_auth(authorized_app="1Password")

    settings = load_settings(env_file=None)
    stop = EmergencyStopController(session_id="sess-m5")
    executor = MacOSDesktopExecutor(
        settings,
        emergency_stop=stop,
        target_verifier=_FakeTargetVerifier(_snapshot()),
        app_activator=lambda _app, _t: None,
        clock=lambda: FIXED_NOW,
    )
    prop = ActionProposal(
        proposal_id="prop-auth",
        task_id="task-m5",
        step_number=1,
        action_type=ActionType.NOOP,
        target_app="Calculator",
        rationale="No-op check.",
    )
    decision = _make_approval(prop, snapshot=_snapshot())

    # Wrong session_id
    with pytest.raises(DesktopAuthorizationError, match="session_id"):
        executor.execute_approved(
            prop, decision, authorization=_make_auth(session_id="sess-other"), now=FIXED_NOW
        )

    # Wrong task_id
    with pytest.raises(DesktopAuthorizationError, match="task_id"):
        executor.execute_approved(
            prop, decision, authorization=_make_auth(task_id="task-other"), now=FIXED_NOW
        )

    # Wrong authorized_app
    with pytest.raises(DesktopAuthorizationError, match="authorized_app"):
        executor.execute_approved(
            prop, decision, authorization=_make_auth(authorized_app="Notes"), now=FIXED_NOW
        )

    # Action excluded from authorization
    with pytest.raises(DesktopAuthorizationError, match="allowed_actions"):
        executor.execute_approved(
            prop,
            decision,
            authorization=_make_auth(allowed_actions=(ActionType.WAIT,)),
            now=FIXED_NOW,
        )


@pytest.mark.parametrize(
    "drift_kwargs",
    [
        {"app_name": "Safari"},
        {"bundle_id": "com.apple.Safari"},
        {"pid": 9999},
        {"window_id": "win-999"},
        {"window_title": "Changed Window Title"},
        {"screen_state_hash": HASH_B},
    ],
)
def test_stable_target_identity_drift_fails_closed_and_invalidates_approval(
    drift_kwargs: dict[str, Any],
) -> None:
    field_name = next(iter(drift_kwargs))
    session_id = f"sess-m5-drift-{field_name}"
    settings = load_settings(env_file=None)
    stop = EmergencyStopController(session_id=session_id)
    approved_snap = _snapshot()
    drifted_snap = _snapshot(**drift_kwargs)
    verifier = _FakeTargetVerifier(drifted_snap)
    activations: list[str] = []

    executor = MacOSDesktopExecutor(
        settings,
        emergency_stop=stop,
        target_verifier=verifier,
        app_activator=lambda app, _t: activations.append(app),
        clock=lambda: FIXED_NOW,
    )
    prop = ActionProposal(
        proposal_id=f"prop-drift-{field_name}",
        task_id="task-m5",
        step_number=1,
        action_type=ActionType.FOCUS_APP,
        target_app="Calculator",
        rationale="Focus Calculator from verified Finder state.",
    )
    decision = _make_approval(prop, session_id=session_id, snapshot=approved_snap)
    auth = _make_auth(session_id=session_id)

    result = executor.execute_approved(prop, decision, authorization=auth, now=FIXED_NOW)
    assert result.status == DesktopExecutionStatus.ABORTED_TARGET_CHANGED
    assert result.executed is False
    assert result.approval_invalidated is True
    assert result.auto_retry_allowed is False
    assert activations == []

    # Even if live target reverts back to approved_snap, the invalidated approval CANNOT be reused
    verifier.snapshot = approved_snap
    with pytest.raises(PermissionError, match="already been consumed or invalidated"):
        executor.execute_approved(prop, decision, authorization=auth, now=FIXED_NOW)


def test_unreliable_target_identity_fails_closed_and_invalidates_approval() -> None:
    settings = load_settings(env_file=None)
    stop = EmergencyStopController(session_id="sess-m5")
    verifier = _FakeTargetVerifier(RuntimeError("Accessibility/WindowServer unavailable"))
    activations: list[str] = []

    executor = MacOSDesktopExecutor(
        settings,
        emergency_stop=stop,
        target_verifier=verifier,
        app_activator=lambda app, _t: activations.append(app),
        clock=lambda: FIXED_NOW,
    )
    prop = ActionProposal(
        proposal_id="prop-unverifiable",
        task_id="task-m5",
        step_number=1,
        action_type=ActionType.FOCUS_APP,
        target_app="Calculator",
        rationale="Focus Calculator.",
    )
    decision = _make_approval(prop, snapshot=_snapshot())

    result = executor.execute_approved(prop, decision, authorization=_make_auth(), now=FIXED_NOW)
    assert result.status == DesktopExecutionStatus.ABORTED_VERIFICATION_FAILED
    assert result.executed is False
    assert result.approval_invalidated is True
    assert activations == []


def test_focus_app_destination_verification_success_and_unexpected_focus_abort() -> None:
    settings = load_settings(env_file=None)
    stop = EmergencyStopController(session_id="sess-m5")
    auth = _make_auth(authorized_app="Calculator", authorized_bundle_id="com.apple.calculator")

    # 1. Success: source matches, activator called once, destination matches app + bundle_id
    activations: list[str] = []
    verifier_ok = _FakeTargetVerifier(
        snapshot=_snapshot(),
        frontmost=_app_id(app_name="Calculator", bundle_id="com.apple.calculator", pid=4200),
    )
    exec_ok = MacOSDesktopExecutor(
        settings,
        emergency_stop=stop,
        target_verifier=verifier_ok,
        app_activator=lambda app, _t: activations.append(app),
        clock=lambda: FIXED_NOW,
    )
    p1 = ActionProposal(
        proposal_id="prop-focus-ok",
        task_id="task-m5",
        step_number=1,
        action_type=ActionType.FOCUS_APP,
        target_app="Calculator",
        rationale="Focus Calculator.",
    )
    r1 = exec_ok.execute_approved(p1, _make_approval(p1, snapshot=_snapshot()), authorization=auth)
    assert r1.status == DesktopExecutionStatus.EXECUTED
    assert r1.executed is True
    assert r1.partial is False
    assert activations == ["Calculator"]

    # 2. Unexpected destination focus (e.g. popup/other app stole focus) -> ABORTED_UNEXPECTED_FOCUS,
    #    partial=True, approval invalidated, ZERO automatic retries
    activations_bad: list[str] = []
    verifier_bad = _FakeTargetVerifier(
        snapshot=_snapshot(),
        frontmost=_app_id(app_name="Safari", bundle_id="com.apple.Safari", pid=5555),
    )
    exec_bad = MacOSDesktopExecutor(
        settings,
        emergency_stop=stop,
        target_verifier=verifier_bad,
        app_activator=lambda app, _t: activations_bad.append(app),
        clock=lambda: FIXED_NOW,
    )
    p2 = ActionProposal(
        proposal_id="prop-focus-stolen",
        task_id="task-m5",
        step_number=2,
        action_type=ActionType.FOCUS_APP,
        target_app="Calculator",
        rationale="Focus Calculator.",
    )
    d2 = _make_approval(p2, snapshot=_snapshot())
    r2 = exec_bad.execute_approved(p2, d2, authorization=auth)
    assert r2.status == DesktopExecutionStatus.ABORTED_UNEXPECTED_FOCUS
    assert r2.executed is True
    assert r2.partial is True
    assert r2.approval_invalidated is True
    assert r2.auto_retry_allowed is False
    assert activations_bad == ["Calculator"]  # Called once; never auto-retried

    with pytest.raises(PermissionError, match="already been consumed or invalidated"):
        exec_bad.execute_approved(p2, d2, authorization=auth)


def test_noop_and_wait_partial_interruption_on_emergency_stop() -> None:
    settings = load_settings(env_file=None)
    stop = EmergencyStopController(session_id="sess-m5")
    auth = _make_auth()

    sleeps: list[float] = []

    def _sleep_and_stop(duration: float) -> None:
        sleeps.append(duration)
        if len(sleeps) == 1:
            stop.trigger("Operator triggered emergency stop mid-wait")

    executor = MacOSDesktopExecutor(
        settings,
        emergency_stop=stop,
        target_verifier=_FakeTargetVerifier(_snapshot()),
        app_activator=lambda _app, _t: None,
        sleep_fn=_sleep_and_stop,
        clock=lambda: FIXED_NOW,
        wait_slice_seconds=0.05,
    )

    # 1. noop succeeds before stop
    p_noop = ActionProposal(
        proposal_id="prop-noop",
        task_id="task-m5",
        step_number=1,
        action_type=ActionType.NOOP,
        target_app="Calculator",
        rationale="Safe no-op.",
    )
    r_noop = executor.execute_approved(
        p_noop, _make_approval(p_noop, snapshot=_snapshot()), authorization=auth
    )
    assert r_noop.status == DesktopExecutionStatus.EXECUTED
    assert r_noop.executed is True

    # 2. wait is interrupted after 1/4 slices -> reports PARTIAL accurately, no auto-retry
    p_wait = ActionProposal(
        proposal_id="prop-wait",
        task_id="task-m5",
        step_number=2,
        action_type=ActionType.WAIT,
        target_app="Calculator",
        parameters={"seconds": 0.2},
        rationale="Short bounded wait.",
    )
    r_wait = executor.execute_approved(
        p_wait, _make_approval(p_wait, snapshot=_snapshot()), authorization=auth
    )
    assert stop.is_triggered is True
    assert r_wait.status == DesktopExecutionStatus.PARTIAL
    assert r_wait.executed is True
    assert r_wait.partial is True
    assert r_wait.completed_chunks == 1
    assert r_wait.total_chunks == 4
    assert r_wait.approval_invalidated is True
    assert r_wait.auto_retry_allowed is False
    assert len(sleeps) == 1


def test_mock_chunked_text_guard_rechecks_focus_and_emergency_stop_between_chunks() -> None:
    expected = _app_id(
        app_name="Notes",
        bundle_id="com.apple.Notes",
        pid=3003,
        window_id="win-notes-1",
        window_title="Draft Note",
    )
    prop = ActionProposal(
        proposal_id="prop-chunk-1",
        task_id="task-chunk",
        step_number=1,
        action_type=ActionType.TYPE_TEXT,
        target_app="Notes",
        parameters={"text": "abcdefgh12345678zzzz"},
        rationale="Mocked chunked typing verification.",
    )

    # 1. Focus changes between chunk 1 and chunk 2 -> halts immediately, accurate partial report
    stop1 = EmergencyStopController(session_id="sess-chunk-1")
    stolen = _app_id(
        app_name="Safari",
        bundle_id="com.apple.Safari",
        pid=8888,
        window_id="win-safari",
        window_title="Login",
    )
    written1: list[str] = []
    guard1 = MockChunkedTextGuard(
        emergency_stop=stop1,
        target_verifier=_FakeTargetVerifier(_snapshot(), frontmost=[expected, stolen]),
        chunk_writer=written1.append,
        chunk_size=8,
        clock=lambda: FIXED_NOW,
    )
    res1 = guard1.run_mock_chunked_text(prop, expected, "abcdefgh12345678zzzz")
    assert res1.status == DesktopExecutionStatus.PARTIAL
    assert res1.executed is True
    assert res1.partial is True
    assert res1.completed_chunks == 1
    assert res1.total_chunks == 3
    assert res1.approval_invalidated is True
    assert res1.auto_retry_allowed is False
    assert written1 == ["abcdefgh"]

    # 2. Emergency stop triggered between chunk 2 and chunk 3 -> halts immediately
    stop2 = EmergencyStopController(session_id="sess-chunk-2")
    written2: list[str] = []

    def _write_and_stop(chunk: str) -> None:
        written2.append(chunk)
        if len(written2) == 2:
            stop2.trigger("Emergency stop between typing chunks")

    guard2 = MockChunkedTextGuard(
        emergency_stop=stop2,
        target_verifier=_FakeTargetVerifier(_snapshot(), frontmost=expected),
        chunk_writer=_write_and_stop,
        chunk_size=8,
        clock=lambda: FIXED_NOW,
    )
    res2 = guard2.run_mock_chunked_text(prop, expected, "abcdefgh12345678zzzz")
    assert res2.status == DesktopExecutionStatus.PARTIAL
    assert res2.completed_chunks == 2
    assert res2.total_chunks == 3
    assert res2.auto_retry_allowed is False
    assert written2 == ["abcdefgh", "12345678"]


def test_approval_consumed_by_executor_a_cannot_be_reused_by_executor_b_in_same_session() -> None:
    settings = load_settings(env_file=None)
    stop = EmergencyStopController(session_id="sess-shared-ledger-01")
    auth = _make_auth(session_id="sess-shared-ledger-01")

    activations_a: list[str] = []
    activations_b: list[str] = []

    executor_a = MacOSDesktopExecutor(
        settings,
        emergency_stop=stop,
        target_verifier=_FakeTargetVerifier(
            snapshot=_snapshot(),
            frontmost=_app_id(app_name="Calculator", bundle_id="com.apple.calculator", pid=4200),
        ),
        app_activator=lambda app, _t: activations_a.append(app),
        clock=lambda: FIXED_NOW,
    )
    executor_b = MacOSDesktopExecutor(
        settings,
        emergency_stop=stop,
        target_verifier=_FakeTargetVerifier(
            snapshot=_snapshot(),
            frontmost=_app_id(app_name="Calculator", bundle_id="com.apple.calculator", pid=4200),
        ),
        app_activator=lambda app, _t: activations_b.append(app),
        clock=lambda: FIXED_NOW,
    )

    prop = ActionProposal(
        proposal_id="prop-cross-exec-1",
        task_id="task-m5",
        step_number=1,
        action_type=ActionType.FOCUS_APP,
        target_app="Calculator",
        rationale="Focus Calculator once.",
    )
    decision = _make_approval(prop, session_id="sess-shared-ledger-01", snapshot=_snapshot())

    # 1. Executor A executes and consumes the approval
    res_a = executor_a.execute_approved(prop, decision, authorization=auth, now=FIXED_NOW)
    assert res_a.status == DesktopExecutionStatus.EXECUTED
    assert activations_a == ["Calculator"]

    # 2. Executor B (separate instance, same session) MUST reject reuse of that approval
    with pytest.raises(PermissionError, match="already been consumed or invalidated"):
        executor_b.execute_approved(prop, decision, authorization=auth, now=FIXED_NOW)
    assert activations_b == []

    # 3. Also verify drift invalidation on Executor A blocks reuse on Executor B
    prop_drift = ActionProposal(
        proposal_id="prop-cross-exec-2",
        task_id="task-m5",
        step_number=2,
        action_type=ActionType.FOCUS_APP,
        target_app="Calculator",
        rationale="Focus Calculator after drift.",
    )
    decision_drift = _make_approval(
        prop_drift, session_id="sess-shared-ledger-01", snapshot=_snapshot()
    )
    executor_a_drift = MacOSDesktopExecutor(
        settings,
        emergency_stop=stop,
        target_verifier=_FakeTargetVerifier(snapshot=_snapshot(window_title="Popup")),
        app_activator=lambda app, _t: activations_a.append(app),
        clock=lambda: FIXED_NOW,
    )
    drift_res = executor_a_drift.execute_approved(
        prop_drift, decision_drift, authorization=auth, now=FIXED_NOW
    )
    assert drift_res.status == DesktopExecutionStatus.ABORTED_TARGET_CHANGED
    assert drift_res.approval_invalidated is True

    with pytest.raises(PermissionError, match="already been consumed or invalidated"):
        executor_b.execute_approved(prop_drift, decision_drift, authorization=auth, now=FIXED_NOW)
    assert activations_b == []


def test_focus_app_requires_destination_bundle_id_and_rejects_spoofed_bundle() -> None:
    # 1. RealDesktopAuthorization rejects focus_app without authorized_bundle_id
    with pytest.raises(ValidationError, match="authorized_bundle_id is required"):
        _make_auth(
            authorized_app="Calculator",
            authorized_bundle_id=None,
            allowed_actions=(ActionType.FOCUS_APP,),
        )

    # 2. Matching app_name ('Calculator') with spoofed/mismatched bundle_id MUST abort
    settings = load_settings(env_file=None)
    stop = EmergencyStopController(session_id="sess-bundle-spoof")
    auth = _make_auth(
        session_id="sess-bundle-spoof",
        authorized_app="Calculator",
        authorized_bundle_id="com.apple.calculator",
    )
    verifier = _FakeTargetVerifier(
        snapshot=_snapshot(),
        frontmost=_app_id(
            app_name="Calculator",
            bundle_id="com.untrusted.spoofed-calculator",
            pid=7777,
        ),
    )
    executor = MacOSDesktopExecutor(
        settings,
        emergency_stop=stop,
        target_verifier=verifier,
        app_activator=lambda _app, _t: None,
        clock=lambda: FIXED_NOW,
    )
    prop = ActionProposal(
        proposal_id="prop-spoof",
        task_id="task-m5",
        step_number=1,
        action_type=ActionType.FOCUS_APP,
        target_app="Calculator",
        rationale="Focus Calculator.",
    )
    decision = _make_approval(prop, session_id="sess-bundle-spoof", snapshot=_snapshot())

    result = executor.execute_approved(prop, decision, authorization=auth, now=FIXED_NOW)
    assert result.status == DesktopExecutionStatus.ABORTED_UNEXPECTED_FOCUS
    assert result.executed is True
    assert result.partial is True
    assert result.approval_invalidated is True
    assert result.auto_retry_allowed is False

