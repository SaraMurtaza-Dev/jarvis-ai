"""Milestone 9 Phase 3 tests: API config, schemas, auth, audit/retention routes & approval broker."""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from jarvis import (
    REAL_INPUT_ACTIONS_ENABLED,
    ActionPlan,
    ActionProposal,
    ActionRiskTier,
    ActionType,
    ApprovalBrokerError,
    ApprovalDecisionRequest,
    ApprovalStatus,
    EmergencyStopController,
    EmergencyStopResponse,
    LoopAuditEvent,
    LoopStage,
    LoopStepRecord,
    PendingApprovalBroker,
    PlanValidationResult,
    PolicyEvaluation,
    RunListResponse,
    SensitiveDataRedactor,
    SQLiteMemoryStore,
    StepOutcomeStatus,
    StorageError,
    SubmitTaskRequest,
    TargetStateSnapshot,
    TaskRunResult,
    TaskRunStatus,
    TerminalReasonCode,
    create_app,
    load_settings,
)

BASE_TIME = datetime(2027, 1, 1, 16, 0, 0, tzinfo=UTC)
FULL_HASH = "1234567890abcdef1234567890abcdef1234567890abcdef1234567890abcdef"
LITERAL_SECRET = "m9-phase3-literal-secret-998877"
API_TOKEN = "test-local-jarvis-api-token-abc123"


def _make_snapshot() -> TargetStateSnapshot:
    return TargetStateSnapshot(
        app_name="Calculator",
        bundle_id="com.apple.calculator",
        pid=6100,
        window_id="win-6100",
        window_title=f"Calc {LITERAL_SECRET}",
        screen_state_hash=FULL_HASH,
        captured_at=BASE_TIME,
    )


def _seed_store(tmp_path: Path) -> tuple[SQLiteMemoryStore, str, str]:
    db_path = tmp_path / "m9p3_store" / "jarvis.db"
    redactor = SensitiveDataRedactor(secrets=[LITERAL_SECRET])
    store = SQLiteMemoryStore(
        db_path=db_path,
        retention_days=7,
        redactor=redactor,
        clock=lambda: BASE_TIME,
    )
    fin = BASE_TIME + timedelta(seconds=2)
    run = TaskRunResult(
        session_id="sess-m9-1",
        task_id="task-m9-1",
        redacted_task_description=f"Inspect Calculator {LITERAL_SECRET}",
        terminal_status=TaskRunStatus.COMPLETED,
        reason_code=TerminalReasonCode.TASK_COMPLETED,
        reason="Completed cleanly.",
        steps_attempted=1,
        steps_completed=1,
        step_records=(
            LoopStepRecord(
                step_number=1,
                outcome=StepOutcomeStatus.EXECUTED_DESKTOP,
                detail="Executed noop.",
                duration_ms=4.2,
                recorded_at=fin,
            ),
        ),
        audit_events=(
            LoopAuditEvent(
                session_id="sess-m9-1",
                task_id="task-m9-1",
                step_number=1,
                stage=LoopStage.OBSERVE,
                status="ok",
                target_app="Calculator",
                window_id="win-6100",
                screen_state_hash_prefix=FULL_HASH[:12],
                latency_ms=2.0,
                detail=f"Observed {LITERAL_SECRET}",
                recorded_at=BASE_TIME,
            ),
            LoopAuditEvent(
                session_id="sess-m9-1",
                task_id="task-m9-1",
                step_number=1,
                stage=LoopStage.TERMINATE,
                status="completed",
                reason_code=TerminalReasonCode.TASK_COMPLETED,
                latency_ms=8.0,
                detail="Done.",
                recorded_at=fin,
            ),
        ),
        total_latency_ms=8.0,
        total_prompt_tokens=50,
        total_completion_tokens=15,
        total_tokens=65,
        started_at=BASE_TIME,
        finished_at=fin,
    )
    run_id = store.save_task_run(run, authorized_by="alice")
    return store, "sess-m9-1", run_id


