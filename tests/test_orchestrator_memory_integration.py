"""Milestone 8 Phase 4 mocked integration tests for Level 1 & Level 2 orchestrator memory."""

from __future__ import annotations

import traceback
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from jarvis import (
    REAL_INPUT_ACTIONS_ENABLED,
    ActionPlan,
    ActionProposal,
    ActionType,
    AuditPersistenceError,
    AuditStore,
    BoundedPlanOptIn,
    BoundedPlanOrchestrator,
    EmergencyStopController,
    ExecutionLoopOrchestrator,
    LoopAuditEvent,
    LoopStage,
    MacOSDesktopExecutor,
    ModelProposalResult,
    TokenUsage,
    PermissionEngine,
    PlanProposalResult,
    PlanRequest,
    PlanRunResult,
    ProposalRequest,
    PurgeResult,
    RealDesktopAuthorization,
    SensitiveDataRedactor,
    SQLiteMemoryStore,
    StoredSessionRecord,
    StoredTaskRunDetail,
    StoredTaskRunSummary,
    TargetStateSnapshot,
    TaskRunResult,
    TaskRunStatus,
    TerminalApprovalGate,
    TerminalReasonCode,
    load_settings,
)
from jarvis.orchestrator.loop import _ACTIVE_TASK_KEYS

BASE_TIME = datetime(2027, 1, 1, 15, 0, 0, tzinfo=UTC)
FULL_HASH = "f0e1d2c3b4a5968778695a4b3c2d1e0f00112233445566778899aabbccddeeff"
LITERAL_SECRET = "m8-phase4-literal-secret-773311"


class _FakeVerifier:
    def __init__(self, snapshot: TargetStateSnapshot) -> None:
        self._snapshot = snapshot
        self.calls = 0

    def observe_target_state(self) -> TargetStateSnapshot:
        self.calls += 1
        return self._snapshot


class _FakeModelProvider:
    max_retries = 0

    def __init__(self, proposals: list[ActionProposal]) -> None:
        self._proposals = list(proposals)
        self.calls = 0

    def propose_action(self, request: ProposalRequest) -> ModelProposalResult:
        self.calls += 1
        idx = min(self.calls - 1, len(self._proposals) - 1)
        return ModelProposalResult(
            proposal=self._proposals[idx],
            provider="mock-gemini",
            model_name="mock-gemini",
            latency_ms=4.0,
            usage=TokenUsage(prompt_tokens=40, completion_tokens=15, total_tokens=55),
        )


class _FakePlanProvider:
    max_retries = 0

    def __init__(self, plan: ActionPlan) -> None:
        self._plan = plan
        self.calls = 0

    def propose_plan(self, request: PlanRequest) -> PlanProposalResult:
        self.calls += 1
        return PlanProposalResult(
            plan=self._plan,
            provider="mock-plan-provider",
            model_name="mock-plan-provider",
            latency_ms=5.0,
            usage=TokenUsage(prompt_tokens=60, completion_tokens=25, total_tokens=85),
        )


class _CountingFailingStore:
    """Implements AuditStore protocol; counts save calls and raises or returns invalid ID."""

    def __init__(
        self,
        *,
        error: Exception | None = None,
        return_value: Any = "run-mock-1",
    ) -> None:
        self._error = error
        self._return_value = return_value
        self.save_task_calls = 0
        self.save_plan_calls = 0

    def record_session(self, session_id: str, **kwargs: Any) -> StoredSessionRecord:
        raise NotImplementedError

    def record_emergency_stop(self, session_id: str, **kwargs: Any) -> None:
        raise NotImplementedError

    def save_task_run(self, result: TaskRunResult, **kwargs: Any) -> str:
        self.save_task_calls += 1
        if self._error is not None:
            raise self._error
        return self._return_value

    def save_plan_run(self, result: PlanRunResult, **kwargs: Any) -> str:
        self.save_plan_calls += 1
        if self._error is not None:
            raise self._error
        return self._return_value

    def get_session(self, session_id: str) -> StoredSessionRecord | None:
        return None

    def get_run(self, run_id: str) -> StoredTaskRunDetail | None:
        return None

    def list_runs(self, **kwargs: Any) -> tuple[StoredTaskRunSummary, ...]:
        return ()

    def list_audit_events(self, **kwargs: Any) -> tuple[LoopAuditEvent, ...]:
        return ()

    def delete_run(self, run_id: str) -> bool:
        return False

    def delete_session(self, session_id: str) -> bool:
        return False

    def purge_expired_records(self, **kwargs: Any) -> PurgeResult:
        return PurgeResult(runs_deleted=0, sessions_deleted=0, purged_at=BASE_TIME)

    def close(self) -> None:
        return None


