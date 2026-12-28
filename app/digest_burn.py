"""Digest-and-Burn closed loop: Transactional Outbox + JSONL ledger + zero-orphan storage purge.

OmniKeep serves as a cross-project intelligence digest furnace rather than a dead archive:
1. Extract actionable upgrades into target project specs/decisions/reports;
2. Call `mark_internalized(item_id, target_project, spec_or_commit_ref, purge=True)` or
   `dismiss_with_evidence(item_id, evidence, target_project="", purge=True)`;
3. Inside ONE SQLite `BEGIN IMMEDIATE` transaction, the target item(s) are deleted (or slimmed)
   AND replayable receipts (preserving any `item_evaluations` such as `approve_l2`) are written
   to `burn_outbox`, then flushed with `fsync` deduplication to `internalized_ledger.jsonl`.
"""
from __future__ import annotations

import errno
import json
import logging
import os
import re
import sqlite3
import time
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Set, Tuple
from urllib.parse import urlsplit

from app.config import BASE_DIR, settings
from app.database import _delete_item_rows_in_tx, get_db_connection
from app.deep_diagram import PAGE_POLICY, delete_diagram
from app.file_lock import FileLock
from app.snapshot import delete_html_snapshot
from app.url_canon import canonical_url

logger = logging.getLogger("omnikeep.digest_burn")

_HEX12_ID = re.compile(r"^[0-9a-f]{12}$")
_SAFE_STEM = re.compile(r"^[A-Za-z0-9_-]{1,100}$")
_HTTP_PREFIX = re.compile(r"^https?://", re.IGNORECASE)

_LedgerIndex = Tuple[
    Dict[str, Dict[str, Any]],
    Dict[str, Dict[str, Any]],
    Dict[str, Dict[str, Any]],
    Dict[str, Dict[str, Any]],
]
_LEDGER_CACHE: Optional[Tuple[Tuple[str, int, int, int], _LedgerIndex]] = None


def ledger_path() -> Path:
    raw = str(getattr(settings, "INTERNALIZED_LEDGER_PATH", "") or "").strip()
    if raw:
        p = Path(raw)
        return p if p.is_absolute() else (Path(settings.DATABASE_PATH).resolve().parent / p)
    return Path(settings.DATABASE_PATH).resolve().parent / "internalized_ledger.jsonl"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _is_link_or_junction(path: Path) -> bool:
    if path.is_symlink():
        return True
    is_junc = getattr(path, "is_junction", None)
    return bool(callable(is_junc) and is_junc())


@contextmanager
def _acquire_ledger_lock(timeout_sec: float = 5.0) -> Iterator[None]:
    lock_file = Path(f"{ledger_path()}.lock")
    lock = FileLock(lock_file)
    deadline = time.monotonic() + max(0.05, timeout_sec)
    while not lock.acquire():
        if time.monotonic() >= deadline:
            raise sqlite3.OperationalError("Internalized ledger lock is busy; please retry")
        time.sleep(0.025)
    try:
        yield
    finally:
        lock.release()


def _ensure_outbox_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS burn_outbox (
            item_id TEXT PRIMARY KEY,
            receipt_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )


def _read_outbox_entries() -> List[Dict[str, Any]]:
    db_file = Path(settings.DATABASE_PATH)
    if not db_file.is_file():
        return []
    try:
        with closing(get_db_connection()) as conn:
            row = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'burn_outbox'"
            ).fetchone()
            if not row:
                return []
            rows = conn.execute(
                "SELECT item_id, receipt_json FROM burn_outbox ORDER BY created_at ASC, rowid ASC"
            ).fetchall()
    except sqlite3.Error:
        return []
    out: List[Dict[str, Any]] = []
    for r in rows:
        try:
            obj = json.loads(r["receipt_json"])
            if isinstance(obj, dict):
                out.append(obj)
        except ValueError:
            continue
    return out


def _fsync_strict(fd: int) -> None:
    try:
        os.fsync(fd)
    except OSError as exc:
        if exc.errno in (errno.EINVAL, errno.EBADF, getattr(errno, "ENOTSUP", -1)):
            return
        raise


