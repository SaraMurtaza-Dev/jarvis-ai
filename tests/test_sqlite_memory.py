"""Milestone 8 Phase 3 unit tests for standalone SQLiteMemoryStore, privacy, and retention."""

from __future__ import annotations

import os
import sqlite3
import stat
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from jarvis import (
    CURRENT_SCHEMA_VERSION,
    REAL_INPUT_ACTIONS_ENABLED,
    ActionPlan,
    ActionProposal,
    ActionType,
    ApprovalStatus,
    AuditStore,
    DesktopExecutionStatus,
    LoopAuditEvent,
    LoopStage,
    LoopStepRecord,
    PlanRunResult,
    SanitizedApprovalSummary,
    SanitizedExecutionSummary,
    SanitizedPlanSummary,
    SanitizedProposalSummary,
    SanitizedTargetSummary,
    SensitiveDataRedactor,
    SQLiteMemoryStore,
    StepOutcomeStatus,
    StorageSchemaError,
    StorageSecurityError,
    TargetStateSnapshot,
    TaskRunResult,
    TaskRunStatus,
    TerminalReasonCode,
    load_settings,
)

BASE_TIME = datetime(2027, 1, 1, 14, 0, 0, tzinfo=UTC)
FULL_HASH = "a1b2c3d4e5f60718293a4b5c6d7e8f9011223344556677889900aabbccddeeff"
LITERAL_SECRET = "my-m8-unpatterned-literal-secret-5544"
PATTERN_SECRET = "AIzaSyD-TestSecretKeyValue1234567890"


def _make_task_run(
    *,
    session_id: str = "sess-m8-1",
    task_id: str = "task-m8-1",
    started_at: datetime = BASE_TIME,
    finished_at: datetime | None = None,
    description: str = "Inspect Calculator",
    reason: str = "Task completed cleanly.",
    terminal_status: TaskRunStatus = TaskRunStatus.COMPLETED,
    reason_code: TerminalReasonCode = TerminalReasonCode.TASK_COMPLETED,
    step_numbers: tuple[int, ...] = (1,),
    redactor: SensitiveDataRedactor | None = None,
) -> TaskRunResult:
    fin = finished_at or (started_at + timedelta(seconds=2))
    red = redactor or SensitiveDataRedactor()
    snap = TargetStateSnapshot(
        app_name="Calculator",
        bundle_id="com.apple.calculator",
        pid=4200,
        window_id="win-4200",
        window_title=f"Calc {LITERAL_SECRET}",
        screen_state_hash=FULL_HASH,
        captured_at=started_at,
    )
    prop = ActionProposal(
        proposal_id=f"prop-{task_id}-1",
        task_id=task_id,
        step_number=1,
        action_type=ActionType.NOOP,
        target_app="Calculator",
        parameters={"note_body": "raw-secret-param-value-9911"},
        rationale=f"Safe check with {LITERAL_SECRET}",
    )
    steps = tuple(
        LoopStepRecord(
            step_number=sn,
            pre_target=SanitizedTargetSummary.from_snapshot(snap, red),
            proposal=SanitizedProposalSummary.from_proposal(prop, red),
            policy_allowed=True,
            approval=SanitizedApprovalSummary(
                status=ApprovalStatus.APPROVED,
                risk_tier="low",
                target_bound=True,
                decided_at=started_at,
                expires_at=started_at + timedelta(seconds=60),
                redacted_reason="Approved",
            ),
            execution=SanitizedExecutionSummary(
                status=DesktopExecutionStatus.EXECUTED,
                executed=True,
                partial=False,
                approval_invalidated=False,
                redacted_detail="Executed noop",
                recorded_at=fin,
            ),
            post_target=SanitizedTargetSummary.from_snapshot(snap, red),
            state_changed=False,
            outcome=StepOutcomeStatus.EXECUTED_DESKTOP,
            detail=f"Step {sn} detail {LITERAL_SECRET}",
            duration_ms=5.5,
            recorded_at=fin,
        )
        for sn in step_numbers
    )
    events = (
        LoopAuditEvent(
            session_id=session_id,
            task_id=task_id,
            step_number=1,
            stage=LoopStage.OBSERVE,
            status="ok",
            target_app="Calculator",
            window_id="win-4200",
            screen_state_hash_prefix=FULL_HASH[:12],
            latency_ms=3.2,
            detail=f"Observed with {LITERAL_SECRET}",
            recorded_at=started_at,
        ),
        LoopAuditEvent(
            session_id=session_id,
            task_id=task_id,
            step_number=1,
            stage=LoopStage.TERMINATE,
            status=terminal_status.value,
            reason_code=reason_code,
            latency_ms=10.0,
            detail=reason,
            recorded_at=fin,
        ),
    )
    return TaskRunResult(
        session_id=session_id,
        task_id=task_id,
        redacted_task_description=description,
        terminal_status=terminal_status,
        reason_code=reason_code,
        reason=reason,
        steps_attempted=len(steps),
        steps_completed=len(steps) if terminal_status == TaskRunStatus.COMPLETED else 0,
        step_records=steps,
        audit_events=events,
        total_latency_ms=10.0,
        total_prompt_tokens=100,
        total_completion_tokens=20,
        total_tokens=120,
        started_at=started_at,
        finished_at=fin,
    )


