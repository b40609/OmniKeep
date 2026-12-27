"""One disclosure policy. Keep provenance until the last SDK/HTTP call.

A scope is task-local, including awaited failovers. It carries no prompt or key.
A saved grant pins the effective endpoint independently of the editable row.
"""
import asyncio
import hashlib
import json
import logging
import sqlite3
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from urllib.parse import urlsplit

from app.config import settings

log = logging.getLogger("omnikeep.outbound")
GEMINI = "https://generativelanguage.googleapis.com"
VERTEX = "https://aiplatform.googleapis.com"
LEGACY = {"llm": "OPENAI_BASE_URL", "ollama": "OLLAMA_BASE_URL", "brain": "BRAIN_BASE_URL"}
CONSENT = "請先確認 API 位址，並勾選同意將資料交給這個第三方服務。"


class Blocked(ValueError):
    def __init__(self, reason):
        log.info("已阻擋外送：%s", reason)
        super().__init__(reason)


def endpoint(url):
    url = str(url).strip().rstrip("/")
    p = urlsplit(url)
    if (p.scheme not in ("http", "https") or not p.hostname or p.username is not None
            or p.query or p.fragment or "\\" in url or any(c.isspace() for c in url)
            or any(part in (".", "..") for part in p.path.split("/"))):
        raise Blocked("API 位址不完整或含有無法確認的轉址資訊。")
    return url


def local(url):
    return urlsplit(endpoint(url)).hostname in ("127.0.0.1", "::1", "localhost")


def destination(kind, base_url, caps):
    if kind == "gemini":
        return VERTEX if caps.get("vertex") else GEMINI
    return endpoint(base_url)


def confirm(url, consent, previous=None):
    if not local(url) and consent is not True and (not previous or endpoint(url) != endpoint(previous)):
        raise Blocked(CONSENT)


def _digest(url):
    return hashlib.sha256(endpoint(url).encode()).hexdigest()


def pin(db, key, url):
    db.execute("INSERT OR REPLACE INTO ai_meta(key,value,updated_at) VALUES(?,?,CURRENT_TIMESTAMP)",
               ("outbound:" + key, _digest(url)))


def migrate(db):
    """Called after settings overrides are loaded, once, including for old databases."""
    if not db.execute("INSERT OR IGNORE INTO ai_meta VALUES ('outbound_v1','1',CURRENT_TIMESTAMP)").rowcount:
        return
    for row in db.execute("SELECT id,kind,base_url,caps_json FROM ai_connections").fetchall():
        try:
            pin(db, f"c{row[0]}", destination(row[1], row[2], json.loads(row[3] or "{}")))
        except (TypeError, ValueError, AttributeError):
            log.warning("連線 %s 位址無效，請到設定重新確認。", row[0])
    for key, field in LEGACY.items():
        url = getattr(settings, field)
        if url and not (key == "llm" and not settings.OPENAI_API_KEY and "api.openai.com" in url):
            try:
                pin(db, key, url)
            except Blocked:
                log.warning("無法確認 %s 舊版服務位址，略過授權。", key)
    if settings.gemini_keys:
        pin(db, "gemini", GEMINI)


def is_pinned(key, url):
    from app.database import get_db_connection
    with closing(get_db_connection()) as db:
        row = db.execute("SELECT value FROM ai_meta WHERE key=?", ("outbound:" + key,)).fetchone()
        return bool(row and row[0] == _digest(url))


def _saved(key, url):
    from app.database import get_db_connection
    key = "llm" if key == "embeddings" else key
    with closing(get_db_connection()) as db:
        row = db.execute("SELECT value FROM ai_meta WHERE key=?", ("outbound:" + key,)).fetchone()
        if not row or row[0] != _digest(url):
            return False
        if key.startswith("c") and key[1:].isdigit():
            conn = db.execute("SELECT kind,base_url,caps_json FROM ai_connections WHERE enabled=1 AND id=?",
                              (int(key[1:]),)).fetchone()
            return bool(conn and destination(conn[0], conn[1], json.loads(conn[2])) == endpoint(url))
        if key == "gemini":
            return bool(settings.gemini_keys)
        return key in LEGACY and endpoint(getattr(settings, LEGACY[key])) == endpoint(url)


def snapshot(db):
    """Decide once, before importing or capturing anything. A backup includes this row."""
    db.execute("""INSERT OR IGNORE INTO ai_meta(key, value, updated_at)
                  VALUES ('capture_v1', CASE WHEN EXISTS(SELECT 1 FROM items)
                  THEN 'existing' ELSE 'strict' END, CURRENT_TIMESTAMP)""")


def existing_library(db=None):
    """Only a positive, persisted upgrade decision (or an unupgraded DB with items) relaxes capture rules."""
    try:
        if db is None:
            from app.database import get_db_connection
            with closing(get_db_connection()) as conn:
                return existing_library(conn)
        try:
            row = db.execute("SELECT value FROM ai_meta WHERE key='capture_v1'").fetchone()
        except sqlite3.Error:
            row = None
        if row is not None:
            return row[0] == "existing"
        return bool(db.execute("SELECT 1 FROM items LIMIT 1").fetchone())
    except sqlite3.Error:
        log.warning("讀不到收藏庫升級記錄，套用新安裝的保護。")
        return False


