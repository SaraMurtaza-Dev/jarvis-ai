"""Milestone 9 Phase 4 mocked HTTP integration tests for task lifecycle, approvals & stop."""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from jarvis import (
    REAL_INPUT_ACTIONS_ENABLED,
    ActionPlan,
    ActionProposal,
    ActionType,
    LocalTaskManager,
    ModelProposalResult,
    PlanProposalResult,
    PlanRequest,
    ProposalRequest,
    PurgeResult,
    SensitiveDataRedactor,
    SQLiteMemoryStore,
    StorageError,
    StoredSessionRecord,
    TargetStateSnapshot,
    TokenUsage,
    create_app,
    load_settings,
)

BASE_TIME = datetime(2027, 1, 1, 17, 0, 0, tzinfo=UTC)
FULL_HASH = "abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789"
LITERAL_SECRET = "m9-phase4-literal-secret-556677"
API_TOKEN = "test-m9-phase4-token-xyz789"
HEADERS = {"X-Jarvis-Token": API_TOKEN}


class _FakeVerifier:
    def __init__(self, snapshot: TargetStateSnapshot) -> None:
        self._snapshot = snapshot

    def observe_target_state(self) -> TargetStateSnapshot:
        return self._snapshot


class _FakeModelProvider:
    max_retries = 0

    def __init__(self, action_sequence: list[ActionType]) -> None:
        self._actions = list(action_sequence)
        self._idx = 0

    def propose_action(self, request: ProposalRequest) -> ModelProposalResult:
        action = self._actions[min(self._idx, len(self._actions) - 1)]
        self._idx += 1
        prop = ActionProposal(
            proposal_id=f"p-{request.task_id}-{request.step_number}",
            task_id=request.task_id,
            step_number=request.step_number,
            action_type=action,
            target_app="Calculator",
            parameters={},
            rationale=f"Safe step {request.step_number}",
        )
        return ModelProposalResult(
            proposal=prop,
            provider="mock-gemini",
            model_name="mock-gemini",
            latency_ms=3.0,
            usage=TokenUsage(prompt_tokens=30, completion_tokens=10, total_tokens=40),
        )


class _FakePlanProvider:
    max_retries = 0

    def propose_plan(self, request: PlanRequest) -> PlanProposalResult:
        plan = ActionPlan(
            plan_id=f"plan-{request.task_id}",
            task_id=request.task_id,
            steps=(
                ActionProposal(
                    proposal_id=f"pp-{request.task_id}-1",
                    task_id=request.task_id,
                    step_number=1,
                    action_type=ActionType.NOOP,
                    target_app="Calculator",
                    parameters={},
                    rationale="Safe bounded noop",
                ),
                ActionProposal(
                    proposal_id=f"pp-{request.task_id}-2",
                    task_id=request.task_id,
                    step_number=2,
                    action_type=ActionType.COMPLETE,
                    target_app="Calculator",
                    parameters={},
                    rationale="Finish plan",
                ),
            ),
            summary="Bounded Calculator check",
            created_at=BASE_TIME,
        )
        return PlanProposalResult(
            plan=plan,
            provider="mock-plan-provider",
            model_name="mock-plan-provider",
            latency_ms=4.0,
            usage=TokenUsage(prompt_tokens=50, completion_tokens=20, total_tokens=70),
        )


def _make_snapshot() -> TargetStateSnapshot:
    return TargetStateSnapshot(
        app_name="Calculator",
        bundle_id="com.apple.calculator",
        pid=7200,
        window_id="win-7200",
        window_title="Calculator",
        screen_state_hash=FULL_HASH,
        captured_at=BASE_TIME,
    )


def _wait_for_pending(client: TestClient, *, timeout_iters: int = 200) -> dict[str, Any]:
    for _ in range(timeout_iters):
        r = client.get("/api/v1/approvals/pending", headers=HEADERS)
        assert r.status_code == 200
        body = r.json()
        if body["count"] > 0:
            return body["items"][0]
        threading.Event().wait(0.005)
    raise AssertionError("Timed out waiting for pending approval.")