def _make_plan_run(
    *,
    session_id: str = "sess-m8-plan",
    task_id: str = "task-m8-plan",
    started_at: datetime = BASE_TIME,
    redactor: SensitiveDataRedactor | None = None,
) -> PlanRunResult:
    red = redactor or SensitiveDataRedactor()
    fin = started_at + timedelta(seconds=3)
    p = ActionPlan(
        plan_id="plan-m8-01",
        task_id=task_id,
        steps=(
            ActionProposal(
                proposal_id="pm8-1",
                task_id=task_id,
                step_number=1,
                action_type=ActionType.NOOP,
                target_app="Calculator",
                parameters={"custom_arg": "raw-plan-value-8877"},
                rationale=f"Plan step {LITERAL_SECRET}",
            ),
        ),
        summary=f"Bounded plan {LITERAL_SECRET}",
        created_at=started_at,
    )
    step_rec = LoopStepRecord(
        step_number=1,
        outcome=StepOutcomeStatus.EXECUTED_DESKTOP,
        detail=f"Plan step done {LITERAL_SECRET}",
        duration_ms=4.0,
        recorded_at=fin,
    )
    return PlanRunResult(
        session_id=session_id,
        task_id=task_id,
        redacted_task_description=f"Run plan {LITERAL_SECRET}",
        plan_summary=SanitizedPlanSummary.from_plan(p, red),
        plan_approved=True,
        terminal_status=TaskRunStatus.COMPLETED,
        reason_code=TerminalReasonCode.TASK_COMPLETED,
        reason=f"Completed {LITERAL_SECRET}",
        steps_planned=1,
        steps_attempted=1,
        steps_completed=1,
        step_records=(step_rec,),
        audit_events=(
            LoopAuditEvent(
                session_id=session_id,
                task_id=task_id,
                step_number=1,
                stage=LoopStage.TERMINATE,
                status="completed",
                reason_code=TerminalReasonCode.TASK_COMPLETED,
                detail=f"Plan done {LITERAL_SECRET}",
                recorded_at=fin,
            ),
        ),
        total_latency_ms=12.0,
        total_prompt_tokens=90,
        total_completion_tokens=30,
        total_tokens=120,
        started_at=started_at,
        finished_at=fin,
    )


def test_retention_settings_validation_and_redacted_summary() -> None:
    assert REAL_INPUT_ACTIONS_ENABLED is False
    default_settings = load_settings(env_file=None)
    assert default_settings.jarvis_audit_retention_days == 30
    assert default_settings.redacted_summary()["jarvis_audit_retention_days"] == 30

    for bad_days in (0, -1, 366):
        with pytest.raises(ValidationError):
            load_settings(env_file=None, jarvis_audit_retention_days=bad_days)


