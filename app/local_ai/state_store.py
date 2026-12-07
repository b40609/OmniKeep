"""Zero-schema-change persistence for Local AI Runtime (LAR).

- Durable user decisions (discovery mode, per-key tombstones `local_ai.tomb.<hash>`,
  `auto_connections` ownership, `slot_owner`, `conn_meta` tiers, overrides) live in the
  existing `ai_meta` table under `local_ai.*` keys so `app_settings` and `/api/settings`
  remain 100% untouched.
- Cross-process runtime coordination (`slot_leases`, `fg_leases`, `heavy_units`,
  `quota_ledger`, `capability_facts`, `probe_cache`) lives in `<db_dir>/local_ai/runtime_cache.sqlite`
  accessed via atomic `BEGIN IMMEDIATE` transactions (or in-memory under OMNIKEEP_TESTING=1).
"""
from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Optional, TypeVar

from app.database import get_db_connection
from app.local_ai.config import runtime_config, sidecar_dir

logger = logging.getLogger("omnikeep.local_ai.state")

META_PREFIX = "local_ai."
T = TypeVar("T")

_mem_lock = threading.RLock()
_mem_meta: Dict[str, Any] = {}
_mem_db_tag: str = ""
_cache_lock = threading.RLock()
_mem_cache_conn: Optional[sqlite3.Connection] = None
_mem_cache_tag: str = ""


def _current_db_tag() -> str:
    from app.config import settings
    return str(getattr(settings, "DATABASE_PATH", "") or "")


def _sync_memory_namespace() -> None:
    """Isolate in-memory test state whenever `settings.DATABASE_PATH` rotates between test cases."""
    global _mem_db_tag, _mem_cache_conn, _mem_cache_tag
    tag = _current_db_tag()
    with _mem_lock:
        if _mem_db_tag != tag:
            _mem_meta.clear()
            _mem_db_tag = tag
    with _cache_lock:
        if _mem_cache_tag != tag:
            if _mem_cache_conn is not None:
                try:
                    _mem_cache_conn.close()
                except sqlite3.Error:
                    pass
                _mem_cache_conn = None
            _mem_cache_tag = tag

_CACHE_SCHEMA = """
CREATE TABLE IF NOT EXISTS capability_facts (
    endpoint_id TEXT NOT NULL,
    model_key TEXT NOT NULL,
    model_fp TEXT NOT NULL,
    name TEXT NOT NULL,
    value_json TEXT NOT NULL,
    source TEXT NOT NULL,
    confidence REAL NOT NULL,
    observed_at REAL NOT NULL,
    expires_at REAL,
    PRIMARY KEY (endpoint_id, model_key, model_fp, name, source)
);
CREATE TABLE IF NOT EXISTS quota_ledger (
    provider TEXT NOT NULL,
    project_tag TEXT NOT NULL,
    model TEXT NOT NULL,
    day_key TEXT NOT NULL,
    used INTEGER NOT NULL DEFAULT 0,
    daily_limit INTEGER,
    exhausted_until REAL NOT NULL DEFAULT 0,
    cooldown_until REAL NOT NULL DEFAULT 0,
    strike_count INTEGER NOT NULL DEFAULT 0,
    last_strike_at REAL NOT NULL DEFAULT 0,
    bg_blocked_day TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (provider, project_tag, model, day_key)
);
CREATE TABLE IF NOT EXISTS probe_cache (
    endpoint_key TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    pid INTEGER,
    observed_at REAL NOT NULL,
    expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS slot_leases (
    lease_id TEXT PRIMARY KEY,
    lane_key TEXT NOT NULL,
    pid INTEGER NOT NULL,
    priority TEXT NOT NULL,
    generation INTEGER NOT NULL DEFAULT 1,
    acquired_at REAL NOT NULL,
    heartbeat_at REAL NOT NULL,
    expires_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_slot_leases_lane ON slot_leases(lane_key, expires_at);
CREATE TABLE IF NOT EXISTS fg_leases (
    lease_id TEXT PRIMARY KEY,
    lane_key TEXT NOT NULL,
    pid INTEGER NOT NULL,
    state TEXT NOT NULL,
    updated_at REAL NOT NULL,
    expires_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_fg_leases_lane ON fg_leases(lane_key, expires_at);
CREATE TABLE IF NOT EXISTS lane_clock (
    lane_key TEXT PRIMARY KEY,
    last_p0_at REAL NOT NULL DEFAULT 0,
    grace_until REAL NOT NULL DEFAULT 0,
    ext_busy_until REAL NOT NULL DEFAULT 0,
    ext_busy_backoff_s REAL NOT NULL DEFAULT 30.0,
    lease_seq INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS heavy_units (
    unit_key TEXT PRIMARY KEY,
    overrun_count INTEGER NOT NULL DEFAULT 0,
    is_heavy INTEGER NOT NULL DEFAULT 0,
    preempt_count INTEGER NOT NULL DEFAULT 0,
    needs_user_action INTEGER NOT NULL DEFAULT 0,
    model_fp TEXT NOT NULL DEFAULT '',
    build_info TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS session_taints (
    session_id TEXT PRIMARY KEY,
    tainted INTEGER NOT NULL DEFAULT 1,
    reason TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL DEFAULT 0
);
"""