def _append_dedup_to_ledger_file(entries: List[Dict[str, Any]]) -> Path:
    p = ledger_path()
    p.parent.mkdir(parents=True, exist_ok=True)

    existing_keys: Set[Tuple[str, bool]] = set()
    needs_leading_nl = False
    if p.is_file():
        raw_bytes = p.read_bytes()
        if raw_bytes and not raw_bytes.endswith(b"\n"):
            needs_leading_nl = True
        for ln in raw_bytes.decode("utf-8", errors="replace").splitlines():
            s = ln.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
            except ValueError:
                continue
            if isinstance(obj, dict) and obj.get("item_id"):
                existing_keys.add((str(obj["item_id"]), bool(obj.get("purged", True))))

    to_write = [
        e for e in entries
        if (str(e.get("item_id") or ""), bool(e.get("purged", True))) not in existing_keys
    ]
    if not to_write and not needs_leading_nl:
        return p

    prefix = "\n" if needs_leading_nl else ""
    payload = prefix + "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in to_write)
    with p.open("a", encoding="utf-8") as fh:
        fh.write(payload)
        fh.flush()
        _fsync_strict(fh.fileno())
    _invalidate_cache()
    return p


def flush_burn_outbox(*, strict: bool = False) -> int:
    """Replay any committed `burn_outbox` receipts to `internalized_ledger.jsonl` and clear them."""
    pending = _read_outbox_entries()
    if not pending:
        return 0
    try:
        _append_dedup_to_ledger_file(pending)
        ids = [str(e["item_id"]) for e in pending if e.get("item_id")]
        if ids:
            with closing(get_db_connection()) as conn, conn:
                marks = ",".join("?" for _ in ids)
                conn.execute(f"DELETE FROM burn_outbox WHERE item_id IN ({marks})", ids)
        _invalidate_cache()
        return len(ids)
    except (OSError, sqlite3.Error):
        if strict:
            raise
        return 0


def _safe_page_canon(url: str) -> str:
    clean = (url or "").strip()
    if not clean:
        return ""
    if not _HTTP_PREFIX.match(clean):
        return clean.split("#", 1)[0].rstrip("/")
    try:
        return canonical_url(clean, repo_level=False) or clean
    except ValueError:
        return clean


def _safe_repo_root_canon(url: str) -> str:
    clean = (url or "").strip()
    if not clean or not _HTTP_PREFIX.match(clean):
        return ""
    try:
        page_c = canonical_url(clean, repo_level=False)
        repo_c = canonical_url(clean, repo_level=True)
    except ValueError:
        return ""
    if page_c and repo_c and page_c == repo_c and repo_c.startswith("https://github.com/"):
        return repo_c
    return ""


def _safe_repo_lookup_canon(url: str) -> str:
    clean = (url or "").strip()
    if not clean or not _HTTP_PREFIX.match(clean):
        return ""
    try:
        return canonical_url(clean, repo_level=True) or ""
    except ValueError:
        return ""