def test_api_settings_and_schema_contracts() -> None:
    assert REAL_INPUT_ACTIONS_ENABLED is False

    # Settings defaults & loopback host validation
    s = load_settings(env_file=None, jarvis_api_token=LITERAL_SECRET)
    assert s.jarvis_api_host == "127.0.0.1"
    assert s.jarvis_api_port == 8765
    assert s.has_api_token() is True
    assert s.redacted_summary()["jarvis_api_token"] == "[REDACTED]"
    assert LITERAL_SECRET not in str(s.redacted_summary())

    for bad_host in ("0.0.0.0", "192.168.1.10", "example.com"):
        with pytest.raises(ValidationError):
            load_settings(env_file=None, jarvis_api_host=bad_host)

    # SubmitTaskRequest strict contracts: blocks click/type_text & invalid L2 opt-in
    with pytest.raises(ValidationError):
        SubmitTaskRequest(
            task_id="t1",
            task_description="Try click",
            authorized_by="alice",
            authorized_app="Calculator",
            authorized_bundle_id="com.apple.calculator",
            allowed_apps=("Calculator",),
            allowed_actions=("click",),  # type: ignore[arg-type]
            explicit_human_authorization=True,
        )
    with pytest.raises(ValidationError):
        SubmitTaskRequest(
            task_id="t2",
            task_description="L2 missing opt-in",
            authorized_by="alice",
            authorized_app="Calculator",
            authorized_bundle_id="com.apple.calculator",
            allowed_apps=("Calculator",),
            allowed_actions=("noop",),
            explicit_human_authorization=True,
            autonomy_level=2,
            explicit_level2_opt_in=False,
            max_plan_steps=3,
        )
    with pytest.raises(ValidationError):
        SubmitTaskRequest(
            task_id="t3",
            task_description="L1 with opt-in",
            authorized_by="alice",
            authorized_app="Calculator",
            authorized_bundle_id="com.apple.calculator",
            allowed_apps=("Calculator",),
            allowed_actions=("noop",),
            explicit_human_authorization=True,
            autonomy_level=1,
            explicit_level2_opt_in=True,
        )

    # Count consistency & EmergencyStopResponse persistence_error invariants
    with pytest.raises(ValidationError):
        RunListResponse(items=(), count=1, limit=50, offset=0)
    with pytest.raises(ValidationError):
        EmergencyStopResponse(
            session_id="s1",
            reason="stop",
            triggered_at=BASE_TIME,
            persisted=False,
            persistence_failed=True,
            persistence_error=None,
        )


def test_host_enforcement_token_auth_and_health_endpoint(tmp_path: Path) -> None:
    store, session_id, _ = _seed_store(tmp_path)
    try:
        app = create_app(audit_store=store, api_token=API_TOKEN, allow_test_host=True)
        client = TestClient(app)

        # Health endpoint works without token on loopback/test host
        r_health = client.get("/api/v1/health")
        assert r_health.status_code == 200
        assert r_health.json() == {
            "status": "ok",
            "real_input_actions_enabled": False,
            "autonomy_default": 1,
        }

        # Non-loopback Host rejected with 400 INVALID_HOST on both health and protected routes
        r_bad_host = client.get("/api/v1/health", headers={"Host": "evil.example.com"})
        assert r_bad_host.status_code == 400
        assert r_bad_host.json()["error_code"] == "INVALID_HOST"

        r_bad_host2 = client.get(
            f"/api/v1/sessions/{session_id}",
            headers={"Host": "192.168.1.5:8765", "X-Jarvis-Token": API_TOKEN},
        )
        assert r_bad_host2.status_code == 400
        assert r_bad_host2.json()["error_code"] == "INVALID_HOST"

        # Missing or wrong token -> 401 UNAUTHORIZED
        assert client.get(f"/api/v1/sessions/{session_id}").status_code == 401
        r_wrong = client.get(
            f"/api/v1/sessions/{session_id}",
            headers={"X-Jarvis-Token": "wrong-token"},
        )
        assert r_wrong.status_code == 401
        assert r_wrong.json()["error_code"] == "UNAUTHORIZED"

        # Both X-Jarvis-Token and Authorization: Bearer work
        r_ok1 = client.get(
            f"/api/v1/sessions/{session_id}",
            headers={"X-Jarvis-Token": API_TOKEN},
        )
        assert r_ok1.status_code == 200
        r_ok2 = client.get(
            f"/api/v1/sessions/{session_id}",
            headers={"Authorization": f"Bearer {API_TOKEN}"},
        )
        assert r_ok2.status_code == 200

        # Invalid constructor inputs fail closed
        with pytest.raises(ValueError, match="blank"):
            create_app(api_token="   ")
        with pytest.raises(TypeError, match="AuditStore"):
            create_app(audit_store=object())  # type: ignore[arg-type]
    finally:
        store.close()