def _wait_for_terminal(
    client: TestClient, task_id: str, *, timeout_iters: int = 200
) -> dict[str, Any]:
    terminal = {"completed", "rejected", "aborted", "failed", "max_steps_reached"}
    for _ in range(timeout_iters):
        r = client.get(f"/api/v1/tasks/{task_id}", headers=HEADERS)
        assert r.status_code == 200
        body = r.json()
        if body["state"] in terminal:
            return body
        threading.Event().wait(0.005)
    raise AssertionError(f"Timed out waiting for task '{task_id}' to reach terminal state.")


def _task_payload(
    *,
    task_id: str,
    session_id: str | None = None,
    authorized_by: str = "alice",
    autonomy_level: int = 1,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "task_id": task_id,
        "task_description": "Verify Calculator safely",
        "authorized_by": authorized_by,
        "authorized_app": "Calculator",
        "authorized_bundle_id": "com.apple.calculator",
        "allowed_apps": ["Calculator"],
        "allowed_actions": ["noop", "wait"],
        "explicit_human_authorization": True,
        "autonomy_level": autonomy_level,
    }
    if session_id is not None:
        payload["session_id"] = session_id
    if autonomy_level == 2:
        payload["explicit_level2_opt_in"] = True
        payload["max_plan_steps"] = 4
    return payload


def test_level1_http_lifecycle_concurrency_conflict_replay_and_persistence(
    tmp_path: Path,
) -> None:
    assert REAL_INPUT_ACTIONS_ENABLED is False
    settings = load_settings(env_file=None)
    store = SQLiteMemoryStore(
        db_path=tmp_path / "m9p4_l1_store" / "jarvis.db",
        retention_days=30,
        clock=lambda: BASE_TIME,
    )
    try:
        manager = LocalTaskManager(
            settings=settings,
            target_verifier=_FakeVerifier(_make_snapshot()),
            model_provider=_FakeModelProvider([ActionType.NOOP, ActionType.COMPLETE]),
            audit_store=store,
            approval_timeout_seconds=5.0,
            clock=lambda: BASE_TIME,
        )
        app = create_app(
            settings=settings,
            audit_store=store,
            task_manager=manager,
            api_token=API_TOKEN,
            allow_test_host=True,
        )
        with TestClient(app) as client:
            r_sub = client.post(
                "/api/v1/tasks",
                json=_task_payload(task_id="task-l1-1", session_id="sess-l1-1"),
                headers=HEADERS,
            )
            assert r_sub.status_code == 202
            assert r_sub.json()["task_id"] == "task-l1-1"

            # Wait for step 1 (NOOP) approval
            appr1 = _wait_for_pending(client)
            assert appr1["task_id"] == "task-l1-1"
            assert appr1["kind"] == "action"

            # Single-active-task policy: second submission returns 409 ACTIVE_TASK_CONFLICT
            r_conflict = client.post(
                "/api/v1/tasks",
                json=_task_payload(task_id="task-l1-concurrent"),
                headers=HEADERS,
            )
            assert r_conflict.status_code == 409
            assert r_conflict.json()["error_code"] == "ACTIVE_TASK_CONFLICT"

            # Approve step 1
            dec1 = {
                "decision": "approve",
                "fingerprint_prefix": appr1["fingerprint_prefix"],
                "target_hash_prefix": appr1["target_hash_prefix"],
            }
            r_ack1 = client.post(
                f"/api/v1/approvals/{appr1['approval_id']}",
                json=dec1,
                headers=HEADERS,
            )
            assert r_ack1.status_code == 200
            assert r_ack1.json()["status"] == "approved"

            # Replay POST on already-consumed approval -> 409 APPROVAL_CONFLICT
            r_replay = client.post(
                f"/api/v1/approvals/{appr1['approval_id']}",
                json=dec1,
                headers=HEADERS,
            )
            assert r_replay.status_code == 409
            assert r_replay.json()["error_code"] == "APPROVAL_CONFLICT"

            # Approve step 2 (COMPLETE)
            appr2 = _wait_for_pending(client)
            assert appr2["step_number"] == 2
            r_ack2 = client.post(
                f"/api/v1/approvals/{appr2['approval_id']}",
                json={
                    "decision": "approve",
                    "fingerprint_prefix": appr2["fingerprint_prefix"],
                    "target_hash_prefix": appr2["target_hash_prefix"],
                },
                headers=HEADERS,
            )
            assert r_ack2.status_code == 200

            final = _wait_for_terminal(client, "task-l1-1")
            assert final["state"] == "completed"
            assert final["persisted_run_id"] is not None
            assert final["persistence_failed"] is False
            assert final["task_result"]["terminal_status"] == "completed"

            # Verify persisted run is readable via audit endpoint
            r_run = client.get(f"/api/v1/runs/{final['persisted_run_id']}", headers=HEADERS)
            assert r_run.status_code == 200
            assert r_run.json()["summary"]["autonomy_level"] == 1

            # Duplicate task_id rejected with 409 DUPLICATE_TASK_ID
            r_dup = client.post(
                "/api/v1/tasks",
                json=_task_payload(task_id="task-l1-1", session_id="sess-l1-other"),
                headers=HEADERS,
            )
            assert r_dup.status_code == 409
            assert r_dup.json()["error_code"] == "DUPLICATE_TASK_ID"
    finally:
        store.close()


