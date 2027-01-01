"""Standalone local-first SQLite storage engine for Milestone 8 (Phase 3).

Design & privacy invariants:
- Persists ONLY explicitly allowlisted, redacted sanitized records (`TaskRunResult`,
  `PlanRunResult`, `LoopStepRecord`, `LoopAuditEvent`, and `StoredSessionRecord`).
- Never persists raw screenshots/pixels, API keys, passwords, raw `ActionProposal`
  parameter values, or full 64-character hashes/fingerprints.
- Requires a dedicated private storage directory (`0o700`); never blindly `chmod`s
  an unrelated existing directory and rejects symbolic links on the storage
  directory, `.db`, `-wal`, and `-shm` files (`StorageSecurityError`).
- Validates BOTH `schema_migrations` version AND actual table/column structures on
  open; fails closed (`StorageSchemaError`) on corrupt, malformed, or incompatible DBs.
- Enforces monotonic emergency-stop latching (`0 -> 1` only) and rejects conflicting
  `session_id` reuse with a different `authorized_by` principal.
- Historical records are strictly read-only audit/history data and can never restore
  approvals, authorize actions, or reset emergency-stop state.
- Retention cleanup (`purge_expired_records`) deletes expired runs (cascading to
  steps/events) and orphaned expired sessions inside an atomic transaction, then runs
  `PRAGMA wal_checkpoint(TRUNCATE)` and `PRAGMA incremental_vacuum` as standard SQLite
  storage cleanup (not guaranteed forensic secure deletion on SSD/APFS media).
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

from jarvis.config import JarvisSettings
from jarvis.orchestrator.models import (
    LoopAuditEvent,
    LoopStage,
    LoopStepRecord,
    TaskRunResult,
    TaskRunStatus,
    TerminalReasonCode,
)
from jarvis.planning.models import PlanRunResult
from jarvis.safety.redaction import SensitiveDataRedactor
from jarvis.schemas import ActionType
from jarvis.storage.base import (
    StorageError,
    StorageSchemaError,
    StorageSecurityError,
)
from jarvis.storage.models import (
    PurgeResult,
    StoredSessionRecord,
    StoredTaskRunDetail,
    StoredTaskRunSummary,
)

CURRENT_SCHEMA_VERSION: Final[int] = 1
MAX_QUERY_LIMIT: Final[int] = 500

_EXPECTED_TABLES: Final[dict[str, frozenset[str]]] = {
    "schema_migrations": frozenset({"version", "applied_at"}),
    "sessions": frozenset(
        {
            "session_id",
            "authorized_by",
            "created_at",
            "expires_at",
            "emergency_stop_triggered",
            "emergency_stop_reason",
            "emergency_stop_at",
        }
    ),
    "task_runs": frozenset(
        {
            "run_id",
            "session_id",
            "task_id",
            "autonomy_level",
            "redacted_task_description",
            "plan_id",
            "plan_fingerprint_prefix",
            "plan_approved",
            "terminal_status",
            "reason_code",
            "reason",
            "steps_planned",
            "steps_attempted",
            "steps_completed",
            "total_prompt_tokens",
            "total_completion_tokens",
            "total_tokens",
            "total_latency_ms",
            "started_at",
            "finished_at",
            "expires_at",
        }
    ),
    "step_records": frozenset(
        {
            "id",
            "run_id",
            "step_number",
            "outcome",
            "reason_code",
            "detail",
            "duration_ms",
            "recorded_at",
            "sanitized_payload_json",
        }
    ),
    "audit_events": frozenset(
        {
            "id",
            "run_id",
            "session_id",
            "task_id",
            "step_number",
            "stage",
            "status",
            "reason_code",
            "proposal_id",
            "action_type",
            "target_app",
            "window_id",
            "screen_state_hash_prefix",
            "latency_ms",
            "detail",
            "recorded_at",
        }
    ),
}

_EXPECTED_PRIMARY_KEYS: Final[dict[str, tuple[str, ...]]] = {
    "schema_migrations": ("version",),
    "sessions": ("session_id",),
    "task_runs": ("run_id",),
    "step_records": ("id",),
    "audit_events": ("id",),
}

_EXPECTED_FOREIGN_KEYS: Final[dict[str, frozenset[tuple[str, str, str, str]]]] = {
    "task_runs": frozenset({("session_id", "sessions", "session_id", "CASCADE")}),
    "step_records": frozenset({("run_id", "task_runs", "run_id", "CASCADE")}),
    "audit_events": frozenset({("run_id", "task_runs", "run_id", "CASCADE")}),
}

_EXPECTED_UNIQUE_CONSTRAINTS: Final[dict[str, frozenset[tuple[str, ...]]]] = {
    "step_records": frozenset({("run_id", "step_number")}),
}

_EXPECTED_CHECK_CLAUSES: Final[dict[str, tuple[str, ...]]] = {
    "sessions": ("check (emergency_stop_triggered in (0, 1))",),
    "task_runs": (
        "check (autonomy_level in (1, 2))",
        "check (plan_fingerprint_prefix is null or length(plan_fingerprint_prefix) = 12)",
        "check (plan_approved in (0, 1))",
        "check (steps_planned >= 0)",
        "check (steps_attempted >= 0)",
        "check (steps_completed >= 0)",
        "check (total_prompt_tokens >= 0)",
        "check (total_completion_tokens >= 0)",
        "check (total_tokens >= 0)",
        "check (total_latency_ms >= 0.0)",
    ),
    "step_records": (
        "check (step_number >= 1)",
        "check (duration_ms >= 0.0)",
    ),
    "audit_events": (
        "check (step_number >= 0)",
        "check (screen_state_hash_prefix is null or length(screen_state_hash_prefix) = 12)",
        "check (latency_ms >= 0.0)",
    ),
}

# Maps index_name -> (table_name, tuple of (column_name, is_desc))
_EXPECTED_INDEXES: Final[dict[str, tuple[str, tuple[tuple[str, int], ...]]]] = {
    "idx_sessions_expires_at": ("sessions", (("expires_at", 0),)),
    "idx_task_runs_session_started": ("task_runs", (("session_id", 0), ("started_at", 1))),
    "idx_task_runs_task_started": ("task_runs", (("task_id", 0), ("started_at", 1))),
    "idx_task_runs_expires_at": ("task_runs", (("expires_at", 0),)),
    "idx_step_records_run_step": ("step_records", (("run_id", 0), ("step_number", 0))),
    "idx_audit_events_run_id": ("audit_events", (("run_id", 0), ("id", 0))),
    "idx_audit_events_session_recorded": ("audit_events", (("session_id", 0), ("recorded_at", 1))),
}


def _normalize_sql(sql: str) -> str:
    return " ".join(sql.lower().split())


_SCHEMA_DDL: Final[tuple[str, ...]] = (
    """
    CREATE TABLE IF NOT EXISTS schema_migrations (
        version INTEGER PRIMARY KEY,
        applied_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sessions (
        session_id TEXT PRIMARY KEY,
        authorized_by TEXT NOT NULL,
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        emergency_stop_triggered INTEGER NOT NULL DEFAULT 0
            CHECK (emergency_stop_triggered IN (0, 1)),
        emergency_stop_reason TEXT,
        emergency_stop_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS task_runs (
        run_id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
        task_id TEXT NOT NULL,
        autonomy_level INTEGER NOT NULL CHECK (autonomy_level IN (1, 2)),
        redacted_task_description TEXT NOT NULL,
        plan_id TEXT,
        plan_fingerprint_prefix TEXT
            CHECK (plan_fingerprint_prefix IS NULL OR length(plan_fingerprint_prefix) = 12),
        plan_approved INTEGER NOT NULL DEFAULT 0 CHECK (plan_approved IN (0, 1)),
        terminal_status TEXT NOT NULL,
        reason_code TEXT NOT NULL,
        reason TEXT NOT NULL,
        steps_planned INTEGER NOT NULL DEFAULT 0 CHECK (steps_planned >= 0),
        steps_attempted INTEGER NOT NULL CHECK (steps_attempted >= 0),
        steps_completed INTEGER NOT NULL CHECK (steps_completed >= 0),
        total_prompt_tokens INTEGER NOT NULL DEFAULT 0 CHECK (total_prompt_tokens >= 0),
        total_completion_tokens INTEGER NOT NULL DEFAULT 0 CHECK (total_completion_tokens >= 0),
        total_tokens INTEGER NOT NULL DEFAULT 0 CHECK (total_tokens >= 0),
        total_latency_ms REAL NOT NULL CHECK (total_latency_ms >= 0.0),
        started_at TEXT NOT NULL,
        finished_at TEXT NOT NULL,
        expires_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS step_records (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id TEXT NOT NULL REFERENCES task_runs(run_id) ON DELETE CASCADE,
        step_number INTEGER NOT NULL CHECK (step_number >= 1),
        outcome TEXT NOT NULL,
        reason_code TEXT,
        detail TEXT NOT NULL,
        duration_ms REAL NOT NULL CHECK (duration_ms >= 0.0),
        recorded_at TEXT NOT NULL,
        sanitized_payload_json TEXT NOT NULL,
        UNIQUE(run_id, step_number)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS audit_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id TEXT NOT NULL REFERENCES task_runs(run_id) ON DELETE CASCADE,
        session_id TEXT NOT NULL,
        task_id TEXT NOT NULL,
        step_number INTEGER NOT NULL CHECK (step_number >= 0),
        stage TEXT NOT NULL,
        status TEXT NOT NULL,
        reason_code TEXT,
        proposal_id TEXT,
        action_type TEXT,
        target_app TEXT,
        window_id TEXT,
        screen_state_hash_prefix TEXT
            CHECK (screen_state_hash_prefix IS NULL OR length(screen_state_hash_prefix) = 12),
        latency_ms REAL NOT NULL CHECK (latency_ms >= 0.0),
        detail TEXT NOT NULL,
        recorded_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_sessions_expires_at ON sessions(expires_at)",
    "CREATE INDEX IF NOT EXISTS idx_task_runs_session_started ON task_runs(session_id, started_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_task_runs_task_started ON task_runs(task_id, started_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_task_runs_expires_at ON task_runs(expires_at)",
    "CREATE INDEX IF NOT EXISTS idx_step_records_run_step ON step_records(run_id, step_number)",
    "CREATE INDEX IF NOT EXISTS idx_audit_events_run_id ON audit_events(run_id, id)",
    "CREATE INDEX IF NOT EXISTS idx_audit_events_session_recorded ON audit_events(session_id, recorded_at DESC)",
)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _require_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("Datetime values persisted to SQLite must be timezone-aware (UTC).")
    return dt.astimezone(UTC)


def _to_iso(dt: datetime) -> str:
    return _require_utc(dt).isoformat(timespec="microseconds")


def _from_iso(raw: str) -> datetime:
    return _require_utc(datetime.fromisoformat(raw))


class SQLiteMemoryStore:
    """Thread-safe local-first SQLite audit & task-history store (Milestone 8)."""

    def __init__(
        self,
        *,
        db_path: Path | str | None = None,
        settings: JarvisSettings | None = None,
        retention_days: int | None = None,
        redactor: SensitiveDataRedactor | None = None,
        clock: Callable[[], datetime] = _utc_now,
        auto_purge_on_startup: bool = True,
    ) -> None:
        if db_path is None and settings is None:
            raise ValueError("Either db_path or settings must be provided.")

        raw_path = Path(db_path) if db_path is not None else settings.jarvis_sqlite_db_path  # type: ignore[union-attr]
        if not str(raw_path).strip() or str(raw_path).strip() == ":memory:":
            raise StorageSecurityError("db_path must be a concrete local filesystem path.")
        if ".." in raw_path.parts:
            raise StorageSecurityError("Parent directory traversal ('..') is prohibited in db_path.")

        resolved_retention = (
            retention_days
            if retention_days is not None
            else (settings.jarvis_audit_retention_days if settings is not None else 30)
        )
        if (
            isinstance(resolved_retention, bool)
            or not isinstance(resolved_retention, int)
            or not (1 <= resolved_retention <= 365)
        ):
            raise ValueError("retention_days must be an integer between 1 and 365.")

        self._db_path = raw_path
        self._wal_path = Path(f"{raw_path}-wal")
        self._shm_path = Path(f"{raw_path}-shm")
        self._retention_days = resolved_retention
        self._redactor = redactor or (
            SensitiveDataRedactor.from_settings(settings)
            if settings is not None
            else SensitiveDataRedactor()
        )
        self._clock = clock
        self._lock = threading.RLock()
        self._closed = False

        self._prepare_private_storage_dir()
        self._conn = self._open_connection()
        try:
            self._initialize_or_validate_schema()
            self._tighten_db_files()
            if auto_purge_on_startup:
                self.purge_expired_records(now=self._clock())
        except Exception:
            self._conn.close()
            self._closed = True
            raise

    @property
    def db_path(self) -> Path:
        return self._db_path

    @property
    def retention_days(self) -> int:
        return self._retention_days

    def _allowed_companion_names(self) -> frozenset[str]:
        base = self._db_path.name
        return frozenset({base, f"{base}-wal", f"{base}-shm", f"{base}-journal"})

    def _assert_no_symlinks(self) -> None:
        parent = self._db_path.parent
        for candidate in (parent, self._db_path, self._wal_path, self._shm_path):
            if candidate.is_symlink():
                raise StorageSecurityError(
                    f"Symbolic link detected at storage path '{candidate.name}'; failing closed."
                )

    def _prepare_private_storage_dir(self) -> None:
        self._assert_no_symlinks()
        parent = self._db_path.parent

        if not parent.exists():
            # Ensure no non-existent intermediate symlink is traversed when creating
            os.makedirs(parent, mode=0o700, exist_ok=True)
            os.chmod(parent, 0o700)
            return

        if not parent.is_dir():
            raise StorageSecurityError(
                f"Storage parent path '{parent}' exists and is not a directory."
            )

        # Never blindly chmod an unrelated existing directory: require dedicated storage dir.
        allowed_names = self._allowed_companion_names()
        existing_entries = {entry.name for entry in parent.iterdir()}
        unrelated = existing_entries - allowed_names
        if unrelated:
            raise StorageSecurityError(
                "SQLite database must reside in a dedicated private storage directory; "
                "refusing to share or chmod a directory containing unrelated files."
            )

        os.chmod(parent, 0o700)

    def _tighten_db_files(self) -> None:
        self._assert_no_symlinks()
        for path in (self._db_path, self._wal_path, self._shm_path):
            if path.exists():
                if not path.is_file():
                    raise StorageSecurityError(
                        f"Storage path '{path.name}' is not a regular file."
                    )
                os.chmod(path, 0o600)

    def _open_connection(self) -> sqlite3.Connection:
        self._assert_no_symlinks()
        try:
            conn = sqlite3.connect(
                str(self._db_path),
                timeout=5.0,
                isolation_level=None,  # Explicit BEGIN IMMEDIATE / COMMIT / ROLLBACK
                check_same_thread=False,
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA auto_vacuum = INCREMENTAL")
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.execute("PRAGMA busy_timeout = 5000")
            return conn
        except sqlite3.DatabaseError as exc:
            raise StorageSchemaError(f"Failed to open SQLite database: {exc}") from exc

    def _ensure_open(self) -> None:
        if self._closed:
            raise StorageError("SQLiteMemoryStore connection is closed.")

    def _initialize_or_validate_schema(self) -> None:
        with self._lock:
            try:
                rows = self._conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
                existing_tables = {str(r["name"]) for r in rows}

                if not existing_tables:
                    self._conn.execute("BEGIN IMMEDIATE")
                    try:
                        for ddl in _SCHEMA_DDL:
                            self._conn.execute(ddl)
                        self._conn.execute(
                            "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                            (CURRENT_SCHEMA_VERSION, _to_iso(self._clock())),
                        )
                        self._conn.execute("COMMIT")
                    except Exception:
                        self._conn.execute("ROLLBACK")
                        raise
                    return

                # Existing non-empty DB: validate schema_migrations AND every table/column.
                if "schema_migrations" not in existing_tables:
                    raise StorageSchemaError(
                        "Existing SQLite database is missing schema_migrations table."
                    )

                ver_row = self._conn.execute(
                    "SELECT MAX(version) AS max_ver FROM schema_migrations"
                ).fetchone()
                max_ver = ver_row["max_ver"] if ver_row is not None else None
                if not isinstance(max_ver, int) or max_ver != CURRENT_SCHEMA_VERSION:
                    raise StorageSchemaError(
                        f"Incompatible SQLite schema version: found {max_ver!r}, "
                        f"expected {CURRENT_SCHEMA_VERSION}."
                    )

                table_sql_rows = self._conn.execute(
                    "SELECT name, sql FROM sqlite_master "
                    "WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
                table_sql_map = {
                    str(r["name"]): _normalize_sql(str(r["sql"] or ""))
                    for r in table_sql_rows
                }

                for table_name, required_cols in _EXPECTED_TABLES.items():
                    if table_name not in existing_tables:
                        raise StorageSchemaError(
                            f"Existing SQLite database is missing required table '{table_name}'."
                        )
                    col_rows = self._conn.execute(f"PRAGMA table_info({table_name})").fetchall()
                    actual_cols = {str(c["name"]) for c in col_rows}
                    missing = required_cols - actual_cols
                    if missing:
                        raise StorageSchemaError(
                            f"Table '{table_name}' is missing required columns: "
                            f"{sorted(missing)}."
                        )

                    # Verify primary key columns and ordering.
                    expected_pk = _EXPECTED_PRIMARY_KEYS[table_name]
                    actual_pk = tuple(
                        str(c["name"])
                        for c in sorted(
                            (c for c in col_rows if int(c["pk"]) > 0),
                            key=lambda c: int(c["pk"]),
                        )
                    )
                    if actual_pk != expected_pk:
                        raise StorageSchemaError(
                            f"Table '{table_name}' has incompatible primary key: "
                            f"found {actual_pk}, expected {expected_pk}."
                        )

                    # Verify required foreign keys and ON DELETE CASCADE behavior.
                    expected_fks = _EXPECTED_FOREIGN_KEYS.get(table_name, frozenset())
                    if expected_fks:
                        fk_rows = self._conn.execute(
                            f"PRAGMA foreign_key_list({table_name})"
                        ).fetchall()
                        actual_fks = {
                            (
                                str(fk["from"]),
                                str(fk["table"]),
                                str(fk["to"]),
                                str(fk["on_delete"]).upper(),
                            )
                            for fk in fk_rows
                        }
                        missing_fks = expected_fks - actual_fks
                        if missing_fks:
                            raise StorageSchemaError(
                                f"Table '{table_name}' is missing required foreign key(s) or "
                                f"ON DELETE CASCADE behavior: {sorted(missing_fks)}."
                            )

                    # Verify required UNIQUE constraints.
                    expected_uniques = _EXPECTED_UNIQUE_CONSTRAINTS.get(table_name, frozenset())
                    if expected_uniques:
                        idx_rows = self._conn.execute(
                            f"PRAGMA index_list({table_name})"
                        ).fetchall()
                        actual_uniques: set[tuple[str, ...]] = set()
                        for idx in idx_rows:
                            if int(idx["unique"]) != 1:
                                continue
                            idx_name = str(idx["name"]).replace('"', '""')
                            info_rows = self._conn.execute(
                                f'PRAGMA index_info("{idx_name}")'
                            ).fetchall()
                            cols = tuple(
                                str(ir["name"])
                                for ir in sorted(info_rows, key=lambda ir: int(ir["seqno"]))
                            )
                            actual_uniques.add(cols)
                        missing_uniques = expected_uniques - actual_uniques
                        if missing_uniques:
                            raise StorageSchemaError(
                                f"Table '{table_name}' is missing required UNIQUE constraint(s): "
                                f"{sorted(missing_uniques)}."
                            )

                    # Verify required CHECK constraints in table DDL.
                    expected_checks = _EXPECTED_CHECK_CLAUSES.get(table_name, ())
                    normalized_ddl = table_sql_map.get(table_name, "")
                    for check_clause in expected_checks:
                        if check_clause not in normalized_ddl:
                            raise StorageSchemaError(
                                f"Table '{table_name}' is missing required CHECK constraint: "
                                f"{check_clause}."
                            )

                # Verify all 7 required indexes and their exact table/column/order definitions.
                index_rows = self._conn.execute(
                    "SELECT name, tbl_name FROM sqlite_master WHERE type = 'index'"
                ).fetchall()
                existing_indexes = {str(r["name"]): str(r["tbl_name"]) for r in index_rows}
                for index_name, (expected_tbl, expected_cols) in _EXPECTED_INDEXES.items():
                    if index_name not in existing_indexes:
                        raise StorageSchemaError(
                            f"Existing SQLite database is missing required index '{index_name}'."
                        )
                    if existing_indexes[index_name] != expected_tbl:
                        raise StorageSchemaError(
                            f"Index '{index_name}' targets table '{existing_indexes[index_name]}', "
                            f"expected '{expected_tbl}'."
                        )
                    safe_idx = index_name.replace('"', '""')
                    xinfo_rows = self._conn.execute(
                        f'PRAGMA index_xinfo("{safe_idx}")'
                    ).fetchall()
                    actual_idx_cols = tuple(
                        (str(xr["name"]), int(xr["desc"]))
                        for xr in sorted(
                            (xr for xr in xinfo_rows if int(xr["key"]) == 1),
                            key=lambda xr: int(xr["seqno"]),
                        )
                    )
                    if actual_idx_cols != expected_cols:
                        raise StorageSchemaError(
                            f"Index '{index_name}' has incompatible definition: "
                            f"found {actual_idx_cols}, expected {expected_cols}."
                        )
            except StorageSchemaError:
                raise
            except sqlite3.DatabaseError as exc:
                raise StorageSchemaError(
                    f"Malformed or corrupt SQLite database: {exc}"
                ) from exc

    def _upsert_session_in_tx(
        self,
        *,
        session_id: str,
        authorized_by: str,
        created_at: datetime,
        expires_at: datetime,
        emergency_stop_triggered: bool,
        emergency_stop_reason: str | None,
        emergency_stop_at: datetime | None,
    ) -> StoredSessionRecord:
        cleaned_session = session_id.strip()
        cleaned_auth = self._redactor.redact_text(authorized_by.strip())
        if not cleaned_session or not cleaned_auth:
            raise ValueError("session_id and authorized_by must not be blank.")

        redacted_stop_reason = (
            self._redactor.redact_text(emergency_stop_reason)
            if emergency_stop_reason is not None
            else None
        )
        created_iso = _to_iso(created_at)
        expires_iso = _to_iso(expires_at)
        stop_at_iso = _to_iso(emergency_stop_at) if emergency_stop_at is not None else None
        stop_int = 1 if emergency_stop_triggered else 0

        existing = self._conn.execute(
            "SELECT * FROM sessions WHERE session_id = ?",
            (cleaned_session,),
        ).fetchone()

        if existing is not None:
            if str(existing["authorized_by"]) != cleaned_auth:
                raise StorageSecurityError(
                    f"Conflicting session_id reuse detected for '{cleaned_session}': "
                    "existing session is bound to a different authorized_by principal."
                )
            # Preserve monotonic emergency_stop latching (0 -> 1 only) and extend expires_at.
            merged_stop = 1 if (int(existing["emergency_stop_triggered"]) == 1 or stop_int == 1) else 0
            merged_reason = (
                existing["emergency_stop_reason"]
                if existing["emergency_stop_reason"] is not None
                else redacted_stop_reason
            )
            merged_stop_at = (
                existing["emergency_stop_at"]
                if existing["emergency_stop_at"] is not None
                else stop_at_iso
            )
            merged_expires = max(str(existing["expires_at"]), expires_iso)

            self._conn.execute(
                """
                UPDATE sessions
                SET expires_at = ?,
                    emergency_stop_triggered = ?,
                    emergency_stop_reason = ?,
                    emergency_stop_at = ?
                WHERE session_id = ?
                """,
                (merged_expires, merged_stop, merged_reason, merged_stop_at, cleaned_session),
            )
            return StoredSessionRecord(
                session_id=cleaned_session,
                authorized_by=cleaned_auth,
                created_at=_from_iso(str(existing["created_at"])),
                expires_at=_from_iso(merged_expires),
                emergency_stop_triggered=bool(merged_stop),
                emergency_stop_reason=merged_reason,
                emergency_stop_at=_from_iso(merged_stop_at) if merged_stop_at else None,
            )

        self._conn.execute(
            """
            INSERT INTO sessions (
                session_id,
                authorized_by,
                created_at,
                expires_at,
                emergency_stop_triggered,
                emergency_stop_reason,
                emergency_stop_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                cleaned_session,
                cleaned_auth,
                created_iso,
                expires_iso,
                stop_int,
                redacted_stop_reason,
                stop_at_iso,
            ),
        )
        return StoredSessionRecord(
            session_id=cleaned_session,
            authorized_by=cleaned_auth,
            created_at=_require_utc(created_at),
            expires_at=_require_utc(expires_at),
            emergency_stop_triggered=bool(stop_int),
            emergency_stop_reason=redacted_stop_reason,
            emergency_stop_at=_require_utc(emergency_stop_at) if emergency_stop_at else None,
        )

    def record_session(
        self,
        session_id: str,
        *,
        authorized_by: str,
        created_at: datetime,
        emergency_stop_triggered: bool = False,
        emergency_stop_reason: str | None = None,
        emergency_stop_at: datetime | None = None,
    ) -> StoredSessionRecord:
        """Create or monotonically update a session record inside an atomic transaction."""
        with self._lock:
            self._ensure_open()
            expires_at = _require_utc(created_at) + timedelta(days=self._retention_days)
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                rec = self._upsert_session_in_tx(
                    session_id=session_id,
                    authorized_by=authorized_by,
                    created_at=created_at,
                    expires_at=expires_at,
                    emergency_stop_triggered=emergency_stop_triggered,
                    emergency_stop_reason=emergency_stop_reason,
                    emergency_stop_at=emergency_stop_at,
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
            self._tighten_db_files()
            return rec

    def record_emergency_stop(
        self,
        session_id: str,
        *,
        reason: str,
        triggered_at: datetime,
    ) -> None:
        """Monotonically latch emergency stop on an existing session record."""
        with self._lock:
            self._ensure_open()
            cleaned_session = session_id.strip()
            redacted_reason = self._redactor.redact_text(reason.strip() or "Emergency stop latched.")
            triggered_iso = _to_iso(triggered_at)
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self._conn.execute(
                    """
                    UPDATE sessions
                    SET emergency_stop_triggered = 1,
                        emergency_stop_reason = COALESCE(emergency_stop_reason, ?),
                        emergency_stop_at = COALESCE(emergency_stop_at, ?)
                    WHERE session_id = ?
                    """,
                    (redacted_reason, triggered_iso, cleaned_session),
                )
                if cur.rowcount == 0:
                    raise StorageError(
                        f"Cannot record emergency stop: session '{cleaned_session}' not found."
                    )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
            self._tighten_db_files()

    def _insert_steps_and_events_in_tx(
        self,
        *,
        run_id: str,
        step_records: tuple[LoopStepRecord, ...],
        audit_events: tuple[LoopAuditEvent, ...],
    ) -> None:
        for step in step_records:
            raw_payload = step.model_dump(mode="json")
            redacted_payload = self._redactor.redact_value(raw_payload)
            sanitized_json = json.dumps(redacted_payload, sort_keys=True, separators=(",", ":"))
            self._conn.execute(
                """
                INSERT INTO step_records (
                    run_id,
                    step_number,
                    outcome,
                    reason_code,
                    detail,
                    duration_ms,
                    recorded_at,
                    sanitized_payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    step.step_number,
                    step.outcome.value,
                    step.reason_code.value if step.reason_code is not None else None,
                    self._redactor.redact_text(step.detail),
                    step.duration_ms,
                    _to_iso(step.recorded_at),
                    sanitized_json,
                ),
            )

        for event in audit_events:
            self._conn.execute(
                """
                INSERT INTO audit_events (
                    run_id,
                    session_id,
                    task_id,
                    step_number,
                    stage,
                    status,
                    reason_code,
                    proposal_id,
                    action_type,
                    target_app,
                    window_id,
                    screen_state_hash_prefix,
                    latency_ms,
                    detail,
                    recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    event.session_id,
                    event.task_id,
                    event.step_number,
                    event.stage.value,
                    event.status,
                    event.reason_code.value if event.reason_code is not None else None,
                    event.proposal_id,
                    event.action_type.value if event.action_type is not None else None,
                    (
                        self._redactor.redact_text(event.target_app)
                        if event.target_app is not None
                        else None
                    ),
                    (
                        self._redactor.redact_text(event.window_id)
                        if event.window_id is not None
                        else None
                    ),
                    event.screen_state_hash_prefix,
                    event.latency_ms,
                    self._redactor.redact_text(event.detail),
                    _to_iso(event.recorded_at),
                ),
            )

    def save_task_run(
        self,
        result: TaskRunResult,
        *,
        authorized_by: str = "user",
        emergency_stop_triggered: bool = False,
        emergency_stop_reason: str | None = None,
        emergency_stop_at: datetime | None = None,
    ) -> str:
        """Atomically persist a sanitized Level 1 `TaskRunResult` and return `run_id`."""
        if not isinstance(result, TaskRunResult):
            raise TypeError("save_task_run requires a TaskRunResult.")
        with self._lock:
            self._ensure_open()
            run_id = f"run-{uuid.uuid4().hex[:16]}"
            expires_at = _require_utc(result.finished_at) + timedelta(days=self._retention_days)
            stop_latched = (
                emergency_stop_triggered
                or result.reason_code == TerminalReasonCode.EMERGENCY_STOP
            )
            stop_reason = (
                emergency_stop_reason
                if emergency_stop_reason is not None
                else (result.reason if stop_latched else None)
            )
            stop_time = (
                emergency_stop_at
                if emergency_stop_at is not None
                else (result.finished_at if stop_latched else None)
            )

            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._upsert_session_in_tx(
                    session_id=result.session_id,
                    authorized_by=authorized_by,
                    created_at=result.started_at,
                    expires_at=expires_at,
                    emergency_stop_triggered=stop_latched,
                    emergency_stop_reason=stop_reason,
                    emergency_stop_at=stop_time,
                )
                self._conn.execute(
                    """
                    INSERT INTO task_runs (
                        run_id, session_id, task_id, autonomy_level,
                        redacted_task_description, plan_id, plan_fingerprint_prefix, plan_approved,
                        terminal_status, reason_code, reason,
                        steps_planned, steps_attempted, steps_completed,
                        total_prompt_tokens, total_completion_tokens, total_tokens,
                        total_latency_ms, started_at, finished_at, expires_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        run_id,
                        result.session_id,
                        result.task_id,
                        1,
                        self._redactor.redact_text(result.redacted_task_description),
                        None,
                        None,
                        0,
                        result.terminal_status.value,
                        result.reason_code.value,
                        self._redactor.redact_text(result.reason),
                        0,
                        result.steps_attempted,
                        result.steps_completed,
                        result.total_prompt_tokens,
                        result.total_completion_tokens,
                        result.total_tokens,
                        result.total_latency_ms,
                        _to_iso(result.started_at),
                        _to_iso(result.finished_at),
                        _to_iso(expires_at),
                    ),
                )
                self._insert_steps_and_events_in_tx(
                    run_id=run_id,
                    step_records=result.step_records,
                    audit_events=result.audit_events,
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
            self._tighten_db_files()
            return run_id

    def save_plan_run(
        self,
        result: PlanRunResult,
        *,
        authorized_by: str = "user",
        emergency_stop_triggered: bool = False,
        emergency_stop_reason: str | None = None,
        emergency_stop_at: datetime | None = None,
    ) -> str:
        """Atomically persist a sanitized Level 2 `PlanRunResult` and return `run_id`."""
        if not isinstance(result, PlanRunResult):
            raise TypeError("save_plan_run requires a PlanRunResult.")
        with self._lock:
            self._ensure_open()
            run_id = f"run-{uuid.uuid4().hex[:16]}"
            expires_at = _require_utc(result.finished_at) + timedelta(days=self._retention_days)
            stop_latched = (
                emergency_stop_triggered
                or result.reason_code == TerminalReasonCode.EMERGENCY_STOP
            )
            stop_reason = (
                emergency_stop_reason
                if emergency_stop_reason is not None
                else (result.reason if stop_latched else None)
            )
            stop_time = (
                emergency_stop_at
                if emergency_stop_at is not None
                else (result.finished_at if stop_latched else None)
            )

            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._upsert_session_in_tx(
                    session_id=result.session_id,
                    authorized_by=authorized_by,
                    created_at=result.started_at,
                    expires_at=expires_at,
                    emergency_stop_triggered=stop_latched,
                    emergency_stop_reason=stop_reason,
                    emergency_stop_at=stop_time,
                )
                self._conn.execute(
                    """
                    INSERT INTO task_runs (
                        run_id, session_id, task_id, autonomy_level,
                        redacted_task_description, plan_id, plan_fingerprint_prefix, plan_approved,
                        terminal_status, reason_code, reason,
                        steps_planned, steps_attempted, steps_completed,
                        total_prompt_tokens, total_completion_tokens, total_tokens,
                        total_latency_ms, started_at, finished_at, expires_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        run_id,
                        result.session_id,
                        result.task_id,
                        2,
                        self._redactor.redact_text(result.redacted_task_description),
                        result.plan_summary.plan_id if result.plan_summary else None,
                        (
                            result.plan_summary.plan_fingerprint_prefix
                            if result.plan_summary
                            else None
                        ),
                        1 if result.plan_approved else 0,
                        result.terminal_status.value,
                        result.reason_code.value,
                        self._redactor.redact_text(result.reason),
                        result.steps_planned,
                        result.steps_attempted,
                        result.steps_completed,
                        result.total_prompt_tokens,
                        result.total_completion_tokens,
                        result.total_tokens,
                        result.total_latency_ms,
                        _to_iso(result.started_at),
                        _to_iso(result.finished_at),
                        _to_iso(expires_at),
                    ),
                )
                self._insert_steps_and_events_in_tx(
                    run_id=run_id,
                    step_records=result.step_records,
                    audit_events=result.audit_events,
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
            self._tighten_db_files()
            return run_id

    @staticmethod
    def _row_to_session(row: sqlite3.Row) -> StoredSessionRecord:
        return StoredSessionRecord(
            session_id=str(row["session_id"]),
            authorized_by=str(row["authorized_by"]),
            created_at=_from_iso(str(row["created_at"])),
            expires_at=_from_iso(str(row["expires_at"])),
            emergency_stop_triggered=bool(int(row["emergency_stop_triggered"])),
            emergency_stop_reason=(
                str(row["emergency_stop_reason"])
                if row["emergency_stop_reason"] is not None
                else None
            ),
            emergency_stop_at=(
                _from_iso(str(row["emergency_stop_at"]))
                if row["emergency_stop_at"] is not None
                else None
            ),
        )

    @staticmethod
    def _row_to_run_summary(row: sqlite3.Row) -> StoredTaskRunSummary:
        return StoredTaskRunSummary(
            run_id=str(row["run_id"]),
            session_id=str(row["session_id"]),
            task_id=str(row["task_id"]),
            autonomy_level=1 if int(row["autonomy_level"]) == 1 else 2,
            redacted_task_description=str(row["redacted_task_description"]),
            plan_id=str(row["plan_id"]) if row["plan_id"] is not None else None,
            plan_fingerprint_prefix=(
                str(row["plan_fingerprint_prefix"])
                if row["plan_fingerprint_prefix"] is not None
                else None
            ),
            plan_approved=bool(int(row["plan_approved"])),
            terminal_status=TaskRunStatus(str(row["terminal_status"])),
            reason_code=TerminalReasonCode(str(row["reason_code"])),
            reason=str(row["reason"]),
            steps_planned=int(row["steps_planned"]),
            steps_attempted=int(row["steps_attempted"]),
            steps_completed=int(row["steps_completed"]),
            total_prompt_tokens=int(row["total_prompt_tokens"]),
            total_completion_tokens=int(row["total_completion_tokens"]),
            total_tokens=int(row["total_tokens"]),
            total_latency_ms=float(row["total_latency_ms"]),
            started_at=_from_iso(str(row["started_at"])),
            finished_at=_from_iso(str(row["finished_at"])),
            expires_at=_from_iso(str(row["expires_at"])),
        )

    @staticmethod
    def _row_to_audit_event(row: sqlite3.Row) -> LoopAuditEvent:
        return LoopAuditEvent(
            session_id=str(row["session_id"]),
            task_id=str(row["task_id"]),
            step_number=int(row["step_number"]),
            stage=LoopStage(str(row["stage"])),
            status=str(row["status"]),
            reason_code=(
                TerminalReasonCode(str(row["reason_code"]))
                if row["reason_code"] is not None
                else None
            ),
            proposal_id=str(row["proposal_id"]) if row["proposal_id"] is not None else None,
            action_type=(
                ActionType(str(row["action_type"])) if row["action_type"] is not None else None
            ),
            target_app=str(row["target_app"]) if row["target_app"] is not None else None,
            window_id=str(row["window_id"]) if row["window_id"] is not None else None,
            screen_state_hash_prefix=(
                str(row["screen_state_hash_prefix"])
                if row["screen_state_hash_prefix"] is not None
                else None
            ),
            latency_ms=float(row["latency_ms"]),
            detail=str(row["detail"]),
            recorded_at=_from_iso(str(row["recorded_at"])),
        )

    def get_session(self, session_id: str) -> StoredSessionRecord | None:
        with self._lock:
            self._ensure_open()
            row = self._conn.execute(
                "SELECT * FROM sessions WHERE session_id = ?",
                (session_id.strip(),),
            ).fetchone()
            return self._row_to_session(row) if row is not None else None

    def get_run(self, run_id: str) -> StoredTaskRunDetail | None:
        with self._lock:
            self._ensure_open()
            run_row = self._conn.execute(
                "SELECT * FROM task_runs WHERE run_id = ?",
                (run_id.strip(),),
            ).fetchone()
            if run_row is None:
                return None

            step_rows = self._conn.execute(
                "SELECT sanitized_payload_json FROM step_records WHERE run_id = ? ORDER BY step_number ASC",
                (run_id.strip(),),
            ).fetchall()
            steps = tuple(
                LoopStepRecord.model_validate_json(str(r["sanitized_payload_json"]))
                for r in step_rows
            )

            event_rows = self._conn.execute(
                "SELECT * FROM audit_events WHERE run_id = ? ORDER BY id ASC",
                (run_id.strip(),),
            ).fetchall()
            events = tuple(self._row_to_audit_event(r) for r in event_rows)

            return StoredTaskRunDetail(
                summary=self._row_to_run_summary(run_row),
                step_records=steps,
                audit_events=events,
            )

    @staticmethod
    def _validate_pagination(limit: int, offset: int) -> None:
        if isinstance(limit, bool) or not isinstance(limit, int) or not (1 <= limit <= MAX_QUERY_LIMIT):
            raise ValueError(f"limit must be an integer between 1 and {MAX_QUERY_LIMIT}.")
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise ValueError("offset must be an integer >= 0.")

    def list_runs(
        self,
        *,
        session_id: str | None = None,
        task_id: str | None = None,
        terminal_status: TaskRunStatus | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[StoredTaskRunSummary, ...]:
        self._validate_pagination(limit, offset)
        clauses: list[str] = []
        params: list[Any] = []
        if session_id is not None:
            clauses.append("session_id = ?")
            params.append(session_id.strip())
        if task_id is not None:
            clauses.append("task_id = ?")
            params.append(task_id.strip())
        if terminal_status is not None:
            clauses.append("terminal_status = ?")
            params.append(terminal_status.value)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = (
            f"SELECT * FROM task_runs {where_sql} "
            "ORDER BY started_at DESC, run_id DESC LIMIT ? OFFSET ?"
        )
        params.extend([limit, offset])

        with self._lock:
            self._ensure_open()
            rows = self._conn.execute(sql, params).fetchall()
            return tuple(self._row_to_run_summary(r) for r in rows)

    def list_audit_events(
        self,
        *,
        run_id: str | None = None,
        session_id: str | None = None,
        task_id: str | None = None,
        stage: LoopStage | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[LoopAuditEvent, ...]:
        self._validate_pagination(limit, offset)
        clauses: list[str] = []
        params: list[Any] = []
        if run_id is not None:
            clauses.append("run_id = ?")
            params.append(run_id.strip())
        if session_id is not None:
            clauses.append("session_id = ?")
            params.append(session_id.strip())
        if task_id is not None:
            clauses.append("task_id = ?")
            params.append(task_id.strip())
        if stage is not None:
            clauses.append("stage = ?")
            params.append(stage.value)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM audit_events {where_sql} ORDER BY id ASC LIMIT ? OFFSET ?"
        params.extend([limit, offset])

        with self._lock:
            self._ensure_open()
            rows = self._conn.execute(sql, params).fetchall()
            return tuple(self._row_to_audit_event(r) for r in rows)

    def delete_run(self, run_id: str) -> bool:
        with self._lock:
            self._ensure_open()
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self._conn.execute(
                    "DELETE FROM task_runs WHERE run_id = ?",
                    (run_id.strip(),),
                )
                deleted = cur.rowcount > 0
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
            self._tighten_db_files()
            return deleted

    def delete_session(self, session_id: str) -> bool:
        with self._lock:
            self._ensure_open()
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self._conn.execute(
                    "DELETE FROM sessions WHERE session_id = ?",
                    (session_id.strip(),),
                )
                deleted = cur.rowcount > 0
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
            self._tighten_db_files()
            return deleted

    def purge_expired_records(self, *, now: datetime | None = None) -> PurgeResult:
        """Delete expired runs (cascading to steps/events) and orphaned expired sessions.

        NOTE: `PRAGMA wal_checkpoint(TRUNCATE)` and `PRAGMA incremental_vacuum` perform
        standard SQLite storage cleanup and are NOT guaranteed forensic secure deletion
        on SSDs or copy-on-write filesystems such as APFS.
        """
        current = _require_utc(now) if now is not None else _require_utc(self._clock())
        now_iso = _to_iso(current)

        with self._lock:
            self._ensure_open()
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                runs_cur = self._conn.execute(
                    "DELETE FROM task_runs WHERE expires_at <= ?",
                    (now_iso,),
                )
                runs_deleted = runs_cur.rowcount

                sess_cur = self._conn.execute(
                    """
                    DELETE FROM sessions
                    WHERE expires_at <= ?
                      AND NOT EXISTS (
                          SELECT 1 FROM task_runs WHERE task_runs.session_id = sessions.session_id
                      )
                    """,
                    (now_iso,),
                )
                sessions_deleted = sess_cur.rowcount
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

            if runs_deleted > 0 or sessions_deleted > 0:
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                self._conn.execute("PRAGMA incremental_vacuum")
            self._tighten_db_files()

            return PurgeResult(
                runs_deleted=runs_deleted,
                sessions_deleted=sessions_deleted,
                purged_at=current,
            )

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._conn.close()
                self._closed = True