def permits(classification, db=None):
    return classification == "public" or (classification in ("private", "unknown") and existing_library(db))


def remember(db, item_id, classification):
    if classification not in ("public", "private", "unknown"):
        raise Blocked("無效的擷取來源。")
    db.execute("INSERT OR REPLACE INTO ai_meta VALUES(?,?,CURRENT_TIMESTAMP)",
               ("capture:" + item_id, classification))


def access(item_id, db=None) -> str | None:
    if db is None:
        from app.database import get_db_connection
        with closing(get_db_connection()) as conn:
            return access(item_id, conn)
    row = db.execute("""SELECT analysis_status, (SELECT value FROM ai_meta WHERE key='capture:'||items.id)
                        FROM items WHERE id=?""", (item_id,)).fetchone()
    if not row:
        return None
    return "private" if row[0] == "private" and row[1] != "unknown" else row[1] or "unknown"


def visible(item, *, db=None):
    if not item or not item.get("id"):
        return False
    if db is None:
        from app.database import get_db_connection
        with closing(get_db_connection()) as conn:
            return visible(item, db=conn)
    return permits(access(item["id"], db), db)


def public_repo(repo):
    if repo.get("private") is True or repo.get("visibility") not in (None, "public"):
        return False
    return repo.get("private") is False or repo.get("visibility") == "public"


def classify(*, browser=False, authenticated=False, anonymous=False, availability=None):
    if browser or authenticated or availability in ("private", "subscriber_only", "premium_only", "needs_auth"):
        return "private"
    return "public" if anonymous and availability in (None, "", "public", "unlisted") else "unknown"


@dataclass(frozen=True)
class Source:
    reason: str
    ids: tuple = ()
    draft: str = ""


_source: ContextVar[Source | None] = ContextVar("outbound_source", default=None)


@contextmanager
def capture_session():
    handle = _source.set(None)
    try:
        yield
    finally:
        _source.reset(handle)


def allow_capture(classification, item_id=None):
    if not permits(classification):
        raise Blocked("資料為私密或尚未確認來源。")
    _source.set(Source("公開擷取或沿用既有庫權限", (item_id,) if item_id else ()))


async def run(source, fn, /, *args, **kwargs):
    """Declare the origin before flattening records to a prompt or vector input."""
    if isinstance(source, dict):
        source = [source]
    if isinstance(source, (list, tuple)):
        if not source or not all(visible(item) for item in source):
            raise Blocked("收藏為私密或尚未判定公開。")
        source = Source("已確認的收藏", tuple(i["id"] for i in source if i.get("id")))
    if not isinstance(source, Source):
        raise Blocked("尚未確認資料來源。")
    parent = _source.get()
    if parent and parent.ids:
        source = Source(source.reason, parent.ids + source.ids, source.draft)
    token = _source.set(source)
    try:
        return await fn(*args, **kwargs)
    finally:
        _source.reset(token)


def _authorize(url, key, source=None):
    url = endpoint(url)
    source = source or _source.get()
    if not source:
        raise Blocked("尚未判定內容是否可以外送。")
    if key.startswith("c") and url.endswith("/v1") and not local(url):
        from app.database import get_db_connection
        with closing(get_db_connection()) as db:
            if db.execute("SELECT 1 FROM ai_connections WHERE id=? AND kind='ollama'", (key[1:],)).fetchone():
                url = url[:-3]
    if source.draft != url and not local(url) and not _saved(key, url):
        raise Blocked(CONSENT)
    if source.ids:
        from app.database import get_db_connection
        with closing(get_db_connection()) as db:
            for item_id in set(source.ids):
                if not permits(access(item_id, db), db):
                    raise Blocked("收藏已移除、為私密或尚未判定公開。")


async def authorize(url, key):
    await asyncio.to_thread(_authorize, url, key)


async def post(client, key, url, **kwargs):
    """No redirects. Remove only the operation suffix added by this client."""
    base, sep, op = url.rstrip("/").rpartition("/")
    if not sep or op not in ("chat", "embed", "embeddings"):
        raise Blocked("無法確認請求目的地。")
    if op != "embeddings":
        base = base.removesuffix("/api")
    await authorize(base, key)
    return await client.post(url, **kwargs)


def _chat_destination(url):
    parsed = urlsplit(endpoint(url))
    try:
        port = parsed.port
    except ValueError as exc:
        raise Blocked("API 連接埠無效。") from exc
    if port is None:
        port = 443 if parsed.scheme == "https" else 80
    return parsed.scheme, parsed.hostname, port, parsed.path


async def authorize_chat(client, key, expected):
    if _chat_destination(str(client.base_url)) != _chat_destination(expected):
        raise Blocked("送出前的 API 位址已變更，請重新確認。")
    # The SDK normalizes host case and default ports. Existing grants hash the saved spelling.
    await authorize(expected, key)


def post_sync(client, source, key, base, operation, **kwargs):
    """Sync maintenance scripts use the same check as the async providers."""
    url = endpoint(base)
    if operation not in ("/api/embed", "/chat/completions"):
        raise Blocked("未知的 API 操作。")
    _authorize(url, key, source)
    return client.post(url + operation, follow_redirects=False, **kwargs)