def test_audit_query_validation_delete_purge_and_error_redaction(tmp_path: Path) -> None:
    store, session_id, run_id = _seed_store(tmp_path)
    redactor = SensitiveDataRedactor(secrets=[LITERAL_SECRET])
    headers = {"X-Jarvis-Token": API_TOKEN}

    try:
        app = create_app(
            audit_store=store,
            redactor=redactor,
            api_token=API_TOKEN,
            allow_test_host=True,
        )
        client = TestClient(app)

        # List runs, get run detail, list audit events
        r_runs = client.get("/api/v1/runs", params={"session_id": session_id}, headers=headers)
        assert r_runs.status_code == 200
        runs_body = r_runs.json()
        assert runs_body["count"] == 1
        assert runs_body["items"][0]["run_id"] == run_id
        assert LITERAL_SECRET not in r_runs.text

        r_detail = client.get(f"/api/v1/runs/{run_id}", headers=headers)
        assert r_detail.status_code == 200
        assert len(r_detail.json()["step_records"]) == 1
        assert len(r_detail.json()["audit_events"]) == 2
        assert LITERAL_SECRET not in r_detail.text

        r_events = client.get(
            "/api/v1/audit-events",
            params={"run_id": run_id, "stage": "observe"},
            headers=headers,
        )
        assert r_events.status_code == 200
        assert r_events.json()["count"] == 1

        # Consistent 422 VALIDATION_ERROR for all invalid query parameters
        for bad_params in (
            {"limit": 0},
            {"limit": 501},
            {"offset": -1},
            {"terminal_status": f"bad-{LITERAL_SECRET}"},
        ):
            r_bad = client.get("/api/v1/runs", params=bad_params, headers=headers)
            assert r_bad.status_code == 422
            assert r_bad.json()["error_code"] == "VALIDATION_ERROR"
            assert LITERAL_SECRET not in r_bad.text

        # 404 on unknown IDs
        assert client.get("/api/v1/runs/run-does-not-exist", headers=headers).status_code == 404
        assert client.get("/api/v1/sessions/sess-nope", headers=headers).status_code == 404

        # Retention purge & explicit deletes
        r_purge = client.post("/api/v1/retention/purge", headers=headers)
        assert r_purge.status_code == 200
        assert r_purge.json()["runs_deleted"] == 0

        r_del_run = client.delete(f"/api/v1/runs/{run_id}", headers=headers)
        assert r_del_run.status_code == 200
        assert r_del_run.json() == {"resource_type": "run", "resource_id": run_id, "deleted": True}
        assert client.delete(f"/api/v1/runs/{run_id}", headers=headers).status_code == 404

        r_del_sess = client.delete(f"/api/v1/sessions/{session_id}", headers=headers)
        assert r_del_sess.status_code == 200
        assert r_del_sess.json()["resource_type"] == "session"
        assert client.delete(f"/api/v1/sessions/{session_id}", headers=headers).status_code == 404
    finally:
        store.close()

    # 503 AUDIT_STORE_UNAVAILABLE when no store is configured
    app_no_store = create_app(audit_store=None, api_token=API_TOKEN, allow_test_host=True)
    c_no_store = TestClient(app_no_store)
    r_503 = c_no_store.get("/api/v1/runs", headers=headers)
    assert r_503.status_code == 503
    assert r_503.json()["error_code"] == "AUDIT_STORE_UNAVAILABLE"

    # StorageError containing a registered secret -> redacted 500 INTERNAL_ERROR
    class _ExplodingStore:
        def record_session(self, session_id: str, **kwargs: Any) -> Any: ...
        def record_emergency_stop(self, session_id: str, **kwargs: Any) -> None: ...
        def save_task_run(self, result: Any, **kwargs: Any) -> str: ...
        def save_plan_run(self, result: Any, **kwargs: Any) -> str: ...
        def get_session(self, session_id: str) -> Any: ...
        def get_run(self, run_id: str) -> Any: ...
        def list_runs(self, **kwargs: Any) -> Any:
            raise StorageError(f"sqlite failure with {LITERAL_SECRET} and {API_TOKEN}")
        def list_audit_events(self, **kwargs: Any) -> Any: ...
        def delete_run(self, run_id: str) -> bool: ...
        def delete_session(self, session_id: str) -> bool: ...
        def purge_expired_records(self, **kwargs: Any) -> Any: ...
        def close(self) -> None: ...

    app_err = create_app(
        audit_store=_ExplodingStore(),
        redactor=redactor,
        api_token=API_TOKEN,
        allow_test_host=True,
    )
    c_err = TestClient(app_err, raise_server_exceptions=False)
    r_500 = c_err.get("/api/v1/runs", headers=headers)
    assert r_500.status_code == 500
    assert r_500.json()["error_code"] == "INTERNAL_ERROR"
    assert LITERAL_SECRET not in r_500.text
    assert API_TOKEN not in r_500.text


