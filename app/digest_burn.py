"""Digest-and-Burn closed loop: record verifiable receipt to JSONL ledger, then purge DB & disk bloat.

OmniKeep serves as a cross-project intelligence digest furnace rather than a dead archive:
1. Extract actionable upgrades into target project specs/decisions/reports;
2. Call `mark_internalized(item_id, target_project, spec_or_commit_ref, purge=True)` or
   `dismiss_with_evidence(item_id, evidence, target_project="", purge=True)`;
3. After the SQLite transaction succeeds, one compact JSON line is appended under cross-process
   file lock to `internalized_ledger.jsonl` (carrying `target_project`, `title`, `source_url`,
   and `spec_or_commit_ref` for bidirectional reconciliation and anti-zombie deduplication),
   while heavy `content_raw`, FTS5 trigrams, `sqlite-vec` chunks, and disk snapshots are wiped.
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import time
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple
from urllib.parse import urlsplit

from app.config import BASE_DIR, settings
from app.database import delete_item, get_db_connection, get_item_by_id, update_item_field
from app.deep_diagram import PAGE_POLICY, delete_diagram
from app.file_lock import FileLock
from app.snapshot import delete_html_snapshot
from app.url_canon import canonical_url

logger = logging.getLogger("omnikeep.digest_burn")

_HEX12_ID = re.compile(r"^[0-9a-f]{12}$")
_SAFE_STEM = re.compile(r"^[A-Za-z0-9_-]{1,100}$")
_HTTP_PREFIX = re.compile(r"^https?://", re.IGNORECASE)

# Cache keyed by (ledger_path_str, mtime_ns, size) ->
#   (by_item_id, by_page_canon, by_loose_page, by_repo_root_canon)
_LedgerIndex = Tuple[
    Dict[str, Dict[str, Any]],
    Dict[str, Dict[str, Any]],
    Dict[str, Dict[str, Any]],
    Dict[str, Dict[str, Any]],
]
_LEDGER_CACHE: Optional[Tuple[Tuple[str, int, int], _LedgerIndex]] = None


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


def _safe_page_canon(url: str) -> str:
    """Canonicalize a page URL without extracting embedded URLs from non-HTTP internal schemes."""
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
    """Return repo-level canonical URL ONLY when `url` itself points to the repository root.

    Dismissing a single issue/PR/discussion page (e.g. `github.com/org/repo/issues/123`) must NOT
    block future fan-out of the entire `org/repo` project.
    """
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
    """Scheme- and `www.`-insensitive key for general web URLs so http/www variants match."""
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


def _load_ledger_index() -> _LedgerIndex:
    global _LEDGER_CACHE
    p = ledger_path()
    empty: _LedgerIndex = ({}, {}, {}, {})
    if not p.is_file():
        return empty
    try:
        st = p.stat()
    except OSError:
        return empty

    cache_key = (str(p.resolve()), st.st_mtime_ns, st.st_size)
    if _LEDGER_CACHE is not None and _LEDGER_CACHE[0] == cache_key:
        return _LEDGER_CACHE[1]

    by_id: Dict[str, Dict[str, Any]] = {}
    by_page: Dict[str, Dict[str, Any]] = {}
    by_loose: Dict[str, Dict[str, Any]] = {}
    by_repo: Dict[str, Dict[str, Any]] = {}
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return empty

    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            entry = json.loads(s)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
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

    built: _LedgerIndex = (by_id, by_page, by_loose, by_repo)
    _LEDGER_CACHE = (cache_key, built)
    return built


def _invalidate_cache() -> None:
    global _LEDGER_CACHE
    _LEDGER_CACHE = None


def _append_ledger_entries(entries: List[Dict[str, Any]]) -> Path:
    p = ledger_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in entries)
    with p.open("a", encoding="utf-8") as fh:
        fh.write(payload)
        fh.flush()
        try:
            os.fsync(fh.fileno())
        except OSError:
            pass
    _invalidate_cache()
    return p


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
    """Return newest ledger entries first, filtered by `target_project` and optional `query`."""
    p = ledger_path()
    if not p.is_file():
        return []
    try:
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    proj_filter = (target_project or "").strip().lower()
    terms = [t.casefold() for t in (query or "").strip().split() if t.strip()]
    out: List[Dict[str, Any]] = []
    for raw in reversed(lines):
        s = raw.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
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


def _slim_item_in_place(item_id: str, agent_status: str) -> None:
    """Keep a minimal shell row (purge=False) while deleting raw content, deep analysis, vectors, and disk HTML."""
    from app.vector import delete_item_embeddings, load_vec_extension

    now = _now_iso()
    with closing(get_db_connection()) as conn, conn:
        has_vec = load_vec_extension(conn)
        conn.execute("BEGIN IMMEDIATE")
        delete_item_embeddings(conn, [item_id], has_vec)
        conn.execute(
            """
            UPDATE items
            SET content_raw = '',
                deep_analysis = '',
                is_read = 1,
                archived_at = COALESCE(archived_at, ?),
                agent_status = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (now, agent_status, now, item_id),
        )
    delete_html_snapshot(item_id)
    delete_diagram(item_id)


