import sqlite3
import logging
import json
import os
import threading
import uuid
import re
from contextlib import closing, contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import List, Dict, Any, Optional
from datetime import datetime, timezone
from urllib.parse import urlparse
from app.config import settings

def get_db_connection() -> sqlite3.Connection:
    if os.environ.get("OMNIKEEP_TESTING") == "1":
        root = Path(os.environ["OMNIKEEP_TEST_ROOT"]).resolve()
        if not Path(settings.DATABASE_PATH).resolve().is_relative_to(root):
            raise RuntimeError("Tests must use an isolated database")
    conn = sqlite3.connect(settings.DATABASE_PATH, timeout=10.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA cache_size = -64000")  # 64MB memory page cache
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


# ── Connections kept open for the reads a screen waits on ────────
#
# Opening a connection costs more than the read it is opened for: five PRAGMAs, and the
# first statement on a new connection parses the whole schema again (measured with 1,500
# items: one list page 38.6 ms on a new connection, 3.9 ms on one already open). The list,
# its count, the sidebar counts, the categories and one item are read through
# read_connection(), which keeps a few connections open between requests.
#
# Only reads go through here. Whatever writes keeps opening its own connection, so a
# transaction never outlives the function that began it.

_KEPT_READERS = 3
# A kept connection keeps its page cache as well: 16 MB each instead of 64.
_KEPT_READER_CACHE_KIB = 16000
_readers: List[tuple] = []  # (which file, connection), idle ones only
_readers_lock = threading.Lock()
_readers_closed = 0  # times close_kept_connections() has run
_readers_held_off = 0  # no_kept_connections() blocks open right now


def _database_file() -> tuple:
    """Which file DATABASE_PATH is right now. A database deleted and made again, or
    restored, at the same path is a different file, and a connection to the old one
    would go on reading the old one."""
    path = os.path.abspath(settings.DATABASE_PATH)
    try:
        found = os.stat(path)
    except OSError:
        return (path, None, None)
    return (path, found.st_dev, found.st_ino)


@contextmanager
def read_connection():
    """A connection for reading only, handed to one caller at a time and kept open for the
    next. After an error it is closed, not kept; nor is it kept when the connections were
    closed while it was out (a restore, the service stopping) or DATABASE_PATH is another
    file by the time it comes back."""
    wanted = _database_file()
    conn = None
    stale = []
    with _readers_lock:
        closed_before = _readers_closed
        for at in range(len(_readers) - 1, -1, -1):  # newest first; every one on another file goes
            file, kept = _readers[at]
            if file != wanted:
                stale.append(kept)
                del _readers[at]
            elif conn is None:
                conn = kept
                del _readers[at]
    for old in stale:
        old.close()
    if conn is None:
        conn = get_db_connection()
        conn.execute(f"PRAGMA cache_size = -{_KEPT_READER_CACHE_KIB}")
        conn.create_function("item_kind", 2, item_kind, deterministic=True)
        # Kept only if DATABASE_PATH named the same file before and after it was opened: then this
        # is a connection to that file. A file made by this very open (there was none before), or
        # a path that changed meanwhile, leaves it unclear which file it is on: used once, not kept.
        if _database_file() != wanted:
            wanted = None
    try:
        yield conn
        if conn.in_transaction:  # nothing read through here may hold the database
            conn.rollback()
    except BaseException:
        conn.close()
        raise
    if wanted is not None and wanted == _database_file():
        with _readers_lock:
            if closed_before == _readers_closed and not _readers_held_off and len(_readers) < _KEPT_READERS:
                _readers.append((wanted, conn))
                return
    conn.close()


def close_kept_connections() -> None:
    """Close every idle kept connection, and have those out on a read closed when they come
    back: before the database file is moved or replaced (an open file cannot be moved on
    Windows), and when the service stops."""
    global _readers_closed
    with _readers_lock:
        _readers_closed += 1
        kept, _readers[:] = list(_readers), []
    for _file, conn in kept:
        conn.close()


@contextmanager
def no_kept_connections():
    """For as long as the database file is being moved or replaced: no idle connection is open
    on it when the block starts, and a read that happens inside the block closes its
    connection as reads did before connections were kept."""
    global _readers_held_off, _readers_closed
    with _readers_lock:
        _readers_held_off += 1
    try:
        close_kept_connections()
        yield
    finally:
        with _readers_lock:
            _readers_held_off -= 1
            _readers_closed += 1  # a read that began inside the block and ends after it is not kept either


def init_db():
    conn = get_db_connection()
    cursor = conn.cursor()

    # Only seed defaults when creating a new database. Restarting must never
    # restore categories that a user intentionally deleted.
    new_categories = cursor.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'categories'"
    ).fetchone() is None

    # 1. Categories table
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS categories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE NOT NULL,
            icon TEXT DEFAULT 'tag',
            sort_order INTEGER DEFAULT 0,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # 2. Neutral starting categories. All remain user-editable.
    if new_categories:
        for idx, cat_name in enumerate(["文章", "影片", "工具", "筆記"]):
            cursor.execute("""
                INSERT INTO categories (name, sort_order)
                VALUES (?, ?)
            """, (cat_name, idx))

    # 3. Items table
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS items (
            id TEXT PRIMARY KEY,
            url TEXT UNIQUE NOT NULL,
            source_type TEXT NOT NULL,
            category_name TEXT DEFAULT 'Inbox',
            title_l1 TEXT NOT NULL,
            summary_l1 TEXT NOT NULL,
            tech_tags TEXT NOT NULL,
            deep_analysis TEXT,
            content_raw TEXT,
            author TEXT,
            published_date TEXT,
            cover_image TEXT,
            is_starred INTEGER DEFAULT 0,
            is_read INTEGER DEFAULT 0,
            analysis_status TEXT NOT NULL DEFAULT 'done',
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # 4. Indexes
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_items_category ON items(category_name)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_items_created ON items(created_at DESC)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_items_starred ON items(is_starred)")

    # 5. FTS5 Virtual Table for full-text search. The trigram tokenizer (SQLite >= 3.34)
    # matches any substring of three or more characters, so Chinese words inside a
    # sentence are found; unicode61 treated a whole run of Chinese as one token.
    # An older unicode61 index is a derived copy of `items`: it is rebuilt once here.
    _ensure_trigram_fts(cursor)

    # 6. Triggers to keep FTS in sync
    cursor.execute("""
        CREATE TRIGGER IF NOT EXISTS items_ai AFTER INSERT ON items BEGIN
            INSERT INTO items_fts(id, title_l1, summary_l1, tech_tags, deep_analysis, content_raw)
            VALUES (new.id, new.title_l1, new.summary_l1, new.tech_tags, new.deep_analysis, new.content_raw);
        END;
    """)
    cursor.execute("""
        CREATE TRIGGER IF NOT EXISTS items_ad AFTER DELETE ON items BEGIN
            DELETE FROM items_fts WHERE id = old.id;
        END;
    """)
    _ensure_fts_update_trigger(cursor)

    new_radar_sources = cursor.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'radar_sources'"
    ).fetchone() is None

    # 7. Radar Subscriptions table
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS radar_sources (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            source_type TEXT NOT NULL,
            url TEXT NOT NULL,
            tier INTEGER DEFAULT 2,
            hot_hours TEXT DEFAULT '[]',
            check_interval_minutes INTEGER DEFAULT 60,
            last_fetched_at TEXT,
            last_published_at TEXT,
            etag TEXT,
            last_modified_header TEXT,
            is_active INTEGER DEFAULT 1,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # Offer optional sample sources on first setup, initially disabled. Never
    # resurrect subscriptions intentionally removed by the user.
    default_sources = [
        ("src_hn_best", "Hacker News (Top Stories)", "rss", "https://hnrss.org/best", 1, 180),
        ("src_arxiv_ai", "ArXiv Computer Science (AI)", "rss", "https://rss.arxiv.org/rss/cs.AI", 2, 360),
        ("src_verge_tech", "The Verge (Tech News)", "rss", "https://www.theverge.com/rss/index.xml", 2, 240),
        ("src_fastapi_rel", "FastAPI (GitHub Releases)", "github", "https://github.com/fastapi/fastapi", 2, 720),
    ]
    if new_radar_sources:
        for src_id, name, stype, url, tier, interval in default_sources:
            cursor.execute("""
                INSERT INTO radar_sources (id, name, source_type, url, tier, check_interval_minutes, is_active)
                VALUES (?, ?, ?, ?, ?, ?, 0)
            """, (src_id, name, stype, url, tier, interval))


    # 7b. Radar Settings table (User configurable scheduler & notification policy).
    # `enabled` alone decides background scans; new installs start with it off (opt-in).
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS radar_settings (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            enabled INTEGER DEFAULT 0,
            interval_minutes INTEGER DEFAULT 180,
            max_analyze_per_cycle INTEGER DEFAULT 3,
            notification_mode TEXT DEFAULT 'silent',
            daily_digest_hour INTEGER DEFAULT 8,
            vip_threshold REAL DEFAULT 4.0,
            auto_digest_push INTEGER DEFAULT 0,
            auto_star_push INTEGER DEFAULT 0,
            updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            migrated_env_enabled INTEGER
        )
    """)
    radar_settings_cols = {col[1] for col in cursor.execute("PRAGMA table_info(radar_settings)").fetchall()}
    if "notification_mode" not in radar_settings_cols:
        cursor.execute("ALTER TABLE radar_settings ADD COLUMN notification_mode TEXT DEFAULT 'silent'")
    if "daily_digest_hour" not in radar_settings_cols:
        cursor.execute("ALTER TABLE radar_settings ADD COLUMN daily_digest_hour INTEGER DEFAULT 8")
    if "vip_threshold" not in radar_settings_cols:
        cursor.execute("ALTER TABLE radar_settings ADD COLUMN vip_threshold REAL DEFAULT 4.0")
    if "migrated_env_enabled" not in radar_settings_cols:
        # Older versions only scanned when RADAR_ENABLED in .env was also on, so the
        # toggle could read "on" while nothing ran. Carry the state that actually took
        # effect into the toggle, once; the column's presence marks it done.
        cursor.execute("ALTER TABLE radar_settings ADD COLUMN migrated_env_enabled INTEGER")
        env_enabled = 1 if settings.RADAR_ENABLED else 0
        cursor.execute("UPDATE radar_settings SET enabled = enabled AND ?, migrated_env_enabled = ?",
                       (env_enabled, env_enabled))
    cursor.execute("""
        INSERT OR IGNORE INTO radar_settings (id, enabled, interval_minutes, max_analyze_per_cycle, notification_mode, daily_digest_hour, vip_threshold, auto_digest_push, auto_star_push)
        VALUES (1, 0, 180, 3, 'silent', 8, 4.0, 0, 0)
    """)

    # 8. User Topic Weights table (Signal Tuner: Boost / Dampen / Mute)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS user_topic_weights (
            topic_tag TEXT PRIMARY KEY,
            weight REAL DEFAULT 1.0,
            boost_count INTEGER DEFAULT 0,
            dampen_count INTEGER DEFAULT 0,
            is_blocked INTEGER DEFAULT 0,
            last_interacted_at TEXT,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # 9. Radar Events table (Cross-source deduplication & clustering)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS radar_events (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            summary TEXT NOT NULL,
            primary_item_id TEXT NOT NULL,
            related_item_ids TEXT DEFAULT '[]',
            unique_source_count INTEGER DEFAULT 1,
            score REAL DEFAULT 1.0,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # 10. Radar Digests table (Batched multi-source digests)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS radar_digests (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            digest_type TEXT NOT NULL,
            markdown_content TEXT NOT NULL,
            item_ids TEXT NOT NULL,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # 11. Item Citations table (Entity Fan-out & Linking)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS item_citations (
            id TEXT PRIMARY KEY,
            target_item_id TEXT,
            source_parent_id TEXT NOT NULL,
            target_canonical_url TEXT NOT NULL,
            target_name TEXT NOT NULL,
            mention_context TEXT,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(source_parent_id) REFERENCES items(id) ON DELETE CASCADE,
            FOREIGN KEY(target_item_id) REFERENCES items(id) ON DELETE SET NULL
        )
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_citations_target ON item_citations(target_item_id)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_citations_parent ON item_citations(source_parent_id)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_citations_canonical ON item_citations(target_canonical_url)")

    # 12. Ingest Tasks table (Persistent Task Queue / Hoarder Pattern)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS ingest_tasks (
            id TEXT PRIMARY KEY,
            url TEXT NOT NULL,
            source TEXT DEFAULT 'telegram',
            chat_id TEXT,
            message_id INTEGER,
            status TEXT NOT NULL DEFAULT 'queued',
            error_message TEXT,
            item_id TEXT,
            retry_count INTEGER DEFAULT 0,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_tasks_status ON ingest_tasks(status)")
    # The category picked when the link was added (新增 panel); NULL lets the AI choose.
    cursor.execute("PRAGMA table_info(ingest_tasks)")
    if "category" not in {row[1] for row in cursor.fetchall()}:
        cursor.execute("ALTER TABLE ingest_tasks ADD COLUMN category TEXT")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_tasks_created ON ingest_tasks(created_at ASC)")

    # 13. User Settings table (Per-user preference persistence)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS user_settings (
            user_id TEXT PRIMARY KEY,
            interaction_mode TEXT DEFAULT 'heartbeat',
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # 14. Watch Targets table (Local Proposal Engine: what OmniKeep may watch & how much)
    # Two independent permission axes, stored as JSON toggle maps:
    #   read_scope         — what the LOCAL scanner may read from disk
    #   outbound_consent   — what may be SENT to the cloud LLM (Agnes) for analysis
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS watch_targets (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            target_type TEXT NOT NULL DEFAULT 'folder',
            path TEXT NOT NULL,
            preset TEXT DEFAULT 'balanced',
            read_scope TEXT NOT NULL DEFAULT '{}',
            outbound_consent TEXT NOT NULL DEFAULT '{}',
            is_active INTEGER DEFAULT 1,
            last_scan_at TEXT,
            fingerprint_item_id TEXT,
            fingerprint_version TEXT,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # 15. Proposals table (glass-box suggestion cards; card text lives in items/提案)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS proposals (
            id TEXT PRIMARY KEY,
            item_id TEXT NOT NULL,
            target_id TEXT,
            proposal_type TEXT NOT NULL DEFAULT 'risk',
            impact REAL DEFAULT 5.0,
            confidence REAL DEFAULT 5.0,
            effort REAL DEFAULT 5.0,
            user_impact REAL,
            user_confidence REAL,
            user_effort REAL,
            correction_reason TEXT,
            status TEXT NOT NULL DEFAULT 'pending',
            decided_at TEXT,
            dedup_key TEXT,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_proposals_status ON proposals(status)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_proposals_dedup ON proposals(dedup_key)")

    # 16. Backup Runs table (multi-sink backup audit trail)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS backup_runs (
            id TEXT PRIMARY KEY,
            sink TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'ok',
            file_path TEXT,
            size_bytes INTEGER,
            error TEXT,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # 17. Behavior Events table (P1: swipe/click/view fuel for the future
    # local preference model — content stays in items, behavior lives here)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS behavior_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_type TEXT NOT NULL,
            item_id TEXT,
            proposal_id TEXT,
            source TEXT DEFAULT 'api',
            meta TEXT DEFAULT '{}',
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_behavior_item ON behavior_events(item_id)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_behavior_type ON behavior_events(event_type)")

    # 18. items.origin migration (radar | manual | agent | watch | proposal)
    cursor.execute("PRAGMA table_info(items)")
    item_cols = {row[1] for row in cursor.fetchall()}
    if "origin" not in item_cols:
        cursor.execute("ALTER TABLE items ADD COLUMN origin TEXT DEFAULT 'manual'")
    # analysis_status: 'pending' = radar stub saved past the per-cycle LLM
    # budget, awaiting backfill; 'done' = fully analyzed.
    if "analysis_status" not in item_cols:
        cursor.execute("ALTER TABLE items ADD COLUMN analysis_status TEXT NOT NULL DEFAULT 'done'")

    # 19. Interest profile (free text woven into analysis/digest prompts)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS user_interest_profile (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            profile_text TEXT NOT NULL DEFAULT '',
            updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # 20. Dream Pass Proposals (self-reflection on user behavior)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS profile_dreampass_proposals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            status TEXT NOT NULL DEFAULT 'pending',
            observations TEXT NOT NULL,
            suggested_profile TEXT NOT NULL,
            diff_summary TEXT NOT NULL,
            current_profile TEXT NOT NULL DEFAULT '',
            created_at DATETIME NOT NULL,
            applied_at DATETIME
        )
    """)

    # 21. Hard Rules Engine (Karakeep pattern: deterministic automation)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS rules (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            is_active INTEGER NOT NULL DEFAULT 1,
            priority INTEGER NOT NULL DEFAULT 10,
            field TEXT NOT NULL,
            operator TEXT NOT NULL,
            value TEXT NOT NULL,
            action_type TEXT NOT NULL,
            action_value TEXT NOT NULL DEFAULT '',
            created_at DATETIME NOT NULL,
            updated_at DATETIME NOT NULL
        )
    """)

    # 22. PWA Web Push subscriptions (one row per browser/device endpoint)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS push_subscriptions (
            endpoint TEXT PRIMARY KEY,
            p256dh TEXT NOT NULL,
            auth TEXT NOT NULL,
            user_agent TEXT NOT NULL DEFAULT '',
            created_at DATETIME NOT NULL,
            last_success_at DATETIME,
            last_error TEXT
        )
    """)

    # 23. Telegram one-time pairing code: at most one pending, and only its hash is kept
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS telegram_pairing (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            code_hash TEXT,
            expires_at REAL
        )
    """)

    # 24. Settings saved in the app (app/app_settings.py); they override .env.
    #     Credentials are encrypted (is_secret = 1) with a key kept outside this database.
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS app_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            is_secret INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL
        )
    """)
    # 25. Which setting changed and when; never the value.
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS app_settings_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            key TEXT NOT NULL,
            action TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
    """)
    # 26. AI provider connections (app/ai_connections.py). key_enc is encrypted with
    #     app.secret_box like the secrets in app_settings; caps_json holds capability flags.
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS ai_connections (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            card TEXT NOT NULL,
            kind TEXT NOT NULL,
            label TEXT NOT NULL,
            base_url TEXT NOT NULL DEFAULT '',
            model TEXT NOT NULL DEFAULT '',
            key_enc TEXT NOT NULL DEFAULT '',
            caps_json TEXT NOT NULL DEFAULT '{}',
            min_interval REAL,
            max_concurrency INTEGER,
            origin TEXT NOT NULL DEFAULT '',
            enabled INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)
    # 27. Which connections each task uses, in fallback order (position 0 = primary).
    #     model overrides the connection's own model for this task (empty = the connection's).
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS ai_slots (
            slot TEXT NOT NULL,
            position INTEGER NOT NULL,
            connection_id INTEGER NOT NULL REFERENCES ai_connections(id) ON DELETE CASCADE,
            model TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (slot, position)
        )
    """)
    # 28. One-off markers for the AI connections (e.g. the flat settings were migrated).
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS ai_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)
    from app import outbound
    outbound.snapshot(cursor)
    is_existing = outbound.existing_library(cursor)
    # Pin the previous policy exactly once for pre-existing libraries, matching capture_v1.
    # The markers also make a later explicit reset to the safer default durable.
    cursor.execute("INSERT OR IGNORE INTO ai_meta (key, value, updated_at) "
                   "VALUES ('cloud_privacy_v1', '1', CURRENT_TIMESTAMP)")
    if cursor.rowcount and is_existing:
        cursor.execute("INSERT OR IGNORE INTO app_settings (key, value, updated_at) "
                       "VALUES ('PROTECT_CLOUD_INPUTS', 'false', CURRENT_TIMESTAMP)")
    cursor.execute("INSERT OR IGNORE INTO ai_meta (key, value, updated_at) "
                   "VALUES ('mcp_access_v1', '1', CURRENT_TIMESTAMP)")
    if cursor.rowcount and is_existing:
        cursor.execute("INSERT OR IGNORE INTO app_settings (key, value, updated_at) "
                       "VALUES ('MCP_ENABLED', 'true', CURRENT_TIMESTAMP)")
    # 29. Requests and tokens OmniKeep sent per connection per local day (app/ai_usage.py),
    #     so the settings page can show what is left of a free tier's allowance.
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS ai_usage (
            connection_id INTEGER NOT NULL REFERENCES ai_connections(id) ON DELETE CASCADE,
            day TEXT NOT NULL,
            requests INTEGER NOT NULL DEFAULT 0,
            failures INTEGER NOT NULL DEFAULT 0,
            prompt_tokens INTEGER NOT NULL DEFAULT 0,
            completion_tokens INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (connection_id, day)
        )
    """)
    # 30. The same counts split by the program a call was made for (app/llm_gateway.py).
    from app.ai_usage import ensure_sources_table
    ensure_sources_table(cursor)

    # 31. Mobile Agent evaluation loop columns and item_evaluations table (2026-11-23).
    cursor.execute("PRAGMA table_info(items)")
    item_cols_v2 = {row[1] for row in cursor.fetchall()}
    for col_name, col_ddl in (
        ("user_note", "TEXT DEFAULT ''"),
        ("intent", "TEXT DEFAULT 'read'"),
        ("eval_track", "TEXT DEFAULT ''"),
        ("agent_status", "TEXT DEFAULT 'none'"),
        ("merged_into_id", "TEXT DEFAULT ''"),
        ("community_counterpoints", "TEXT DEFAULT '[]'"),
    ):
        if col_name not in item_cols_v2:
            cursor.execute(f"ALTER TABLE items ADD COLUMN {col_name} {col_ddl}")

    cursor.execute("PRAGMA table_info(ingest_tasks)")
    task_cols_v2 = {row[1] for row in cursor.fetchall()}
    for col_name, col_ddl in (
        ("user_note", "TEXT DEFAULT ''"),
        ("intent", "TEXT DEFAULT 'read'"),
        ("target_project", "TEXT DEFAULT ''"),
    ):
        if col_name not in task_cols_v2:
            cursor.execute(f"ALTER TABLE ingest_tasks ADD COLUMN {col_name} {col_ddl}")

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS item_evaluations (
            id TEXT PRIMARY KEY,
            item_id TEXT NOT NULL,
            eval_track TEXT NOT NULL DEFAULT 'tool',
            adapter TEXT NOT NULL DEFAULT 'omnikit',
            status TEXT NOT NULL DEFAULT 'queued',
            target_repo TEXT DEFAULT '',
            target_url TEXT DEFAULT '',
            security_badge TEXT DEFAULT '',
            l0_json TEXT DEFAULT '{}',
            l1_json TEXT DEFAULT '{}',
            l2_request_json TEXT DEFAULT '{}',
            l2_result_json TEXT DEFAULT '{}',
            community_counterpoints_json TEXT DEFAULT '[]',
            decision TEXT DEFAULT '',
            decision_note TEXT DEFAULT '',
            trigger_when TEXT DEFAULT '',
            decided_at TEXT DEFAULT '',
            error_message TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY(item_id) REFERENCES items(id) ON DELETE CASCADE
        )
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_item_evaluations_item_id ON item_evaluations(item_id)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_item_evaluations_status ON item_evaluations(status)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_items_agent_status ON items(agent_status)")

    # 32. Archive (2026-11-29). An archived item is kept but left out of the lists, the
    #     search box, digests and pushes until asked for ("含封存"); archived_at is when.
    #     last_accessed_at is when it was last opened or turned up in a search, so that
    #     archived items nobody came back to can be listed later. Both stay NULL until set.
    _ensure_archive_columns(cursor)

    # 33. Transactional outbox for Digest-and-Burn receipts so DB delete + receipt persistence
    #     commit atomically before flushing to internalized_ledger.jsonl.
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS burn_outbox (
            item_id TEXT PRIMARY KEY,
            receipt_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
    """)

    conn.commit()
    conn.close()

    try:
        from app.vector import init_vector_db
        init_vector_db()
    except Exception:
        pass

    try:
        from app.app_settings import apply_overrides
        apply_overrides()
    except Exception as exc:  # a settings problem must not keep the service from starting
        import logging
        logging.getLogger("omnikeep.database").error(
            "Could not apply settings saved in the app (%s); using .env values", type(exc).__name__)