def test_level2_http_lifecycle_explicit_yes_and_session_identity_conflict(
    tmp_path: Path,
) -> None:
    settings = load_settings(env_file=None)
    store = SQLiteMemoryStore(
        db_path=tmp_path / "m9p4_l2_store" / "jarvis.db",
        retention_days=30,
        clock=lambda: BASE_TIME,
    )
    try:
        # Seed a persisted session owned by bob to test SQLite-backed SESSION_IDENTITY_CONFLICT
        store.record_session("sess-persisted-bob", authorized_by="bob", created_at=BASE_TIME)

        manager = LocalTaskManager(
            settings=settings,
            target_verifier=_FakeVerifier(_make_snapshot()),
            plan_provider=_FakePlanProvider(),
            audit_store=store,
            approval_timeout_seconds=5.0,
            clock=lambda: BASE_TIME,
        )
        app = create_app(
            settings=settings,
            audit_store=store,
            task_manager=manager,
            api_token=API_TOKEN,
            allow_test_host=True,
        )
        with TestClient(app) as client:
            # Conflicting authorized_by against persisted SQLite session -> 409 SESSION_IDENTITY_CONFLICT
            r_conf_db = client.post(
                "/api/v1/tasks",
                json=_task_payload(
                    task_id="task-conflict-db",
                    session_id="sess-persisted-bob",
                    authorized_by="mallory",
                    autonomy_level=2,
                ),
                headers=HEADERS,
            )
            assert r_conf_db.status_code == 409
            assert r_conf_db.json()["error_code"] == "SESSION_IDENTITY_CONFLICT"

            # Valid Level 2 submission
            r_sub = client.post(
                "/api/v1/tasks",
                json=_task_payload(
                    task_id="task-l2-1",
                    session_id="sess-l2-1",
                    authorized_by="alice",
                    autonomy_level=2,
                ),
                headers=HEADERS,
            )
            assert r_sub.status_code == 202

            appr = _wait_for_pending(client)
            assert appr["kind"] == "plan"
            assert appr["requires_explicit_yes"] is True

            # Short 'y' rejected with 409 APPROVAL_CONFLICT
            r_short = client.post(
                f"/api/v1/approvals/{appr['approval_id']}",
                json={
                    "decision": "approve",
                    "fingerprint_prefix": appr["fingerprint_prefix"],
                    "target_hash_prefix": appr["target_hash_prefix"],
                    "confirm_text": "y",
                },
                headers=HEADERS,
            )
            assert r_short.status_code == 409

            # Explicit 'yes' succeeds
            r_yes = client.post(
                f"/api/v1/approvals/{appr['approval_id']}",
                json={
                    "decision": "approve",
                    "fingerprint_prefix": appr["fingerprint_prefix"],
                    "target_hash_prefix": appr["target_hash_prefix"],
                    "confirm_text": "yes",
                },
                headers=HEADERS,
            )
            assert r_yes.status_code == 200

            final = _wait_for_terminal(client, "task-l2-1")
            assert final["state"] == "completed"
            assert final["plan_result"]["plan_approved"] is True
            assert final["persisted_run_id"] is not None

            # Conflicting authorized_by against live session -> 409 SESSION_IDENTITY_CONFLICT
            r_conf_live = client.post(
                "/api/v1/tasks",
                json=_task_payload(
                    task_id="task-conflict-live",
                    session_id="sess-l2-1",
                    authorized_by="eve",
                    autonomy_level=2,
                ),
                headers=HEADERS,
            )
            assert r_conf_live.status_code == 409
            assert r_conf_live.json()["error_code"] == "SESSION_IDENTITY_CONFLICT"
    finally:
        store.close()