def _fetch_merged_children(primary_id: str) -> List[Dict[str, Any]]:
    with closing(get_db_connection()) as conn:
        rows = conn.execute(
            "SELECT id, url, title_l1, summary_l1, agent_status FROM items WHERE merged_into_id = ?",
            (primary_id,),
        ).fetchall()
    return [dict(r) for r in rows]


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
        entry["evidence"] = ref[:300]
    if note:
        entry["note"] = note[:300]
    if merged_into_id:
        entry["merged_into_id"] = merged_into_id
    return entry


def _execute_disposition(
    *,
    disposition: str,
    item_id: str,
    target_project: str,
    ref: str,
    purge: bool,
    note: str = "",
) -> Dict[str, Any]:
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

    with _acquire_ledger_lock():
        prior = get_burned_entry_by_item_id(clean_id)
        item = get_item_by_id(clean_id)
        if not item:
            if prior is not None:
                return {
                    "ok": True,
                    "already_burned": True,
                    "purged": bool(prior.get("purged", True)),
                    "entry": prior,
                }
            raise ValueError(f"找不到 ID 為「{clean_id}」的收藏，且吸收帳本亦無紀錄")

        if prior is not None and (bool(prior.get("purged", False)) or not purge):
            return {
                "ok": True,
                "already_burned": True,
                "purged": bool(prior.get("purged", False)),
                "entry": prior,
            }

        ts = _now_iso()
        merged_children = _fetch_merged_children(clean_id)

        # 1. Execute DB mutation FIRST and persist each deleted row's receipt immediately
        #    so neither a primary failure nor a child failure leaves unrecorded state.
        if purge:
            for child in merged_children:
                cid = str(child["id"])
                delete_item(cid)
                _append_ledger_entries([
                    _build_receipt(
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
                    )
                ])
            delete_item(clean_id)
        else:
            cur_agent = str(item.get("agent_status") or "")
            if disposition == "internalized":
                next_status = "on_demand" if cur_agent == "on_demand" else "adopted"
            else:
                next_status = "rejected"
            for child in merged_children:
                _slim_item_in_place(str(child["id"]), agent_status=next_status)
            _slim_item_in_place(clean_id, agent_status=next_status)
            if clean_note and not item.get("user_note"):
                update_item_field(clean_id, {"user_note": clean_note[:500]})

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
        )

        # 2. Persist primary receipt under the cross-process lock after DB state is committed.
        path = _append_ledger_entries([main_entry])

    return {
        "ok": True,
        "already_burned": False,
        "purged": bool(purge),
        "merged_burned_count": len(merged_children) if purge else 0,
        "ledger_path": str(path),
        "entry": main_entry,
    }


def mark_internalized(
    item_id: str,
    target_project: str,
    spec_or_commit_ref: str,
    purge: bool = True,
    note: str = "",
) -> Dict[str, Any]:
    """Record an item as internalized into `target_project` (`spec_or_commit_ref`) and burn raw data."""
    return _execute_disposition(
        disposition="internalized",
        item_id=item_id,
        target_project=target_project,
        ref=spec_or_commit_ref,
        purge=purge,
        note=note,
    )


def dismiss_with_evidence(
    item_id: str,
    evidence: str,
    target_project: str = "",
    purge: bool = True,
    note: str = "",
) -> Dict[str, Any]:
    """Record an item as dismissed with concrete counter-evidence and burn raw data."""
    return _execute_disposition(
        disposition="dismissed",
        item_id=item_id,
        target_project=target_project or "rejected",
        ref=evidence,
        purge=purge,
        note=note,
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
) -> Dict[str, Any]:
    """Prune orphan snapshot/diagram HTMLs, empty shell radar_digests, rebuild FTS5/vec0, and VACUUM.

    When `require_offline=True` (default), acquires the server's `.worker.lock` so `DROP TABLE vec_items`
    and `VACUUM` never race an active OmniKeep web/worker process.
    """
    from app.vector import delete_item_embeddings, init_vector_db, load_vec_extension

    worker_lock: Optional[FileLock] = None
    if require_offline:
        worker_lock = FileLock(f"{settings.DATABASE_PATH}.worker.lock")
        if not worker_lock.acquire():
            raise RuntimeError(
                "OmniKeep 伺服器正在運行中；請先停止服務後再執行 compact（或於受控離線視窗執行），避免向量索引重建空窗與鎖衝突。"
            )

    try:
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

                # Rebuild trigram FTS5 segments cleanly inside the write transaction
                conn.execute("INSERT INTO items_fts(items_fts) VALUES('rebuild')")
                if has_vec and (require_offline or not alive_ids):
                    conn.execute("DROP TABLE IF EXISTS vec_items")

        # Recreate compact vec_items virtual table matching active embedding dimension
        init_vector_db()

        orphan_snaps_removed = 0
        orphan_snap_bytes = 0
        if prune_orphan_snapshots:
            for html_file, stem in iter_managed_snapshot_files():
                if stem not in alive_ids:
                    if not require_offline and get_item_by_id(stem) is not None:
                        continue
                    try:
                        sz = html_file.stat().st_size
                        html_file.unlink()
                        orphan_snaps_removed += 1
                        orphan_snap_bytes += sz
                    except OSError:
                        continue

        vacuumed = False
        if vacuum:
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
            "orphan_embeddings_removed": orphan_embeddings_removed,
            "empty_digests_removed": empty_digests_removed,
            "ledger_entries": len(_load_ledger_index()[0]),
        }
    finally:
        if worker_lock is not None:
            worker_lock.release()