def _make_snapshot(window_title: str = "Calculator") -> TargetStateSnapshot:
    return TargetStateSnapshot(
        app_name="Calculator",
        bundle_id="com.apple.calculator",
        pid=5100,
        window_id="win-5100",
        window_title=window_title,
        screen_state_hash=FULL_HASH,
        captured_at=BASE_TIME,
    )


def _build_l1_orchestrator(
    *,
    session_id: str,
    task_id: str,
    authorized_by: str = "alice",
    proposals: list[ActionProposal] | None = None,
    approve_responses: list[str] | None = None,
    audit_store: Any = None,
    emergency_stop: EmergencyStopController | None = None,
    redactor: SensitiveDataRedactor | None = None,
    task_description: str = "Inspect Calculator safely",
    snapshot: TargetStateSnapshot | None = None,
) -> tuple[ExecutionLoopOrchestrator, _FakeVerifier, _FakeModelProvider, EmergencyStopController]:
    settings = load_settings(env_file=None)
    stop = emergency_stop or EmergencyStopController(
        session_id=session_id,
        authorized_by=authorized_by,
        clock=lambda: BASE_TIME,
    )
    snap = snapshot or _make_snapshot()
    verifier = _FakeVerifier(snap)
    policy = PermissionEngine(settings, emergency_stop=stop, task_allowed_apps=("Calculator",))
    auth = RealDesktopAuthorization(
        session_id=stop.session_id,
        task_id=task_id,
        authorized_app="Calculator",
        authorized_bundle_id="com.apple.calculator",
        allowed_actions=(ActionType.NOOP, ActionType.WAIT, ActionType.FOCUS_APP),
        authorized_by=authorized_by,
        explicit_human_authorization=True,
        granted_at=BASE_TIME,
    )
    responses = iter(approve_responses if approve_responses is not None else ["y", "y"])
    gate = TerminalApprovalGate(
        settings,
        emergency_stop=stop,
        redactor=redactor,
        input_fn=lambda _: next(responses),
        output_fn=lambda _: None,
        clock=lambda: BASE_TIME,
    )
    executor = MacOSDesktopExecutor(
        settings=settings,
        emergency_stop=stop,
        target_verifier=verifier,
        redactor=redactor,
        app_activator=lambda _app, _t: None,
        sleep_fn=lambda _s: None,
        clock=lambda: BASE_TIME,
    )
    props = proposals or [
        ActionProposal(
            proposal_id=f"p-{task_id}-1",
            task_id=task_id,
            step_number=1,
            action_type=ActionType.NOOP,
            target_app="Calculator",
            parameters={"note": "raw-param-secret-value-4455"},
            rationale="Verify Calculator safely",
        ),
        ActionProposal(
            proposal_id=f"p-{task_id}-2",
            task_id=task_id,
            step_number=2,
            action_type=ActionType.COMPLETE,
            target_app="Calculator",
            parameters={},
            rationale="Complete task",
        ),
    ]
    provider = _FakeModelProvider(props)
    orch = ExecutionLoopOrchestrator(
        task_id=task_id,
        task_description=task_description,
        settings=settings,
        emergency_stop=stop,
        target_verifier=verifier,
        model_provider=provider,
        permission_engine=policy,
        approval_gate=gate,
        desktop_executor=executor,
        authorization=auth,
        audit_store=audit_store,
        redactor=redactor,
        clock=lambda: BASE_TIME,
    )
    return orch, verifier, provider, stop