def test_dedicated_private_directory_permissions_and_symlink_rejection(tmp_path: Path) -> None:
    # 1. Dedicated private directory created with 0o700 and DB/WAL/SHM tightened to 0o600
    db_dir = tmp_path / "jarvis_private_store"
    db_path = db_dir / "jarvis.db"
    store = SQLiteMemoryStore(db_path=db_path, retention_days=14, clock=lambda: BASE_TIME)
    assert isinstance(store, AuditStore)
    try:
        store.save_task_run(_make_task_run())
        assert stat.S_IMODE(os.stat(db_dir).st_mode) == 0o700
        assert stat.S_IMODE(os.stat(db_path).st_mode) == 0o600
        for companion in (Path(f"{db_path}-wal"), Path(f"{db_path}-shm")):
            if companion.exists():
                assert stat.S_IMODE(os.stat(companion).st_mode) == 0o600
    finally:
        store.close()

    # 2. Refuses to share or chmod an unrelated existing directory containing other files
    shared_dir = tmp_path / "shared_user_dir"
    shared_dir.mkdir(mode=0o755)
    os.chmod(shared_dir, 0o755)
    (shared_dir / "unrelated.txt").write_text("do not touch", encoding="utf-8")
    with pytest.raises(StorageSecurityError, match="dedicated private storage directory"):
        SQLiteMemoryStore(db_path=shared_dir / "jarvis.db")
    # Unrelated directory permissions were NOT modified!
    assert stat.S_IMODE(os.stat(shared_dir).st_mode) == 0o755

    # 3. Symbolic links rejected on parent dir, .db, and -wal
    real_dir = tmp_path / "real_target_dir"
    real_dir.mkdir(mode=0o700)
    sym_dir = tmp_path / "sym_store_dir"
    sym_dir.symlink_to(real_dir)
    with pytest.raises(StorageSecurityError, match="Symbolic link"):
        SQLiteMemoryStore(db_path=sym_dir / "jarvis.db")

    sym_db_dir = tmp_path / "sym_db_dir"
    sym_db_dir.mkdir(mode=0o700)
    real_file = tmp_path / "outside.db"
    real_file.write_bytes(b"")
    (sym_db_dir / "jarvis.db").symlink_to(real_file)
    with pytest.raises(StorageSecurityError, match="Symbolic link"):
        SQLiteMemoryStore(db_path=sym_db_dir / "jarvis.db")

    sym_wal_dir = tmp_path / "sym_wal_dir"
    sym_wal_dir.mkdir(mode=0o700)
    (sym_wal_dir / "jarvis.db-wal").symlink_to(real_file)
    with pytest.raises(StorageSecurityError, match="Symbolic link"):
        SQLiteMemoryStore(db_path=sym_wal_dir / "jarvis.db")


def test_schema_compatibility_validation_fails_closed_on_corrupt_or_mismatched_db(
    tmp_path: Path,
) -> None:
    # 1. Corrupt non-SQLite file -> StorageSchemaError
    corrupt_dir = tmp_path / "corrupt_store"
    corrupt_dir.mkdir(mode=0o700)
    corrupt_db = corrupt_dir / "jarvis.db"
    corrupt_db.write_bytes(b"not a valid sqlite database file at all")
    with pytest.raises(StorageSchemaError):
        SQLiteMemoryStore(db_path=corrupt_db)

    # 2. Newer schema version (v99) -> StorageSchemaError
    v99_dir = tmp_path / "v99_store"
    v99_db = v99_dir / "jarvis.db"
    s = SQLiteMemoryStore(db_path=v99_db, clock=lambda: BASE_TIME)
    s.close()
    conn = sqlite3.connect(str(v99_db))
    conn.execute(
        "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
        (CURRENT_SCHEMA_VERSION + 98, BASE_TIME.isoformat()),
    )
    conn.commit()
    conn.close()
    with pytest.raises(StorageSchemaError, match="Incompatible SQLite schema version"):
        SQLiteMemoryStore(db_path=v99_db)

    # 3. Missing required table (even with valid version 1) -> StorageSchemaError
    missing_tbl_dir = tmp_path / "missing_tbl_store"
    missing_tbl_db = missing_tbl_dir / "jarvis.db"
    s2 = SQLiteMemoryStore(db_path=missing_tbl_db, clock=lambda: BASE_TIME)
    s2.close()
    conn2 = sqlite3.connect(str(missing_tbl_db))
    conn2.execute("DROP TABLE audit_events")
    conn2.commit()
    conn2.close()
    with pytest.raises(StorageSchemaError, match="missing required table 'audit_events'"):
        SQLiteMemoryStore(db_path=missing_tbl_db)

    # 4. Missing required column (even with valid version 1 & all table names) -> StorageSchemaError
    missing_col_dir = tmp_path / "missing_col_store"
    missing_col_db = missing_col_dir / "jarvis.db"
    s3 = SQLiteMemoryStore(db_path=missing_col_db, clock=lambda: BASE_TIME)
    s3.close()
    conn3 = sqlite3.connect(str(missing_col_db))
    conn3.execute("DROP TABLE step_records")
    conn3.execute("CREATE TABLE step_records (id INTEGER PRIMARY KEY, run_id TEXT)")
    conn3.commit()
    conn3.close()
    with pytest.raises(StorageSchemaError, match="missing required columns"):
        SQLiteMemoryStore(db_path=missing_col_db)