ARCHIVE_COLUMNS = (("archived_at", "TEXT DEFAULT NULL"), ("last_accessed_at", "TEXT DEFAULT NULL"))


def _ensure_archive_columns(cursor) -> None:
    """Add the archive columns and their index; safe to run again on any database.

    封存 used to be is_read = 1 alone, and such an item stayed in the lists and the search.
    When archived_at is added, the items archived that way get it (their last change is the
    best time known), so that one word keeps one meaning: archived means out of the lists.
    A starred one is left out: it was in 加星 all along, and archiving it now would empty
    that view behind the user's back."""
    cursor.execute("PRAGMA table_info(items)")
    have = {row[1] for row in cursor.fetchall()}
    for col_name, col_ddl in ARCHIVE_COLUMNS:
        if col_name not in have:
            cursor.execute(f"ALTER TABLE items ADD COLUMN {col_name} {col_ddl}")
    if "archived_at" not in have and "is_read" in have:
        not_starred = " AND COALESCE(is_starred, 0) = 0" if "is_starred" in have else ""
        cursor.execute(f"""
            UPDATE items SET archived_at = COALESCE(NULLIF(updated_at, ''), NULLIF(created_at, ''), ?)
            WHERE is_read = 1{not_starred}
        """, (datetime.now(timezone.utc).isoformat(),))
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_items_archived ON items(archived_at)")


# ── Categories DAO ──────────────────────────────────────────────

def get_all_categories() -> List[Dict[str, Any]]:
    # Also fetch count of items for each category: what the category lists, so 封存 items are left out
    with read_connection() as conn:
        return [dict(row) for row in conn.execute("""
            SELECT c.id, c.name, c.icon, c.sort_order, COUNT(i.id) AS item_count
            FROM categories c
            LEFT JOIN items i ON i.category_name = c.name AND (i.merged_into_id IS NULL OR i.merged_into_id = '')
                AND i.archived_at IS NULL
            GROUP BY c.id
            ORDER BY c.sort_order ASC, c.name ASC
        """).fetchall()]

def add_category(name: str, icon: str = "tag") -> Optional[Dict[str, Any]]:
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("INSERT INTO categories (name, icon) VALUES (?, ?)", (name.strip(), icon))
        conn.commit()
        cat_id = cursor.lastrowid
        conn.close()
        return {"id": cat_id, "name": name.strip(), "icon": icon, "item_count": 0}
    except sqlite3.IntegrityError:
        conn.close()
        return None

def delete_category(name: str) -> bool:
    conn = get_db_connection()
    cursor = conn.cursor()
    # Move items to 'Inbox'
    cursor.execute("UPDATE items SET category_name = 'Inbox' WHERE category_name = ?", (name,))
    cursor.execute("DELETE FROM categories WHERE name = ?", (name,))
    changed = cursor.rowcount > 0
    conn.commit()
    conn.close()
    return changed

# ── Items DAO ───────────────────────────────────────────────────