def _build_l2_orchestrator(
    *,
    session_id: str,
    task_id: str,
    authorized_by: str = "alice",
    plan: ActionPlan | None = None,
    approve_response: str = "yes",
    audit_store: Any = None,
    emergency_stop: EmergencyStopController | None = None,
    redactor: SensitiveDataRedactor | None = None,
    task_description: str = "Run bounded Calculator plan",
    snapshot: TargetStateSnapshot | None = None,
) -> tuple[BoundedPlanOrchestrator, _FakeVerifier, _FakePlanProvider, EmergencyStopController]:
    settings = load_settings(env_file=None)
    stop = emergency_stop or EmergencyStopController(
        session_id=session_id,
        authorized_by=authorized_by,
        clock=lambda: BASE_TIME,
    )
    snap = snapshot or _make_snapshot()
    verifier = _FakeVerifier(snap)
    policy = PermissionEngine(settings, emergency_stop=stop, task_allowed_apps=("Calculator",))
    auth = RealDesktopAuthorization(
        session_id=stop.session_id,
        task_id=task_id,
        authorized_app="Calculator",
        authorized_bundle_id="com.apple.calculator",
        allowed_actions=(ActionType.NOOP, ActionType.WAIT, ActionType.FOCUS_APP),
        authorized_by=authorized_by,
        explicit_human_authorization=True,
        granted_at=BASE_TIME,
    )
    opt_in = BoundedPlanOptIn(
        session_id=stop.session_id,
        task_id=task_id,
        authorized_by=authorized_by,
        granted_at=BASE_TIME,
        max_plan_steps=5,
        explicit_level2_opt_in=True,
    )
    gate = TerminalApprovalGate(
        settings,
        emergency_stop=stop,
        redactor=redactor,
        input_fn=lambda _: approve_response,
        output_fn=lambda _: None,
        clock=lambda: BASE_TIME,
    )
    executor = MacOSDesktopExecutor(
        settings=settings,
        emergency_stop=stop,
        target_verifier=verifier,
        redactor=redactor,
        app_activator=lambda _app, _t: None,
        sleep_fn=lambda _s: None,
        clock=lambda: BASE_TIME,
    )
    default_plan = plan or ActionPlan(
        plan_id=f"plan-{task_id}",
        task_id=task_id,
        steps=(
            ActionProposal(
                proposal_id=f"pp-{task_id}-1",
                task_id=task_id,
                step_number=1,
                action_type=ActionType.NOOP,
                target_app="Calculator",
                parameters={"detail_key": "raw-plan-param-secret-6677"},
                rationale="Safe bounded noop",
            ),
            ActionProposal(
                proposal_id=f"pp-{task_id}-2",
                task_id=task_id,
                step_number=2,
                action_type=ActionType.COMPLETE,
                target_app="Calculator",
                parameters={},
                rationale="Finish bounded plan",
            ),
        ),
        summary="Bounded Calculator check",
        created_at=BASE_TIME,
    )
    provider = _FakePlanProvider(default_plan)
    orch = BoundedPlanOrchestrator(
        task_id=task_id,
        task_description=task_description,
        settings=settings,
        opt_in=opt_in,
        emergency_stop=stop,
        target_verifier=verifier,
        plan_provider=provider,
        permission_engine=policy,
        approval_gate=gate,
        desktop_executor=executor,
        authorization=auth,
        audit_store=audit_store,
        redactor=redactor,
        clock=lambda: BASE_TIME,
    )
    return orch, verifier, provider, stop


def test_backward_compatibility_and_audit_store_protocol_validation() -> None:
    assert REAL_INPUT_ACTIONS_ENABLED is False
    assert isinstance(_CountingFailingStore(), AuditStore)

    # audit_store=None preserves existing Level 1 & Level 2 behavior with last_persisted_run_id=None
    l1, _, _, _ = _build_l1_orchestrator(
        session_id="sess-m8p4-compat-l1",
        task_id="task-m8p4-compat-l1",
        audit_store=None,
    )
    r1 = l1.run()
    assert r1.terminal_status == TaskRunStatus.COMPLETED
    assert l1.last_persisted_run_id is None

    l2, _, _, _ = _build_l2_orchestrator(
        session_id="sess-m8p4-compat-l2",
        task_id="task-m8p4-compat-l2",
        audit_store=None,
    )
    r2 = l2.run()
    assert r2.terminal_status == TaskRunStatus.COMPLETED
    assert l2.last_persisted_run_id is None

    # Invalid audit_store fails closed at constructor time with TypeError
    with pytest.raises(TypeError, match="AuditStore"):
        _build_l1_orchestrator(
            session_id="sess-m8p4-bad-store-l1",
            task_id="task-m8p4-bad-store-l1",
            audit_store=object(),
        )
    with pytest.raises(TypeError, match="AuditStore"):
        _build_l2_orchestrator(
            session_id="sess-m8p4-bad-store-l2",
            task_id="task-m8p4-bad-store-l2",
            audit_store="not-a-store",
        )


