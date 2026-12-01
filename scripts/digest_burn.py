"""CLI for OmniKeep's Digest-and-Burn pipeline (status, internalize, dismiss, ledger, compact, batch)."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import sys
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import settings  # noqa: E402
from app.database import get_db_connection  # noqa: E402
from app.digest_burn import (  # noqa: E402
    compact_and_prune_storage,
    dismiss_with_evidence,
    fetch_merged_subtree,
    iter_managed_snapshot_files,
    ledger_path,
    list_burned_ledger,
    mark_internalized,
)
from app.file_lock import FileLock  # noqa: E402


def _backup_before_write(tag: str) -> Path:
    """Back up SQLite DB, internalized ledger, HTML snapshots, and Archify diagrams before destructive runs."""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    dest_dir = Path(settings.BACKUP_DIR) / f"pre-{tag}-{stamp}"
    dest_dir.mkdir(parents=True, exist_ok=True)

    src_db = Path(settings.DATABASE_PATH).resolve()
    if src_db.is_file():
        dst_db = dest_dir / src_db.name
        uri = src_db.as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as src, closing(sqlite3.connect(str(dst_db))) as dst:
            with dst:
                src.backup(dst)

    lp = ledger_path()
    if lp.is_file():
        shutil.copy2(lp, dest_dir / lp.name)

    snap_root = Path(settings.SNAPSHOT_DIR)
    for html_file, _ in iter_managed_snapshot_files(snap_root):
        rel = html_file.relative_to(snap_root)
        dst_html = dest_dir / "snapshots" / rel
        dst_html.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(html_file, dst_html)

    return dest_dir


def cmd_status() -> int:
    db_file = Path(settings.DATABASE_PATH)
    db_mb = round(db_file.stat().st_size / 1048576.0, 2) if db_file.is_file() else 0.0
    with closing(get_db_connection()) as conn:
        alive_ids = {r["id"] for r in conn.execute("SELECT id FROM items").fetchall()}
        digests = conn.execute("SELECT id, item_ids FROM radar_digests").fetchall()

    empty_digests = 0
    for d in digests:
        try:
            d_ids = json.loads(d["item_ids"] or "[]")
        except ValueError:
            d_ids = []
        if not any(str(x) in alive_ids for x in (d_ids if isinstance(d_ids, list) else [])):
            empty_digests += 1

    alive_snaps, orphan_snaps, orphan_bytes, total_snap_bytes = 0, 0, 0, 0
    for f, stem in iter_managed_snapshot_files():
        try:
            sz = f.stat().st_size
        except OSError:
            continue
        total_snap_bytes += sz
        if stem in alive_ids:
            alive_snaps += 1
        else:
            orphan_snaps += 1
            orphan_bytes += sz

    lp = ledger_path()
    ledger_count = 0
    if lp.is_file():
        ledger_count = sum(1 for ln in lp.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip())

    payload = {
        "db_path": str(db_file),
        "db_size_mb": db_mb,
        "alive_items": len(alive_ids),
        "radar_digests_total": len(digests),
        "radar_digests_empty_shells": empty_digests,
        "snapshots_alive_files": alive_snaps,
        "snapshots_orphan_files": orphan_snaps,
        "snapshots_orphan_mb": round(orphan_bytes / 1048576.0, 2),
        "snapshots_total_mb": round(total_snap_bytes / 1048576.0, 2),
        "ledger_path": str(lp),
        "ledger_entries": ledger_count,
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def cmd_compact(yes: bool, allow_online: bool) -> int:
    if not yes:
        print("Dry run: nothing changed. Pass --yes to back up DB/snapshots and execute compact.")
        return cmd_status()

    worker_lock: Optional[FileLock] = None
    if not allow_online:
        worker_lock = FileLock(f"{settings.DATABASE_PATH}.worker.lock")
        if not worker_lock.acquire():
            raise RuntimeError(
                "OmniKeep 伺服器正在運行中；請先停止服務後再執行 compact，避免線上鎖衝突與新快照競態。"
            )
    try:
        bdir = _backup_before_write("compact")
        res = compact_and_prune_storage(
            require_offline=not allow_online,
            _worker_lock_already_held=worker_lock is not None,
        )
        res["backup_dir"] = str(bdir)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    finally:
        if worker_lock is not None:
            worker_lock.release()


def _load_manifest(manifest_path: Path) -> List[Dict[str, Any]]:
    if not manifest_path.is_file():
        raise ValueError(f"找不到批次清單檔案：{manifest_path}")
    raw_text = manifest_path.read_text(encoding="utf-8-sig").strip()
    if not raw_text:
        raise ValueError("批次清單檔案為空")

    records: List[Any]
    if raw_text.startswith("["):
        parsed = json.loads(raw_text)
        if not isinstance(parsed, list):
            raise ValueError("JSON 批次清單根節點必須為陣列")
        records = parsed
    else:
        records = [json.loads(ln) for ln in raw_text.splitlines() if ln.strip()]

    seen_ids: Set[str] = set()
    validated: List[Dict[str, Any]] = []
    for idx, rec in enumerate(records, 1):
        if not isinstance(rec, dict):
            raise ValueError(f"第 {idx} 筆清單紀錄必須為 JSON 物件")
        iid = str(rec.get("item_id") or "").strip()
        disp = str(rec.get("disposition") or "").strip().lower()
        proj = str(rec.get("target_project") or "").strip()
        ref = str(rec.get("spec_or_commit_ref") or rec.get("ref") or "").strip()
        evidence = str(rec.get("evidence") or "").strip()
        note = str(rec.get("note") or "").strip()

        if "purge" in rec:
            raw_purge = rec["purge"]
            if not isinstance(raw_purge, bool):
                raise ValueError(f"第 {idx} 筆 ({iid}) purge 必須為 JSON 布林值 true 或 false，收到 {raw_purge!r}")
            purge = raw_purge
        else:
            purge = True

        if not iid:
            raise ValueError(f"第 {idx} 筆缺少 item_id")
        if iid in seen_ids:
            raise ValueError(f"第 {idx} 筆 ({iid}) 於清單中重複出現")
        seen_ids.add(iid)

        if disp not in ("internalized", "dismissed"):
            raise ValueError(f"第 {idx} 筆 ({iid}) disposition 必須為 'internalized' 或 'dismissed'")
        if disp == "internalized":
            if not proj:
                raise ValueError(f"第 {idx} 筆 ({iid}) internalized 必須填寫 target_project")
            if not ref:
                raise ValueError(f"第 {idx} 筆 ({iid}) internalized 必須填寫 spec_or_commit_ref")
        else:
            if not (evidence or ref):
                raise ValueError(f"第 {idx} 筆 ({iid}) dismissed 必須填寫 evidence")

        validated.append({
            "item_id": iid,
            "disposition": disp,
            "target_project": proj or "rejected",
            "spec_or_commit_ref": ref,
            "evidence": evidence or ref,
            "purge": purge,
            "note": note,
        })
    return validated


def cmd_batch(manifest: str, yes: bool, allow_online: bool) -> int:
    entries = _load_manifest(Path(manifest))
    explicit_ids: Set[str] = {e["item_id"] for e in entries}
    by_proj: Dict[str, int] = {}
    by_disp: Dict[str, int] = {"internalized": 0, "dismissed": 0}
    by_purge: Dict[str, int] = {"purge": 0, "keep_shell": 0}
    for e in entries:
        by_disp[e["disposition"]] = by_disp.get(e["disposition"], 0) + 1
        by_proj[e["target_project"]] = by_proj.get(e["target_project"], 0) + 1
        if e["purge"]:
            by_purge["purge"] += 1
        else:
            by_purge["keep_shell"] += 1

    implicit_merged_ids: Set[str] = set()
    if Path(settings.DATABASE_PATH).is_file():
        with closing(get_db_connection()) as conn:
            for e in entries:
                if e["purge"]:
                    for ch in fetch_merged_subtree(conn, e["item_id"]):
                        cid = str(ch["id"])
                        if cid not in explicit_ids:
                            implicit_merged_ids.add(cid)

    plan: Dict[str, Any] = {
        "manifest": str(Path(manifest).resolve()),
        "dry_run": not yes,
        "manifest_entries": len(entries),
        "by_disposition": by_disp,
        "by_purge": by_purge,
        "by_project": by_proj,
        "implicit_merged_duplicates_count": len(implicit_merged_ids),
    }
    if not yes:
        print("Dry run: manifest validated, nothing changed. Pass --yes after owner confirmation to execute.")
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return 0

    worker_lock: Optional[FileLock] = FileLock(f"{settings.DATABASE_PATH}.worker.lock")
    got_offline_lock = worker_lock.acquire()
    if not got_offline_lock:
        worker_lock = None

    try:
        bdir = _backup_before_write("batch-burn")
        executed = 0
        already_burned = 0
        for e in entries:
            if e["disposition"] == "internalized":
                res = mark_internalized(
                    item_id=e["item_id"],
                    target_project=e["target_project"],
                    spec_or_commit_ref=e["spec_or_commit_ref"],
                    purge=e["purge"],
                    note=e["note"],
                    skip_merged_ids=explicit_ids,
                )
            else:
                res = dismiss_with_evidence(
                    item_id=e["item_id"],
                    evidence=e["evidence"],
                    target_project=e["target_project"],
                    purge=e["purge"],
                    note=e["note"],
                    skip_merged_ids=explicit_ids,
                )
            if res.get("already_burned"):
                already_burned += 1
            else:
                executed += 1

        compaction: Optional[Dict[str, Any]] = None
        compact_skipped_reason = ""
        if got_offline_lock or allow_online:
            compaction = compact_and_prune_storage(
                require_offline=not allow_online,
                _worker_lock_already_held=got_offline_lock,
            )
        else:
            compact_skipped_reason = "伺服器在線中，已略過離線快照清理與 VACUUM（請於停機後執行 compact --yes）"

        out: Dict[str, Any] = {
            **plan,
            "backup_dir": str(bdir),
            "burned_executed": executed,
            "already_burned": already_burned,
            "compaction": compaction,
        }
        if compact_skipped_reason:
            out["compact_skipped"] = compact_skipped_reason
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    finally:
        if worker_lock is not None:
            worker_lock.release()


def main(argv: Optional[Sequence[str]] = None) -> int:
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if callable(reconfigure):
        reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="OmniKeep Digest-and-Burn CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="Show DB size, orphan snapshot/diagram counts, empty digests, and ledger stats")

    p_int = sub.add_parser("internalize", help="Record item internalized into project and burn raw data")
    p_int.add_argument("item_id")
    p_int.add_argument("--project", required=True, help="Target project name")
    p_int.add_argument("--ref", required=True, help="Target spec path, report path, or commit SHA")
    p_int.add_argument("--note", default="", help="Optional short note")
    p_int.add_argument("--no-purge", action="store_true", help="Keep shell row while clearing content_raw & vectors")

    p_dis = sub.add_parser("dismiss", help="Dismiss item with concrete evidence and burn raw data")
    p_dis.add_argument("item_id")
    p_dis.add_argument("--evidence", required=True, help="Counter-evidence or rejection reason")
    p_dis.add_argument("--project", default="", help="Optional project context")
    p_dis.add_argument("--note", default="", help="Optional short note")
    p_dis.add_argument("--no-purge", action="store_true", help="Keep shell row while clearing content_raw & vectors")

    p_led = sub.add_parser("ledger", help="Search or list recent entries in internalized_ledger.jsonl")
    p_led.add_argument("--limit", type=int, default=20)
    p_led.add_argument("--project", default="", help="Filter by target_project")
    p_led.add_argument("--query", default="", help="Keyword filter across title, source_url, spec_or_commit_ref")

    p_cmp = sub.add_parser("compact", help="Remove orphan snapshots/diagrams, empty digests, rebuild FTS5/vec0, VACUUM")
    p_cmp.add_argument("--yes", action="store_true", help="Execute after creating full backup")
    p_cmp.add_argument("--allow-online", action="store_true", help="Run DB-only safe cleanup without offline lock")

    p_bat = sub.add_parser("batch", help="Execute verified Digest-and-Burn manifest (.json or .jsonl)")
    p_bat.add_argument("--manifest", required=True, help="Path to verified JSON/JSONL disposition manifest")
    p_bat.add_argument("--yes", action="store_true", help="Execute after creating full backup")
    p_bat.add_argument("--allow-online", action="store_true", help="Run DB-only safe post-cleanup without offline lock")

    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        if args.cmd == "status":
            return cmd_status()
        if args.cmd == "internalize":
            res = mark_internalized(
                item_id=args.item_id,
                target_project=args.project,
                spec_or_commit_ref=args.ref,
                purge=not args.no_purge,
                note=args.note,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        if args.cmd == "dismiss":
            res = dismiss_with_evidence(
                item_id=args.item_id,
                evidence=args.evidence,
                target_project=args.project,
                purge=not args.no_purge,
                note=args.note,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        if args.cmd == "ledger":
            rows = list_burned_ledger(limit=args.limit, target_project=args.project, query=args.query)
            print(json.dumps(rows, ensure_ascii=False, indent=2))
            return 0
        if args.cmd == "compact":
            return cmd_compact(yes=bool(args.yes), allow_online=bool(args.allow_online))
        if args.cmd == "batch":
            return cmd_batch(manifest=args.manifest, yes=bool(args.yes), allow_online=bool(args.allow_online))
    except (ValueError, RuntimeError, sqlite3.Error, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    return 1


if __name__ == "__main__":
    os.environ.setdefault("PYTHONUTF8", "1")
    raise SystemExit(main())