def test_atomic_roundtrip_sql_safety_rollback_and_session_identity_protection(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "roundtrip_store" / "jarvis.db"
    redactor = SensitiveDataRedactor(secrets=[LITERAL_SECRET])
    store = SQLiteMemoryStore(
        db_path=db_path,
        retention_days=30,
        redactor=redactor,
        clock=lambda: BASE_TIME,
    )
    try:
        # 1. Level 1 & Level 2 round-trip + SQL injection safety
        tr = _make_task_run(
            session_id="sess-' OR '1'='1",
            task_id="task-rt-1",
            redactor=redactor,
        )
        run_id_1 = store.save_task_run(tr, authorized_by="alice")
        detail_1 = store.get_run(run_id_1)
        assert detail_1 is not None
        assert detail_1.summary.autonomy_level == 1
        assert detail_1.summary.session_id == "sess-' OR '1'='1"
        assert len(detail_1.step_records) == 1
        assert len(detail_1.audit_events) == 2

        pr = _make_plan_run(session_id="sess-plan-1", task_id="task-plan-1", redactor=redactor)
        run_id_2 = store.save_plan_run(pr, authorized_by="bob")
        detail_2 = store.get_run(run_id_2)
        assert detail_2 is not None
        assert detail_2.summary.autonomy_level == 2
        assert detail_2.summary.plan_id == "plan-m8-01"
        assert detail_2.summary.plan_approved is True

        # Filtering & pagination
        assert len(store.list_runs(session_id="sess-plan-1")) == 1
        assert len(store.list_runs(limit=1, offset=0)) == 1
        assert len(store.list_audit_events(run_id=run_id_1, stage=LoopStage.OBSERVE)) == 1

        # 2. Monotonic emergency-stop latching (0 -> 1 only; cannot reset to 0)
        store.record_emergency_stop(
            "sess-plan-1",
            reason=f"User stop {LITERAL_SECRET}",
            triggered_at=BASE_TIME + timedelta(seconds=5),
        )
        sess_stopped = store.get_session("sess-plan-1")
        assert sess_stopped is not None
        assert sess_stopped.emergency_stop_triggered is True
        assert LITERAL_SECRET not in (sess_stopped.emergency_stop_reason or "")

        # Subsequent record_session with emergency_stop_triggered=False MUST NOT reset it!
        after_reupsert = store.record_session(
            "sess-plan-1",
            authorized_by="bob",
            created_at=BASE_TIME + timedelta(seconds=10),
            emergency_stop_triggered=False,
        )
        assert after_reupsert.emergency_stop_triggered is True

        # 3. Conflicting session_id reuse with a different authorized_by MUST fail closed
        with pytest.raises(StorageSecurityError, match="Conflicting session_id reuse"):
            store.record_session(
                "sess-plan-1",
                authorized_by="eve",
                created_at=BASE_TIME + timedelta(seconds=12),
            )

        # 4. Transactional rollback on duplicate step_number (UNIQUE(run_id, step_number))
        bad_run = _make_task_run(
            session_id="sess-rollback",
            task_id="task-rollback",
            step_numbers=(1, 1),  # Duplicate step_number violates UNIQUE constraint
            redactor=redactor,
        )
        with pytest.raises(sqlite3.IntegrityError):
            store.save_task_run(bad_run, authorized_by="carol")
        # Entire transaction rolled back: neither session nor run exists
        assert store.get_session("sess-rollback") is None
        assert store.list_runs(session_id="sess-rollback") == ()
    finally:
        store.close()


def test_retention_independent_session_expiry_startup_purge_and_explicit_delete(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "retention_store" / "jarvis.db"
    current_time = BASE_TIME

    store = SQLiteMemoryStore(
        db_path=db_path,
        retention_days=7,
        clock=lambda: current_time,
    )
    try:
        # Run 1 (old, expires at BASE_TIME + 7d + 2s)
        r1 = store.save_task_run(
            _make_task_run(session_id="sess-mix", task_id="t-old", started_at=BASE_TIME),
            authorized_by="alice",
        )
        # Run 2 in SAME session, 3 days later (expires at BASE_TIME + 10d + 2s)
        r2 = store.save_task_run(
            _make_task_run(
                session_id="sess-mix",
                task_id="t-new",
                started_at=BASE_TIME + timedelta(days=3),
            ),
            authorized_by="alice",
        )
        # Orphan session with no runs (expires at BASE_TIME + 7d)
        store.record_session("sess-orphan", authorized_by="bob", created_at=BASE_TIME)

        # At BASE_TIME + 8 days: r1 & sess-orphan expired, r2 still active -> sess-mix preserved!
        purge1 = store.purge_expired_records(now=BASE_TIME + timedelta(days=8))
        assert purge1.runs_deleted == 1
        assert purge1.sessions_deleted == 1
        assert store.get_run(r1) is None
        assert store.get_run(r2) is not None
        assert store.get_session("sess-mix") is not None
        assert store.get_session("sess-orphan") is None
        assert store.list_audit_events(run_id=r1) == ()
    finally:
        store.close()

    # Reopen store at BASE_TIME + 12 days -> startup auto-purge cleans r2 and sess-mix
    store2 = SQLiteMemoryStore(
        db_path=db_path,
        retention_days=7,
        clock=lambda: BASE_TIME + timedelta(days=12),
        auto_purge_on_startup=True,
    )
    try:
        assert store2.get_run(r2) is None
        assert store2.get_session("sess-mix") is None

        # Explicit delete_run and delete_session cascade cleanly
        r3 = store2.save_task_run(
            _make_task_run(
                session_id="sess-del",
                task_id="t-del",
                started_at=BASE_TIME + timedelta(days=12),
            ),
            authorized_by="alice",
        )
        assert store2.delete_run(r3) is True
        assert store2.delete_run(r3) is False
        assert store2.delete_session("sess-del") is True
        assert store2.get_session("sess-del") is None
    finally:
        store2.close()


def test_separate_sqlite_connections_concurrency_and_raw_file_redaction_scan(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "concurrent_store" / "jarvis.db"
    settings = load_settings(env_file=None, gemini_api_key=LITERAL_SECRET)
    redactor = SensitiveDataRedactor.from_settings(settings)

    store_a = SQLiteMemoryStore(
        db_path=db_path,
        settings=settings,
        redactor=redactor,
        clock=lambda: BASE_TIME,
    )
    store_b = SQLiteMemoryStore(
        db_path=db_path,
        settings=settings,
        redactor=redactor,
        clock=lambda: BASE_TIME,
    )
    errors: list[Exception] = []
    barrier = threading.Barrier(2)

    def _writer(store: SQLiteMemoryStore, prefix: str) -> None:
        try:
            barrier.wait(timeout=2.0)
            for i in range(5):
                store.save_task_run(
                    _make_task_run(
                        session_id=f"sess-{prefix}-{i}",
                        task_id=f"task-{prefix}-{i}",
                        description=f"Task {LITERAL_SECRET} {PATTERN_SECRET}",
                        reason=f"Done password=superSecret99 {LITERAL_SECRET}",
                        redactor=redactor,
                    ),
                    authorized_by=f"user-{prefix}",
                )
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    try:
        t1 = threading.Thread(target=_writer, args=(store_a, "connA"), daemon=True)
        t2 = threading.Thread(target=_writer, args=(store_b, "connB"), daemon=True)
        t1.start()
        t2.start()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)

        assert errors == []
        assert len(store_a.list_runs(limit=50)) == 10
        assert len(store_b.list_runs(limit=50)) == 10

        # Raw-byte scan across .db, -wal, and -shm: ZERO secrets, raw params, or full 64-char hashes!
        forbidden_bytes = (
            LITERAL_SECRET.encode("utf-8"),
            PATTERN_SECRET.encode("utf-8"),
            b"superSecret99",
            b"raw-secret-param-value-9911",
            FULL_HASH.encode("utf-8"),
        )
        for path in (db_path, Path(f"{db_path}-wal"), Path(f"{db_path}-shm")):
            if path.exists():
                raw = path.read_bytes()
                for secret_bytes in forbidden_bytes:
                    assert secret_bytes not in raw, f"Leaked {secret_bytes!r} in {path.name}"
    finally:
        store_a.close()
        store_b.close()


def test_schema_validation_rejects_altered_pk_fk_unique_check_and_indexes(
    tmp_path: Path,
) -> None:
    def _init_valid_db(name: str) -> Path:
        db = tmp_path / name / "jarvis.db"
        s = SQLiteMemoryStore(db_path=db, clock=lambda: BASE_TIME)
        s.close()
        return db

    # 1. Missing primary key on sessions -> StorageSchemaError (and never silently repaired)
    pk_db = _init_valid_db("bad_pk_store")
    conn = sqlite3.connect(str(pk_db))
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("DROP TABLE sessions")
    conn.execute(
        """
        CREATE TABLE sessions (
            session_id TEXT NOT NULL,
            authorized_by TEXT NOT NULL,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            emergency_stop_triggered INTEGER NOT NULL DEFAULT 0
                CHECK (emergency_stop_triggered IN (0, 1)),
            emergency_stop_reason TEXT,
            emergency_stop_at TEXT
        )
        """
    )
    conn.execute("CREATE INDEX idx_sessions_expires_at ON sessions(expires_at)")
    conn.commit()
    conn.close()
    with pytest.raises(StorageSchemaError, match="incompatible primary key"):
        SQLiteMemoryStore(db_path=pk_db)
    # Re-opening still fails: DB was not silently repaired
    with pytest.raises(StorageSchemaError, match="incompatible primary key"):
        SQLiteMemoryStore(db_path=pk_db)

    # 2. Foreign key missing ON DELETE CASCADE on step_records -> StorageSchemaError
    fk_db = _init_valid_db("bad_fk_store")
    conn = sqlite3.connect(str(fk_db))
    conn.execute("DROP TABLE step_records")
    conn.execute(
        """
        CREATE TABLE step_records (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT NOT NULL REFERENCES task_runs(run_id) ON DELETE NO ACTION,
            step_number INTEGER NOT NULL CHECK (step_number >= 1),
            outcome TEXT NOT NULL,
            reason_code TEXT,
            detail TEXT NOT NULL,
            duration_ms REAL NOT NULL CHECK (duration_ms >= 0.0),
            recorded_at TEXT NOT NULL,
            sanitized_payload_json TEXT NOT NULL,
            UNIQUE(run_id, step_number)
        )
        """
    )
    conn.execute("CREATE INDEX idx_step_records_run_step ON step_records(run_id, step_number)")
    conn.commit()
    conn.close()
    with pytest.raises(StorageSchemaError, match="ON DELETE CASCADE"):
        SQLiteMemoryStore(db_path=fk_db)

    # 3. Missing UNIQUE(run_id, step_number) on step_records -> StorageSchemaError
    uniq_db = _init_valid_db("bad_unique_store")
    conn = sqlite3.connect(str(uniq_db))
    conn.execute("DROP TABLE step_records")
    conn.execute(
        """
        CREATE TABLE step_records (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT NOT NULL REFERENCES task_runs(run_id) ON DELETE CASCADE,
            step_number INTEGER NOT NULL CHECK (step_number >= 1),
            outcome TEXT NOT NULL,
            reason_code TEXT,
            detail TEXT NOT NULL,
            duration_ms REAL NOT NULL CHECK (duration_ms >= 0.0),
            recorded_at TEXT NOT NULL,
            sanitized_payload_json TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX idx_step_records_run_step ON step_records(run_id, step_number)")
    conn.commit()
    conn.close()
    with pytest.raises(StorageSchemaError, match="UNIQUE constraint"):
        SQLiteMemoryStore(db_path=uniq_db)

    # 4. Missing CHECK constraint on sessions -> StorageSchemaError
    chk_db = _init_valid_db("bad_check_store")
    conn = sqlite3.connect(str(chk_db))
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("DROP TABLE sessions")
    conn.execute(
        """
        CREATE TABLE sessions (
            session_id TEXT PRIMARY KEY,
            authorized_by TEXT NOT NULL,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            emergency_stop_triggered INTEGER NOT NULL DEFAULT 0,
            emergency_stop_reason TEXT,
            emergency_stop_at TEXT
        )
        """
    )
    conn.execute("CREATE INDEX idx_sessions_expires_at ON sessions(expires_at)")
    conn.commit()
    conn.close()
    with pytest.raises(StorageSchemaError, match="CHECK constraint"):
        SQLiteMemoryStore(db_path=chk_db)

    # 5. Missing required index -> StorageSchemaError
    miss_idx_db = _init_valid_db("missing_index_store")
    conn = sqlite3.connect(str(miss_idx_db))
    conn.execute("DROP INDEX idx_audit_events_session_recorded")
    conn.commit()
    conn.close()
    with pytest.raises(StorageSchemaError, match="missing required index"):
        SQLiteMemoryStore(db_path=miss_idx_db)

    # 6. Altered index definition (ASC instead of DESC) -> StorageSchemaError
    alt_idx_db = _init_valid_db("altered_index_store")
    conn = sqlite3.connect(str(alt_idx_db))
    conn.execute("DROP INDEX idx_task_runs_session_started")
    conn.execute(
        "CREATE INDEX idx_task_runs_session_started ON task_runs(session_id, started_at ASC)"
    )
    conn.commit()
    conn.close()
    with pytest.raises(StorageSchemaError, match="incompatible definition"):
        SQLiteMemoryStore(db_path=alt_idx_db)


def test_same_session_separate_connections_latch_and_identity_protection(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "same_session_store" / "jarvis.db"
    store_a = SQLiteMemoryStore(db_path=db_path, retention_days=30, clock=lambda: BASE_TIME)
    store_b = SQLiteMemoryStore(db_path=db_path, retention_days=30, clock=lambda: BASE_TIME)
    try:
        # Store A creates session and latches emergency stop
        store_a.record_session("sess-shared-1", authorized_by="alice", created_at=BASE_TIME)
        store_a.record_emergency_stop(
            "sess-shared-1",
            reason="Operator emergency stop",
            triggered_at=BASE_TIME + timedelta(seconds=2),
        )

        # Store B writes a task run on the same session with emergency_stop_triggered=False:
        # monotonic latching MUST preserve emergency_stop_triggered=True across both stores.
        run_id = store_b.save_task_run(
            _make_task_run(session_id="sess-shared-1", task_id="task-shared-1"),
            authorized_by="alice",
            emergency_stop_triggered=False,
        )
        assert store_a.get_run(run_id) is not None
        sess_a = store_a.get_session("sess-shared-1")
        sess_b = store_b.get_session("sess-shared-1")
        assert sess_a is not None and sess_a.emergency_stop_triggered is True
        assert sess_b is not None and sess_b.emergency_stop_triggered is True

        # Store B attempting to reuse sess-shared-1 with a different authorized_by MUST fail closed
        with pytest.raises(StorageSecurityError, match="Conflicting session_id reuse"):
            store_b.record_session(
                "sess-shared-1",
                authorized_by="mallory",
                created_at=BASE_TIME + timedelta(seconds=5),
            )
        with pytest.raises(StorageSecurityError, match="Conflicting session_id reuse"):
            store_b.save_task_run(
                _make_task_run(session_id="sess-shared-1", task_id="task-shared-2"),
                authorized_by="mallory",
            )
    finally:
        store_a.close()
        store_b.close()


def test_fixed_width_microsecond_utc_timestamps_and_exact_expiry_boundary(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "boundary_store" / "jarvis.db"
    store = SQLiteMemoryStore(db_path=db_path, retention_days=7, clock=lambda: BASE_TIME)
    try:
        finished_at = BASE_TIME + timedelta(seconds=2)  # microsecond == 0
        run_id = store.save_task_run(
            _make_task_run(
                session_id="sess-boundary",
                task_id="task-boundary",
                started_at=BASE_TIME,
                finished_at=finished_at,
            ),
            authorized_by="alice",
        )
        # Verify fixed-width microsecond UTC ISO formatting stored in SQLite
        conn = sqlite3.connect(str(db_path))
        row = conn.execute(
            "SELECT started_at, finished_at, expires_at FROM task_runs WHERE run_id = ?",
            (run_id,),
        ).fetchone()
        conn.close()
        assert row is not None
        for ts in row:
            assert ".000000+00:00" in str(ts)

        exact_expiry = finished_at + timedelta(days=7)

        # 1 microsecond BEFORE expiration -> preserved
        before = store.purge_expired_records(now=exact_expiry - timedelta(microseconds=1))
        assert before.runs_deleted == 0
        assert before.sessions_deleted == 0
        assert store.get_run(run_id) is not None
        assert store.get_session("sess-boundary") is not None

        # EXACTLY AT expiration -> deleted
        at_expiry = store.purge_expired_records(now=exact_expiry)
        assert at_expiry.runs_deleted == 1
        assert at_expiry.sessions_deleted == 1
        assert store.get_run(run_id) is None
        assert store.get_session("sess-boundary") is None
    finally:
        store.close()


def test_audit_event_target_app_and_window_id_redacted_before_persistence(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "event_redact_store" / "jarvis.db"
    redactor = SensitiveDataRedactor(secrets=[LITERAL_SECRET])
    store = SQLiteMemoryStore(
        db_path=db_path,
        retention_days=14,
        redactor=redactor,
        clock=lambda: BASE_TIME,
    )
    try:
        fin = BASE_TIME + timedelta(seconds=1)
        run = TaskRunResult(
            session_id="sess-ev-redact",
            task_id="task-ev-redact",
            redacted_task_description="Inspect window",
            terminal_status=TaskRunStatus.COMPLETED,
            reason_code=TerminalReasonCode.TASK_COMPLETED,
            reason="Done",
            steps_attempted=0,
            steps_completed=0,
            step_records=(),
            audit_events=(
                LoopAuditEvent(
                    session_id="sess-ev-redact",
                    task_id="task-ev-redact",
                    step_number=1,
                    stage=LoopStage.OBSERVE,
                    status="ok",
                    target_app=f"Calc-{LITERAL_SECRET}",
                    window_id=f"win-{LITERAL_SECRET}",
                    screen_state_hash_prefix=FULL_HASH[:12],
                    latency_ms=1.5,
                    detail="Observed",
                    recorded_at=fin,
                ),
            ),
            total_latency_ms=2.0,
            total_prompt_tokens=0,
            total_completion_tokens=0,
            total_tokens=0,
            started_at=BASE_TIME,
            finished_at=fin,
        )
        run_id = store.save_task_run(run, authorized_by="alice")
        events = store.list_audit_events(run_id=run_id)
        assert len(events) == 1
        assert LITERAL_SECRET not in (events[0].target_app or "")
        assert LITERAL_SECRET not in (events[0].window_id or "")
        assert "[REDACTED]" in (events[0].target_app or "")
        assert "[REDACTED]" in (events[0].window_id or "")

        secret_bytes = LITERAL_SECRET.encode("utf-8")
        for path in (db_path, Path(f"{db_path}-wal"), Path(f"{db_path}-shm")):
            if path.exists():
                assert secret_bytes not in path.read_bytes()
    finally:
        store.close()