def test_level1_and_level2_full_lifecycle_persistence_and_raw_redaction(tmp_path: Path) -> None:
    db_path = tmp_path / "m8p4_lifecycle_store" / "jarvis.db"
    redactor = SensitiveDataRedactor(secrets=[LITERAL_SECRET])
    store = SQLiteMemoryStore(
        db_path=db_path,
        retention_days=30,
        redactor=redactor,
        clock=lambda: BASE_TIME,
    )
    try:
        # Level 1 completed run
        l1, _, _, _ = _build_l1_orchestrator(
            session_id="sess-m8p4-l1-ok",
            task_id="task-m8p4-l1-ok",
            audit_store=store,
            redactor=redactor,
            task_description=f"Inspect Calculator {LITERAL_SECRET}",
            snapshot=_make_snapshot(window_title=f"Calc {LITERAL_SECRET}"),
        )
        res1 = l1.run()
        assert res1.terminal_status == TaskRunStatus.COMPLETED
        assert l1.last_persisted_run_id is not None

        detail1 = store.get_run(l1.last_persisted_run_id)
        assert detail1 is not None
        assert detail1.summary.autonomy_level == 1
        assert detail1.summary.terminal_status == TaskRunStatus.COMPLETED
        assert detail1.summary.steps_attempted == 2
        assert detail1.summary.steps_completed == 2
        assert len(detail1.step_records) == 2
        assert len(detail1.audit_events) == len(res1.audit_events)
        assert store.get_session("sess-m8p4-l1-ok") is not None

        # Level 2 completed run
        l2, _, _, _ = _build_l2_orchestrator(
            session_id="sess-m8p4-l2-ok",
            task_id="task-m8p4-l2-ok",
            audit_store=store,
            redactor=redactor,
            task_description=f"Bounded plan {LITERAL_SECRET}",
            snapshot=_make_snapshot(window_title=f"Calc {LITERAL_SECRET}"),
        )
        res2 = l2.run()
        assert res2.terminal_status == TaskRunStatus.COMPLETED
        assert l2.last_persisted_run_id is not None

        detail2 = store.get_run(l2.last_persisted_run_id)
        assert detail2 is not None
        assert detail2.summary.autonomy_level == 2
        assert detail2.summary.plan_id == "plan-task-m8p4-l2-ok"
        assert detail2.summary.plan_fingerprint_prefix is not None
        assert len(detail2.summary.plan_fingerprint_prefix) == 12
        assert detail2.summary.plan_approved is True
        assert detail2.summary.steps_planned == 2
        assert detail2.summary.steps_completed == 2

        # Raw-byte redaction scan across .db, -wal, and -shm
        forbidden = (
            LITERAL_SECRET.encode("utf-8"),
            b"raw-param-secret-value-4455",
            b"raw-plan-param-secret-6677",
            FULL_HASH.encode("utf-8"),
        )
        for path in (db_path, Path(f"{db_path}-wal"), Path(f"{db_path}-shm")):
            if path.exists():
                raw = path.read_bytes()
                for forbidden_bytes in forbidden:
                    assert forbidden_bytes not in raw, f"Leaked {forbidden_bytes!r} in {path.name}"
    finally:
        store.close()