def _loose_http_key(canon: str) -> str:
    if not canon or not _HTTP_PREFIX.match(canon):
        return ""
    try:
        parts = urlsplit(canon)
    except ValueError:
        return ""
    host = (parts.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if not host:
        return ""
    try:
        port = parts.port
    except ValueError:
        port = None
    netloc = host if port in (None, 80, 443) else f"{host}:{port}"
    path = (parts.path or "").rstrip("/")
    query = f"?{parts.query}" if parts.query else ""
    return f"{netloc}{path}{query}"


def _index_entry(
    entry: Dict[str, Any],
    by_id: Dict[str, Dict[str, Any]],
    by_page: Dict[str, Dict[str, Any]],
    by_loose: Dict[str, Dict[str, Any]],
    by_repo: Dict[str, Dict[str, Any]],
) -> None:
    iid = str(entry.get("item_id") or "").strip()
    if iid:
        by_id[iid] = entry
    raw_u = str(entry.get("source_url") or entry.get("url") or "").strip()
    page_c = str(entry.get("canonical_url") or "").strip() or _safe_page_canon(raw_u)
    if page_c:
        by_page[page_c] = entry
        lk = _loose_http_key(page_c)
        if lk:
            by_loose[lk] = entry
    repo_c = (
        str(entry.get("repo_canonical_url") or "").strip()
        if "repo_canonical_url" in entry
        else _safe_repo_root_canon(raw_u)
    )
    if repo_c:
        by_repo[repo_c] = entry


def _load_ledger_index() -> _LedgerIndex:
    global _LEDGER_CACHE
    outbox = _read_outbox_entries()
    p = ledger_path()
    mtime_ns, fsize = 0, -1
    if p.is_file():
        try:
            st = p.stat()
            mtime_ns, fsize = st.st_mtime_ns, st.st_size
        except OSError:
            pass

    if fsize < 0 and not outbox:
        return {}, {}, {}, {}

    cache_key = (str(p), mtime_ns, fsize, len(outbox))
    if _LEDGER_CACHE is not None and _LEDGER_CACHE[0] == cache_key and not outbox:
        return _LEDGER_CACHE[1]

    by_id: Dict[str, Dict[str, Any]] = {}
    by_page: Dict[str, Dict[str, Any]] = {}
    by_loose: Dict[str, Dict[str, Any]] = {}
    by_repo: Dict[str, Dict[str, Any]] = {}

    if p.is_file():
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        for line in text.splitlines():
            s = line.strip()
            if not s:
                continue
            try:
                entry = json.loads(s)
            except ValueError:
                continue
            if isinstance(entry, dict):
                _index_entry(entry, by_id, by_page, by_loose, by_repo)

    for ob_entry in outbox:
        _index_entry(ob_entry, by_id, by_page, by_loose, by_repo)

    built: _LedgerIndex = (by_id, by_page, by_loose, by_repo)
    if not outbox:
        _LEDGER_CACHE = (cache_key, built)
    return built


def _invalidate_cache() -> None:
    global _LEDGER_CACHE
    _LEDGER_CACHE = None


def get_burned_entry_by_item_id(item_id: str) -> Optional[Dict[str, Any]]:
    clean_id = (item_id or "").strip()
    if not clean_id:
        return None
    by_id, _, _, _ = _load_ledger_index()
    return by_id.get(clean_id)


def is_url_burned(url: str, *, repo_level: bool = False) -> Optional[Dict[str, Any]]:
    """Return the burned ledger receipt if `url` was already internalized or dismissed, else None."""
    clean = (url or "").strip()
    if not clean:
        return None
    _, by_page, by_loose, by_repo = _load_ledger_index()
    if repo_level:
        rk = _safe_repo_lookup_canon(clean)
        if rk and rk in by_repo:
            return by_repo[rk]
        pk = _safe_page_canon(clean)
        return by_page.get(pk) if pk else None

    pk = _safe_page_canon(clean)
    if not pk:
        return None
    hit = by_page.get(pk)
    if hit is not None:
        return hit
    lk = _loose_http_key(pk)
    return by_loose.get(lk) if lk else None


def list_burned_ledger(
    limit: int = 50,
    target_project: str = "",
    query: str = "",
) -> List[Dict[str, Any]]:
    """Return newest ledger entries first (including unflushed outbox receipts), filtered by project/query."""
    flush_burn_outbox(strict=False)
    p = ledger_path()
    combined: List[Dict[str, Any]] = []
    seen_ids: Set[Tuple[str, bool]] = set()

    if p.is_file():
        try:
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            lines = []
        for raw in lines:
            s = raw.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
            except ValueError:
                continue
            if isinstance(obj, dict):
                combined.append(obj)
                if obj.get("item_id"):
                    seen_ids.add((str(obj["item_id"]), bool(obj.get("purged", True))))

    for ob in _read_outbox_entries():
        key = (str(ob.get("item_id") or ""), bool(ob.get("purged", True)))
        if key not in seen_ids:
            combined.append(ob)

    proj_filter = (target_project or "").strip().lower()
    terms = [t.casefold() for t in (query or "").strip().split() if t.strip()]
    out: List[Dict[str, Any]] = []
    for obj in reversed(combined):
        if proj_filter and str(obj.get("target_project") or "").strip().lower() != proj_filter:
            continue
        if terms:
            hay = " ".join(
                str(obj.get(k) or "")
                for k in (
                    "item_id",
                    "target_project",
                    "title",
                    "title_l1",
                    "source_url",
                    "url",
                    "spec_or_commit_ref",
                    "evidence",
                    "ref",
                    "summary",
                    "note",
                )
            ).casefold()
            if not all(t in hay for t in terms):
                continue
        out.append(obj)
        if len(out) >= max(1, limit):
            break
    return out


def _slim_item_rows_in_tx(
    conn: sqlite3.Connection,
    item_id: str,
    agent_status: str,
    now: str,
    has_vec: bool,
    extra_user_note: str = "",
) -> None:
    from app.vector import delete_item_embeddings

    delete_item_embeddings(conn, [item_id], has_vec)
    conn.execute(
        """
        UPDATE items
        SET content_raw = '',
            deep_analysis = '',
            is_read = 1,
            archived_at = COALESCE(archived_at, ?),
            agent_status = ?,
            user_note = CASE WHEN ? != '' AND COALESCE(user_note, '') = '' THEN ? ELSE user_note END,
            updated_at = ?
        WHERE id = ?
        """,
        (now, agent_status, extra_user_note, extra_user_note, now, item_id),
    )


def fetch_merged_subtree(conn: sqlite3.Connection, root_id: str) -> List[Dict[str, Any]]:
    """Recursively enumerate all items merged directly or transitively (`C -> B -> A`) into `root_id`."""
    rows = conn.execute(
        """
        WITH RECURSIVE merged_tree(id, url, title_l1, summary_l1, agent_status, user_note, depth) AS (
            SELECT id, url, title_l1, summary_l1, agent_status, user_note, 1
            FROM items
            WHERE merged_into_id = ?
            UNION ALL
            SELECT i.id, i.url, i.title_l1, i.summary_l1, i.agent_status, i.user_note, mt.depth + 1
            FROM items i
            JOIN merged_tree mt ON i.merged_into_id = mt.id
            WHERE mt.depth < 16
        )
        SELECT id, url, title_l1, summary_l1, agent_status, user_note
        FROM merged_tree
        ORDER BY depth DESC
        """,
        (root_id,),
    ).fetchall()
    seen: Set[str] = set()
    out: List[Dict[str, Any]] = []
    for r in rows:
        cid = str(r["id"])
        if cid != root_id and cid not in seen:
            seen.add(cid)
            out.append(dict(r))
    return out


def _fetch_item_evaluations_snapshot(conn: sqlite3.Connection, item_id: str) -> List[Dict[str, Any]]:
    """Capture L0/L1/L2 evaluations and mobile sign-off (`approve_l2`, `trigger_when`, etc.) before hard delete."""
    rows = conn.execute(
        """
        SELECT id, eval_track, adapter, status, target_repo, target_url, security_badge,
               decision, decision_note, trigger_when, decided_at,
               l0_json, l1_json, l2_request_json, l2_result_json, created_at, updated_at
        FROM item_evaluations
        WHERE item_id = ?
        ORDER BY created_at ASC, rowid ASC
        """,
        (item_id,),
    ).fetchall()
    snapshots: List[Dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        snap: Dict[str, Any] = {
            "id": d["id"],
            "eval_track": d.get("eval_track") or "",
            "adapter": d.get("adapter") or "",
            "status": d.get("status") or "",
            "target_repo": d.get("target_repo") or "",
            "target_url": d.get("target_url") or "",
            "security_badge": d.get("security_badge") or "",
            "decision": d.get("decision") or "",
            "decision_note": d.get("decision_note") or "",
            "trigger_when": d.get("trigger_when") or "",
            "decided_at": d.get("decided_at") or "",
            "created_at": d.get("created_at") or "",
            "updated_at": d.get("updated_at") or "",
        }
        for jcol, out_key in (
            ("l0_json", "l0"),
            ("l1_json", "l1"),
            ("l2_request_json", "l2_request"),
            ("l2_result_json", "l2_result"),
        ):
            raw_j = d.get(jcol) or "{}"
            try:
                parsed = json.loads(raw_j)
            except ValueError:
                parsed = {}
            if parsed:
                snap[out_key] = parsed
        snapshots.append(snap)
    return snapshots


def _build_receipt(
    *,
    ts: str,
    disposition: str,
    item_id: str,
    title: str,
    summary: str,
    url_raw: str,
    target_project: str,
    ref: str,
    purge: bool,
    note: str = "",
    merged_into_id: str = "",
    evaluations: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    is_internalized = disposition == "internalized"
    title_trim = title[:160]
    summary_trim = summary[:200]
    ref_trim = ref[:300]
    entry: Dict[str, Any] = {
        "ts": ts,
        "disposition": disposition,
        "item_id": item_id,
        "target_project": target_project,
        "title": title_trim,
        "title_l1": title_trim,
        "source_url": url_raw,
        "url": url_raw,
        "canonical_url": _safe_page_canon(url_raw),
        "repo_canonical_url": _safe_repo_root_canon(url_raw),
        "spec_or_commit_ref": ref_trim if is_internalized else "",
        "ref": ref_trim,
        "summary": summary_trim,
        "summary_l1": summary_trim,
        "purged": bool(purge),
    }
    if not is_internalized:
        entry["evidence"] = ref_trim
    if note:
        entry["note"] = note[:300]
    if merged_into_id:
        entry["merged_into_id"] = merged_into_id
    if evaluations:
        entry["evaluations"] = evaluations
    return entry


def _execute_disposition(
    *,
    disposition: str,
    item_id: str,
    target_project: str,
    ref: str,
    purge: bool,
    note: str = "",
    skip_merged_ids: Optional[Set[str]] = None,
) -> Dict[str, Any]:
    from app.vector import load_vec_extension

    clean_id = (item_id or "").strip()
    if not clean_id:
        raise ValueError("item_id 不能為空")
    clean_ref = (ref or "").strip()
    if not clean_ref:
        field_label = "spec_or_commit_ref" if disposition == "internalized" else "evidence"
        raise ValueError(f"{field_label} 不能為空（必須附上可查證之規格路徑、commit 或淘汰證據）")
    clean_proj = (target_project or "").strip()
    if disposition == "internalized" and not clean_proj:
        raise ValueError("target_project 不能為空（必須指明內化至哪個目標專案）")
    effective_proj = clean_proj or "rejected"
    clean_note = (note or "").strip()
    explicit_skip = skip_merged_ids or set()

    with _acquire_ledger_lock():
        # First attempt best-effort replay of any prior outbox items
        flush_burn_outbox(strict=False)

        files_to_clean: List[str] = []
        merged_burned = 0

        with closing(get_db_connection()) as conn:
            has_vec = load_vec_extension(conn)
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                _ensure_outbox_table(conn)

                row = conn.execute(
                    "SELECT id, url, title_l1, summary_l1, agent_status, user_note FROM items WHERE id = ?",
                    (clean_id,),
                ).fetchone()
                prior = get_burned_entry_by_item_id(clean_id)

                if row is None:
                    if prior is not None:
                        flush_burn_outbox(strict=True)
                        return {
                            "ok": True,
                            "already_burned": True,
                            "purged": bool(prior.get("purged", True)),
                            "entry": prior,
                        }
                    raise ValueError(f"找不到 ID 為「{clean_id}」的收藏，且吸收帳本亦無紀錄")

                if prior is not None and (bool(prior.get("purged", False)) or not purge):
                    flush_burn_outbox(strict=True)
                    return {
                        "ok": True,
                        "already_burned": True,
                        "purged": bool(prior.get("purged", False)),
                        "entry": prior,
                    }

                item = dict(row)
                ts = _now_iso()
                subtree = fetch_merged_subtree(conn, clean_id)
                cascade_children: List[Dict[str, Any]] = []
                for ch in subtree:
                    cid = str(ch["id"])
                    if cid in explicit_skip:
                        # Manifest explicitly governs `cid`; detach so it keeps its own disposition/purge
                        conn.execute("UPDATE items SET merged_into_id = '' WHERE id = ?", (cid,))
                    else:
                        cascade_children.append(ch)

                main_evals = _fetch_item_evaluations_snapshot(conn, clean_id) if purge else []
                outbox_rows: List[Tuple[str, str, str]] = []

                if purge:
                    for child in cascade_children:
                        cid = str(child["id"])
                        ch_evals = _fetch_item_evaluations_snapshot(conn, cid)
                        _delete_item_rows_in_tx(conn, cid, has_vec)
                        ch_receipt = _build_receipt(
                            ts=ts,
                            disposition=disposition,
                            item_id=cid,
                            title=str(child.get("title_l1") or ""),
                            summary=str(child.get("summary_l1") or ""),
                            url_raw=str(child.get("url") or ""),
                            target_project=effective_proj,
                            ref=clean_ref,
                            purge=True,
                            note=clean_note,
                            merged_into_id=clean_id,
                            evaluations=ch_evals,
                        )
                        outbox_rows.append((cid, json.dumps(ch_receipt, ensure_ascii=False), ts))
                        files_to_clean.append(cid)
                        merged_burned += 1

                    _delete_item_rows_in_tx(conn, clean_id, has_vec)
                    files_to_clean.append(clean_id)
                else:
                    cur_agent = str(item.get("agent_status") or "")
                    if disposition == "internalized":
                        next_status = "on_demand" if cur_agent == "on_demand" else "adopted"
                    else:
                        next_status = "rejected"
                    for child in cascade_children:
                        cid = str(child["id"])
                        _slim_item_rows_in_tx(conn, cid, next_status, ts, has_vec)
                        files_to_clean.append(cid)
                    _slim_item_rows_in_tx(
                        conn,
                        clean_id,
                        next_status,
                        ts,
                        has_vec,
                        extra_user_note=clean_note[:500] if clean_note else "",
                    )
                    files_to_clean.append(clean_id)

                main_entry = _build_receipt(
                    ts=ts,
                    disposition=disposition,
                    item_id=clean_id,
                    title=str(item.get("title_l1") or ""),
                    summary=str(item.get("summary_l1") or ""),
                    url_raw=str(item.get("url") or ""),
                    target_project=effective_proj,
                    ref=clean_ref,
                    purge=purge,
                    note=clean_note,
                    evaluations=main_evals,
                )
                outbox_rows.append((clean_id, json.dumps(main_entry, ensure_ascii=False), ts))
                conn.executemany(
                    "INSERT OR REPLACE INTO burn_outbox (item_id, receipt_json, created_at) VALUES (?, ?, ?)",
                    outbox_rows,
                )

        # Clean disk attachments after DB commit (junction-safe)
        for fid in files_to_clean:
            delete_html_snapshot(fid)
            delete_diagram(fid)

        _invalidate_cache()
        # Flush durable outbox receipts to JSONL with strict fsync; if disk fails here,
        # receipts remain safely in `burn_outbox` for immediate anti-zombie protection & retry replay!
        flush_burn_outbox(strict=True)
        path = ledger_path()

    return {
        "ok": True,
        "already_burned": False,
        "purged": bool(purge),
        "merged_burned_count": merged_burned,
        "ledger_path": str(path),
        "entry": main_entry,
    }


def mark_internalized(
    item_id: str,
    target_project: str,
    spec_or_commit_ref: str,
    purge: bool = True,
    note: str = "",
    *,
    skip_merged_ids: Optional[Set[str]] = None,
) -> Dict[str, Any]:
    """Record an item as internalized into `target_project` (`spec_or_commit_ref`) and burn raw data."""
    return _execute_disposition(
        disposition="internalized",
        item_id=item_id,
        target_project=target_project,
        ref=spec_or_commit_ref,
        purge=purge,
        note=note,
        skip_merged_ids=skip_merged_ids,
    )


def dismiss_with_evidence(
    item_id: str,
    evidence: str,
    target_project: str = "",
    purge: bool = True,
    note: str = "",
    *,
    skip_merged_ids: Optional[Set[str]] = None,
) -> Dict[str, Any]:
    """Record an item as dismissed with concrete counter-evidence and burn raw data."""
    return _execute_disposition(
        disposition="dismissed",
        item_id=item_id,
        target_project=target_project or "rejected",
        ref=evidence,
        purge=purge,
        note=note,
        skip_merged_ids=skip_merged_ids,
    )


def validate_snapshot_root(snap_root: Path) -> Path:
    """Ensure `SNAPSHOT_DIR` is not a symlink/junction and never points at repo root or parent directories."""
    if snap_root.exists() and _is_link_or_junction(snap_root):
        raise ValueError(f"拒絕操作為符號連結或目錄連結的 SNAPSHOT_DIR：{snap_root}")
    resolved = snap_root.resolve()
    repo_root = BASE_DIR.resolve()
    forbidden = {
        repo_root,
        (repo_root / "frontend").resolve(),
        (repo_root / "static").resolve(),
        (repo_root / "site").resolve(),
        (repo_root / "app").resolve(),
    }
    if resolved in forbidden or resolved in repo_root.parents:
        raise ValueError(f"SNAPSHOT_DIR 指向上層或受保護程式碼目錄，拒絕掃描清理：{resolved}")
    return resolved


def _is_managed_html_file(path: Path, *, is_diagram: bool) -> bool:
    if not path.is_file() or _is_link_or_junction(path):
        return False
    stem = path.stem
    if not _SAFE_STEM.fullmatch(stem):
        return False
    if _HEX12_ID.fullmatch(stem):
        return True
    try:
        with path.open("rb") as fh:
            head = fh.read(4096).decode("utf-8", errors="ignore")
    except OSError:
        return False
    if is_diagram:
        return PAGE_POLICY in head
    return "omnikeep-snapshot-banner" in head


def iter_managed_snapshot_files(snap_root: Optional[Path] = None) -> List[Tuple[Path, str]]:
    """Yield `(file_path, item_id)` only from `SNAPSHOT_DIR/*.html` and `SNAPSHOT_DIR/diagrams/*.html`."""
    root = snap_root if snap_root is not None else Path(settings.SNAPSHOT_DIR)
    validate_snapshot_root(root)
    if not root.is_dir():
        return []
    found: List[Tuple[Path, str]] = []
    for f in sorted(root.glob("*.html")):
        if _is_managed_html_file(f, is_diagram=False):
            found.append((f, f.stem))
    diag_dir = root / "diagrams"
    if diag_dir.is_dir() and not _is_link_or_junction(diag_dir):
        for f in sorted(diag_dir.glob("*.html")):
            if _is_managed_html_file(f, is_diagram=True):
                found.append((f, f.stem))
    return found


def compact_and_prune_storage(
    *,
    prune_orphan_snapshots: bool = True,
    prune_empty_digests: bool = True,
    vacuum: bool = True,
    require_offline: bool = True,
    _worker_lock_already_held: bool = False,
) -> Dict[str, Any]:
    """Prune orphan snapshot/diagram HTMLs, empty shell radar_digests, rebuild FTS5/vec0, and VACUUM.

    Disk snapshot deletion and `DROP TABLE vec_items` run ONLY when offline ownership (`.worker.lock`)
    is held, eliminating race windows with live ingestion.
    """
    from app.vector import delete_item_embeddings, init_vector_db, load_vec_extension

    flush_burn_outbox(strict=False)

    worker_lock: Optional[FileLock] = None
    has_offline_exclusivity = _worker_lock_already_held
    if require_offline and not _worker_lock_already_held:
        worker_lock = FileLock(f"{settings.DATABASE_PATH}.worker.lock")
        if not worker_lock.acquire():
            raise RuntimeError(
                "OmniKeep 伺服器正在運行中；請先停止服務後再執行 compact（或於受控離線視窗執行），避免向量索引重建空窗與鎖衝突。"
            )
        has_offline_exclusivity = True

    try:
        # Always validate SNAPSHOT_DIR safety upfront
        if prune_orphan_snapshots:
            validate_snapshot_root(Path(settings.SNAPSHOT_DIR))

        db_file = Path(settings.DATABASE_PATH)
        before_bytes = db_file.stat().st_size if db_file.is_file() else 0

        empty_digests_removed = 0
        orphan_embeddings_removed = 0
        with closing(get_db_connection()) as conn:
            has_vec = load_vec_extension(conn)
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                alive_ids = {r["id"] for r in conn.execute("SELECT id FROM items").fetchall()}

                if prune_empty_digests:
                    digests = conn.execute("SELECT id, item_ids FROM radar_digests").fetchall()
                    stale_digest_ids: List[str] = []
                    for d in digests:
                        try:
                            d_ids = json.loads(d["item_ids"] or "[]")
                        except ValueError:
                            d_ids = []
                        if not any(str(x) in alive_ids for x in (d_ids if isinstance(d_ids, list) else [])):
                            stale_digest_ids.append(d["id"])
                    if stale_digest_ids:
                        marks = ",".join("?" for _ in stale_digest_ids)
                        empty_digests_removed = conn.execute(
                            f"DELETE FROM radar_digests WHERE id IN ({marks})",
                            stale_digest_ids,
                        ).rowcount

                orphan_emb_rows = conn.execute(
                    "SELECT item_id FROM item_embeddings WHERE item_id NOT IN (SELECT id FROM items)"
                ).fetchall()
                if orphan_emb_rows:
                    orphan_emb_ids = [str(r["item_id"]) for r in orphan_emb_rows]
                    delete_item_embeddings(conn, orphan_emb_ids, has_vec)
                    orphan_embeddings_removed = len(orphan_emb_ids)

                conn.execute("INSERT INTO items_fts(items_fts) VALUES('rebuild')")
                if has_vec and has_offline_exclusivity:
                    conn.execute("DROP TABLE IF EXISTS vec_items")

        if has_offline_exclusivity:
            init_vector_db()

        orphan_snaps_removed = 0
        orphan_snap_bytes = 0
        snapshots_skipped_online = False
        if prune_orphan_snapshots:
            if has_offline_exclusivity:
                for html_file, stem in iter_managed_snapshot_files():
                    if stem not in alive_ids:
                        try:
                            sz = html_file.stat().st_size
                            html_file.unlink()
                            from app.database import record_asset
                            record_asset(html_file, present=False)
                            orphan_snaps_removed += 1
                            orphan_snap_bytes += sz
                        except OSError:
                            continue
            else:
                snapshots_skipped_online = True

        vacuumed = False
        if vacuum and has_offline_exclusivity:
            with closing(get_db_connection()) as vconn:
                vconn.isolation_level = None
                try:
                    vconn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                except sqlite3.Error:
                    pass
                try:
                    vconn.execute("VACUUM")
                    vacuumed = True
                except sqlite3.OperationalError as exc:
                    logger.warning("[DigestBurn] VACUUM skipped (database busy): %s", exc)
                try:
                    vconn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                except sqlite3.Error:
                    pass

        after_bytes = db_file.stat().st_size if db_file.is_file() else 0
        return {
            "alive_items": len(alive_ids),
            "db_before_mb": round(before_bytes / 1048576.0, 2),
            "db_after_mb": round(after_bytes / 1048576.0, 2),
            "db_saved_mb": round((before_bytes - after_bytes) / 1048576.0, 2),
            "vacuumed": vacuumed,
            "orphan_snapshots_removed": orphan_snaps_removed,
            "orphan_snapshots_saved_mb": round(orphan_snap_bytes / 1048576.0, 2),
            "snapshots_skipped_online": snapshots_skipped_online,
            "orphan_embeddings_removed": orphan_embeddings_removed,
            "empty_digests_removed": empty_digests_removed,
            "ledger_entries": len(_load_ledger_index()[0]),
        }
    finally:
        if worker_lock is not None:
            worker_lock.release()
