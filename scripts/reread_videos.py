"""Public video re-read on an explicit collection copy. Run with python -m scripts.reread_videos."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

FIELDS = ("source_type", "content_raw", "analysis_status", "summary_l1", "deep_analysis", "updated_at")


def _target(row):
    from app.parsers.reel import is_video_reel_url
    from app.parsers.x_posts import x_status
    from app.parsers.transcript import TRANSCRIPT_MISSING

    raw = row["content_raw"] or ""
    return (
        is_video_reel_url(row["url"]) and row["source_type"] == "web"
        or TRANSCRIPT_MISSING in raw
        or x_status(row["url"]) and ("影片：" in raw or "video.twimg.com/" in raw)
        or row["source_type"] in ("youtube", "bilibili", "reel") and row["analysis_status"] in ("failed", "partial")
    )


async def _read(row):
    from app.pipeline import parse_url, FETCH_FAILED_TAG
    from app.parsers.cookie_manager import public_only
    from app.parsers.dead_link import DeadLinkError
    from app.parsers.reel import ReelUnavailableError
    from app.parsers.transcript import TRANSCRIPT_MISSING
    from app.video_status import apply_partial_markers

    try:
        with public_only():
            data = await parse_url(row["url"], cloud_ok=False)
    except (DeadLinkError, ReelUnavailableError) as exc:
        data = {"video_status": "failed", "video_missing_reason": str(exc),
                "content_raw": f"{TRANSCRIPT_MISSING}\n原因：{exc}"}
    status = data.get("video_status")
    if status not in ("failed", "partial", "done") or data.get("used_cookies_or_auth"):
        raise ValueError("未取得公開影片判定，保留原紀錄")
    reason = data.get("video_missing_reason") or data.get("transcript_reason") or ""
    summary, deep = "已重讀聲音與畫面，尚未重新摘要。", ""
    if status == "partial":
        summary, deep = apply_partial_markers("尚未重新摘要。", "", data["video_missing"], reason)
    elif status == "failed":
        summary, deep = FETCH_FAILED_TAG + (reason or "未讀到影片內容"), "可重新擷取。"
    return {**row, "source_type": data.get("source_type", row["source_type"]),
            "content_raw": data["content_raw"], "analysis_status": status, "summary_l1": summary,
            "deep_analysis": deep, "updated_at": datetime.now(timezone.utc).isoformat()}


def _write(conn, old, new):
    assignments = ", ".join(f"{key}=?" for key in FIELDS)
    changed = conn.execute(f"UPDATE items SET {assignments} WHERE id=? AND url=? AND updated_at IS ?",
                           (*[new[k] for k in FIELDS], old["id"], old["url"], old["updated_at"]))
    if changed.rowcount != 1:
        raise ValueError("紀錄已變更，停止寫入")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--id", action="append", default=[])
    parser.add_argument("--out", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--execute", action="store_true")
    mode.add_argument("--restore", action="store_true")
    args = parser.parse_args(argv)
    path = args.db.resolve(strict=True)
    if (args.execute or args.restore) and not args.out:
        parser.error("--execute / --restore 需要 --out")
    if __name__ == "__main__":
        # Keep CLI imports independent of the desktop configuration and browser.
        os.environ.update(OMNIKEEP_TESTING="1", OMNIKEEP_TEST_ROOT=str(path.parent),
                          DATABASE_PATH=str(path), BROWSER_CDP_AUTOLAUNCH="false",
                          HF_HUB_OFFLINE="1", HF_HUB_DISABLE_IMPLICIT_TOKEN="1")
    from app.config import settings
    if Path(settings.DATABASE_PATH).resolve() != path:
        parser.error("目前程序連線與 --db 不符")
    uri = path.as_uri() + ("?mode=rw" if args.execute or args.restore else "?mode=ro")
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        if args.restore:
            with (args.out / "after.jsonl").open(encoding="utf-8") as journal:
                versions = {r["id"]: r["updated_at"] for r in map(json.loads, journal)}
            with conn, (args.out / "before.jsonl").open(encoding="utf-8") as backup:
                for line in backup:
                    old = json.loads(line)
                    if old["id"] not in versions:
                        continue
                    current = conn.execute("SELECT updated_at FROM items WHERE id=?", (old["id"],)).fetchone()
                    if current and current[0] == old["updated_at"]:
                        continue  # interrupted before commit, or already restored
                    _write(conn, {**old, "updated_at": versions[old["id"]]}, old)
            return 0
        rows = [dict(r) for r in conn.execute(
            f"SELECT id, url, {', '.join(FIELDS)} FROM items WHERE archived_at IS NULL AND analysis_status NOT IN ('private','pending') "
            "AND NOT EXISTS (SELECT 1 FROM ai_meta WHERE key='capture:' || items.id AND value='private') "
            "AND url IS NOT NULL ORDER BY id")
            if (not args.id or r["id"] in args.id) and _target(r)]
        for row in rows:
            print(row["id"], row["source_type"], row["analysis_status"])
        if not args.execute or not rows:
            return 0
        args.out.mkdir(mode=0o700, parents=True, exist_ok=False)
        with (args.out / "before.jsonl").open("x", encoding="utf-8") as backup:
            for row in rows:
                backup.write(json.dumps(row, ensure_ascii=False) + "\n")
            backup.flush()
            os.fsync(backup.fileno())
        failures = 0
        with (args.out / "after.jsonl").open("x", encoding="utf-8") as journal:
            for row in rows:
                try:
                    new = asyncio.run(_read(row))
                except Exception as exc:  # noqa: BLE001 - isolate a failed network/parser job
                    print(row["id"], type(exc).__name__)
                    failures += 1
                    continue
                journal.write(json.dumps({"id": row["id"], "updated_at": new["updated_at"]}) + "\n")
                journal.flush()
                os.fsync(journal.fileno())
                with conn:
                    _write(conn, row, new)
                print(row["id"], new["analysis_status"])
        return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