def test_emergency_stop_wakes_approval_and_survives_audit_persistence_failure() -> None:
    settings = load_settings(env_file=None)
    redactor = SensitiveDataRedactor(secrets=[LITERAL_SECRET])

    class _FailingStopStore:
        def record_session(self, session_id: str, **kwargs: Any) -> Any: ...
        def record_emergency_stop(self, session_id: str, **kwargs: Any) -> None:
            raise StorageError(f"write failed for {LITERAL_SECRET}")
        def save_task_run(self, result: Any, **kwargs: Any) -> str:
            raise StorageError(f"save_task_run failed for {LITERAL_SECRET}")
        def save_plan_run(self, result: Any, **kwargs: Any) -> str:
            raise StorageError(f"save_plan_run failed for {LITERAL_SECRET}")
        def get_session(self, session_id: str) -> StoredSessionRecord | None:
            if session_id == "sess-stop-live":
                return StoredSessionRecord(
                    session_id="sess-stop-live",
                    authorized_by="alice",
                    created_at=BASE_TIME,
                    expires_at=BASE_TIME + timedelta(days=7),
                )
            return None
        def get_run(self, run_id: str) -> Any:
            return None
        def list_runs(self, **kwargs: Any) -> tuple[Any, ...]:
            return ()
        def list_audit_events(self, **kwargs: Any) -> tuple[Any, ...]:
            return ()
        def delete_run(self, run_id: str) -> bool:
            return False
        def delete_session(self, session_id: str) -> bool:
            return False
        def purge_expired_records(self, **kwargs: Any) -> PurgeResult:
            return PurgeResult(runs_deleted=0, sessions_deleted=0, purged_at=BASE_TIME)
        def close(self) -> None:
            return None

    failing_store = _FailingStopStore()
    manager = LocalTaskManager(
        settings=settings,
        target_verifier=_FakeVerifier(_make_snapshot()),
        model_provider=_FakeModelProvider([ActionType.NOOP]),
        audit_store=failing_store,
        redactor=redactor,
        approval_timeout_seconds=10.0,
        clock=lambda: BASE_TIME,
    )
    app = create_app(
        settings=settings,
        audit_store=failing_store,
        task_manager=manager,
        redactor=redactor,
        api_token=API_TOKEN,
        allow_test_host=True,
    )
    with TestClient(app) as client:
        # Unknown session -> 404 NOT_FOUND
        r_404 = client.post(
            "/api/v1/sessions/sess-unknown/emergency-stop",
            json={"reason": "Stop unknown"},
            headers=HEADERS,
        )
        assert r_404.status_code == 404

        # Submit task -> wait until blocked on approval
        assert (
            client.post(
                "/api/v1/tasks",
                json=_task_payload(task_id="task-stop-1", session_id="sess-stop-live"),
                headers=HEADERS,
            ).status_code
            == 202
        )
        _wait_for_pending(client)

        # Trigger emergency stop: live stop latches & wakes approval despite SQLite failure!
        r_stop = client.post(
            "/api/v1/sessions/sess-stop-live/emergency-stop",
            json={"reason": f"Emergency {LITERAL_SECRET}"},
            headers=HEADERS,
        )
        assert r_stop.status_code == 200
        stop_body = r_stop.json()
        assert stop_body["emergency_stop_triggered"] is True
        assert stop_body["persisted"] is False
        assert stop_body["persistence_failed"] is True
        assert stop_body["persistence_error"] is not None
        assert LITERAL_SECRET not in r_stop.text

        # Task terminates as aborted with preserved task_result AND redacted persistence_error
        final = _wait_for_terminal(client, "task-stop-1")
        assert final["state"] == "aborted"
        assert final["task_result"]["reason_code"] == "emergency_stop"
        assert final["persistence_failed"] is True
        assert final["persisted_run_id"] is None
        assert LITERAL_SECRET not in (final["persistence_error"] or "")


