"""Archive in bulk, and list archived items nobody came back to (2026-11-29 大整理).

Archiving keeps every item: it is only left out of the lists, the search box (unless
含封存 is ticked), digests and pushes. Nothing here deletes anything.

  apply      Archive every item saved up to now except the ids in --keep (a JSON list, or
             an object with "keep_ids"). Dry run unless --yes. Writes a receipt with the
             cut-off time, the archived and the kept ids to --receipt. is_read is left as
             it was: these items were put away, not read.
  untouched  Archived items that were not opened and did not turn up in a search since
             they were archived (last_accessed_at), with a sample: the list to offer for
             deletion later. --batch <applied_at from the receipt> narrows it to one bulk
             archive. Read-only.

Usage:
  python scripts/archive_cleanup.py apply --keep keep.json [--db omnikeep.db] [--yes] [--receipt out.json]
  python scripts/archive_cleanup.py untouched [--db omnikeep.db] [--batch ISO | --archived-before ISO] [--json]
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))


def default_db() -> str:
    from app.config import settings
    return settings.DATABASE_PATH


def load_keep(path: str) -> list[str]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    ids = data.get("keep_ids") if isinstance(data, dict) else data
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
        raise SystemExit(f"{path}: expected a JSON list of item ids (or {{'keep_ids': [...]}})")
    return ids


def connect(db: str, read_only: bool) -> sqlite3.Connection:
    if read_only:
        conn = sqlite3.connect(Path(db).resolve().as_uri() + "?mode=ro", uri=True, timeout=10.0)
    else:
        conn = sqlite3.connect(db, timeout=30.0)
        conn.execute("PRAGMA busy_timeout = 30000")
    conn.row_factory = sqlite3.Row
    return conn


def plan(conn: sqlite3.Connection, keep: list[str], cutoff: str) -> dict:
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS keep_ids (id TEXT PRIMARY KEY)")
    conn.execute("DELETE FROM keep_ids")
    conn.executemany("INSERT OR IGNORE INTO keep_ids (id) VALUES (?)", [(i,) for i in keep])
    where = ("archived_at IS NULL AND id NOT IN (SELECT id FROM keep_ids) "
             "AND julianday(created_at) <= julianday(?)")
    total = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
    to_archive = conn.execute(f"SELECT COUNT(*) FROM items WHERE {where}", (cutoff,)).fetchone()[0]
    kept_found = conn.execute("SELECT COUNT(*) FROM items WHERE id IN (SELECT id FROM keep_ids)").fetchone()[0]
    by_origin = {r[0] or "": r[1] for r in conn.execute(
        f"SELECT origin, COUNT(*) FROM items WHERE {where} GROUP BY origin", (cutoff,))}
    starred = conn.execute(f"SELECT COUNT(*) FROM items WHERE {where} AND is_starred = 1", (cutoff,)).fetchone()[0]
    return {"total": total, "to_archive": to_archive, "kept_found": kept_found, "kept_listed": len(set(keep)),
            "already_archived": conn.execute("SELECT COUNT(*) FROM items WHERE archived_at IS NOT NULL").fetchone()[0],
            "by_origin": by_origin, "starred_to_archive": starred, "where": where}


def cmd_apply(args: argparse.Namespace) -> int:
    db = args.db or default_db()
    keep = load_keep(args.keep)
    cutoff = args.cutoff or datetime.now(timezone.utc).isoformat()
    conn = connect(db, read_only=False)
    try:
        # The columns exist once the service has started on this version; add them otherwise.
        from app.database import _ensure_archive_columns
        _ensure_archive_columns(conn.cursor())
        conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        info = plan(conn, keep, cutoff)
        where = info.pop("where")
        report = {"db": str(Path(db).resolve()), "cutoff": cutoff, **info}
        if not args.yes:
            conn.rollback()
            print(json.dumps({"dry_run": True, **report}, ensure_ascii=False, indent=1))
            return 0
        applied_at = datetime.now(timezone.utc).isoformat()
        archived_ids = [r[0] for r in conn.execute(f"SELECT id FROM items WHERE {where} ORDER BY id", (cutoff,))]
        changed = conn.execute(f"UPDATE items SET archived_at = ? WHERE {where}", (applied_at, cutoff)).rowcount
        conn.commit()
    finally:
        conn.close()
    receipt = {"applied_at": applied_at, "archived": changed, **report, "keep_ids": sorted(set(keep)),
               "archived_ids": archived_ids}
    if args.receipt:
        Path(args.receipt).write_text(json.dumps(receipt, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({k: v for k, v in receipt.items() if k not in ("keep_ids", "archived_ids")},
                     ensure_ascii=False, indent=1))
    return 0


def cmd_untouched(args: argparse.Namespace) -> int:
    db = args.db or default_db()
    conn = connect(db, read_only=True)
    try:
        scope = ["archived_at IS NOT NULL"]
        params: list = []
        if args.batch:  # one bulk archive: every item it archived got its applied_at
            scope.append("archived_at = ?")
            params.append(args.batch)
        elif args.archived_before:
            scope.append("archived_at <= ?")
            params.append(args.archived_before)
        in_scope_clause = " AND ".join(scope)
        clause = in_scope_clause + " AND (last_accessed_at IS NULL OR last_accessed_at < archived_at)"
        archived = conn.execute("SELECT COUNT(*) FROM items WHERE archived_at IS NOT NULL").fetchone()[0]
        in_scope = conn.execute(f"SELECT COUNT(*) FROM items WHERE {in_scope_clause}", params).fetchone()[0]
        count = conn.execute(f"SELECT COUNT(*) FROM items WHERE {clause}", params).fetchone()[0]
        by_origin = {r[0] or "": r[1] for r in conn.execute(
            f"SELECT origin, COUNT(*) FROM items WHERE {clause} GROUP BY origin", params)}
        starred = conn.execute(f"SELECT COUNT(*) FROM items WHERE {clause} AND is_starred = 1", params).fetchone()[0]
        sample = [dict(r) for r in conn.execute(
            f"SELECT id, title_l1, origin, archived_at FROM items WHERE {clause} "
            "ORDER BY created_at DESC LIMIT ?", [*params, args.sample])]
    finally:
        conn.close()
    result = {"archived": archived, "in_scope": in_scope, "untouched": count, "came_back_to": in_scope - count,
              "by_origin": by_origin, "starred": starred, "sample": sample}
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=1))
    else:
        print(f"封存 {archived} 張；範圍內 {in_scope} 張，其中 {count} 張封存後沒被打開、也沒被搜尋命中"
              f"（來源：{by_origin}，加星 {starred} 張）")
        for row in sample:
            print(f"  {row['id']}  {row['title_l1']}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    p_apply = sub.add_parser("apply", help="archive everything saved up to now except --keep")
    p_apply.add_argument("--keep", required=True, help="JSON list of item ids to leave as they are")
    p_apply.add_argument("--db", help="database path (default: the service's DATABASE_PATH)")
    p_apply.add_argument("--cutoff", help="archive items saved up to this ISO time (default: now)")
    p_apply.add_argument("--receipt", help="write the receipt (JSON) here")
    p_apply.add_argument("--yes", action="store_true", help="really archive; without it this is a dry run")
    p_apply.set_defaults(func=cmd_apply)
    p_untouched = sub.add_parser("untouched", help="archived items not opened or searched since")
    p_untouched.add_argument("--db", help="database path (default: the service's DATABASE_PATH)")
    p_untouched.add_argument("--batch", help="only the items one bulk archive archived (its receipt's applied_at)")
    p_untouched.add_argument("--archived-before", help="only items archived by this ISO time")
    p_untouched.add_argument("--sample", type=int, default=20)
    p_untouched.add_argument("--json", action="store_true")
    p_untouched.set_defaults(func=cmd_untouched)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