def test_non_completed_outcomes_and_emergency_stop_latching_persisted(tmp_path: Path) -> None:
    db_path = tmp_path / "m8p4_terminal_store" / "jarvis.db"
    store = SQLiteMemoryStore(db_path=db_path, retention_days=30, clock=lambda: BASE_TIME)
    try:
        # 1. Level 1 user-denied approval -> REJECTED persisted
        l1_deny, _, _, _ = _build_l1_orchestrator(
            session_id="sess-m8p4-deny",
            task_id="task-m8p4-deny",
            approve_responses=["n"],
            audit_store=store,
        )
        res_deny = l1_deny.run()
        assert res_deny.terminal_status == TaskRunStatus.REJECTED
        assert l1_deny.last_persisted_run_id is not None
        stored_deny = store.get_run(l1_deny.last_persisted_run_id)
        assert stored_deny is not None
        assert stored_deny.summary.terminal_status == TaskRunStatus.REJECTED

        # 2. Level 1 pre-step emergency stop -> ABORTED / EMERGENCY_STOP latches session
        stop_l1 = EmergencyStopController(
            session_id="sess-m8p4-stop-l1",
            authorized_by="alice",
            clock=lambda: BASE_TIME,
        )
        stop_l1.trigger("Operator pressed emergency stop")
        l1_stop, _, _, _ = _build_l1_orchestrator(
            session_id="sess-m8p4-stop-l1",
            task_id="task-m8p4-stop-l1",
            emergency_stop=stop_l1,
            audit_store=store,
        )
        res_stop1 = l1_stop.run()
        assert res_stop1.terminal_status == TaskRunStatus.ABORTED
        assert res_stop1.reason_code == TerminalReasonCode.EMERGENCY_STOP
        sess1 = store.get_session("sess-m8p4-stop-l1")
        assert sess1 is not None and sess1.emergency_stop_triggered is True

        # 3. Level 2 user-denied plan approval -> REJECTED persisted with plan_approved=False
        l2_deny, _, _, _ = _build_l2_orchestrator(
            session_id="sess-m8p4-deny-l2",
            task_id="task-m8p4-deny-l2",
            approve_response="no",
            audit_store=store,
        )
        res_deny2 = l2_deny.run()
        assert res_deny2.terminal_status == TaskRunStatus.REJECTED
        assert l2_deny.last_persisted_run_id is not None
        stored_deny2 = store.get_run(l2_deny.last_persisted_run_id)
        assert stored_deny2 is not None
        assert stored_deny2.summary.autonomy_level == 2
        assert stored_deny2.summary.terminal_status == TaskRunStatus.REJECTED
        assert stored_deny2.summary.plan_approved is False

        # 4. Level 2 pre-plan emergency stop -> ABORTED / EMERGENCY_STOP latches session
        stop_l2 = EmergencyStopController(
            session_id="sess-m8p4-stop-l2",
            authorized_by="alice",
            clock=lambda: BASE_TIME,
        )
        stop_l2.trigger("Operator stopped plan")
        l2_stop, _, _, _ = _build_l2_orchestrator(
            session_id="sess-m8p4-stop-l2",
            task_id="task-m8p4-stop-l2",
            emergency_stop=stop_l2,
            audit_store=store,
        )
        res_stop2 = l2_stop.run()
        assert res_stop2.terminal_status == TaskRunStatus.ABORTED
        assert res_stop2.reason_code == TerminalReasonCode.EMERGENCY_STOP
        sess2 = store.get_session("sess-m8p4-stop-l2")
        assert sess2 is not None and sess2.emergency_stop_triggered is True
    finally:
        store.close()