def test_bounded_terminal_task_eviction_and_graceful_lifespan_shutdown() -> None:
    settings = load_settings(env_file=None)
    tick = [BASE_TIME]

    def _clock() -> datetime:
        tick[0] = tick[0] + timedelta(seconds=1)
        return tick[0]

    manager = LocalTaskManager(
        settings=settings,
        target_verifier=_FakeVerifier(_make_snapshot()),
        model_provider=_FakeModelProvider([ActionType.COMPLETE]),
        audit_store=None,
        max_retained_tasks=2,
        approval_timeout_seconds=5.0,
        clock=_clock,
    )
    app = create_app(
        settings=settings,
        task_manager=manager,
        api_token=API_TOKEN,
        allow_test_host=True,
    )

    with TestClient(app) as client:
        for idx in (1, 2, 3):
            tid = f"task-evict-{idx}"
            assert (
                client.post(
                    "/api/v1/tasks",
                    json=_task_payload(task_id=tid),
                    headers=HEADERS,
                ).status_code
                == 202
            )
            appr = _wait_for_pending(client)
            assert (
                client.post(
                    f"/api/v1/approvals/{appr['approval_id']}",
                    json={
                        "decision": "approve",
                        "fingerprint_prefix": appr["fingerprint_prefix"],
                        "target_hash_prefix": appr["target_hash_prefix"],
                    },
                    headers=HEADERS,
                ).status_code
                == 200
            )
            final = _wait_for_terminal(client, tid)
            assert final["state"] == "completed"

        # Oldest terminal task (task-evict-1) evicted FIFO; 2 newest retained
        assert client.get("/api/v1/tasks/task-evict-1", headers=HEADERS).status_code == 404
        assert client.get("/api/v1/tasks/task-evict-2", headers=HEADERS).status_code == 200
        assert client.get("/api/v1/tasks/task-evict-3", headers=HEADERS).status_code == 200

        # Start a 4th task blocked on approval and exit TestClient to verify lifespan shutdown!
        assert (
            client.post(
                "/api/v1/tasks",
                json=_task_payload(task_id="task-shutdown-active"),
                headers=HEADERS,
            ).status_code
            == 202
        )
        _wait_for_pending(client)

    # Lifespan shutdown latched stop, woke approval, and joined worker thread cleanly
    status_after = manager.get_task_status("task-shutdown-active")
    assert status_after.state.value == "aborted"
