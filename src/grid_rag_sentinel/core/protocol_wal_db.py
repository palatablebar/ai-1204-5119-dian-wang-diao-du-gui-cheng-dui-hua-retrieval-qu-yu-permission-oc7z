"""SQLite WAL persistence layer and atomic JSON export utility."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sqlite3
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, TypeVar

T = TypeVar("T")

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parents[3] / "configs" / "grid_dispatch_rag.json"


class StorageLockError(RuntimeError):
    """Raised when SQLite WAL write transaction fails after bounded lock retries."""


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).isoformat()


def load_runtime_config(config_path: str | Path | None = None) -> dict[str, Any]:
    """Load service configuration JSON with deterministic fallback defaults."""
    defaults: dict[str, Any] = {
        "service_name": "grid-rag-sentinel",
        "schema_version": "2026.1",
        "retrieval": {
            "bm25_k1": 1.4,
            "bm25_b": 0.72,
            "rrf_k": 40,
            "lexical_weight": 0.55,
            "semantic_weight": 0.45,
            "top_k": 5,
            "min_fused_score": 0.005,
            "temperature": 1.0,
            "cache_capacity": 256,
            "voltage_mismatch_policy": "block",
            "voltage_mismatch_lexical_penalty": 0.15,
            "voltage_mismatch_semantic_penalty": 0.30,
            "cross_station_lexical_penalty": 0.15,
            "cross_station_semantic_penalty": 0.25,
            "context_rerank": True,
        },
        "clearance": {
            "tier_rank": {
                "NATIONAL": 4,
                "REGIONAL": 3,
                "PROVINCIAL": 2,
                "PREFECTURAL": 1,
            },
            "strict_region_isolation": True,
            "allow_downward_inheritance": True,
        },
        "evidence": {
            "min_span_chars": 8,
            "max_sentences": 4,
            "require_exact_substring": True,
            "refuse_when_empty": True,
        },
        "storage": {
            "busy_timeout_ms": 5000,
            "max_lock_retries": 5,
            "retry_base_ms": 15,
            "wal_synchronous": "NORMAL",
        },
    }
    target = Path(config_path) if config_path else DEFAULT_CONFIG_PATH
    if not target.is_file():
        return defaults
    raw = json.loads(target.read_text(encoding="utf-8"))
    for section, values in raw.items():
        if isinstance(values, dict) and isinstance(defaults.get(section), dict):
            defaults[section].update(values)
        else:
            defaults[section] = values
    return defaults


def write_json_atomic(target_path: str | Path, payload: dict[str, Any]) -> Path:
    """Atomically write UTF-8 JSON to disk via temp file + fsync + os.replace."""
    destination = Path(target_path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{destination.name}.",
        suffix=".tmp",
        dir=str(destination.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, destination)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise
    return destination


class ProtocolWalDatabase:
    """Thread-safe SQLite WAL store for dispatch protocol revisions, ACL rules, and audit logs."""

    SCHEMA_SQL = """
    CREATE TABLE IF NOT EXISTS system_edition (
        singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
        edition INTEGER NOT NULL,
        config_hash TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        last_event TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS protocol_revisions (
        clause_id TEXT NOT NULL,
        revision_id TEXT NOT NULL,
        clause_family_id TEXT NOT NULL,
        protocol_code TEXT NOT NULL,
        title TEXT NOT NULL,
        region_code TEXT NOT NULL,
        clearance_tier TEXT NOT NULL,
        substation TEXT NOT NULL,
        voltage_kv INTEGER NOT NULL,
        equipment_tags_json TEXT NOT NULL,
        effective_from TEXT NOT NULL,
        effective_to TEXT,
        status TEXT NOT NULL,
        revoked_at TEXT,
        superseded_by TEXT,
        raw_text TEXT NOT NULL,
        version INTEGER NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (clause_id, revision_id)
    );

    CREATE INDEX IF NOT EXISTS idx_protocol_family_region
        ON protocol_revisions (clause_family_id, region_code);

    CREATE INDEX IF NOT EXISTS idx_protocol_region_status
        ON protocol_revisions (region_code, status);

    CREATE TABLE IF NOT EXISTS acl_rules (
        rule_id TEXT PRIMARY KEY,
        region_code TEXT NOT NULL,
        min_tier TEXT NOT NULL,
        allowed_prefixes_json TEXT NOT NULL,
        denied_regions_json TEXT NOT NULL,
        restricted_tags_json TEXT NOT NULL,
        version INTEGER NOT NULL,
        updated_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS compliance_audit_log (
        audit_id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL,
        dispatcher_id TEXT NOT NULL,
        dispatcher_region TEXT NOT NULL,
        dispatcher_tier TEXT NOT NULL,
        edition INTEGER NOT NULL,
        config_hash TEXT NOT NULL,
        operation_at TEXT NOT NULL,
        decision_status TEXT NOT NULL,
        cited_clause_ids_json TEXT NOT NULL,
        dropped_revoked_count INTEGER NOT NULL,
        unauthorized_blocked_count INTEGER NOT NULL,
        zero_breach_verified INTEGER NOT NULL,
        report_json TEXT NOT NULL,
        created_at TEXT NOT NULL
    );
    """

    def __init__(
        self,
        db_path: str | Path,
        busy_timeout_ms: int = 5000,
        max_lock_retries: int = 5,
        wal_synchronous: str = "NORMAL",
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.busy_timeout_ms = max(500, int(busy_timeout_ms))
        self.max_lock_retries = max(1, int(max_lock_retries))
        self.wal_synchronous = wal_synchronous if wal_synchronous in {"OFF", "NORMAL", "FULL", "EXTRA"} else "NORMAL"
        self._write_lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=self.busy_timeout_ms / 1000.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute(f"PRAGMA synchronous={self.wal_synchronous};")
        conn.execute(f"PRAGMA busy_timeout={self.busy_timeout_ms};")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_schema(self) -> None:
        with self._write_lock:
            conn = self._connect()
            try:
                conn.executescript(self.SCHEMA_SQL)
                row = conn.execute(
                    "SELECT edition FROM system_edition WHERE singleton_id = 1"
                ).fetchone()
                if row is None:
                    initial_hash = hashlib.sha256(b"grid-rag-sentinel:init:0").hexdigest()
                    conn.execute(
                        """
                        INSERT INTO system_edition (singleton_id, edition, config_hash, updated_at, last_event)
                        VALUES (1, 0, ?, ?, 'INIT')
                        """,
                        (initial_hash, utc_now_iso()),
                    )
            finally:
                conn.close()

    @contextlib.contextmanager
    def read_connection(self) -> Iterator[sqlite3.Connection]:
        """Yield a read-only WAL connection that sees committed snapshots without blocking writers."""
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    def run_write_transaction(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        """Execute a serialized BEGIN IMMEDIATE transaction with bounded lock retry."""
        last_error: sqlite3.OperationalError | None = None
        for attempt in range(self.max_lock_retries):
            with self._write_lock:
                conn = self._connect()
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    result = fn(conn)
                    conn.execute("COMMIT")
                    return result
                except sqlite3.OperationalError as exc:
                    with contextlib.suppress(sqlite3.Error):
                        conn.execute("ROLLBACK")
                    msg = str(exc).lower()
                    if "locked" in msg or "busy" in msg:
                        last_error = exc
                        waiter = threading.Event()
                        waiter.wait(min(0.05 * (attempt + 1), 0.25))
                        continue
                    raise
                except Exception:
                    with contextlib.suppress(sqlite3.Error):
                        conn.execute("ROLLBACK")
                    raise
                finally:
                    conn.close()
        raise StorageLockError(
            f"SQLite WAL write transaction failed after {self.max_lock_retries} retries: {last_error}"
        )

    def read_journal_mode(self) -> str:
        """Inspect active SQLite journal_mode pragma for health verification."""
        with self.read_connection() as conn:
            row = conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else "unknown"