def _ensure_cache_columns(conn: sqlite3.Connection) -> None:
    """Idempotently add newer columns to disposable sidecar cache tables without touching main DB schema."""
    migrations = (
        ("slot_leases", "generation", "INTEGER NOT NULL DEFAULT 1"),
        ("lane_clock", "lease_seq", "INTEGER NOT NULL DEFAULT 0"),
        ("heavy_units", "preempt_count", "INTEGER NOT NULL DEFAULT 0"),
        ("heavy_units", "needs_user_action", "INTEGER NOT NULL DEFAULT 0"),
        ("heavy_units", "model_fp", "TEXT NOT NULL DEFAULT ''"),
        ("heavy_units", "build_info", "TEXT NOT NULL DEFAULT ''"),
    )
    for table, col, ddl in migrations:
        cols = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if col not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _full_key(key: str) -> str:
    return key if key.startswith(META_PREFIX) else f"{META_PREFIX}{key}"


def reset_memory_state() -> None:
    """Reset in-memory testing stores."""
    global _mem_cache_conn
    with _mem_lock:
        _mem_meta.clear()
    with _cache_lock:
        if _mem_cache_conn is not None:
            try:
                _mem_cache_conn.close()
            except sqlite3.Error:
                pass
            _mem_cache_conn = None


# ── Durable KV stored in existing `ai_meta` table (C3 atomic BEGIN IMMEDIATE) ──


def get_meta(key: str, default: Any = None, *, use_db_in_tests: bool = False) -> Any:
    """Read a JSON-encoded `local_ai.*` value from `ai_meta` (or memory in tests)."""
    full = _full_key(key)
    cfg = runtime_config()
    if cfg.state_store == "memory" and not use_db_in_tests:
        _sync_memory_namespace()
        with _mem_lock:
            return _mem_meta.get(full, default)
    try:
        with closing(get_db_connection()) as db:
            row = db.execute("SELECT value FROM ai_meta WHERE key = ?", (full,)).fetchone()
        if row is None:
            return default
        return json.loads(row["value"])
    except (sqlite3.Error, ValueError, TypeError) as exc:
        logger.debug("[local_ai] get_meta(%s) failed: %s", full, exc)
        return default


def set_meta(key: str, value: Any, *, use_db_in_tests: bool = False) -> None:
    """Write a JSON-encoded `local_ai.*` value to `ai_meta` using BEGIN IMMEDIATE (C3)."""
    full = _full_key(key)
    cfg = runtime_config()
    if cfg.state_store == "memory" and not use_db_in_tests:
        _sync_memory_namespace()
        with _mem_lock:
            _mem_meta[full] = value
        return
    encoded = json.dumps(value, ensure_ascii=False)
    with closing(get_db_connection()) as db:
        db.isolation_level = None
        db.execute("BEGIN IMMEDIATE")
        try:
            db.execute(
                "INSERT INTO ai_meta (key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (full, encoded, _now_iso()),
            )
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise


def update_meta_atomic(
    key: str,
    updater: Callable[[Any], Any],
    *,
    default: Any = None,
    use_db_in_tests: bool = False,
) -> Any:
    """Atomic read-modify-write on a single `ai_meta` key under BEGIN IMMEDIATE (C3)."""
    full = _full_key(key)
    cfg = runtime_config()
    if cfg.state_store == "memory" and not use_db_in_tests:
        _sync_memory_namespace()
        with _mem_lock:
            cur = _mem_meta.get(full, default)
            nxt = updater(cur)
            _mem_meta[full] = nxt
            return nxt
    with closing(get_db_connection()) as db:
        db.isolation_level = None
        db.execute("BEGIN IMMEDIATE")
        try:
            row = db.execute("SELECT value FROM ai_meta WHERE key = ?", (full,)).fetchone()
            cur = json.loads(row["value"]) if row is not None else default
            nxt = updater(cur)
            encoded = json.dumps(nxt, ensure_ascii=False)
            db.execute(
                "INSERT INTO ai_meta (key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (full, encoded, _now_iso()),
            )
            db.execute("COMMIT")
            return nxt
        except BaseException:
            db.execute("ROLLBACK")
            raise


def delete_meta(key: str, *, use_db_in_tests: bool = False) -> None:
    full = _full_key(key)
    cfg = runtime_config()
    if cfg.state_store == "memory" and not use_db_in_tests:
        _sync_memory_namespace()
        with _mem_lock:
            _mem_meta.pop(full, None)
        return
    with closing(get_db_connection()) as db:
        db.isolation_level = None
        db.execute("BEGIN IMMEDIATE")
        try:
            db.execute("DELETE FROM ai_meta WHERE key = ?", (full,))
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise


def list_meta(prefix: str = "", *, use_db_in_tests: bool = False) -> Dict[str, Any]:
    full_prefix = _full_key(prefix)
    cfg = runtime_config()
    if cfg.state_store == "memory" and not use_db_in_tests:
        _sync_memory_namespace()
        with _mem_lock:
            return {k: v for k, v in _mem_meta.items() if k.startswith(full_prefix)}
    out: Dict[str, Any] = {}
    try:
        with closing(get_db_connection()) as db:
            rows = db.execute(
                "SELECT key, value FROM ai_meta WHERE key LIKE ?",
                (f"{full_prefix}%",),
            ).fetchall()
        for row in rows:
            try:
                out[row["key"]] = json.loads(row["value"])
            except ValueError:
                out[row["key"]] = row["value"]
    except sqlite3.Error as exc:
        logger.debug("[local_ai] list_meta(%s) failed: %s", full_prefix, exc)
    return out


# ── Disposable cross-process sidecar SQLite (`runtime_cache.sqlite`) ───────────


def cache_db_path() -> Optional[Path]:
    cfg = runtime_config()
    if cfg.state_store == "memory":
        return None
    return sidecar_dir() / "runtime_cache.sqlite"


def open_cache_db(path: Optional[Path] = None) -> sqlite3.Connection:
    """Open the sidecar cache DB (in-memory under OMNIKEEP_TESTING=1 unless `path` is explicitly given)."""
    global _mem_cache_conn
    target = path if path is not None else cache_db_path()
    if target is None:
        _sync_memory_namespace()
        with _cache_lock:
            if _mem_cache_conn is None:
                conn = sqlite3.connect(":memory:", check_same_thread=False)
                conn.row_factory = sqlite3.Row
                conn.executescript(_CACHE_SCHEMA)
                _ensure_cache_columns(conn)
                _mem_cache_conn = conn
            return _mem_cache_conn

    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(target), timeout=10.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.executescript(_CACHE_SCHEMA)
    _ensure_cache_columns(conn)
    return conn


def run_cache_tx(fn: Callable[[sqlite3.Connection], T], *, path: Optional[Path] = None) -> T:
    """Run `fn(conn)` inside an atomic BEGIN IMMEDIATE transaction (cross-process safe)."""
    target = path if path is not None else cache_db_path()
    if target is None:
        with _cache_lock:
            conn = open_cache_db(None)
            conn.execute("BEGIN IMMEDIATE")
            try:
                res = fn(conn)
                conn.execute("COMMIT")
                return res
            except BaseException:
                conn.execute("ROLLBACK")
                raise
    with closing(open_cache_db(target)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            res = fn(conn)
            conn.execute("COMMIT")
            return res
        except BaseException:
            conn.execute("ROLLBACK")
            raise


def load_probe_cache(
    endpoint_key: str,
    *,
    now: Optional[float] = None,
    path: Optional[Path] = None,
) -> Optional[Dict[str, Any]]:
    ts = time.time() if now is None else now

    def _op(conn: sqlite3.Connection) -> Optional[Dict[str, Any]]:
        row = conn.execute(
            "SELECT kind, payload_json, pid, observed_at, expires_at FROM probe_cache WHERE endpoint_key = ?",
            (endpoint_key,),
        ).fetchone()
        if row is None or float(row["expires_at"]) <= ts:
            return None
        try:
            payload = json.loads(row["payload_json"])
        except ValueError:
            return None
        return {
            "kind": row["kind"],
            "payload": payload,
            "pid": row["pid"],
            "observed_at": float(row["observed_at"]),
            "expires_at": float(row["expires_at"]),
        }

    return run_cache_tx(_op, path=path)


def save_probe_cache(
    endpoint_key: str,
    kind: str,
    payload: Dict[str, Any],
    *,
    ttl_s: float,
    pid: Optional[int] = None,
    now: Optional[float] = None,
    path: Optional[Path] = None,
) -> None:
    ts = time.time() if now is None else now
    encoded = json.dumps(payload, ensure_ascii=False)

    def _op(conn: sqlite3.Connection) -> None:
        conn.execute(
            "INSERT INTO probe_cache (endpoint_key, kind, payload_json, pid, observed_at, expires_at) "
            "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(endpoint_key) DO UPDATE SET "
            "kind=excluded.kind, payload_json=excluded.payload_json, pid=excluded.pid, "
            "observed_at=excluded.observed_at, expires_at=excluded.expires_at",
            (endpoint_key, kind, encoded, pid, ts, ts + max(1.0, ttl_s)),
        )

    run_cache_tx(_op, path=path)