def save_item(item_data: Dict[str, Any], *, capture: str = "unknown") -> str:
    with closing(get_db_connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        return _save_item(conn, item_data, capture)


def _save_item(conn, item_data: Dict[str, Any], capture: str = "unknown") -> str:
    cursor = conn.cursor()

    # Check if url already exists to preserve and return the true existing item id
    cursor.execute("SELECT id FROM items WHERE url = ? LIMIT 1", (item_data["url"],))
    existing_row = cursor.fetchone()
    if existing_row:
        item_id = existing_row["id"]
    else:
        item_id = item_data.get("id") or uuid.uuid4().hex[:12]

    now = datetime.now(timezone.utc).isoformat()

    tags = item_data.get("tech_tags", [])
    if isinstance(tags, list):
        tags_str = json.dumps(tags, ensure_ascii=False)
    else:
        tags_str = str(tags)

    counterpoints = item_data.get("community_counterpoints", [])
    if isinstance(counterpoints, list):
        counterpoints_str = json.dumps(counterpoints, ensure_ascii=False)
    else:
        counterpoints_str = str(counterpoints or "[]")

    cursor.execute("""
        INSERT INTO items (
            id, url, source_type, category_name, title_l1, summary_l1,
            tech_tags, deep_analysis, content_raw, author, published_date,
            cover_image, is_starred, is_read, analysis_status, origin,
            user_note, intent, eval_track, agent_status, merged_into_id, community_counterpoints,
            created_at, updated_at, archived_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(url) DO UPDATE SET
            category_name = excluded.category_name,
            title_l1 = excluded.title_l1,
            summary_l1 = excluded.summary_l1,
            tech_tags = excluded.tech_tags,
            deep_analysis = excluded.deep_analysis,
            content_raw = excluded.content_raw,
            author = COALESCE(NULLIF(excluded.author, ''), items.author),
            published_date = COALESCE(NULLIF(excluded.published_date, ''), items.published_date),
            cover_image = COALESCE(NULLIF(excluded.cover_image, ''), items.cover_image),
            analysis_status = excluded.analysis_status,
            user_note = COALESCE(NULLIF(excluded.user_note, ''), items.user_note),
            intent = CASE WHEN excluded.intent != 'read' THEN excluded.intent ELSE items.intent END,
            eval_track = COALESCE(NULLIF(excluded.eval_track, ''), items.eval_track),
            agent_status = CASE WHEN excluded.agent_status != 'none' THEN excluded.agent_status ELSE items.agent_status END,
            merged_into_id = COALESCE(NULLIF(excluded.merged_into_id, ''), items.merged_into_id),
            community_counterpoints = CASE
                WHEN excluded.community_counterpoints != '[]' AND excluded.community_counterpoints != '' THEN excluded.community_counterpoints
                ELSE items.community_counterpoints
            END,
            updated_at = excluded.updated_at
    """, (
        item_id,
        item_data["url"],
        item_data.get("source_type", "web"),
        item_data.get("category_name", "Inbox"),
        item_data.get("title_l1", "未命名項目"),
        item_data.get("summary_l1", ""),
        tags_str,
        item_data.get("deep_analysis", ""),
        item_data.get("content_raw", ""),
        item_data.get("author", ""),
        item_data.get("published_date", ""),
        item_data.get("cover_image", ""),
        item_data.get("is_starred", 0),
        item_data.get("is_read", 0),
        item_data.get("analysis_status", "done"),
        item_data.get("origin", "manual"),
        item_data.get("user_note", "") or "",
        item_data.get("intent", "read") or "read",
        item_data.get("eval_track", "") or "",
        item_data.get("agent_status", "none") or "none",
        item_data.get("merged_into_id", "") or "",
        counterpoints_str,
        now,
        now,
        # A new item saved as 封存 (a rule that archives) is out of the lists from the start.
        # An existing row keeps its own archived_at: the update above leaves it alone.
        item_data.get("archived_at") or (now if item_data.get("is_read") else None),
    ))
    from app import outbound
    outbound.remember(conn, item_id, capture)
    return item_id

def save_item_if_new(item_data: Dict[str, Any]) -> Optional[str]:
    """Insert the item unless its page is already stored; None when it is.

    save_item() overwrites the stored analysis and raw content of an item with the same
    URL, which is right for a re-analysis and wrong for a bookmark import or the demo
    data: those know nothing about the page. "Already stored" is the same URL or another
    link to the same page (tracking parameters, youtu.be vs watch?v=, a GitHub repository).
    """
    if find_item_by_canonical_or_url(item_data["url"]) is not None:
        return None
    with closing(get_db_connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM items WHERE url = ? LIMIT 1", (item_data["url"],)).fetchone():
            return None  # stored by another writer since the lookup above
        return _save_item(conn, item_data)


FTS_COLUMNS = ("title_l1", "summary_l1", "tech_tags", "deep_analysis", "content_raw")


def _ensure_trigram_fts(cursor) -> None:
    row = cursor.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'items_fts'").fetchone()
    if row is not None and "trigram" in (row[0] or ""):
        return
    if row is not None:
        logging.getLogger("omnikeep.database").info("Rebuilding the full-text index with the trigram tokenizer")
        cursor.execute("DROP TABLE items_fts")
    cursor.execute(f"""
        CREATE VIRTUAL TABLE items_fts USING fts5(
            id UNINDEXED, {", ".join(FTS_COLUMNS)},
            tokenize='trigram'
        )
    """)
    has_items = cursor.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'items'").fetchone() is not None
    if has_items:
        cursor.execute(f"INSERT INTO items_fts(id, {', '.join(FTS_COLUMNS)}) "
                       f"SELECT id, {', '.join(FTS_COLUMNS)} FROM items")


def _ensure_fts_update_trigger(cursor) -> None:
    """Re-index an item only when a column the index holds is written.

    The trigger used to fire on every UPDATE: starring an item or marking it read deleted
    and re-inserted its whole entry, raw content included, and the index only ever grew.
    A trigger created that way is replaced once here.
    """
    row = cursor.execute("SELECT sql FROM sqlite_master WHERE type = 'trigger' AND name = 'items_au'").fetchone()
    if row is not None and "UPDATE OF" in (row[0] or "").upper():
        return
    if row is not None:
        logging.getLogger("omnikeep.database").info(
            "Recreating the items_au trigger so that only text changes update the full-text index")
        cursor.execute("DROP TRIGGER items_au")
    cursor.execute(f"""
        CREATE TRIGGER items_au AFTER UPDATE OF {", ".join(FTS_COLUMNS)} ON items BEGIN
            DELETE FROM items_fts WHERE id = old.id;
            INSERT INTO items_fts(id, {", ".join(FTS_COLUMNS)})
            VALUES (new.id, {", ".join("new." + column for column in FTS_COLUMNS)});
        END;
    """)


def optimize_fts() -> None:
    """Merge the full-text index into one b-tree, dropping the segments that deletes and
    re-indexing leave behind. Rewrites the whole index: for the daily backup and the end
    of bulk updates, not for every write."""
    with closing(get_db_connection()) as conn, conn:
        conn.execute("INSERT INTO items_fts(items_fts) VALUES('optimize')")


def vacuum_if_fragmented(threshold: float = 0.2) -> bool:
    """VACUUM when more than `threshold` of the database file is free pages; True if it ran.

    Pages freed by optimize_fts() or by deleting items stay in the file, and in every
    backup, until then. VACUUM needs the write lock: with another connection writing it
    raises sqlite3.OperationalError after the busy timeout, which the caller decides about.
    """
    with closing(get_db_connection()) as conn:
        pages = conn.execute("PRAGMA page_count").fetchone()[0]
        free = conn.execute("PRAGMA freelist_count").fetchone()[0]
        if not pages or free / pages <= threshold:
            return False
        conn.execute("VACUUM")
        # In WAL mode the rebuilt file went through the log; hand that space back as well.
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return True


# bm25() weight of each items_fts column, in table order: id (UNINDEXED, never matched), then
# FTS_COLUMNS. One occurrence in the title counts like ten in the raw content.
FTS_BM25_WEIGHTS = (0.0, 10.0, 5.0, 5.0, 2.0, 1.0)
# The trigram index cannot match a word shorter than this (兩字中文詞、"AI"); those use LIKE.
FTS_MIN_WORD_LENGTH = 3
# Words past this many are ignored, so a pasted paragraph cannot grow the statement without limit.
SEARCH_MAX_WORDS = 16


def search_words(query: str) -> List[str]:
    """The distinct words of a search query, in the order typed. A double quote is the one
    character with a meaning inside an FTS5 string (and NUL would end it), so they only
    separate words here."""
    words, seen = [], set()
    for word in (query or "").replace('"', " ").replace("\x00", " ").split():
        if word.lower() not in seen:
            seen.add(word.lower())
            words.append(word)
    return words[:SEARCH_MAX_WORDS]


# Chinese, Japanese and Korean are written without spaces, so a whole question arrives as one
# "word" that no item contains. With no dictionary at hand, such a run is cut the way search
# engines index it (overlapping two-character pieces, like the CJK bigram analyzer of Lucene)
# after the words that only shape the question are taken out.
_CJK_CHARS = "\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af"
_SEARCH_RUNS = re.compile(f"[{_CJK_CHARS}]+|[0-9A-Za-z\u00c0-\u024f][0-9A-Za-z\u00c0-\u024f_.+#-]*")
_CJK_RUN = re.compile(f"[{_CJK_CHARS}]+")
# Question and filler words, longest first so 有哪些 goes before 哪些. Single characters are
# limited to particles and pronouns: 有, 對, 用, 要 and the like begin too many real words.
_CJK_STOP_WORDS = sorted((
    "我收藏過", "我收藏的", "收藏過", "收藏的", "收藏了", "收藏", "有沒有", "是不是", "能不能", "可不可以",
    "有哪些", "哪一些", "哪些", "哪個", "哪裡", "哪邊", "什麼", "甚麼", "怎麼", "怎樣", "如何", "為什麼", "為何",
    "是什麼", "是甚麼", "什麼是", "甚麼是", "是什么", "什么是",
    "多少", "有關", "相關", "關於", "內容", "東西", "文章", "幫我", "請問", "請幫", "告訴我", "找出", "找到",
    "列出", "一下", "可以", "以及", "還有", "或是", "或者", "之前", "以前", "那些", "這些", "那個", "這個",
    "一些", "所有", "全部", "之類", "等等", "方面", "的話", "是否", "曾經", "看過", "存過", "提到", "介紹",
    "有关", "相关", "关于", "内容", "东西", "什么", "怎么", "哪里", "这些",
    "的", "了", "嗎", "呢", "吧", "啊", "呀", "我", "你", "您", "吗",
), key=len, reverse=True)
_CJK_STOP = re.compile("|".join(re.escape(word) for word in _CJK_STOP_WORDS))
# Between two terms these join them (語音辨識和語音合成); they are not taken out of a run,
# because each also begins ordinary words (和弦、與會、及時).
_CJK_CONNECTIVES = re.compile("[跟和與及或]")
# A longer piece than this is a clause, not a term: only its two-character pieces are searched.
_CJK_TERM_MAX = 8


def expand_search_words(words: List[str], loose: bool = False) -> List[str]:
    """Search terms for a query typed as a sentence, or [] when there is nothing to add.

    Each run of CJK characters loses its question words; what is left is searched as the
    terms it holds plus their overlapping two-character pieces, so 「我收藏過哪些跟語音轉錄
    有關的內容？」 becomes 語音轉錄, 語音, 音轉, 轉錄. Letters and digits next to them
    (Whisper語音轉錄) become words of their own. Any term is enough to find an item
    (see _terms_statement for the order).

    A run is only cut into pieces when it reads as a sentence: it holds a question word
    or is longer than a term. A term typed on its own (舊標題) that finds nothing should
    find nothing, not everything holding 標題. `loose` cuts every run: a question wants
    related items to choose from (search_candidates)."""
    terms: List[str] = []
    pieces: List[str] = []
    for word in words:
        for run in _SEARCH_RUNS.findall(word):
            if not _CJK_RUN.fullmatch(run):
                terms.append(run.rstrip(".+#-_") or run)
                continue
            fragments = _CJK_STOP.sub(" ", run).split()
            sentence = loose or fragments != [run] or len(run) > _CJK_TERM_MAX
            for fragment in fragments:
                for term in _CJK_CONNECTIVES.split(fragment) if sentence else [fragment]:
                    if 2 <= len(term) <= _CJK_TERM_MAX:
                        terms.append(term)
                if sentence and len(fragment) >= 3:
                    pieces.extend(fragment[n:n + 2] for n in range(len(fragment) - 1))
    expanded, seen = [], set()
    for term in terms + pieces:
        if term.lower() not in seen:
            seen.add(term.lower())
            expanded.append(term)
    expanded = expanded[:SEARCH_MAX_WORDS]
    if [t.lower() for t in expanded] == [w.lower() for w in words]:
        return []
    return expanded


_ALL_WORDS, _ANY_WORD, _SENTENCE_TERMS = "all", "any", "terms"


def _search_stages(words: List[str], loose: bool = False) -> List[tuple]:
    """(words, mode) of each attempt a search makes, in order: every word, then any word,
    then any term of the query read as a sentence. The first to find something wins."""
    stages = [(words, _ALL_WORDS)]
    if len(words) >= 2:
        stages.append((words, _ANY_WORD))
    expanded = expand_search_words(words, loose)
    if expanded:
        stages.append((expanded, _SENTENCE_TERMS))
    return stages


def _like_pattern(word: str) -> str:
    """LIKE pattern (with ESCAPE '~') that finds `word` as literal text."""
    return "%" + word.replace("~", "~~").replace("%", "~%").replace("_", "~_") + "%"


# The kinds the item list can be narrowed to. frontend/src/lib/wall.ts (itemKind) draws
# the same lines for the icon it shows, so the two must be changed together.
ITEM_KINDS = ("project", "post", "video", "article")
ITEM_SORTS = ("newest", "oldest")
_VIDEO_SOURCES = {"youtube", "bilibili", "reel", "tiktok", "video"}
_POST_SOURCES = {"threads", "instagram", "facebook", "twitter", "x", "social"}
_VIDEO_HOSTS = ("youtube.com", "youtu.be", "bilibili.com", "b23.tv", "tiktok.com", "vimeo.com")
_POST_HOSTS = ("threads.net", "threads.com", "x.com", "twitter.com", "facebook.com", "fb.com",
               "instagram.com", "linkedin.com", "bsky.app")


def _web_host(url) -> str:
    """Host of an http(s) address without a leading www., m. or mobile.; '' for anything else."""
    try:
        parsed = urlparse(str(url or "").strip())
        host = (parsed.hostname or "").lower() if parsed.scheme in ("http", "https") else ""
    except ValueError:
        return ""
    return re.sub(r"^(www|m|mobile)\.", "", host)


def _on_site(host: str, sites) -> bool:
    return any(host == site or host.endswith("." + site) for site in sites)


def item_kind(url, source_type) -> str:
    """Every item is exactly one kind; "project" means a github.com address."""
    source = str(source_type or "").lower()
    host = _web_host(url)
    if host == "github.com" or (not host and source == "github"):
        return "project"
    if source in _VIDEO_SOURCES or _on_site(host, _VIDEO_HOSTS):
        return "video"
    if source in _POST_SOURCES or _on_site(host, _POST_HOSTS):
        return "post"
    return "article"


def kept_by_owner_sql(table: str) -> str:
    """SQL: the owner kept this item, by a star or by 想看 (swipe_up) in the deck. `table` is the
    alias or name of `items` in the query (qualified, as behavior_events has an `id` of its own)."""
    return (f"({table}.is_starred = 1 OR EXISTS (SELECT 1 FROM behavior_events k "
            f"WHERE k.item_id = {table}.id AND k.event_type = 'swipe_up'))")


def curated_sql(table: str) -> str:
    """SQL: the item belongs in the main inbox. What the radar found stays in the radar until the
    owner keeps it: the radar never stars on its own and opens no child cards (2026-11-29), and
    this condition is the one place that lets a radar card through."""
    return f"({table}.origin != 'radar' OR {kept_by_owner_sql(table)})"


ARCHIVE_SCOPES = ("exclude", "include", "only")


def _archive_condition(archived: str, alias: str = "i.") -> Optional[str]:
    """SQL for an archive scope: "exclude" (the default everywhere), "include" or "only"."""
    if archived not in ARCHIVE_SCOPES:
        raise ValueError(f"unknown archive scope: {archived!r}")
    if archived == "exclude":
        return f"{alias}archived_at IS NULL"
    if archived == "only":
        return f"{alias}archived_at IS NOT NULL"
    return None


def _item_filters(category, is_starred, is_read, origin, kind=None, archived="exclude"):
    """The list filters of get_items as SQL conditions on `items i`, with named parameters.
    A `kind` condition calls item_kind(), which the connection must have registered.
    Archived items are left out unless `archived` is "include" or "only"."""
    conditions, params = ["(i.merged_into_id IS NULL OR i.merged_into_id = '')"], {}
    archive_condition = _archive_condition(archived)
    if archive_condition:
        conditions.append(archive_condition)
    if kind:
        if kind not in ITEM_KINDS:
            raise ValueError(f"unknown item kind: {kind!r}")
        conditions.append("item_kind(i.url, i.source_type) = :kind")
        params["kind"] = kind
    if category and category != "全部":
        conditions.append("i.category_name = :category")
        params["category"] = category
    if is_starred is not None:
        conditions.append("i.is_starred = :is_starred")
        params["is_starred"] = 1 if is_starred else 0
    if is_read is not None:
        conditions.append("i.is_read = :is_read")
        params["is_read"] = 1 if is_read else 0
    if origin == "curated":
        conditions.append(curated_sql("i"))
    elif origin == "radar":
        conditions.append(f"i.origin = 'radar' AND NOT {kept_by_owner_sql('i')}")
    elif origin and origin != "all":
        conditions.append("i.origin = :origin")
        params["origin"] = origin
    return conditions, params


# List views render title/summary/cover/meta and fetch full bodies on demand via get_item_by_id().
_ITEM_SUMMARY_SELECT = (
    "i.id, i.url, i.source_type, i.category_name, i.title_l1, i.summary_l1, "
    "i.tech_tags, i.author, i.published_date, i.cover_image, i.is_starred, i.is_read, "
    "i.created_at, i.updated_at, i.origin, i.analysis_status, "
    "i.user_note, i.intent, i.eval_track, i.agent_status, i.merged_into_id, i.community_counterpoints, "
    "i.archived_at, i.last_accessed_at"
)


def _item_select_expr(include_body: bool) -> str:
    """The columns of a listed item, with kept_by_owner (the app's inbox test, curated_sql)."""
    return ("i.*" if include_body else _ITEM_SUMMARY_SELECT) + f", {kept_by_owner_sql('i')} AS kept_by_owner"


def _search_statement(words: List[str], require_all: bool, filters, use_fts: bool = True, include_body: bool = True):
    """SQL and named parameters (all but :limit and :offset) of one search, best match first.

    Words of three or more characters go through the trigram index and are scored with
    bm25(); shorter ones are found with LIKE and ranked by the column they are found in
    (title, summary, tags, deep analysis, raw content). With both kinds, each column a
    short word is found higher in raises the bm25 score by a fifth, up to double for the
    title. Without bm25 the order is the column rank; the newest item wins a tie.
    `require_all` asks for every word; otherwise any word is enough and items holding
    more of them come first. `use_fts=False` finds every word with LIKE.
    """
    indexed = [w for w in words if use_fts and len(w) >= FTS_MIN_WORD_LENGTH]
    scanned = [w for w in words if not (use_fts and len(w) >= FTS_MIN_WORD_LENGTH)]
    filter_conditions, params = filters
    params = dict(params)
    nowhere = len(FTS_COLUMNS)

    # Per scanned word: 0 when it is in the title ... 4 in the raw content, 5 when absent.
    column_ranks = []
    for n, word in enumerate(scanned):
        params[f"w{n}"] = _like_pattern(word)
        cases = " ".join(f"WHEN i.{column} LIKE :w{n} ESCAPE '~' THEN {rank}"
                         for rank, column in enumerate(FTS_COLUMNS))
        column_ranks.append(f"(CASE {cases} ELSE {nowhere} END)")
    found = [f"({rank} < {nowhere})" for rank in column_ranks]

    matches, join, conditions, order = "", "", [], []
    if indexed:
        params["fts"] = (" AND " if require_all else " OR ").join(f'"{w}"' for w in indexed)
        weights = ", ".join(str(w) for w in FTS_BM25_WEIGHTS)
        # MATERIALIZED (SQLite >= 3.35): the index is queried once, whichever table the
        # planner starts from. Left to itself it may run the MATCH again for every item.
        matches = f"""WITH m AS MATERIALIZED (
            SELECT id, bm25(items_fts, {weights}) AS score FROM items_fts WHERE items_fts MATCH :fts
        )"""
        # An item found only through its short words has no row in m, hence the LEFT JOIN.
        join = ("JOIN" if require_all or not scanned else "LEFT JOIN") + " m ON m.id = i.id"
    if require_all:
        conditions.extend(found)
    else:
        if scanned:
            conditions.append("(" + " OR ".join(found + (["m.id IS NOT NULL"] if indexed else [])) + ")")
        hits = list(found)
        for n, word in enumerate(indexed):
            params[f"p{n}"] = f'"{word}"'
            hits.append(f"(i.id IN (SELECT id FROM items_fts WHERE items_fts MATCH :p{n}))")
        order.append("(" + " + ".join(hits) + ") DESC")
    if indexed:
        score = "COALESCE(m.score, 0.0)"  # bm25: the better the match, the lower the number
        if scanned:
            worst = nowhere * len(scanned)
            score += f" * (1.0 + ({worst} - ({' + '.join(column_ranks)})) / {float(worst)})"
        order.append(score)
    if scanned:
        order.append(" + ".join(column_ranks))
    order.append("i.created_at DESC")

    sql = f"""
        {matches}
        SELECT {_item_select_expr(include_body)},
               (SELECT COUNT(*) FROM item_citations WHERE target_item_id = i.id) AS citations_count,
               (SELECT COUNT(*) FROM item_citations WHERE source_parent_id = i.id) AS sub_entities_count
        FROM items i {join}
        WHERE {" AND ".join(conditions + filter_conditions) or "1=1"}
        ORDER BY {", ".join(order)}
        LIMIT :limit OFFSET :offset
    """
    return sql, params


def _terms_statement(terms: List[str], filters, include_body: bool = True, *, alternatives=()):
    """SQL and named parameters for the terms of a query read as a sentence.

    Any term finds an item. Each term counts for the best column it is found in, with the
    weights bm25 uses (FTS_BM25_WEIGHTS), and the items with the highest total come first:
    a two-character piece turns up by chance in long raw content, so one term in a title
    outweighs several in the raw content only. Terms are found with LIKE whatever their
    length, since the pieces are mostly too short for the trigram index."""
    params = {}
    weights = []
    # Multiple names for the same concept score only once, in the best column.
    # When widening, several clues in the body can beat a generic title hit.
    column_weights = (1.5, 1.25, 1.25, 1, 1) if alternatives else FTS_BM25_WEIGHTS[1:]
    groups = [(term,) for term in terms]
    groups.extend(alternatives)
    for n, group in enumerate(groups):
        names = [f"w{n}_{j}" for j in range(len(group))]
        params.update({key: _like_pattern(term) for key, term in zip(names, group, strict=True)})
        cases = []
        for column, weight in zip(FTS_COLUMNS, column_weights, strict=True):
            match = " OR ".join(f"i.{column} LIKE :{key} ESCAPE '~'" for key in names)
            score = weight if n < len(terms) else weight * 0.8
            cases.append(f"WHEN {match} THEN {score}")
        weights.append(f"(CASE {' '.join(cases)} ELSE 0 END)")
    return _ranked_terms(" + ".join(weights), params, filters, include_body)


def _clue_statement(clues: List[str], filters):
    # Long bodies will contain almost any individual character. Count distinct
    # clues in the title, short summary and opening only, at least three and
    # at least a third of all clues. Compute the preview once per item.
    params = {f"c{n}": char for n, char in enumerate(clues)}
    total = " + ".join(f"(instr(preview, :{key}) > 0)" for key in params)
    previews = """WITH snippets AS MATERIALIZED (
        SELECT id, coalesce(title_l1, '') || substr(coalesce(summary_l1, ''), 1, 160)
                   || substr(coalesce(content_raw, ''), 1, 240) AS preview FROM items
    )"""
    return _ranked_terms(total, params, filters, True, previews, max(3, (len(clues) + 2) // 3))


def _ranked_terms(total, params, filters, include_body, previews="", minimum=0):
    filter_conditions, filter_params = filters
    condition = f"({total}) >= {minimum}" if minimum else f"({total}) > 0"
    sql = f"""
        {previews}
        SELECT {_item_select_expr(include_body)},
               (SELECT COUNT(*) FROM item_citations WHERE target_item_id = i.id) AS citations_count,
               (SELECT COUNT(*) FROM item_citations WHERE source_parent_id = i.id) AS sub_entities_count
        FROM items i {"JOIN snippets ON snippets.id = i.id" if previews else ""}
        WHERE {" AND ".join([condition] + filter_conditions)}
        ORDER BY ({total}) DESC, i.created_at DESC
        LIMIT :limit OFFSET :offset
    """
    return sql, {**filter_params, **params}


def _stage_statement(stage, filters, use_fts: bool, include_body: bool = True):
    stage_words, mode = stage
    if mode == _SENTENCE_TERMS:
        return _terms_statement(stage_words, filters, include_body=include_body)
    return _search_statement(stage_words, mode == _ALL_WORDS, filters, use_fts, include_body=include_body)


def _search_items(cursor, words: List[str], filters, limit: int, offset: int, include_body: bool = True) -> list:
    """Rows for a search, best match first. Every word has to be found; only when no item
    (within the filters) holds them all does the search widen to items holding any of them,
    and after that to the terms of a query typed as a sentence (_search_stages)."""
    stages = _search_stages(words)

    def run(stage, use_fts, page_limit=limit, page_offset=offset):
        sql, params = _stage_statement(stage, filters, use_fts, include_body=include_body)
        return cursor.execute(sql, {**params, "limit": page_limit, "offset": page_offset}).fetchall()

    def search(use_fts):
        for stage in stages:
            rows = run(stage, use_fts)
            if rows or (offset and run(stage, use_fts, 1, 0)):
                return rows  # an empty page past the end of this stage's results stays empty
        return []

    try:
        return search(use_fts=True)
    except sqlite3.Error as exc:
        if not _has_indexed_word(stages):
            raise
        # A missing or damaged index must not empty the search box: scan with LIKE instead.
        logging.getLogger("omnikeep.database").warning(
            "Full-text query failed (%s); searching with LIKE instead", exc)
        return search(use_fts=False)


def _has_indexed_word(stages) -> bool:
    """Whether any stage asks the full-text index at all (the sentence stage never does)."""
    return any(len(w) >= FTS_MIN_WORD_LENGTH
               for stage_words, mode in stages if mode != _SENTENCE_TERMS for w in stage_words)


def _count_search(cursor, words: List[str], filters) -> int:
    """How many items _search_items would return in all, following the same widening rule."""
    stages = _search_stages(words)

    def run(stage, use_fts):
        sql, params = _stage_statement(stage, filters, use_fts)
        return cursor.execute(f"SELECT COUNT(*) FROM ({sql})", {**params, "limit": -1, "offset": 0}).fetchone()[0]

    def count(use_fts):
        for stage in stages:
            found = run(stage, use_fts)
            if found:
                return found
        return 0

    try:
        return count(use_fts=True)
    except sqlite3.Error:
        if not _has_indexed_word(stages):
            raise
        return count(use_fts=False)


def _hydrate_item_row(row) -> Dict[str, Any]:
    d = dict(row)
    try:
        d["tech_tags"] = json.loads(d.get("tech_tags") or "[]")
    except Exception:
        d["tech_tags"] = []
    try:
        cp = json.loads(d.get("community_counterpoints") or "[]")
        d["community_counterpoints"] = cp if isinstance(cp, list) else []
    except Exception:
        d["community_counterpoints"] = []
    d.setdefault("user_note", "")
    d.setdefault("intent", "read")
    d.setdefault("eval_track", "")
    d.setdefault("agent_status", "none")
    d.setdefault("merged_into_id", "")
    d.setdefault("archived_at", None)
    d.setdefault("last_accessed_at", None)
    return d


def search_candidates(query: Optional[str], limit: int = 20, archived: str = "exclude",
                      *, local_recall: bool = False) -> List[Dict[str, Any]]:
    """Items for the lexical side of hybrid search and of a question, best first.

    The search box stops at the first stage that finds anything. A question needs more
    to choose from: the items holding every word come first, then the ones found by
    reading the query as a sentence (ranked by the column a term is in, which keeps a
    chance hit in long raw content low), then the ones holding any word, until `limit`.
    Local recall widens the sentence stage only when no item holds every word."""
    words = search_words(query)
    if not words:
        return []
    filters = _item_filters(None, None, None, None, archived=archived)
    stages = sorted(_search_stages(words, loose=True),
                    key=lambda stage: (_ALL_WORDS, _SENTENCE_TERMS, _ANY_WORD).index(stage[1]))
    with read_connection() as conn:
        cursor = conn.cursor()

        def collect(use_fts):
            found: Dict[str, Any] = {}
            # URLs aren't part of items_fts. Use the unique URL index, with
            # the same archive and merge filters as the other candidates.
            if local_recall and len(words) == 1 and "://" in words[0]:
                conditions, bindings = filters
                row = cursor.execute(
                    f"SELECT i.* FROM items i WHERE i.url = :url AND {' AND '.join(conditions)}",
                    {**bindings, "url": words[0]},
                ).fetchone()
                if row:
                    found[row["id"]] = row
            for stage in stages:
                sql, params = _stage_statement(stage, filters, use_fts)
                for row in cursor.execute(sql, {**params, "limit": limit, "offset": 0}).fetchall():
                    found.setdefault(row["id"], row)
                if local_recall and stage[1] == _ALL_WORDS and not found:
                    from app.search_recall import related_terms
                    alternatives = related_terms(cursor, words, use_fts)
                    if alternatives:
                        terms = expand_search_words(words, loose=True) or words
                        sql, params = _terms_statement(terms, filters, alternatives=alternatives)
                        rows = cursor.execute(sql, {**params, "limit": limit, "offset": 0})
                        found.update((row["id"], row) for row in rows)
                        break
                if len(found) >= limit:
                    break
            if local_recall and not found and query and len(query) <= 128:
                from app.search_recall import scattered_clues
                clues = scattered_clues(_CJK_STOP.sub(" ", query).split())
                if clues:
                    sql, params = _clue_statement(clues, filters)
                    return list(cursor.execute(sql, {**params, "limit": limit, "offset": 0}))
            return list(found.values())[:limit]

        try:
            db_rows = collect(use_fts=True)
        except sqlite3.Error as exc:
            if not _has_indexed_word(stages):
                raise
            logging.getLogger("omnikeep.database").warning(
                "Full-text query failed (%s); searching with LIKE instead", exc)
            db_rows = collect(use_fts=False)
    return [_hydrate_item_row(r) for r in db_rows]


def count_items(
    category: Optional[str] = None,
    query: Optional[str] = None,
    is_starred: Optional[bool] = None,
    is_read: Optional[bool] = None,
    origin: Optional[str] = None,
    kind: Optional[str] = None,
    archived: str = "exclude",
) -> int:
    """How many items get_items would list in all under the same filters, pages aside."""
    filters = _item_filters(category, is_starred, is_read, origin, kind, archived)
    with read_connection() as conn:
        cursor = conn.cursor()
        words = search_words(query)
        if words:
            return _count_search(cursor, words, filters)
        conditions, params = filters
        return cursor.execute(
            f"SELECT COUNT(*) FROM items i WHERE {' AND '.join(conditions) or '1=1'}", params).fetchone()[0]


def get_items(
    category: Optional[str] = None,
    query: Optional[str] = None,
    is_starred: Optional[bool] = None,
    is_read: Optional[bool] = None,
    origin: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
    kind: Optional[str] = None,
    sort: str = "newest",
    include_body: bool = True,
    archived: str = "exclude",
) -> List[Dict[str, Any]]:
    """One page of the item list. `kind` narrows it to one of ITEM_KINDS; `sort` is
    "newest" or "oldest" by the time an item was saved. A search is ranked by
    relevance, whatever `sort` says. Archived items are left out unless `archived`
    is "include" (the search box's 含封存) or "only"."""
    if sort not in ITEM_SORTS:
        raise ValueError(f"unknown sort order: {sort!r}")
    filters = _item_filters(category, is_starred, is_read, origin, kind, archived)
    with read_connection() as conn:
        cursor = conn.cursor()
        # A query of nothing but quotes or spaces has no words: it lists like no query at all.
        words = search_words(query)
        if words:
            # Ranked by relevance (see _search_statement); the list below is ordered by date.
            db_rows = _search_items(cursor, words, filters, limit, offset, include_body=include_body)
        else:
            conditions, params = filters
            # rowid breaks ties, so items saved in the same instant keep one order across pages.
            direction = "ASC" if sort == "oldest" else "DESC"
            cursor.execute(f"""
                SELECT {_item_select_expr(include_body)},
                       (SELECT COUNT(*) FROM item_citations WHERE target_item_id = i.id) AS citations_count,
                       (SELECT COUNT(*) FROM item_citations WHERE source_parent_id = i.id) AS sub_entities_count
                FROM items i
                WHERE {" AND ".join(conditions) or "1=1"}
                ORDER BY COALESCE(NULLIF(i.updated_at, ''), i.created_at) {direction}, i.rowid {direction}
                LIMIT :limit OFFSET :offset
            """, {**params, "limit": limit, "offset": offset})
            db_rows = cursor.fetchall()
    return [_hydrate_item_row(r) for r in db_rows]

def get_item_by_id(item_id: str) -> Optional[Dict[str, Any]]:
    with read_connection() as conn:
        row = conn.execute(f"""
            SELECT {_item_select_expr(True)},
                   (SELECT COUNT(*) FROM item_citations WHERE target_item_id = i.id) AS citations_count,
                   (SELECT COUNT(*) FROM item_citations WHERE source_parent_id = i.id) AS sub_entities_count
            FROM items i
            WHERE i.id = ?
        """, (item_id,)).fetchone()
    if not row:
        return None
    return _hydrate_item_row(row)

def get_item_cover(item_id: str) -> Optional[str]:
    """The cover address saved on one item, None when the item does not exist."""
    conn = get_db_connection()
    try:
        row = conn.execute("SELECT cover_image FROM items WHERE id = ?", (item_id,)).fetchone()
    finally:
        conn.close()
    return None if row is None else (row[0] or "")

def update_item_field(item_id: str, updates: Dict[str, Any]) -> bool:
    conn = get_db_connection()
    cursor = conn.cursor()
    allowed = {"is_read", "is_starred", "category_name", "title_l1", "summary_l1",
               "tech_tags", "deep_analysis", "content_raw", "cover_image", "origin",
               "user_note", "intent", "eval_track", "agent_status", "merged_into_id",
               "community_counterpoints"}
    if not updates or set(updates) - allowed:
        conn.close()
        raise ValueError("Unsupported item field")
    clean_updates = dict(updates)
    for json_col in ("tech_tags", "community_counterpoints"):
        if json_col in clean_updates and isinstance(clean_updates[json_col], list):
            clean_updates[json_col] = json.dumps(clean_updates[json_col], ensure_ascii=False)
    content_fields = {"title_l1", "summary_l1", "tech_tags", "deep_analysis", "content_raw", "community_counterpoints"}
    now = datetime.now(timezone.utc).isoformat()
    # Only bump updated_at when substantive content changes; metadata toggles (is_starred,
    # is_read, agent_status, etc.) must keep list ordering and offset pagination stable.
    updates = {**clean_updates, "updated_at": now} if (set(clean_updates) & content_fields) else dict(clean_updates)
    fields = ", ".join(f"{k} = ?" for k in updates.keys())
    values = list(updates.values()) + [item_id]
    cursor.execute(f"UPDATE items SET {fields} WHERE id = ?", values)
    ok = cursor.rowcount > 0
    if ok and "is_read" in clean_updates:
        # 封存 (is_read = 1, from the bots, MCP or an older client) takes the item out of the
        # lists like every other archive; moving it back to 待讀 brings it back.
        cursor.execute("""
            UPDATE items SET archived_at = CASE WHEN is_read = 1 THEN COALESCE(archived_at, ?) ELSE NULL END
            WHERE id = ?
        """, (now, item_id))
    conn.commit()
    conn.close()
    return ok

def _escape_like_literal(val: str) -> str:
    return val.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _cleanup_radar_events_for_deleted_items(conn: sqlite3.Connection, deleted_ids: set) -> int:
    """Clean up empty radar_events or promote surviving related items after item deletion."""
    clean_ids = [str(x) for x in deleted_ids if x]
    if not clean_ids:
        return 0
    if len(clean_ids) <= 32:
        id_marks = ",".join("?" for _ in clean_ids)
        like_clauses = " OR ".join("related_item_ids LIKE ? ESCAPE '\\'" for _ in clean_ids)
        like_params = [f'%"{_escape_like_literal(cid)}"%' for cid in clean_ids]
        rows = conn.execute(
            f"SELECT id, primary_item_id, related_item_ids FROM radar_events "
            f"WHERE primary_item_id IN ({id_marks}) OR {like_clauses}",
            [*clean_ids, *like_params],
        ).fetchall()
    else:
        rows = conn.execute("SELECT id, primary_item_id, related_item_ids FROM radar_events").fetchall()
    if not rows:
        return 0
    changed = 0
    now = datetime.now(timezone.utc).isoformat()
    for row in rows:
        ev_id = row["id"]
        primary_id = str(row["primary_item_id"] or "")
        try:
            raw_rel = json.loads(row["related_item_ids"] or "[]")
            rel_ids = [str(x) for x in raw_rel if isinstance(x, (str, int)) and str(x)]
        except (ValueError, TypeError):
            rel_ids = []

        touched = (primary_id in deleted_ids) or any(r in deleted_ids for r in rel_ids)
        if not touched:
            continue

        candidates = [cid for cid in [primary_id, *rel_ids] if cid and cid not in deleted_ids]
        # Deduplicate preserving order and verify existence in items table
        dedup_candidates = list(dict.fromkeys(candidates))
        if dedup_candidates:
            marks = ",".join("?" for _ in dedup_candidates)
            existing = {
                r["id"]
                for r in conn.execute(f"SELECT id FROM items WHERE id IN ({marks})", dedup_candidates).fetchall()
            }
            alive = [cid for cid in dedup_candidates if cid in existing]
        else:
            alive = []

        if not alive:
            conn.execute("DELETE FROM radar_events WHERE id = ?", (ev_id,))
            changed += 1
        else:
            new_primary = alive[0]
            new_related = alive[1:]
            conn.execute(
                """
                UPDATE radar_events
                SET primary_item_id = ?,
                    related_item_ids = ?,
                    unique_source_count = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (new_primary, json.dumps(new_related, ensure_ascii=False), len(alive), now, ev_id),
            )
            changed += 1
    return changed


def _delete_item_rows_in_tx(conn: sqlite3.Connection, item_id: str, has_vec: bool) -> bool:
    """Delete an item's DB rows inside an already-open write transaction."""
    from app.vector import delete_item_embeddings

    delete_item_embeddings(conn, [item_id], has_vec)
    # Deleting a parent removes its outgoing citations; deleting a cited child keeps the
    # surviving parent's citation context intact while clearing the target link (SET NULL).
    conn.execute("DELETE FROM item_citations WHERE source_parent_id = ?", (item_id,))
    conn.execute("UPDATE item_citations SET target_item_id = NULL WHERE target_item_id = ?", (item_id,))
    conn.execute("DELETE FROM item_evaluations WHERE item_id = ?", (item_id,))
    conn.execute(
        "DELETE FROM behavior_events WHERE item_id = ? OR proposal_id IN (SELECT id FROM proposals WHERE item_id = ?)",
        (item_id, item_id),
    )
    conn.execute("DELETE FROM proposals WHERE item_id = ?", (item_id,))
    conn.execute(
        "UPDATE watch_targets SET fingerprint_item_id = NULL, fingerprint_version = NULL WHERE fingerprint_item_id = ?",
        (item_id,),
    )
    conn.execute("UPDATE ingest_tasks SET item_id = NULL WHERE item_id = ?", (item_id,))
    conn.execute("UPDATE items SET merged_into_id = '' WHERE merged_into_id = ?", (item_id,))
    conn.execute("DELETE FROM ai_meta WHERE key=?", ("capture:" + item_id,))
    deleted = conn.execute("DELETE FROM items WHERE id = ?", (item_id,)).rowcount > 0
    if deleted:
        _cleanup_radar_events_for_deleted_items(conn, {item_id})
    return deleted


def delete_item(item_id: str) -> bool:
    from app.deep_diagram import delete_diagram
    from app.snapshot import delete_html_snapshot
    from app.vector import load_vec_extension

    with closing(get_db_connection()) as conn, conn:
        has_vec = load_vec_extension(conn)
        conn.execute("BEGIN IMMEDIATE")
        deleted = _delete_item_rows_in_tx(conn, item_id, has_vec)

    if deleted:
        delete_html_snapshot(item_id)
        delete_diagram(item_id)
    return deleted

# ── Archive ─────────────────────────────────────────────────────

_ID_CHUNK = 500  # well under SQLite's bound-parameter limit


def _chunks(ids: List[str]):
    clean = list(dict.fromkeys(str(i) for i in ids if i))
    for start in range(0, len(clean), _ID_CHUNK):
        yield clean[start:start + _ID_CHUNK]


def set_items_archived(item_ids: List[str], archived: bool, now: Optional[str] = None,
                       sync_read: bool = True) -> int:
    """Archive (封存) or bring back items; returns how many changed state.

    Archiving keeps an item archived already at its first archived_at. With sync_read
    (the 封存 button, the bots) is_read follows: archived is read, brought back is 待讀
    again. updated_at stays, so an archived item does not look newly analysed to the
    digest. The bulk 大整理 passes sync_read=False and touches archived_at only."""
    stamp = now or datetime.now(timezone.utc).isoformat()
    changed = 0
    with closing(get_db_connection()) as conn, conn:
        for chunk in _chunks(item_ids):
            marks = ",".join("?" for _ in chunk)
            if archived:
                if sync_read:
                    conn.execute(f"UPDATE items SET is_read = 1 WHERE is_read != 1 AND id IN ({marks})", chunk)
                cur = conn.execute(
                    f"UPDATE items SET archived_at = ? WHERE archived_at IS NULL AND id IN ({marks})",
                    [stamp, *chunk])
            else:
                if sync_read:
                    conn.execute(
                        f"UPDATE items SET is_read = 0 WHERE archived_at IS NOT NULL AND id IN ({marks})", chunk)
                cur = conn.execute(
                    f"UPDATE items SET archived_at = NULL WHERE archived_at IS NOT NULL AND id IN ({marks})",
                    chunk)
            changed += cur.rowcount
    return changed


def matching_item_ids(
    category: Optional[str] = None,
    query: Optional[str] = None,
    is_starred: Optional[bool] = None,
    is_read: Optional[bool] = None,
    origin: Optional[str] = None,
    kind: Optional[str] = None,
    archived: str = "only",
) -> List[str]:
    """The ids of every item get_items would list under these filters (all pages)."""
    rows = get_items(category=category, query=query, is_starred=is_starred, is_read=is_read,
                     origin=origin, kind=kind, archived=archived, limit=-1, offset=0, include_body=False)
    return [r["id"] for r in rows]


def touch_items(item_ids: List[str], now: Optional[str] = None) -> int:
    """Record that these items were opened or turned up in a search (last_accessed_at)."""
    stamp = now or datetime.now(timezone.utc).isoformat()
    changed = 0
    with closing(get_db_connection()) as conn, conn:
        for chunk in _chunks(item_ids):
            marks = ",".join("?" for _ in chunk)
            changed += conn.execute(
                f"UPDATE items SET last_accessed_at = ? WHERE id IN ({marks})", [stamp, *chunk]).rowcount
    return changed


def archived_ids_among(item_ids: List[str]) -> set:
    """Which of these ids are archived."""
    found: set = set()
    with closing(get_db_connection()) as conn:
        for chunk in _chunks(item_ids):
            marks = ",".join("?" for _ in chunk)
            found.update(r[0] for r in conn.execute(
                f"SELECT id FROM items WHERE archived_at IS NOT NULL AND id IN ({marks})", chunk))
    return found


def drop_archived(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The items that are not archived, in their order (for pushes and digests)."""
    archived = archived_ids_among([str(it.get("id")) for it in items if it.get("id")])
    return [it for it in items if str(it.get("id")) not in archived]


def bring_back_resent_item(item: Dict[str, Any]) -> Dict[str, Any]:
    """A link the owner sent again lands on the item already kept for it. If that item
    was archived it comes back (nothing is analysed again), and the visit is recorded."""
    item_id = str(item.get("id") or "")
    if not item_id:
        return item
    if item.get("archived_at"):
        set_items_archived([item_id], False)
        item = {**item, "archived_at": None, "unarchived": True}
    touch_items([item_id])
    return item


def get_status_counts() -> Dict[str, int]:
    """Counts for the sidebar and the bots. Every count but `archived` leaves archived
    items out, as the lists do."""
    unmerged = "(merged_into_id IS NULL OR merged_into_id = '')"
    visible = f"{unmerged} AND archived_at IS NULL"
    with read_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(f"SELECT COUNT(*) FROM items WHERE {visible} AND is_read = 0 AND {curated_sql('items')}")
        inbox = cursor.fetchone()[0]
        cursor.execute(f"SELECT COUNT(*) FROM items WHERE {visible} AND is_starred = 1")
        starred = cursor.fetchone()[0]
        cursor.execute(f"SELECT COUNT(*) FROM items WHERE {visible} AND origin = 'radar' AND is_read = 0 "
                       f"AND NOT {kept_by_owner_sql('items')}")
        radar = cursor.fetchone()[0]
        cursor.execute(f"SELECT COUNT(*) FROM items WHERE {visible}")
        total = cursor.fetchone()[0]
        cursor.execute(f"SELECT COUNT(*) FROM items WHERE {unmerged} AND archived_at IS NOT NULL")
        archived = cursor.fetchone()[0]
    return {"inbox": inbox, "starred": starred, "archived": archived, "radar": radar, "total": total}

# ── Radar Sources & Recommender DAO ──────────────────────────

def get_all_radar_sources(only_active: bool = False) -> List[Dict[str, Any]]:
    conn = get_db_connection()
    cursor = conn.cursor()
    if only_active:
        cursor.execute("SELECT * FROM radar_sources WHERE is_active = 1 ORDER BY created_at DESC")
    else:
        cursor.execute("SELECT * FROM radar_sources ORDER BY created_at DESC")
    rows = [dict(r) for r in cursor.fetchall()]
    conn.close()
    for r in rows:
        try:
            r["hot_hours"] = json.loads(r.get("hot_hours") or "[]")
        except Exception:
            r["hot_hours"] = []
    return rows

def get_radar_source(source_id: str) -> Optional[Dict[str, Any]]:
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM radar_sources WHERE id = ?", (source_id,))
    row = cursor.fetchone()
    conn.close()
    if not row:
        return None
    d = dict(row)
    try:
        d["hot_hours"] = json.loads(d.get("hot_hours") or "[]")
    except Exception:
        d["hot_hours"] = []
    return d

def save_radar_source(data: Dict[str, Any]) -> str:
    conn = get_db_connection()
    cursor = conn.cursor()
    source_id = data.get("id") or f"src_{uuid.uuid4().hex[:8]}"
    hot_hours_json = json.dumps(data.get("hot_hours") or [])
    cursor.execute("""
        INSERT INTO radar_sources (
            id, name, source_type, url, tier, hot_hours, check_interval_minutes, is_active
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            name = excluded.name,
            url = excluded.url,
            tier = excluded.tier,
            hot_hours = excluded.hot_hours,
            check_interval_minutes = excluded.check_interval_minutes,
            is_active = excluded.is_active
    """, (
        source_id,
        data["name"],
        data["source_type"],
        data["url"],
        data.get("tier", 2),
        hot_hours_json,
        data.get("check_interval_minutes", 60),
        data.get("is_active", 1)
    ))
    conn.commit()
    conn.close()
    return source_id

def delete_radar_source(source_id: str) -> bool:
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM radar_sources WHERE id = ?", (source_id,))
    conn.commit()
    ok = cursor.rowcount > 0
    conn.close()
    return ok

# Source checks (app.setup_flow.check_sources) run the radar adapters on candidates
# that are not saved; inside this context the adapters' fetch bookkeeping is skipped.
# A context variable, so a real radar cycle running at the same time still records its own.
_fetch_meta_disabled: ContextVar[bool] = ContextVar("radar_fetch_meta_disabled", default=False)


@contextmanager
def radar_fetch_meta_disabled():
    token = _fetch_meta_disabled.set(True)
    try:
        yield
    finally:
        _fetch_meta_disabled.reset(token)


def update_radar_source_fetch_meta(
    source_id: str,
    last_fetched_at: str,
    last_published_at: Optional[str] = None,
    etag: Optional[str] = None,
    last_modified_header: Optional[str] = None,
    hot_hours: Optional[List[int]] = None
):
    if _fetch_meta_disabled.get():
        return
    conn = get_db_connection()
    cursor = conn.cursor()
    updates = ["last_fetched_at = ?"]
    params = [last_fetched_at]
    if last_published_at:
        updates.append("last_published_at = ?")
        params.append(last_published_at)
    if etag is not None:
        updates.append("etag = ?")
        params.append(etag)
    if last_modified_header is not None:
        updates.append("last_modified_header = ?")
        params.append(last_modified_header)
    if hot_hours is not None:
        updates.append("hot_hours = ?")
        params.append(json.dumps(hot_hours))
    params.append(source_id)
    cursor.execute(f"UPDATE radar_sources SET {', '.join(updates)} WHERE id = ?", params)
    conn.commit()
    conn.close()

def toggle_radar_source_active(source_id: str, is_active: Optional[bool] = None) -> Optional[Dict[str, Any]]:
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM radar_sources WHERE id = ?", (source_id,))
    row = cursor.fetchone()
    if not row:
        conn.close()
        return None

    if is_active is None:
        new_active = 0 if row["is_active"] else 1
    else:
        new_active = 1 if is_active else 0

    cursor.execute("UPDATE radar_sources SET is_active = ? WHERE id = ?", (new_active, source_id))
    conn.commit()
    conn.close()
    return get_radar_source(source_id)

def get_radar_settings() -> Dict[str, Any]:
    with closing(get_db_connection()) as conn:
        row = conn.execute("SELECT * FROM radar_settings WHERE id = 1").fetchone()
        if not row:
            conn.execute("""
                INSERT OR IGNORE INTO radar_settings (
                    id, enabled, interval_minutes, max_analyze_per_cycle,
                    notification_mode, daily_digest_hour, vip_threshold,
                    auto_digest_push, auto_star_push
                )
                VALUES (1, 0, 180, 3, 'silent', 8, 4.0, 0, 0)
            """)
            conn.commit()
            row = conn.execute("SELECT * FROM radar_settings WHERE id = 1").fetchone()

        keys = row.keys() if hasattr(row, "keys") else []
        return {
            "enabled": bool(row["enabled"]) if "enabled" in keys else False,
            "interval_minutes": int(row["interval_minutes"]) if "interval_minutes" in keys else 180,
            "max_analyze_per_cycle": int(row["max_analyze_per_cycle"]) if "max_analyze_per_cycle" in keys else 3,
            "notification_mode": str(row["notification_mode"]) if ("notification_mode" in keys and row["notification_mode"]) else "silent",
            "daily_digest_hour": int(row["daily_digest_hour"]) if ("daily_digest_hour" in keys and row["daily_digest_hour"] is not None) else 8,
            "vip_threshold": float(row["vip_threshold"]) if ("vip_threshold" in keys and row["vip_threshold"] is not None) else 4.0,
            "auto_digest_push": bool(row["auto_digest_push"]) if "auto_digest_push" in keys else False,
            "auto_star_push": bool(row["auto_star_push"]) if "auto_star_push" in keys else False,
            "updated_at": row["updated_at"] if "updated_at" in keys else ""
        }

def update_radar_settings(
    enabled: Optional[bool] = None,
    interval_minutes: Optional[int] = None,
    max_analyze_per_cycle: Optional[int] = None,
    notification_mode: Optional[str] = None,
    daily_digest_hour: Optional[int] = None,
    vip_threshold: Optional[float] = None,
    auto_digest_push: Optional[bool] = None,
    auto_star_push: Optional[bool] = None,
) -> Dict[str, Any]:
    current = get_radar_settings()
    new_enabled = enabled if enabled is not None else current["enabled"]
    new_interval = interval_minutes if interval_minutes is not None else current["interval_minutes"]
    new_max = max_analyze_per_cycle if max_analyze_per_cycle is not None else current["max_analyze_per_cycle"]
    new_mode = notification_mode if notification_mode is not None else current["notification_mode"]
    new_hour = daily_digest_hour if daily_digest_hour is not None else current["daily_digest_hour"]
    new_vip = vip_threshold if vip_threshold is not None else current["vip_threshold"]
    new_digest = auto_digest_push if auto_digest_push is not None else current["auto_digest_push"]
    new_star = auto_star_push if auto_star_push is not None else current["auto_star_push"]
    now_iso = datetime.now(timezone.utc).isoformat()

    with closing(get_db_connection()) as conn, conn:
        conn.execute("""
            UPDATE radar_settings
            SET enabled = ?,
                interval_minutes = ?,
                max_analyze_per_cycle = ?,
                notification_mode = ?,
                daily_digest_hour = ?,
                vip_threshold = ?,
                auto_digest_push = ?,
                auto_star_push = ?,
                updated_at = ?
            WHERE id = 1
        """, (
            1 if new_enabled else 0,
            new_interval,
            new_max,
            new_mode,
            new_hour,
            new_vip,
            1 if new_digest else 0,
            1 if new_star else 0,
            now_iso
        ))
    return get_radar_settings()

# ── Topic Signal Tuning (Weights) ───────────────────────────

def get_all_topic_weights() -> List[Dict[str, Any]]:
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM user_topic_weights ORDER BY weight DESC, topic_tag ASC")
    rows = [dict(r) for r in cursor.fetchall()]
    conn.close()
    return rows

def get_topic_weight(tag: str) -> float:
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT weight, is_blocked, last_interacted_at FROM user_topic_weights WHERE topic_tag = ?", (tag.strip(),))
    row = cursor.fetchone()
    conn.close()
    if not row:
        return 1.0
    if row["is_blocked"]:
        return -999.0
    from app.radar.recommender import calculate_time_decay
    return calculate_time_decay(float(row["weight"]), row["last_interacted_at"])

def tune_topic_signal(tag: str, action: str) -> Dict[str, Any]:
    if action not in ("boost", "dampen", "mute", "reset"):
        raise ValueError("Unsupported topic action")
    with closing(get_db_connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        return _tune_topic_signal(conn, tag, action)


def _tune_topic_signal(conn, tag: str, action: str) -> Dict[str, Any]:
    """
    Tune topic signal without tacky emojis:
    - action 'boost' (Tune Up): weight += 0.5, boost_count += 1
    - action 'dampen' (Tune Down): weight -= 1.0, dampen_count += 1
    - action 'mute' (Shield / Block): is_blocked = 1, weight = -10.0
    - action 'reset': weight = 1.0, is_blocked = 0
    """
    clean_tag = tag.strip()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM user_topic_weights WHERE topic_tag = ?", (clean_tag,))
    row = cursor.fetchone()
    now_iso = datetime.now(timezone.utc).isoformat()

    if not row:
        cur_weight = 1.0
        b_count = 0
        d_count = 0
        blocked = 0
    else:
        from app.radar.recommender import calculate_time_decay
        cur_weight = calculate_time_decay(float(row["weight"]), row["last_interacted_at"])
        b_count = int(row["boost_count"])
        d_count = int(row["dampen_count"])
        blocked = int(row["is_blocked"])

    if action == "boost":
        new_weight = min(10.0, cur_weight + 0.5)
        b_count += 1
        blocked = 0
    elif action == "dampen":
        new_weight = max(-5.0, cur_weight - 1.0)
        d_count += 1
    elif action == "mute":
        new_weight = -10.0
        blocked = 1
    elif action == "reset":
        new_weight = 1.0
        blocked = 0
    else:
        new_weight = cur_weight

    cursor.execute("""
        INSERT INTO user_topic_weights (
            topic_tag, weight, boost_count, dampen_count, is_blocked, last_interacted_at
        ) VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(topic_tag) DO UPDATE SET
            weight = excluded.weight,
            boost_count = excluded.boost_count,
            dampen_count = excluded.dampen_count,
            is_blocked = excluded.is_blocked,
            last_interacted_at = excluded.last_interacted_at
    """, (clean_tag, new_weight, b_count, d_count, blocked, now_iso))

    return {
        "topic_tag": clean_tag,
        "weight": new_weight,
        "boost_count": b_count,
        "dampen_count": d_count,
        "is_blocked": blocked,
        "last_interacted_at": now_iso
    }

# ── Radar Events & Digests ──────────────────────────────────

def save_radar_event(data: Dict[str, Any]) -> str:
    conn = get_db_connection()
    cursor = conn.cursor()
    event_id = data.get("id") or f"evt_{uuid.uuid4().hex[:10]}"
    related_json = json.dumps(data.get("related_item_ids") or [])
    now_iso = datetime.now(timezone.utc).isoformat()
    cursor.execute("""
        INSERT INTO radar_events (
            id, title, summary, primary_item_id, related_item_ids, unique_source_count, score, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            title = excluded.title,
            summary = excluded.summary,
            related_item_ids = excluded.related_item_ids,
            unique_source_count = excluded.unique_source_count,
            score = excluded.score,
            updated_at = excluded.updated_at
    """, (
        event_id,
        data["title"],
        data["summary"],
        data["primary_item_id"],
        related_json,
        data.get("unique_source_count", 1),
        data.get("score", 1.0),
        now_iso,
        now_iso
    ))
    conn.commit()
    conn.close()
    return event_id

def save_radar_digest(data: Dict[str, Any]) -> str:
    conn = get_db_connection()
    cursor = conn.cursor()
    digest_id = data.get("id") or f"dig_{uuid.uuid4().hex[:10]}"
    items_json = json.dumps(data.get("item_ids") or [])
    now_iso = datetime.now(timezone.utc).isoformat()
    cursor.execute("""
        INSERT INTO radar_digests (
            id, title, digest_type, markdown_content, item_ids, created_at
        ) VALUES (?, ?, ?, ?, ?, ?)
    """, (
        digest_id,
        data["title"],
        data.get("digest_type", "evening"),
        data["markdown_content"],
        items_json,
        now_iso
    ))
    conn.commit()
    conn.close()
    return digest_id

def get_latest_radar_digests(limit: int = 10) -> List[Dict[str, Any]]:
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM radar_digests ORDER BY created_at DESC LIMIT ?", (limit,))
    rows = [dict(r) for r in cursor.fetchall()]
    conn.close()
    for r in rows:
        try:
            r["item_ids"] = json.loads(r["item_ids"])
        except Exception:
            r["item_ids"] = []
    return rows

def get_last_radar_digest_at(digest_type: str) -> Optional[str]:
    """created_at of the newest digest of this type (ISO text), or None."""
    with closing(get_db_connection()) as conn:
        row = conn.execute(
            "SELECT created_at FROM radar_digests WHERE digest_type = ? ORDER BY created_at DESC LIMIT 1",
            (digest_type,),
        ).fetchone()
    return row["created_at"] if row else None

def get_radar_items_updated_since(since_iso: str, limit: int = 200) -> List[Dict[str, Any]]:
    """Analyzed radar items whose row changed after since_iso (UTC ISO, the format save_item writes).

    updated_at, not created_at: a pending stub saved before the cutoff but analyzed after it
    keeps its old created_at, and only updated_at shows when its analysis landed.
    """
    with closing(get_db_connection()) as conn:
        rows = conn.execute("""
            SELECT * FROM items
            WHERE origin = 'radar' AND analysis_status = 'done' AND updated_at > ?
              AND archived_at IS NULL
            ORDER BY updated_at DESC LIMIT ?
        """, (since_iso, limit)).fetchall()
    items = []
    for row in rows:
        d = dict(row)
        try:
            d["tech_tags"] = json.loads(d["tech_tags"])
        except Exception:
            d["tech_tags"] = []
        items.append(d)
    return items

# ── Entity Fan-out & Citations DAO ──────────────────────────

def normalize_canonical_url(url: str) -> str:
    """The canonical form of a link (app/url_canon.py): tracking parameters dropped, one form
    per platform for YouTube, X, Threads and GitHub, other parameters kept."""
    from app.url_canon import canonical_url
    return canonical_url(url)

def find_item_by_canonical_or_url(url: str) -> Optional[Dict[str, Any]]:
    """Look up an existing item by canonical URL or matching git repo slug"""
    if not url:
        return None
    conn = get_db_connection()
    cursor = conn.cursor()

    # 1. Exact match on raw url
    cursor.execute("SELECT * FROM items WHERE url = ? LIMIT 1", (url,))
    row = cursor.fetchone()
    if row:
        conn.close()
        return _hydrate_item_row(row)

    # 2. Canonical match
    canon = normalize_canonical_url(url)
    if canon:
        m = re.match(r'^https?://(?:www\.)?github\.com/([^/]+)/([^/]+)', canon, re.IGNORECASE)
        if m:
            # Narrow SQL candidates but verify the exact normalized repo key.
            # Escaping LIKE metacharacters prevents '_' / '%' wildcard matches.
            slug = f"{m.group(1)}/{m.group(2)}"
            escaped = slug.replace("~", "~~").replace("%", "~%").replace("_", "~_")
            patterns = tuple(
                f"{scheme}://{host}/{escaped}%"
                for scheme in ("https", "http")
                for host in ("github.com", "www.github.com")
            )
            cursor.execute("""
                SELECT * FROM items
                WHERE lower(url) LIKE ? ESCAPE '~'
                   OR lower(url) LIKE ? ESCAPE '~'
                   OR lower(url) LIKE ? ESCAPE '~'
                   OR lower(url) LIKE ? ESCAPE '~'
            """, patterns)
            row = next(
                (candidate for candidate in cursor.fetchall()
                 if normalize_canonical_url(candidate["url"]) == canon),
                None,
            )
            if row:
                conn.close()
                return _hydrate_item_row(row)
        else:
            # Any other link: narrow with a piece every equivalent link contains, then
            # compare canonical forms (tracking parameters, youtu.be vs watch?v=, twitter vs x).
            from app.url_canon import search_key
            key = search_key(canon)
            if key:
                escaped = key.replace("~", "~~").replace("%", "~%").replace("_", "~_")
                cursor.execute("SELECT * FROM items WHERE lower(url) LIKE ? ESCAPE '~'", (f"%{escaped}%",))
                row = next(
                    (candidate for candidate in cursor.fetchall()
                     if normalize_canonical_url(candidate["url"]) == canon),
                    None,
                )
                if row:
                    conn.close()
                    return _hydrate_item_row(row)

        # Check if previously cited with this canonical URL
        cursor.execute("SELECT target_item_id FROM item_citations WHERE target_canonical_url = ? AND target_item_id IS NOT NULL LIMIT 1", (canon,))
        c_row = cursor.fetchone()
        if c_row and c_row["target_item_id"]:
            cursor.execute("SELECT * FROM items WHERE id = ? LIMIT 1", (c_row["target_item_id"],))
            row = cursor.fetchone()
            if row:
                conn.close()
                return _hydrate_item_row(row)

    conn.close()
    return None

def find_item_by_same_page(url: str) -> Optional[Dict[str, Any]]:
    """The item stored under `url` or under another link to the same page (tracking
    parameters, youtu.be vs watch?v=, twitter vs x). Unlike find_item_by_canonical_or_url it
    keeps GitHub pages apart, so a repository's new release is not taken for the repository."""
    from app.url_canon import canonical_url, search_key
    if not url:
        return None
    with closing(get_db_connection()) as conn:
        row = conn.execute("SELECT * FROM items WHERE url = ? LIMIT 1", (url,)).fetchone()
        if row is None:
            canon = canonical_url(url, repo_level=False)
            key = search_key(canon)
            if key:
                escaped = key.replace("~", "~~").replace("%", "~%").replace("_", "~_")
                candidates = conn.execute("SELECT * FROM items WHERE lower(url) LIKE ? ESCAPE '~'",
                                          (f"%{escaped}%",)).fetchall()
                row = next((c for c in candidates if canonical_url(c["url"], repo_level=False) == canon), None)
    if row is None:
        return None
    d = dict(row)
    try:
        d["tech_tags"] = json.loads(d["tech_tags"])
    except Exception:
        d["tech_tags"] = []
    return d


def save_citation(data: Dict[str, Any]) -> str:
    """Save or update citation relationship between a parent digest and a child entity"""
    conn = get_db_connection()
    cursor = conn.cursor()
    cit_id = data.get("id") or f"cit_{uuid.uuid4().hex[:10]}"
    now_iso = datetime.now(timezone.utc).isoformat()

    parent_id = data["source_parent_id"]
    canon_url = normalize_canonical_url(data.get("target_canonical_url", ""))
    target_item_id = data.get("target_item_id")
    target_name = data.get("target_name") or ""
    context = data.get("mention_context") or ""

    # Check if this exact relationship already recorded.
    # When canon_url is empty (unlinked [待確認] mention), match by target_name so
    # multiple unlinked mentions on the same parent do not overwrite each other.
    if canon_url:
        cursor.execute("""
            SELECT id FROM item_citations 
            WHERE source_parent_id = ? AND (target_canonical_url = ? OR (target_item_id = ? AND target_item_id IS NOT NULL))
            LIMIT 1
        """, (parent_id, canon_url, target_item_id))
    else:
        cursor.execute("""
            SELECT id FROM item_citations 
            WHERE source_parent_id = ? AND (
                (target_canonical_url = '' AND LOWER(target_name) = LOWER(?))
                OR (target_item_id = ? AND target_item_id IS NOT NULL)
            )
            LIMIT 1
        """, (parent_id, target_name, target_item_id))
    existing = cursor.fetchone()

    if existing:
        cit_id = existing["id"]
        cursor.execute("""
            UPDATE item_citations 
            SET target_item_id = COALESCE(?, target_item_id),
                target_name = COALESCE(NULLIF(?, ''), target_name),
                mention_context = COALESCE(NULLIF(?, ''), mention_context)
            WHERE id = ?
        """, (target_item_id, target_name, context, cit_id))
    else:
        cursor.execute("""
            INSERT INTO item_citations (
                id, target_item_id, source_parent_id, target_canonical_url, target_name, mention_context, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (cit_id, target_item_id, parent_id, canon_url, target_name, context, now_iso))

    conn.commit()
    conn.close()
    return cit_id

def get_citations_for_target(target_item_id: str) -> List[Dict[str, Any]]:
    """Return all parent digests/videos that cited this target item"""
    with read_connection() as conn:
        return [dict(r) for r in conn.execute("""
            SELECT c.id AS citation_id, c.mention_context, c.created_at AS cited_at,
                   i.id AS parent_id, i.title_l1 AS parent_title, i.url AS parent_url,
                   i.source_type AS parent_source_type, i.cover_image AS parent_cover,
                   i.author AS parent_author
            FROM item_citations c
            JOIN items i ON c.source_parent_id = i.id
            WHERE c.target_item_id = ?
            ORDER BY c.created_at DESC
        """, (target_item_id,)).fetchall()]

def get_sub_entities_for_parent(source_parent_id: str) -> List[Dict[str, Any]]:
    """Return all sub-projects cited/unpacked by this parent digest"""
    with read_connection() as conn:
        rows = [dict(r) for r in conn.execute("""
            SELECT c.id AS citation_id, c.target_item_id, c.target_canonical_url, c.target_name, c.mention_context,
                   i.title_l1, i.summary_l1, i.tech_tags, i.category_name, i.cover_image, i.url AS item_url
            FROM item_citations c
            LEFT JOIN items i ON c.target_item_id = i.id
            WHERE c.source_parent_id = ?
            ORDER BY c.created_at ASC
        """, (source_parent_id,)).fetchall()]
    for r in rows:
        if r.get("tech_tags"):
            try:
                r["tech_tags"] = json.loads(r["tech_tags"])
            except Exception:
                r["tech_tags"] = []
        else:
            r["tech_tags"] = []
    return rows


def get_related_items(item_id: str, limit: int = 4) -> List[Dict[str, Any]]:
    """Find semantically related items in the knowledge base using vector similarity.
    Falls back to tag/keyword matching if embeddings are absent.
    """
    candidates: List[Dict[str, Any]] = []
    try:
        from app.vector import get_item_embedding, search_similar_items
        emb = get_item_embedding(item_id)
        if emb:
            sim_results = search_similar_items(emb, limit=limit + 3, min_similarity=0.35)
            for r in sim_results:
                c_id = r["item_id"]
                if str(c_id) == str(item_id):
                    continue
                it = get_item_by_id(c_id)
                if it and not it.get("archived_at"):
                    candidates.append({
                        "id": it["id"],
                        "title_l1": it["title_l1"],
                        "summary_l1": it["summary_l1"],
                        "category_name": it.get("category_name", "Inbox"),
                        "source_type": it.get("source_type", "web"),
                        "tech_tags": it.get("tech_tags", []),
                        "similarity": r["similarity"],
                        "relation_type": "semantic"
                    })
                if len(candidates) >= limit:
                    break
    except Exception:
        pass

    # Fallback / supplement with tag overlap
    if len(candidates) < limit:
        curr = get_item_by_id(item_id)
        tags = curr.get("tech_tags") if curr else []
        existing_ids = {str(c["id"]) for c in candidates} | {str(item_id)}
        if tags and isinstance(tags, list):
            for tag in tags[:3]:
                if len(candidates) >= limit:
                    break
                items_with_tag = get_items(category=None, query=str(tag), limit=5)
                for it in items_with_tag:
                    if str(it["id"]) not in existing_ids:
                        candidates.append({
                            "id": it["id"],
                            "title_l1": it["title_l1"],
                            "summary_l1": it["summary_l1"],
                            "category_name": it.get("category_name", "Inbox"),
                            "source_type": it.get("source_type", "web"),
                            "tech_tags": it.get("tech_tags", []),
                            "similarity": 0.5,
                            "relation_type": "tag_overlap"
                        })
                        existing_ids.add(str(it["id"]))
                        if len(candidates) >= limit:
                            break

    return candidates[:limit]


def get_item_knowledge_graph(item_id: str) -> Dict[str, Any]:
    """Assemble an entity knowledge graph of nodes and edges surrounding the given item."""
    curr = get_item_by_id(item_id)
    if not curr:
        return {"nodes": [], "edges": []}

    nodes = [{
        "id": str(curr["id"]),
        "label": curr["title_l1"],
        "type": "center",
        "category": curr.get("category_name", "Inbox"),
        "url": curr.get("url", "")
    }]
    edges = []
    seen_nodes = {str(curr["id"])}

    # 1. Backlinks (parents citing this item)
    backlinks = get_citations_for_target(item_id)
    for b in backlinks:
        pid = str(b["parent_id"])
        if pid not in seen_nodes:
            nodes.append({
                "id": pid,
                "label": b.get("parent_title") or "引用來源",
                "type": "backlink",
                "category": b.get("parent_source_type", "web"),
                "url": b.get("parent_url", "")
            })
            seen_nodes.add(pid)
        edges.append({
            "source": pid,
            "target": str(curr["id"]),
            "relation": "cites",
            "context": b.get("mention_context", "")
        })

    # 2. Outbound entities (sub-projects mentioned)
    sub_ents = get_sub_entities_for_parent(item_id)
    for sub in sub_ents:
        target_id = sub.get("target_item_id")
        sub_id = str(target_id) if target_id else f"ent-{sub.get('citation_id')}"
        if sub_id not in seen_nodes:
            nodes.append({
                "id": sub_id,
                "label": sub.get("target_name") or sub.get("title_l1") or "實體項目",
                "type": "entity",
                "category": sub.get("category_name", "實體"),
                "url": sub.get("target_canonical_url", ""),
                "is_internal": target_id is not None
            })
            seen_nodes.add(sub_id)
        edges.append({
            "source": str(curr["id"]),
            "target": sub_id,
            "relation": "mentions",
            "context": sub.get("mention_context", "")
        })

    # 3. Semantic neighbors (vector similarity)
    related = get_related_items(item_id, limit=3)
    for rel in related:
        rid = str(rel["id"])
        if rid not in seen_nodes:
            nodes.append({
                "id": rid,
                "label": rel["title_l1"],
                "type": "semantic",
                "category": rel.get("category_name", "Inbox"),
                "similarity": rel.get("similarity", 0.0)
            })
            seen_nodes.add(rid)
        edges.append({
            "source": str(curr["id"]),
            "target": rid,
            "relation": "similar",
            "weight": rel.get("similarity", 0.0)
        })

    return {"nodes": nodes, "edges": edges}

# ── Ingest Tasks DAO (Hoarder Pattern / Persistent Queue) ──────

# Schema-preserving completion outbox: ingestion remains 'completed' while
# error_message stores a durable delivery cursor until the send succeeds.
# Delivery is at-least-once (a crash after remote success may resend).
_NOTIFY_PREFIX = "notify_v1:"
NOTIFICATION_PENDING = "notify_v1:pending:0"


def _parse_notification_state(value: Optional[str]):
    if not value or not value.startswith(_NOTIFY_PREFIX):
        return None
    parts = value.split(":", 4)
    if len(parts) < 3 or parts[1] not in {"pending", "inflight", "retry"}:
        return None
    try:
        attempts = int(parts[2])
        due = int(parts[3]) if parts[1] == "retry" and len(parts) > 3 else 0
    except ValueError:
        return None
    return parts[1], attempts, due


def claim_completion_notification(task_id: Optional[str] = None, now_epoch: Optional[int] = None):
    """Claim one due delivery with SQLite's write lock (never rerun the LLM)."""
    import time

    now_epoch = int(time.time()) if now_epoch is None else now_epoch
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        query = """
            SELECT * FROM ingest_tasks
            WHERE status = 'completed' AND error_message GLOB 'notify_v1:*'
        """
        params = ()
        if task_id:
            query += " AND id = ?"
            params = (task_id,)
        query += " ORDER BY updated_at ASC"
        for row in conn.execute(query, params).fetchall():
            state = _parse_notification_state(row["error_message"])
            if not state or state[0] == "inflight":
                continue
            if state[0] == "retry" and state[2] > now_epoch:
                continue
            marker = f"notify_v1:inflight:{state[1]}"
            updated = conn.execute("""
                UPDATE ingest_tasks SET error_message = ?, updated_at = ?
                WHERE id = ? AND status = 'completed' AND error_message = ?
            """, (marker, datetime.now(timezone.utc).isoformat(),
                  row["id"], row["error_message"]))
            if updated.rowcount:
                claimed = dict(row)
                claimed["error_message"] = marker
                conn.commit()
                return claimed
        conn.commit()
        return None
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def finish_completion_notification(task_id: str, claim_marker: str, error: Optional[str] = None) -> bool:
    """Clear a successful delivery or persist a capped exponential retry."""
    import time

    state = _parse_notification_state(claim_marker)
    if not state or state[0] != "inflight":
        raise ValueError("Expected a claimed completion notification")
    next_marker = None
    if error is not None:
        attempts = state[1] + 1
        delay = min(30 * (2 ** min(attempts - 1, 7)), 3600)
        due = int(time.time()) + delay
        detail = str(error).replace("\n", " ").replace("\r", " ")[:160]
        next_marker = f"notify_v1:retry:{attempts}:{due}:{detail}"
    with closing(get_db_connection()) as conn, conn:
        updated = conn.execute("""
            UPDATE ingest_tasks SET error_message = ?, updated_at = ?
            WHERE id = ? AND status = 'completed' AND error_message = ?
        """, (next_marker, datetime.now(timezone.utc).isoformat(),
              task_id, claim_marker))
        return updated.rowcount > 0

def create_ingest_task(
    url: str,
    source: str = "telegram",
    chat_id: Optional[Any] = None,
    message_id: Optional[int] = None,
    dedupe_key: Optional[str] = None,
    category: Optional[str] = None,
    user_note: str = "",
    intent: str = "read",
    target_project: str = "",
) -> Dict[str, Any]:
    """Persist a task, deduplicating replayed upstream messages without a migration."""
    conn = get_db_connection()
    cursor = conn.cursor()
    task_id = (uuid.uuid5(uuid.NAMESPACE_URL, f"omnikeep:{source}:{chat_id}:{dedupe_key}").hex[:12]
               if dedupe_key is not None else uuid.uuid4().hex[:12])
    now_iso = datetime.now(timezone.utc).isoformat()
    cursor.execute("""
        INSERT OR IGNORE INTO ingest_tasks (
            id, url, source, chat_id, message_id, status, category,
            user_note, intent, target_project, created_at, updated_at
        )
        VALUES (?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?, ?)
    """, (
        task_id, url.strip(), source, chat_id, message_id, (category or None),
        user_note or "", intent or "read", target_project or "", now_iso, now_iso,
    ))
    conn.commit()
    row = conn.execute("SELECT * FROM ingest_tasks WHERE id = ?", (task_id,)).fetchone()
    conn.close()
    res = dict(row)
    if isinstance(chat_id, int) and res.get("chat_id") is not None:
        try:
            res["chat_id"] = int(res["chat_id"])
        except (ValueError, TypeError):
            pass
    return res


def set_ingest_task_message_id(task_id: str, message_id: int) -> bool:
    """Attach the receipt after durable intake; restore delivery if work finished first."""
    with closing(get_db_connection()) as conn, conn:
        updated = conn.execute("""
            UPDATE ingest_tasks
            SET message_id = ?,
                error_message = CASE
                    WHEN status = 'completed' AND error_message IS NULL THEN ?
                    ELSE error_message
                END,
                updated_at = ?
            WHERE id = ? AND message_id IS NULL
        """, (message_id, NOTIFICATION_PENDING,
              datetime.now(timezone.utc).isoformat(), task_id))
        return updated.rowcount > 0

def claim_next_task() -> Optional[Dict[str, Any]]:
    """Atomically fetch and lock the oldest queued task into 'processing' status"""
    conn = get_db_connection()
    cursor = conn.cursor()
    now_iso = datetime.now(timezone.utc).isoformat()
    try:
        cursor.execute("BEGIN IMMEDIATE")
        cursor.execute("""
            UPDATE ingest_tasks
            SET status = 'processing', updated_at = ?
            WHERE id = (
                SELECT id FROM ingest_tasks
                WHERE status = 'queued'
                  AND (
                      source != 'telegram'
                      OR chat_id IS NULL
                      OR message_id IS NOT NULL
                      OR datetime(created_at) <= datetime('now', '-5 seconds')
                  )
                ORDER BY created_at ASC
                LIMIT 1
            )
            RETURNING *
        """, (now_iso,))
        row = cursor.fetchone()
        conn.commit()
        if row:
            return dict(row)
        return None
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

def update_task_status(
    task_id: str,
    status: str,
    item_id: Optional[str] = None,
    error_message: Optional[str] = None
) -> bool:
    """Update task lifecycle state (completed, failed, processing)"""
    conn = get_db_connection()
    cursor = conn.cursor()
    now_iso = datetime.now(timezone.utc).isoformat()
    cursor.execute("""
        UPDATE ingest_tasks
        SET status = ?,
            item_id = COALESCE(?, item_id),
            error_message = CASE
                WHEN ? = 'completed' AND (
                    (source = 'telegram' AND chat_id IS NOT NULL AND message_id IS NOT NULL)
                    OR (source = 'line' AND chat_id IS NOT NULL)
                ) THEN ?
                ELSE ?
            END,
            updated_at = ?
        WHERE id = ?
    """, (status, item_id, status, NOTIFICATION_PENDING,
          error_message, now_iso, task_id))
    changed = cursor.rowcount > 0
    conn.commit()
    conn.close()
    return changed

def get_ingest_task(task_id: str) -> Optional[Dict[str, Any]]:
    """Retrieve task by id"""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM ingest_tasks WHERE id = ?", (task_id,))
    row = cursor.fetchone()
    conn.close()
    return dict(row) if row else None


def find_item_id_by_telegram_message(chat_id: Any, message_id: int) -> Optional[str]:
    """Locate the saved item_id corresponding to a Telegram card or receipt message."""
    if chat_id is None or message_id is None:
        return None
    with closing(get_db_connection()) as conn:
        row = conn.execute(
            """
            SELECT item_id FROM ingest_tasks
            WHERE source = 'telegram'
              AND CAST(chat_id AS TEXT) = ?
              AND message_id = ?
              AND item_id IS NOT NULL
            ORDER BY updated_at DESC
            LIMIT 1
            """,
            (str(chat_id), int(message_id)),
        ).fetchone()
    return str(row["item_id"]) if row and row["item_id"] else None

def reset_stale_tasks(exclusive_owner: bool = False) -> int:
    """Recover interrupted work only while no other process owns this DB queue."""
    if not exclusive_owner:
        from app.file_lock import FileLock
        ownership = FileLock(settings.DATABASE_PATH + ".worker.lock")
        if not ownership.acquire():
            return 0
        try:
            return reset_stale_tasks(exclusive_owner=True)
        finally:
            ownership.release()
    conn = get_db_connection()
    cursor = conn.cursor()
    now_iso = datetime.now(timezone.utc).isoformat()
    cursor.execute("""
        UPDATE ingest_tasks
        SET status = 'queued',
            retry_count = retry_count + 1,
            updated_at = ?
        WHERE status = 'processing'
    """, (now_iso,))
    count = cursor.rowcount
    # A crash during delivery must restore only the notification, never
    # the completed ingestion or its LLM retry counter.
    cursor.execute("""
        UPDATE ingest_tasks
        SET error_message = replace(error_message, 'notify_v1:inflight:', 'notify_v1:pending:'),
            updated_at = ?
        WHERE status = 'completed' AND error_message GLOB 'notify_v1:inflight:*'
    """, (now_iso,))
    conn.commit()
    conn.close()
    return count

# ── User Settings DAO (Heartbeat / Quiet A/B Mode) ──────────────

def get_user_setting(user_id: Any, default_mode: str = "heartbeat") -> str:
    """Retrieve interaction mode ('heartbeat' or 'quiet') for a given user/chat"""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT interaction_mode FROM user_settings WHERE user_id = ?", (str(user_id),))
    row = cursor.fetchone()
    conn.close()
    if row and row["interaction_mode"]:
        return row["interaction_mode"]
    return default_mode

def set_user_setting(user_id: Any, interaction_mode: str) -> bool:
    """Save or update interaction mode preference"""
    mode = interaction_mode.lower().strip()
    if mode not in ("heartbeat", "quiet"):
        mode = "heartbeat"
    conn = get_db_connection()
    cursor = conn.cursor()
    now_iso = datetime.now(timezone.utc).isoformat()
    cursor.execute("""
        INSERT INTO user_settings (user_id, interaction_mode, created_at, updated_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
            interaction_mode = excluded.interaction_mode,
            updated_at = excluded.updated_at
    """, (str(user_id), mode, now_iso, now_iso))
    conn.commit()
    conn.close()
    return True


# ── Interest Profile DAO (A-minimal: profile-in-prompt) ───────────

MAX_PROFILE_CHARS = 2000

def get_interest_profile_record() -> Dict[str, Any]:
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT profile_text, updated_at FROM user_interest_profile WHERE id = 1")
    row = cursor.fetchone()
    conn.close()
    if not row:
        return {"profile": "", "updated_at": None}
    return {"profile": row["profile_text"] or "", "updated_at": row["updated_at"]}

def get_interest_profile() -> str:
    return get_interest_profile_record()["profile"]

def set_interest_profile(text: str) -> bool:
    clean = (text or "").strip()[:MAX_PROFILE_CHARS]
    conn = get_db_connection()
    cursor = conn.cursor()
    now_iso = datetime.now(timezone.utc).isoformat()
    cursor.execute("""
        INSERT INTO user_interest_profile (id, profile_text, updated_at)
        VALUES (1, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            profile_text = excluded.profile_text,
            updated_at = excluded.updated_at
    """, (clean, now_iso))
    conn.commit()
    conn.close()
    return True

def get_pending_analysis_items(limit: int = 10) -> List[Dict[str, Any]]:
    """Radar stubs saved past the analysis cap, oldest first (backfill queue). An archived
    stub is not analysed: archiving it said it is not wanted."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT * FROM items
        WHERE origin = 'radar' AND analysis_status = 'pending' AND archived_at IS NULL
        ORDER BY created_at ASC LIMIT ?
    """, (limit,))
    rows = []
    for r in cursor.fetchall():
        d = dict(r)
        try:
            d["tech_tags"] = json.loads(d["tech_tags"])
        except Exception:
            d["tech_tags"] = []
        rows.append(d)
    conn.close()
    return rows


# ── Dream Pass (Taste Self-Reflection) DAO ──────────────────────

def create_dreampass_proposal(observations: str, suggested_profile: str, diff_summary: str, current_profile: str = "") -> int:
    conn = get_db_connection()
    cursor = conn.cursor()
    now_iso = datetime.now(timezone.utc).isoformat()
    cursor.execute("""
        INSERT INTO profile_dreampass_proposals
        (status, observations, suggested_profile, diff_summary, current_profile, created_at)
        VALUES ('pending', ?, ?, ?, ?, ?)
    """, (observations.strip(), suggested_profile.strip(), diff_summary.strip(), current_profile.strip(), now_iso))
    conn.commit()
    prop_id = cursor.lastrowid
    conn.close()
    return prop_id

def get_latest_dreampass_proposal(status: Optional[str] = None) -> Optional[Dict[str, Any]]:
    conn = get_db_connection()
    cursor = conn.cursor()
    if status:
        cursor.execute("SELECT * FROM profile_dreampass_proposals WHERE status = ? ORDER BY id DESC LIMIT 1", (status,))
    else:
        cursor.execute("SELECT * FROM profile_dreampass_proposals ORDER BY id DESC LIMIT 1")
    row = cursor.fetchone()
    conn.close()
    return dict(row) if row else None

def get_dreampass_proposal(proposal_id: int) -> Optional[Dict[str, Any]]:
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM profile_dreampass_proposals WHERE id = ?", (proposal_id,))
    row = cursor.fetchone()
    conn.close()
    return dict(row) if row else None

def apply_dreampass_proposal(proposal_id: int) -> bool:
    prop = get_dreampass_proposal(proposal_id)
    if not prop or prop["status"] != "pending":
        return False
    # Update interest profile
    set_interest_profile(prop["suggested_profile"])
    now_iso = datetime.now(timezone.utc).isoformat()
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("""
        UPDATE profile_dreampass_proposals
        SET status = 'applied', applied_at = ?
        WHERE id = ?
    """, (now_iso, proposal_id))
    conn.commit()
    conn.close()
    return True

def dismiss_dreampass_proposal(proposal_id: int) -> bool:
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("""
        UPDATE profile_dreampass_proposals
        SET status = 'dismissed'
        WHERE id = ? AND status = 'pending'
    """, (proposal_id,))
    changed = cursor.rowcount > 0
    conn.commit()
    conn.close()
    return changed

def get_recent_taste_signals(days: int = 7) -> Dict[str, Any]:
    """Aggregates interactions (stars, boosts, dampens, reads) and positive/negative items."""
    conn = get_db_connection()
    cursor = conn.cursor()
    # 1. Behavior counts
    cursor.execute("""
        SELECT event_type, COUNT(*) AS c FROM behavior_events
        WHERE julianday(created_at) > julianday('now', ?)
        GROUP BY event_type
    """, (f"-{days} days",))
    event_counts = {r["event_type"]: r["c"] for r in cursor.fetchall()}

    # 2. Positively engaged items (starred or boosted) - Zero pollution for professional profile
    cursor.execute("""
        SELECT DISTINCT i.id, i.title_l1, i.summary_l1, i.tech_tags, i.category_name, i.source_type
        FROM items i
        LEFT JOIN behavior_events b ON b.item_id = i.id
        WHERE (i.is_starred = 1 OR b.event_type IN ('swipe_star', 'boost', 'open_snapshot'))
          AND julianday(i.created_at) > julianday('now', ?)
          AND (i.category_name IS NULL OR i.category_name NOT IN ('生活娛樂', '迷因語錄', '美食', '旅遊', '隔離區'))
        ORDER BY i.created_at DESC LIMIT 20
    """, (f"-{days} days",))
    from app import outbound
    positive_items = []
    for r in cursor.fetchall():
        d = dict(r)
        if not outbound.visible(d, db=conn):
            continue
        try:
            d["tech_tags"] = json.loads(d["tech_tags"]) if d["tech_tags"] else []
        except Exception:
            d["tech_tags"] = []
        positive_items.append(d)

    # 3. Negatively engaged items (dampened or muted)
    cursor.execute("""
        SELECT DISTINCT i.id, i.title_l1, i.tech_tags, b.event_type
        FROM behavior_events b
        JOIN items i ON b.item_id = i.id
        WHERE b.event_type IN ('dampen', 'mute', 'swipe_down')
          AND julianday(b.created_at) > julianday('now', ?)
          AND (i.category_name IS NULL OR i.category_name NOT IN ('生活娛樂', '迷因語錄', '美食', '旅遊', '隔離區'))
        ORDER BY b.created_at DESC LIMIT 15
    """, (f"-{days} days",))
    negative_items = []
    for r in cursor.fetchall():
        d = dict(r)
        if not outbound.visible(d, db=conn):
            continue
        try:
            d["tech_tags"] = json.loads(d["tech_tags"]) if d["tech_tags"] else []
        except Exception:
            d["tech_tags"] = []
        negative_items.append(d)

    # 4. Top radar topic weights
    cursor.execute("SELECT topic_tag, weight FROM user_topic_weights WHERE is_blocked = 0 ORDER BY weight DESC LIMIT 10")
    top_topics = [{"tag": r["topic_tag"], "weight": r["weight"]} for r in cursor.fetchall()]

    conn.close()
    return {
        "event_counts": event_counts,
        "positive_items": positive_items,
        "negative_items": negative_items,
        "top_topics": top_topics,
        "window_days": days,
    }


# ── Hard Rules Engine DAO ───────────────────────────────────────

def create_rule(name: str, field: str, operator: str, value: str,
                action_type: str, action_value: str = "",
                priority: int = 10, is_active: int = 1) -> int:
    conn = get_db_connection()
    cursor = conn.cursor()
    now_iso = datetime.now(timezone.utc).isoformat()
    cursor.execute("""
        INSERT INTO rules (name, field, operator, value, action_type, action_value, priority, is_active, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (name.strip(), field.strip().lower(), operator.strip().lower(), value.strip(),
          action_type.strip().lower(), (action_value or "").strip(), priority, is_active, now_iso, now_iso))
    conn.commit()
    rule_id = cursor.lastrowid
    conn.close()
    return rule_id

def get_all_rules(active_only: bool = False) -> List[Dict[str, Any]]:
    conn = get_db_connection()
    cursor = conn.cursor()
    if active_only:
        cursor.execute("SELECT * FROM rules WHERE is_active = 1 ORDER BY priority ASC, id ASC")
    else:
        cursor.execute("SELECT * FROM rules ORDER BY priority ASC, id ASC")
    rows = [dict(r) for r in cursor.fetchall()]
    conn.close()
    return rows

def get_rule(rule_id: int) -> Optional[Dict[str, Any]]:
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM rules WHERE id = ?", (rule_id,))
    row = cursor.fetchone()
    conn.close()
    return dict(row) if row else None

def update_rule(rule_id: int, updates: Dict[str, Any]) -> bool:
    allowed = {"name", "is_active", "priority", "field", "operator", "value", "action_type", "action_value"}
    clean_updates = {k: v for k, v in updates.items() if k in allowed}
    if not clean_updates:
        return False
    clean_updates["updated_at"] = datetime.now(timezone.utc).isoformat()
    conn = get_db_connection()
    cursor = conn.cursor()
    set_clause = ", ".join(f"{k} = ?" for k in clean_updates)
    params = list(clean_updates.values()) + [rule_id]
    cursor.execute(f"UPDATE rules SET {set_clause} WHERE id = ?", params)
    changed = cursor.rowcount > 0
    conn.commit()
    conn.close()
    return changed

def delete_rule(rule_id: int) -> bool:
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM rules WHERE id = ?", (rule_id,))
    changed = cursor.rowcount > 0
    conn.commit()
    conn.close()
    return changed




# ── Watch Targets DAO (Local Proposal Engine) ────────────────────

WATCH_READ_KEYS = ["filenames", "readme", "deps", "code", "git"]
WATCH_OUTBOUND_KEYS = ["summary", "docs", "deps", "code", "git"]

WATCH_PRESETS = {
    "open": {
        "read": {k: True for k in WATCH_READ_KEYS},
        "outbound": {k: True for k in WATCH_OUTBOUND_KEYS},
    },
    "balanced": {
        "read": {"filenames": True, "readme": True, "deps": True, "code": False, "git": False},
        "outbound": {"summary": True, "docs": True, "deps": True, "code": False, "git": False},
    },
    "strict": {
        "read": {"filenames": True, "readme": True, "deps": False, "code": False, "git": False},
        "outbound": {"summary": True, "docs": False, "deps": False, "code": False, "git": False},
    },
}

def _normalize_toggle_map(raw: Any, keys: List[str]) -> Dict[str, bool]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw.strip() else {}
        except (ValueError, TypeError):
            raw = {}
    if not isinstance(raw, dict):
        raw = {}
    return {k: bool(raw.get(k, False)) for k in keys}

def _target_row_to_dict(row: Any) -> Dict[str, Any]:
    d = dict(row)
    d["read_scope"] = _normalize_toggle_map(d.get("read_scope"), WATCH_READ_KEYS)
    d["outbound_consent"] = _normalize_toggle_map(d.get("outbound_consent"), WATCH_OUTBOUND_KEYS)
    d["is_active"] = bool(d.get("is_active"))
    return d

def add_watch_target(name: str, path: str, target_type: str = "folder",
                     preset: str = "balanced", read_scope: Optional[Dict] = None,
                     outbound_consent: Optional[Dict] = None) -> Dict[str, Any]:
    tid = uuid.uuid4().hex[:12]
    if preset in WATCH_PRESETS and read_scope is None and outbound_consent is None:
        p = WATCH_PRESETS[preset]
        read_scope, outbound_consent = p["read"], p["outbound"]
    read_scope = _normalize_toggle_map(read_scope or {}, WATCH_READ_KEYS)
    outbound_consent = _normalize_toggle_map(outbound_consent or {}, WATCH_OUTBOUND_KEYS)
    conn = get_db_connection()
    cursor = conn.cursor()
    now_iso = datetime.now(timezone.utc).isoformat()
    cursor.execute("""
        INSERT INTO watch_targets (id, name, target_type, path, preset, read_scope,
                                   outbound_consent, is_active, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
    """, (tid, name.strip(), target_type, str(path), preset,
          json.dumps(read_scope), json.dumps(outbound_consent), now_iso, now_iso))
    conn.commit()
    conn.close()
    return {"id": tid, "name": name.strip(), "path": str(path), "target_type": target_type,
            "preset": preset, "read_scope": read_scope, "outbound_consent": outbound_consent,
            "is_active": True}

def get_watch_targets(active_only: bool = False) -> List[Dict[str, Any]]:
    conn = get_db_connection()
    cursor = conn.cursor()
    q = "SELECT * FROM watch_targets"
    if active_only:
        q += " WHERE is_active = 1"
    q += " ORDER BY created_at ASC"
    cursor.execute(q)
    rows = [_target_row_to_dict(r) for r in cursor.fetchall()]
    conn.close()
    return rows

def get_watch_target(target_id: str) -> Optional[Dict[str, Any]]:
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM watch_targets WHERE id = ?", (target_id,))
    row = cursor.fetchone()
    conn.close()
    return _target_row_to_dict(row) if row else None

def update_watch_target(target_id: str, updates: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    updates = dict(updates)
    if "read_scope" in updates:
        updates["read_scope"] = json.dumps(_normalize_toggle_map(updates["read_scope"], WATCH_READ_KEYS))
    if "outbound_consent" in updates:
        updates["outbound_consent"] = json.dumps(_normalize_toggle_map(updates["outbound_consent"], WATCH_OUTBOUND_KEYS))
    if "is_active" in updates:
        updates["is_active"] = 1 if updates["is_active"] else 0
    allowed = {"name", "path", "target_type", "preset", "read_scope", "outbound_consent",
               "is_active", "last_scan_at", "fingerprint_item_id", "fingerprint_version"}
    fields = {key: value for key, value in updates.items() if key in allowed}
    if fields:
        with closing(get_db_connection()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            fingerprint = fields.get("fingerprint_item_id")
            if fingerprint and not conn.execute("SELECT 1 FROM items WHERE id = ?", (fingerprint,)).fetchone():
                raise ValueError("Unknown fingerprint item")
            fields["updated_at"] = datetime.now(timezone.utc).isoformat()
            sets = ", ".join(f"{key} = ?" for key in fields)
            conn.execute(f"UPDATE watch_targets SET {sets} WHERE id = ?", [*fields.values(), target_id])
    return get_watch_target(target_id)


def delete_watch_target(target_id: str) -> bool:
    with closing(get_db_connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        # Preserve existing proposal cards and decisions, detach the removed target.
        conn.execute("UPDATE proposals SET target_id = NULL WHERE target_id = ?", (target_id,))
        return conn.execute("DELETE FROM watch_targets WHERE id = ?", (target_id,)).rowcount > 0

# ── Proposals DAO (glass-box suggestion cards) ───────────────────

def proposal_seen(dedup_key: str, conn=None) -> bool:
    if conn is None:
        with closing(get_db_connection()) as owned:
            return proposal_seen(dedup_key, owned)
    return conn.execute("""
        SELECT 1 FROM proposals WHERE dedup_key = ?
        AND julianday(created_at) > julianday('now', '-30 days') LIMIT 1
    """, (dedup_key,)).fetchone() is not None


def save_proposal(proposal: Dict[str, Any], item_data=None) -> Optional[Dict[str, Any]]:
    """Atomically deduplicate and save both the card and proposal, without a migration."""
    with closing(get_db_connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if proposal.get("dedup_key") and proposal_seen(proposal["dedup_key"], conn):
            return None
        target_id = proposal.get("target_id")
        if target_id and not conn.execute("SELECT 1 FROM watch_targets WHERE id = ?", (target_id,)).fetchone():
            raise ValueError("Unknown proposal target")
        item_id = _save_item(conn, item_data) if item_data is not None else proposal["item_id"]
        if not conn.execute("SELECT 1 FROM items WHERE id = ?", (item_id,)).fetchone():
            raise ValueError("Unknown proposal item")
        pid = uuid.uuid4().hex[:12]
        conn.execute("""
            INSERT INTO proposals (id, item_id, target_id, proposal_type, impact, confidence,
                                   effort, status, dedup_key, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
        """, (pid, item_id, target_id, proposal.get("proposal_type", "risk"),
              float(proposal.get("impact", 5)), float(proposal.get("confidence", 5)),
              float(proposal.get("effort", 5)), proposal.get("dedup_key"), datetime.now(timezone.utc).isoformat()))
        return dict(conn.execute("SELECT * FROM proposals WHERE id = ?", (pid,)).fetchone())


def get_proposal(proposal_id: str) -> Optional[Dict[str, Any]]:
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM proposals WHERE id = ?", (proposal_id,))
    row = cursor.fetchone()
    conn.close()
    return dict(row) if row else None

def get_proposals(status: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
    conn = get_db_connection()
    cursor = conn.cursor()
    if status:
        cursor.execute(
            "SELECT * FROM proposals WHERE status = ? ORDER BY created_at DESC LIMIT ?",
            (status, limit))
    else:
        cursor.execute("SELECT * FROM proposals ORDER BY created_at DESC LIMIT ?", (limit,))
    rows = [dict(r) for r in cursor.fetchall()]
    conn.close()
    return rows

def decide_proposal(proposal_id: str, status: str,
                    corrections: Optional[Dict[str, float]] = None,
                    reason: str = "") -> Optional[Dict[str, Any]]:
    if status not in ("approved", "dismissed"):
        return None
    conn = get_db_connection()
    cursor = conn.cursor()
    sets = ["status = ?", "decided_at = ?"]
    vals: list = [status, datetime.now(timezone.utc).isoformat()]
    if corrections:
        for k in ("impact", "confidence", "effort"):
            if k in corrections and corrections[k] is not None:
                sets.append(f"user_{k} = ?")
                vals.append(float(corrections[k]))
    if reason:
        sets.append("correction_reason = ?")
        vals.append(reason)
    vals.append(proposal_id)
    cursor.execute(f"UPDATE proposals SET {', '.join(sets)} WHERE id = ?", vals)
    conn.commit()
    ok = cursor.rowcount > 0
    conn.close()
    return get_proposal(proposal_id) if ok else None


def reopen_proposal(proposal_id: str) -> Optional[Dict[str, Any]]:
    """單步撤銷（Undo）：把剛決定的提案退回 pending 狀態，不改歷史分數校正外之其他資料。"""
    with closing(get_db_connection()) as conn, conn:
        cur = conn.execute(
            "UPDATE proposals SET status = 'pending', decided_at = NULL WHERE id = ?",
            (proposal_id,),
        )
        if cur.rowcount <= 0:
            return None
        row = conn.execute("SELECT * FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
    return dict(row) if row else None

# ── Backup Runs DAO ──────────────────────────────────────────────

def log_backup_run(sink: str, status: str, file_path: str = "",
                   size_bytes: int = 0, error: str = "") -> Dict[str, Any]:
    rid = uuid.uuid4().hex[:12]
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("""
        INSERT INTO backup_runs (id, sink, status, file_path, size_bytes, error, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    """, (rid, sink, status, file_path, int(size_bytes), error,
          datetime.now(timezone.utc).isoformat()))
    conn.commit()
    conn.close()
    return {"id": rid, "sink": sink, "status": status, "file_path": file_path,
            "size_bytes": size_bytes, "error": error}

def get_backup_runs(limit: int = 10) -> List[Dict[str, Any]]:
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM backup_runs ORDER BY created_at DESC LIMIT ?", (limit,))
    rows = [dict(r) for r in cursor.fetchall()]
    conn.close()
    return rows

# ── Behavior Events DAO (P1 swipe/click/view fuel) ───────────────
# Design rule: swipe_up/down/star are TRAINING LABELS; snooze ("稍後")
# re-queues only and must NEVER be used as a training label.

SWIPE_LABEL_EVENTS = ("swipe_up", "swipe_down", "swipe_star")

def record_swipe(event_type: str, item_id: str, source: str = "api", meta=None):
    """Exactly one training decision per item; label, weights and item state commit together."""
    if event_type not in (*SWIPE_LABEL_EVENTS, "snooze"):
        raise ValueError("Unsupported swipe event")
    with closing(get_db_connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        item = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
        if not item:
            raise ValueError("Unknown item")
        # 只有訓練標籤受「每項唯一決策」去重；snooze 是非標籤再排隊，絕不可誤回舊訓練標籤的 event_id
        if event_type in SWIPE_LABEL_EVENTS:
            prior = conn.execute(
                "SELECT id, event_type FROM behavior_events WHERE item_id = ? AND event_type IN ('swipe_up','swipe_down','swipe_star') LIMIT 1",
                (item_id,),
            ).fetchone()
            if prior:
                return {**dict(prior), "duplicate": True}
        now = datetime.now(timezone.utc).isoformat()
        prev_state = {
            "is_read": int(item["is_read"] or 0),
            "is_starred": int(item["is_starred"] or 0),
            "archived_at": item["archived_at"],
            "intent": item["intent"] or "read",
        }
        topic_snapshots: Dict[str, Any] = {}
        tags_clean: List[str] = []
        if event_type in SWIPE_LABEL_EVENTS:
            try:
                raw_tags = json.loads(item["tech_tags"] or "[]")
            except (ValueError, TypeError):
                raw_tags = []
            tags_clean = list(dict.fromkeys(str(tag).strip() for tag in (raw_tags if isinstance(raw_tags, list) else []) if str(tag).strip()))
            for tag in tags_clean:
                wrow = conn.execute(
                    "SELECT weight, boost_count, dampen_count, is_blocked, last_interacted_at FROM user_topic_weights WHERE topic_tag = ?",
                    (tag,),
                ).fetchone()
                topic_snapshots[tag] = dict(wrow) if wrow else None
        prev_state["topic_weights"] = topic_snapshots
        stored_meta = dict(meta or {})
        # updated_at orders the lists and tells the digest what is newly analysed: undo puts it back too.
        stored_meta["_undo"] = {**prev_state, "updated_at": item["updated_at"]}
        cursor = conn.execute(
            "INSERT INTO behavior_events (event_type, item_id, source, meta, created_at) VALUES (?, ?, ?, ?, ?)",
            (event_type, item_id, source, json.dumps(stored_meta, ensure_ascii=False), now),
        )
        if event_type in SWIPE_LABEL_EVENTS:
            for tag in tags_clean:
                _tune_topic_signal(conn, tag, "dampen" if event_type == "swipe_down" else "boost")
            # 想看 on a radar card keeps it unread: it moves from the radar to the main inbox (curated_sql).
            # 左滑 (swipe_down) archives the item immediately so skipped items do not clutter the all-items list;
            # single-step undo restores prev_state["archived_at"].
            # Like other metadata toggles (update_item_field, set_items_archived), swipes leave updated_at
            # untouched so kept cards stay in their original chronological slot and are not treated as newly analysed.
            conn.execute(
                """
                UPDATE items
                SET is_read = CASE WHEN ? = 'swipe_up' AND origin = 'radar' THEN 0 ELSE 1 END,
                    is_starred = CASE WHEN ? = 'swipe_star' THEN 1 WHEN ? = 'swipe_down' THEN 0 ELSE is_starred END,
                    archived_at = CASE
                        WHEN ? = 'swipe_down' THEN COALESCE(archived_at, ?)
                        WHEN ? IN ('swipe_up', 'swipe_star') THEN NULL
                        ELSE archived_at
                    END
                WHERE id = ?
                """,
                (event_type, event_type, event_type, event_type, now, event_type, item_id),
            )
        return {"id": cursor.lastrowid, "event_type": event_type, "duplicate": False, "prev_state": prev_state}


def undo_swipe_event(event_id: int) -> Optional[Dict[str, Any]]:
    """單步撤銷滑卡行為：移除該筆 behavior_events、原值還原 items 與 user_topic_weights 整列（絕不破壞封鎖與不對稱權重）。"""
    with closing(get_db_connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        ev = conn.execute("SELECT * FROM behavior_events WHERE id = ?", (int(event_id),)).fetchone()
        if not ev:
            return None
        ev_type = str(ev["event_type"] or "")
        item_id = ev["item_id"]
        if ev_type not in (*SWIPE_LABEL_EVENTS, "snooze") or not item_id:
            return None
        try:
            meta = json.loads(ev["meta"] or "{}")
        except (ValueError, TypeError):
            meta = {}
        prev = meta.get("_undo") if isinstance(meta, dict) else None
        item = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
        conn.execute("DELETE FROM behavior_events WHERE id = ?", (int(event_id),))
        now = datetime.now(timezone.utc).isoformat()
        if item and isinstance(prev, dict):
            tw_snap = prev.get("topic_weights")
            if isinstance(tw_snap, dict):
                for tag, orig in tw_snap.items():
                    if orig is None:
                        conn.execute("DELETE FROM user_topic_weights WHERE topic_tag = ?", (tag,))
                    elif isinstance(orig, dict):
                        conn.execute(
                            """
                            INSERT INTO user_topic_weights (
                                topic_tag, weight, boost_count, dampen_count, is_blocked, last_interacted_at
                            ) VALUES (?, ?, ?, ?, ?, ?)
                            ON CONFLICT(topic_tag) DO UPDATE SET
                                weight = excluded.weight,
                                boost_count = excluded.boost_count,
                                dampen_count = excluded.dampen_count,
                                is_blocked = excluded.is_blocked,
                                last_interacted_at = excluded.last_interacted_at
                            """,
                            (
                                tag,
                                float(orig.get("weight", 1.0)),
                                int(orig.get("boost_count", 0)),
                                int(orig.get("dampen_count", 0)),
                                int(orig.get("is_blocked", 0)),
                                orig.get("last_interacted_at") or now,
                            ),
                        )
            conn.execute(
                "UPDATE items SET is_read = ?, is_starred = ?, archived_at = ?, intent = ?, updated_at = ? WHERE id = ?",
                (
                    int(prev.get("is_read", 0)),
                    int(prev.get("is_starred", 0)),
                    prev.get("archived_at"),
                    str(prev.get("intent") or "read"),
                    prev.get("updated_at", item["updated_at"]),  # swipes recorded before this kept none
                    item_id,
                ),
            )
        return {"undone": True, "event_id": int(event_id), "event_type": ev_type, "item_id": item_id}


def append_telegram_reply_note(
    item_id: str,
    note_text: str,
    *,
    dedupe_key: str,
    max_len: int = 2000,
) -> Dict[str, Any]:
    """以單一 SQLite 事務冪等追加 Telegram 回覆備註（防輪詢重送重複附加、防多段覆蓋、防超限靜默丟字）。"""
    clean_text = str(note_text or "").strip()
    with closing(get_db_connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        item = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
        if not item:
            return {"ok": False, "reason": "not_found"}

        # 依 dedupe_key（chat_id:msg_id 或 update_id）去重，重送時直接冪等回傳
        existing_ev = conn.execute(
            """
            SELECT 1 FROM behavior_events
            WHERE event_type = 'telegram_reply_note'
              AND item_id = ?
              AND json_extract(meta, '$.dedupe_key') = ?
            LIMIT 1
            """,
            (item_id, dedupe_key),
        ).fetchone()
        if existing_ev:
            return {"ok": True, "duplicate": True, "item": dict(item)}

        raw = str(item["content_raw"] or "")
        prev_note = str(item["user_note"] or "").strip()
        if not prev_note and "## 使用者隨手筆記" in raw:
            m_old = re.search(r"## 使用者隨手筆記(?:/備忘)?\s*\n+(.*?)(?=\n## |\Z)", raw, re.DOTALL)
            if m_old:
                prev_note = m_old.group(1).strip()

        candidate = f"{prev_note}\n{clean_text}" if prev_note else clean_text
        if len(candidate) > max_len:
            return {"ok": False, "reason": "too_long", "max_len": max_len, "current_len": len(prev_note)}

        header_block = f"## 使用者隨手筆記\n\n{candidate}\n\n"
        pattern = re.compile(r"## 使用者隨手筆記(?:/備忘)?\s*\n+.*?(?=\n## |\Z)", re.DOTALL)
        if pattern.search(raw):
            merged_raw = pattern.sub(lambda _m: header_block.rstrip("\n"), raw, count=1)
        else:
            merged_raw = header_block + raw

        now = datetime.now(timezone.utc).isoformat()
        conn.execute(
            "UPDATE items SET user_note = ?, content_raw = ?, updated_at = ? WHERE id = ?",
            (candidate, merged_raw, now, item_id),
        )
        conn.execute(
            "INSERT INTO behavior_events (event_type, item_id, source, meta, created_at) VALUES (?, ?, ?, ?, ?)",
            ("telegram_reply_note", item_id, "telegram", json.dumps({"dedupe_key": dedupe_key}, ensure_ascii=False), now),
        )
        updated = dict(conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone())
        return {"ok": True, "duplicate": False, "item": updated}

def log_behavior_event(event_type: str, item_id: Optional[str] = None,
                       proposal_id: Optional[str] = None, source: str = "api",
                       meta: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    with closing(get_db_connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if item_id and not conn.execute("SELECT 1 FROM items WHERE id = ?", (item_id,)).fetchone():
            raise ValueError("Unknown item")
        if proposal_id:
            proposal = conn.execute("SELECT item_id FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
            if not proposal or (item_id and proposal["item_id"] != item_id):
                raise ValueError("Unknown or mismatched proposal")
        cursor = conn.execute("""
            INSERT INTO behavior_events (event_type, item_id, proposal_id, source, meta, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (event_type, item_id, proposal_id, source,
              json.dumps(meta or {}, ensure_ascii=False), datetime.now(timezone.utc).isoformat()))
        return {"id": cursor.lastrowid, "event_type": event_type}


def get_behavior_stats(days: int = 7) -> Dict[str, Any]:
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT event_type, COUNT(*) AS count FROM behavior_events
        WHERE julianday(created_at) > julianday('now', ?)
        GROUP BY event_type ORDER BY count DESC
    """, (f"-{days} days",))
    by_type = {r["event_type"]: r["count"] for r in cursor.fetchall()}
    cursor.execute("SELECT COUNT(*) AS c FROM behavior_events")
    total = cursor.fetchone()["c"]
    conn.close()
    return {"total_events": total, "window_days": days, "by_type": by_type}

def get_daily_review_deck(limit: int = 10) -> List[Dict[str, Any]]:
    """Curated daily review deck (10 cards):
    1. Unread high-scoring candidates (manual & radar, un-swiped).
    2. Spaced repetition: resurface quality past bookmarks from 7, 30, 90 days ago.
    3. Blended through taste rank_deck with exploration interleaving.
    """
    conn = get_db_connection()
    cursor = conn.cursor()

    # 1. Fetch unread candidates (up to 30 candidates to rank)
    cursor.execute("""
        SELECT i.* FROM items i
        WHERE i.is_read = 0
          AND i.analysis_status != 'pending'
          AND i.archived_at IS NULL
          AND NOT EXISTS (
              SELECT 1 FROM behavior_events e
              WHERE e.item_id = i.id AND e.event_type IN ('swipe_up','swipe_down','swipe_star'))
          AND NOT EXISTS (
              SELECT 1 FROM behavior_events e
              WHERE e.item_id = i.id AND e.event_type = 'snooze'
                AND julianday(e.created_at) > julianday('now', '-1 day'))
        ORDER BY i.created_at DESC
        LIMIT 30
    """)
    unread_rows = []
    for r in cursor.fetchall():
        d = dict(r)
        try:
            d["tech_tags"] = json.loads(d["tech_tags"])
        except Exception:
            d["tech_tags"] = []
        d["deck_type"] = "unread"
        unread_rows.append(d)

    # 2. Fetch spaced repetition resurfacing candidates (7, 30, 90 days ago)
    cursor.execute("""
        SELECT i.*,
               CASE
                 WHEN julianday('now') - julianday(i.created_at) BETWEEN 5 AND 14 THEN '7d'
                 WHEN julianday('now') - julianday(i.created_at) BETWEEN 25 AND 35 THEN '30d'
                 WHEN julianday('now') - julianday(i.created_at) BETWEEN 80 AND 100 THEN '90d'
                 ELSE 'past'
               END as age_bucket,
               ROUND(julianday('now') - julianday(i.created_at), 1) as age_days
        FROM items i
        WHERE (i.is_read = 1 OR (i.is_starred = 1 AND i.archived_at IS NULL))
          AND julianday('now') - julianday(i.created_at) >= 5
          AND NOT EXISTS (
              SELECT 1 FROM behavior_events e
              WHERE e.item_id = i.id
                AND julianday(e.created_at) > julianday('now', '-7 days'))
        ORDER BY i.is_starred DESC, RANDOM()
        LIMIT 10
    """)
    resurface_rows = []
    for r in cursor.fetchall():
        d = dict(r)
        try:
            d["tech_tags"] = json.loads(d["tech_tags"])
        except Exception:
            d["tech_tags"] = []
        d["deck_type"] = "resurface"
        d["is_resurfaced"] = True
        bucket = d.get("age_bucket")
        days = int(d.get("age_days", 7))
        if bucket == "7d":
            d["resurfaced_reason"] = "🕰️ 7天前溫故知新"
        elif bucket == "30d":
            d["resurfaced_reason"] = "🕰️ 30天前歷史重現"
        elif bucket == "90d":
            d["resurfaced_reason"] = "🕰️ 90天前經典回顧"
        else:
            d["resurfaced_reason"] = f"🕰️ {days}天前歷史收藏"
        resurface_rows.append(d)

    conn.close()

    from app.watch.taste import rank_deck
    ranked_unread = rank_deck(unread_rows, exploration_ratio=0.2)
    n_resurface = min(len(resurface_rows), 3)
    picked_resurface = resurface_rows[:n_resurface]

    final_deck = ranked_unread[:max(0, limit - len(picked_resurface))]
    for card in picked_resurface:
        pos = min(len(final_deck), 2 if len(final_deck) >= 2 else len(final_deck))
        final_deck.insert(pos, card)

    return final_deck[:limit]

def get_swipe_deck(limit: int = 10) -> List[Dict[str, Any]]:
    """Un-acted radar items, newest first.

    Exclusions: any swipe label ever (decided cards don't return), and
    snoozed cards within the last day (稍後 = re-queue, not a label).
    """
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT i.* FROM items i
        WHERE i.origin = 'radar' AND i.is_read = 0
          AND i.analysis_status != 'pending'
          AND i.archived_at IS NULL
          AND NOT EXISTS (
              SELECT 1 FROM behavior_events e
              WHERE e.item_id = i.id AND e.event_type IN ('swipe_up','swipe_down','swipe_star'))
          AND NOT EXISTS (
              SELECT 1 FROM behavior_events e
              WHERE e.item_id = i.id AND e.event_type = 'snooze'
                AND julianday(e.created_at) > julianday('now', '-1 day'))
        ORDER BY i.created_at DESC
    """)
    rows = []
    for r in cursor.fetchall():
        d = dict(r)
        try:
            d["tech_tags"] = json.loads(d["tech_tags"])
        except Exception:
            d["tech_tags"] = []
        rows.append(d)
    conn.close()
    from app.watch.taste import rank_deck
    return rank_deck(rows)[:limit]


def get_inbox_triage_deck(limit: int = 10) -> List[Dict[str, Any]]:
    """手動收錄意圖分流牌組：優先取出尚未標記關注角度（lens:*）的未讀手動收錄，供快速 1-tap 意圖分流。"""
    with closing(get_db_connection()) as conn:
        rows = conn.execute(
            """
            SELECT i.* FROM items i
            WHERE (i.origin = 'manual' OR i.origin IS NULL OR i.origin = '')
              AND i.is_read = 0
              AND i.archived_at IS NULL
              AND (i.source_type IS NULL OR i.source_type != 'insight')
              AND NOT EXISTS (
                  SELECT 1 FROM behavior_events e
                  WHERE e.item_id = i.id AND e.event_type = 'snooze'
                    AND julianday(e.created_at) > julianday('now', '-1 day')
              )
            ORDER BY
              CASE WHEN COALESCE(i.intent, '') LIKE '%lens:%' THEN 1 ELSE 0 END ASC,
              i.created_at DESC
            LIMIT ?
            """,
            (max(1, min(int(limit), 50)),),
        ).fetchall()
    out: List[Dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        try:
            d["tech_tags"] = json.loads(d["tech_tags"])
        except Exception:
            d["tech_tags"] = []
        d["deck_type"] = "inbox"
        out.append(d)
    return out


def get_approvals_deck(limit: int = 10) -> List[Dict[str, Any]]:
    """Muse 式提案與 L2 審批牌組：取 pending proposals 並附帶關聯項目卡片資訊。"""
    with closing(get_db_connection()) as conn:
        rows = conn.execute(
            """
            SELECT
                p.id AS proposal_id,
                p.proposal_type,
                p.impact,
                p.confidence,
                p.effort,
                p.target_id,
                p.status AS proposal_status,
                p.created_at AS proposal_created_at,
                i.*
            FROM proposals p
            JOIN items i ON p.item_id = i.id
            WHERE p.status = 'pending'
            ORDER BY p.impact DESC, p.created_at DESC
            LIMIT ?
            """,
            (max(1, min(int(limit), 50)),),
        ).fetchall()
    out: List[Dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        try:
            d["tech_tags"] = json.loads(d["tech_tags"])
        except Exception:
            d["tech_tags"] = []
        d["deck_type"] = "proposal"
        out.append(d)
    return out


# ── Web Push Subscriptions DAO ────────────────────────────────────

def upsert_push_subscription(endpoint: str, p256dh: str, auth: str, user_agent: str = "") -> None:
    """A browser re-subscribing (new keys) replaces its row; delivery history restarts."""
    now = datetime.now(timezone.utc).isoformat()
    with closing(get_db_connection()) as conn, conn:
        conn.execute("""
            INSERT INTO push_subscriptions (endpoint, p256dh, auth, user_agent, created_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(endpoint) DO UPDATE SET
                p256dh = excluded.p256dh, auth = excluded.auth, user_agent = excluded.user_agent,
                created_at = excluded.created_at, last_success_at = NULL, last_error = NULL
        """, (endpoint, p256dh, auth, user_agent[:300], now))


def delete_push_subscription(endpoint: str) -> bool:
    with closing(get_db_connection()) as conn, conn:
        return conn.execute("DELETE FROM push_subscriptions WHERE endpoint = ?", (endpoint,)).rowcount > 0


def list_push_subscriptions() -> List[Dict[str, Any]]:
    with closing(get_db_connection()) as conn:
        rows = conn.execute("SELECT * FROM push_subscriptions ORDER BY created_at").fetchall()
    return [dict(r) for r in rows]


def record_push_result(endpoint: str, error: Optional[str] = None) -> None:
    now = datetime.now(timezone.utc).isoformat()
    with closing(get_db_connection()) as conn, conn:
        if error is None:
            conn.execute("UPDATE push_subscriptions SET last_success_at = ?, last_error = NULL WHERE endpoint = ?",
                         (now, endpoint))
        else:
            conn.execute("UPDATE push_subscriptions SET last_error = ? WHERE endpoint = ?",
                         (f"{now} {error}"[:300], endpoint))


# ── Telegram Pairing DAO ──────────────────────────────────────────

def set_telegram_pairing(code_hash: str, expires_at: float) -> None:
    """Store a new pending code; it replaces any earlier one."""
    with closing(get_db_connection()) as conn, conn:
        conn.execute("""
            INSERT INTO telegram_pairing (id, code_hash, expires_at) VALUES (1, ?, ?)
            ON CONFLICT(id) DO UPDATE SET code_hash = excluded.code_hash, expires_at = excluded.expires_at
        """, (code_hash, expires_at))


def consume_telegram_pairing(code_hash: str, now: float) -> bool:
    """True for exactly one caller presenting the pending, unexpired code; it is then gone."""
    with closing(get_db_connection()) as conn, conn:
        return conn.execute("""
            UPDATE telegram_pairing SET code_hash = NULL, expires_at = NULL
            WHERE id = 1 AND code_hash = ? AND expires_at > ?
        """, (code_hash, now)).rowcount == 1


def get_telegram_pairing_expiry(now: float) -> Optional[float]:
    with closing(get_db_connection()) as conn:
        row = conn.execute("SELECT expires_at FROM telegram_pairing WHERE id = 1 AND expires_at > ?",
                           (now,)).fetchone()
    return row["expires_at"] if row else None


def seed_demo_items() -> List[Dict[str, Any]]:
    """Seed high-quality demo items for cold-start first time users. A demo page the user
    has already saved is left as it is; only the items actually added are returned."""
    def demo(url, kind, category, title, author, summary, tags, points, exercise, cover=""):
        return {
            "url": url, "source_type": kind, "category_name": category,
            "title_l1": title, "author": author, "summary_l1": summary,
            "tech_tags": tags, "content_raw": summary, "cover_image": cover,
            "deep_analysis": (
                f"{summary}\n\n## 最重要的 3 件事\n\n"
                + "\n".join(f"{n}. {point}" for n, point in enumerate(points, 1))
                + f"\n\n<details>\n<summary>自己試試看</summary>\n\n{exercise}\n\n</details>"
            ),
            "is_starred": int(kind != "bilibili"), "is_read": 0, "origin": "manual",
        }

    demos = [
        demo("https://www.youtube.com/watch?v=kCc8FmEb1nY", "youtube", "影片",
             "Andrej Karpathy：從零寫一個 GPT", "Andrej Karpathy",
             "從預測下一個字元開始，一步步用 PyTorch 實作小型語言模型。",
             ["GPT", "PyTorch", "Transformer"],
             ["先把字元轉成數字，切出訓練與驗證資料。",
              "用簡單的相鄰字元模型建立比較基準。",
              "加入自注意力，讓模型利用更長的前文。"],
             "用同一份短文訓練兩種模型，比較生成的句子有什麼不同。",
             "https://img.youtube.com/vi/kCc8FmEb1nY/hqdefault.jpg"),
        demo("https://www.bilibili.com/video/BV1Mz8G6FEdf/", "bilibili", "影片",
             "神經網路是什麼？從辨識手寫數字開始", "3Blue1Brown（中文配音版）",
             "從一張手寫數字圖，看神經網路怎麼把像素轉成預測。",
             ["神經網路", "影像辨識"],
             ["每個輸入值代表一格像素的亮度。",
              "權重和偏差決定哪些輸入會讓下一層神經元活躍。",
              "輸出層的數值可用來比較各個數字的可能性。"],
             "各寫一個 3 和 8，找出能幫助區分它們的筆畫。"),
        demo("https://github.com/fastapi/fastapi", "web", "工具",
             "FastAPI：用 Python 型別定義網頁 API", "FastAPI",
             "同一份型別宣告能用來檢查輸入，也能產生 API 文件。",
             ["FastAPI", "Python", "OpenAPI"],
             ["路由決定網址和 HTTP 方法。",
              "參數型別讓框架能檢查請求格式。",
              "自動產生的互動文件可以直接試送請求。"],
             "建立一條只收整數的路由，分別輸入數字和文字，比較回應。"),
    ]
    created = []
    for d in demos:
        if save_item_if_new(d) is not None:
            created.append(d)
    return created