def test_http_approval_gate_and_broker_l1_l2_binding_timeout_and_stop() -> None:
    settings = load_settings(env_file=None)
    redactor = SensitiveDataRedactor(secrets=[LITERAL_SECRET])
    snap = _make_snapshot()

    # 1. Level 1 approval: exact binding + replay rejection
    stop1 = EmergencyStopController(session_id="sess-m9-appr-1", authorized_by="alice")
    broker = PendingApprovalBroker(clock=lambda: BASE_TIME)
    gate1 = broker.create_gate(
        settings=settings,
        emergency_stop=stop1,
        redactor=redactor,
        timeout_seconds=2.0,
    )
    prop = ActionProposal(
        proposal_id="prop-m9-1",
        task_id="task-m9-1",
        step_number=1,
        action_type=ActionType.NOOP,
        target_app="Calculator",
        parameters={"k": "raw-val"},
        rationale=f"Check {LITERAL_SECRET}",
    )
    policy_ok = PolicyEvaluation(
        allowed=True,
        risk_tier=ActionRiskTier.LOW,
        reason="Allowed",
    )
    decision_box: list[Any] = []
    t = threading.Thread(
        target=lambda: decision_box.append(
            gate1.request_approval(prop, policy_ok, target_snapshot=snap)
        ),
        daemon=True,
    )
    t.start()

    pending = ()
    for _ in range(100):
        pending = broker.list_pending()
        if pending:
            break
        threading.Event().wait(0.005)
    assert len(pending) == 1
    view = pending[0]
    assert LITERAL_SECRET not in view.redacted_summary
    assert view.fingerprint_prefix == prop.payload_fingerprint()[:12]
    assert view.target_hash_prefix == FULL_HASH[:12]

    # Wrong fingerprint -> 409 APPROVAL_CONFLICT
    with pytest.raises(ApprovalBrokerError) as bad_fp:
        broker.submit_decision(
            view.approval_id,
            ApprovalDecisionRequest(
                decision="approve",
                fingerprint_prefix="000000000000",
                target_hash_prefix=view.target_hash_prefix,
            ),
        )
    assert bad_fp.value.status_code == 409

    # Valid approval succeeds
    ack = broker.submit_decision(
        view.approval_id,
        ApprovalDecisionRequest(
            decision="approve",
            fingerprint_prefix=view.fingerprint_prefix,
            target_hash_prefix=view.target_hash_prefix,
        ),
    )
    assert ack.status == ApprovalStatus.APPROVED
    t.join(timeout=2.0)
    assert len(decision_box) == 1
    assert decision_box[0].status == ApprovalStatus.APPROVED
    assert decision_box[0].target_snapshot == snap

    # Replay POST -> 409 APPROVAL_CONFLICT
    with pytest.raises(ApprovalBrokerError) as replay_err:
        broker.submit_decision(
            view.approval_id,
            ApprovalDecisionRequest(
                decision="approve",
                fingerprint_prefix=view.fingerprint_prefix,
                target_hash_prefix=view.target_hash_prefix,
            ),
        )
    assert replay_err.value.status_code == 409

    # Unknown approval_id -> 404 NOT_FOUND
    with pytest.raises(ApprovalBrokerError) as not_found:
        broker.submit_decision(
            "appr-missing",
            ApprovalDecisionRequest(
                decision="deny",
                fingerprint_prefix="111111111111",
                target_hash_prefix="222222222222",
            ),
        )
    assert not_found.value.status_code == 404

    # 2. Level 2 plan approval requires confirm_text='yes'
    plan = ActionPlan(
        plan_id="plan-m9-1",
        task_id="task-m9-2",
        steps=(
            ActionProposal(
                proposal_id="p-m9-2-1",
                task_id="task-m9-2",
                step_number=1,
                action_type=ActionType.NOOP,
                target_app="Calculator",
                parameters={},
                rationale="Step 1",
            ),
        ),
        summary="Bounded test plan",
        created_at=BASE_TIME,
    )
    val_ok = PlanValidationResult(allowed=True, reason="Valid")
    plan_box: list[Any] = []
    t2 = threading.Thread(
        target=lambda: plan_box.append(
            gate1.request_plan_approval(plan, val_ok, initial_target_snapshot=snap)
        ),
        daemon=True,
    )
    t2.start()

    pending2 = ()
    for _ in range(100):
        pending2 = broker.list_pending()
        if pending2:
            break
        threading.Event().wait(0.005)
    assert len(pending2) == 1
    pview = pending2[0]
    assert pview.requires_explicit_yes is True

    # Missing 'yes' rejected with 409
    with pytest.raises(ApprovalBrokerError) as need_yes:
        broker.submit_decision(
            pview.approval_id,
            ApprovalDecisionRequest(
                decision="approve",
                fingerprint_prefix=pview.fingerprint_prefix,
                target_hash_prefix=pview.target_hash_prefix,
                confirm_text="y",
            ),
        )
    assert need_yes.value.status_code == 409

    # Explicit 'yes' succeeds
    ack2 = broker.submit_decision(
        pview.approval_id,
        ApprovalDecisionRequest(
            decision="approve",
            fingerprint_prefix=pview.fingerprint_prefix,
            target_hash_prefix=pview.target_hash_prefix,
            confirm_text="yes",
        ),
    )
    assert ack2.status == ApprovalStatus.APPROVED
    t2.join(timeout=2.0)
    assert plan_box[0].status == ApprovalStatus.APPROVED

    # 3. Timeout -> EXPIRED
    gate_fast = broker.create_gate(
        settings=settings,
        emergency_stop=stop1,
        redactor=redactor,
        timeout_seconds=0.03,
        poll_interval_seconds=0.005,
    )
    expired_dec = gate_fast.request_approval(prop, policy_ok, target_snapshot=snap)
    assert expired_dec.status == ApprovalStatus.EXPIRED

    # 4. Emergency stop immediately wakes and denies pending approval
    stop2 = EmergencyStopController(session_id="sess-m9-appr-stop", authorized_by="alice")
    gate2 = broker.create_gate(
        settings=settings,
        emergency_stop=stop2,
        redactor=redactor,
        timeout_seconds=5.0,
    )
    stop_box: list[Any] = []
    t3 = threading.Thread(
        target=lambda: stop_box.append(
            gate2.request_approval(prop, policy_ok, target_snapshot=snap)
        ),
        daemon=True,
    )
    t3.start()
    for _ in range(100):
        if broker.list_pending():
            break
        threading.Event().wait(0.005)
    stop2.trigger("Operator emergency stop")
    woken = broker.notify_emergency_stop("sess-m9-appr-stop")
    assert woken == 1
    t3.join(timeout=2.0)
    assert stop_box[0].status == ApprovalStatus.DENIED