def test_storage_failure_raises_redacted_audit_persistence_error_without_chaining_or_retries() -> (
    None
):
    redactor = SensitiveDataRedactor(secrets=[LITERAL_SECRET])

    # Level 1 persistence failure
    failing_store_l1 = _CountingFailingStore(
        error=RuntimeError(f"disk full while writing {LITERAL_SECRET}")
    )
    l1, _, provider_l1, _ = _build_l1_orchestrator(
        session_id="sess-m8p4-fail-l1",
        task_id="task-m8p4-fail-l1",
        audit_store=failing_store_l1,
        redactor=redactor,
    )
    with pytest.raises(AuditPersistenceError) as exc_l1:
        l1.run()

    err1 = exc_l1.value
    assert isinstance(err1.run_result, TaskRunResult)
    assert err1.run_result.terminal_status == TaskRunStatus.COMPLETED
    assert l1.last_persisted_run_id is None
    assert failing_store_l1.save_task_calls == 1
    assert provider_l1.calls == 2  # Exactly NOOP + COMPLETE; zero retries after persistence error
    assert err1.__cause__ is None
    assert err1.__context__ is None
    formatted_tb1 = "".join(traceback.format_exception(err1))
    assert LITERAL_SECRET not in str(err1)
    assert LITERAL_SECRET not in formatted_tb1
    assert "[REDACTED]" in str(err1)
    assert ("sess-m8p4-fail-l1", "task-m8p4-fail-l1") not in _ACTIVE_TASK_KEYS

    # Level 2 persistence failure
    failing_store_l2 = _CountingFailingStore(
        error=RuntimeError(f"sqlite locked with {LITERAL_SECRET}")
    )
    l2, _, provider_l2, _ = _build_l2_orchestrator(
        session_id="sess-m8p4-fail-l2",
        task_id="task-m8p4-fail-l2",
        audit_store=failing_store_l2,
        redactor=redactor,
    )
    with pytest.raises(AuditPersistenceError) as exc_l2:
        l2.run()

    err2 = exc_l2.value
    assert isinstance(err2.run_result, PlanRunResult)
    assert err2.run_result.terminal_status == TaskRunStatus.COMPLETED
    assert l2.last_persisted_run_id is None
    assert failing_store_l2.save_plan_calls == 1
    assert provider_l2.calls == 1  # Single plan proposal; zero retries
    assert err2.__cause__ is None
    assert err2.__context__ is None
    formatted_tb2 = "".join(traceback.format_exception(err2))
    assert LITERAL_SECRET not in str(err2)
    assert LITERAL_SECRET not in formatted_tb2
    assert "[REDACTED]" in str(err2)
    assert ("sess-m8p4-fail-l2", "task-m8p4-fail-l2") not in _ACTIVE_TASK_KEYS

    # Invalid blank run_id returned by store -> fail closed with AuditPersistenceError (L1 & L2)
    blank_id_store_l1 = _CountingFailingStore(return_value="   ")
    l1_blank, _, _, _ = _build_l1_orchestrator(
        session_id="sess-m8p4-blank-id-l1",
        task_id="task-m8p4-blank-id-l1",
        audit_store=blank_id_store_l1,
    )
    with pytest.raises(AuditPersistenceError, match="invalid run_id"):
        l1_blank.run()
    assert l1_blank.last_persisted_run_id is None

    blank_id_store_l2 = _CountingFailingStore(return_value="   ")
    l2_blank, _, _, _ = _build_l2_orchestrator(
        session_id="sess-m8p4-blank-id-l2",
        task_id="task-m8p4-blank-id-l2",
        audit_store=blank_id_store_l2,
    )
    with pytest.raises(AuditPersistenceError, match="invalid run_id"):
        l2_blank.run()
    assert l2_blank.last_persisted_run_id is None


def test_conflicting_session_identity_and_non_authoritative_memory(tmp_path: Path) -> None:
    db_path = tmp_path / "m8p4_auth_store" / "jarvis.db"
    store = SQLiteMemoryStore(db_path=db_path, retention_days=30, clock=lambda: BASE_TIME)
    try:
        # 1. Seed session owned by alice
        store.record_session("sess-m8p4-conflict", authorized_by="alice", created_at=BASE_TIME)

        # Orchestrator bound to mallory attempting to persist under same session_id -> fail loud
        l1_conflict, _, _, _ = _build_l1_orchestrator(
            session_id="sess-m8p4-conflict",
            task_id="task-m8p4-conflict",
            authorized_by="mallory",
            audit_store=store,
        )
        with pytest.raises(AuditPersistenceError, match="StorageSecurityError") as exc_conf:
            l1_conflict.run()
        assert exc_conf.value.__cause__ is None
        assert exc_conf.value.__context__ is None
        assert l1_conflict.last_persisted_run_id is None
        # Original session remains uncorrupted and owned by alice
        stored_sess = store.get_session("sess-m8p4-conflict")
        assert stored_sess is not None and stored_sess.authorized_by == "alice"

        # 2. Non-authoritative memory: persisting an approved run NEVER skips approval on next run
        l1_first, _, _, _ = _build_l1_orchestrator(
            session_id="sess-m8p4-nonauth-1",
            task_id="task-m8p4-nonauth-1",
            approve_responses=["y", "y"],
            audit_store=store,
        )
        res_first = l1_first.run()
        assert res_first.terminal_status == TaskRunStatus.COMPLETED
        assert l1_first.last_persisted_run_id is not None

        # Second run with same task_description & store MUST still require fresh human approval
        l1_second, _, _, _ = _build_l1_orchestrator(
            session_id="sess-m8p4-nonauth-2",
            task_id="task-m8p4-nonauth-2",
            approve_responses=["n"],  # User denies -> MUST reject despite persisted history!
            audit_store=store,
        )
        res_second = l1_second.run()
        assert res_second.terminal_status == TaskRunStatus.REJECTED
        assert res_second.reason_code == TerminalReasonCode.APPROVAL_DENIED
        assert res_second.steps_completed == 0
    finally:
        store.close()
