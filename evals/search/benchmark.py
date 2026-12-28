"""Reproduce a synthetic search suite with no server or model download.

Run from the repository root with python -m evals.search.benchmark blind --size 1000
"""
import argparse
import asyncio
import csv
import math
import os
import statistics
import time
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory


def isolate(root: Path) -> None:
    # Set test mode before any app import. Never inherit provider settings.
    for name in list(os.environ):
        if name.upper() not in {
            "PATH", "SYSTEMROOT", "WINDIR", "TMP", "TEMP", "TMPDIR", "HOME", "USERPROFILE",
            "APPDATA", "LOCALAPPDATA", "COMSPEC", "PATHEXT", "PYTHONUTF8",
        }:
            del os.environ[name]
    os.environ.update(
        OMNIKEEP_TESTING="1", OMNIKEEP_TEST_ROOT=str(root), OMNIKEEP_LOCAL_AI="off",
        DATABASE_PATH=str(root / "library.db"), SNAPSHOT_DIR=str(root / "snaps"),
        COVER_CACHE_DIR=str(root / "covers"), TRACE_DIR=str(root / "traces"),
        INTERNALIZED_LEDGER_PATH=str(root / "ledger.jsonl"), BACKUP_DIR=str(root / "backups"),
        BACKUP_SINK="off", BACKGROUND_SERVICES_ENABLED="false", BROWSER_CDP_AUTOLAUNCH="false",
    )


def seed(rows: list[list[str]], size: int) -> None:
    from app import database as db, vector

    db.init_db()
    vector.init_vector_db()
    if vector.target_embedding_model() != vector.LOCAL_EMBEDDING_MODEL:
        raise RuntimeError("Expected the offline hash model")
    topics = "海洋 飲品 鏡頭 植栽 組裝 烘焙 公路 生態".split()
    words = "reef coffee star tank keyboard flour chain bird".split()
    # Keep the WAL open throughout data generation.
    with closing(db.get_db_connection()):
        for i in range(size):
            if i < len(rows):
                key, title, body = rows[i][:3]
            else:
                key = f"N{i:04d}"
                title = f"{topics[i % 8]} / field notes {i}"
                body = f"{words[i % 8]} sample {i} / 測站日誌"
            url = "https://example.invalid/doc/" + key
            db.save_item({
                "id": key, "url": url, "title_l1": title, "summary_l1": f"紀錄 #{i} – {title}",
                "category_name": ("自然", "生活", "工程", "旅行")[i % 4],
                "content_raw": f"前言 {i}。\n\n{body}\n\n附錄。", "cover_image": url + ".png",
                "user_note": f"筆記 #{i} O'Reilly <&> 50%_ 🐤\n第二行",
                "tech_tags": ["雙語", f"group-{i % 19}", "C++"], "is_starred": i % 2,
            }, capture="public")
            embedding = vector._deterministic_local_embedding(f"{title} {body}", vector.DEFAULT_DIM)
            if not vector.store_item_embedding(key, embedding, vector.LOCAL_EMBEDDING_MODEL):
                raise RuntimeError(f"Could not index {key}")


async def measure(header: list[str], rows: list[list[str]], rounds: int) -> None:
    import httpx
    from fastapi import FastAPI
    from app.routers import items_router

    app = FastAPI()
    app.include_router(items_router)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test.invalid", trust_env=False) as client:
        async def search(query: str) -> list[str]:
            response = await client.get("/api/items/search/semantic", params={"q": query, "limit": 50})
            return [item["id"] for item in response.raise_for_status().json()]

        await search("warmup")
        times = []
        for _ in range(rounds):
            for column, label in enumerate(header[3:], 3):
                first = five = 0
                for row in rows:
                    start = time.perf_counter()
                    ids = await search(row[column])
                    times.append((time.perf_counter() - start) * 1000)
                    first += row[0] in ids[:1]
                    five += row[0] in ids[:5]
                print(f"{label}  Top 1 {first}/{len(rows)}  Top 5 {five}/{len(rows)}")
        p95 = sorted(times)[math.ceil(0.95 * len(times)) - 1]
        print(f"{len(times)} searches  median {statistics.median(times):.1f} ms  p95 {p95:.1f} ms")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("suite", choices=["holdout", "blind"])
    parser.add_argument("--size", type=int, default=1000)
    parser.add_argument("--rounds", type=int, default=1)
    args = parser.parse_args()
    with Path(__file__).with_name(args.suite + ".tsv").open(encoding="utf-8-sig") as file:
        header, *rows = csv.reader(file, delimiter="\t")
    if args.size < len(rows) or args.rounds < 1:
        parser.error(f"Use at least {len(rows)} items and one round")
    with TemporaryDirectory(prefix="omnikeep-search-") as directory:
        isolate(Path(directory))
        from app import database as db
        try:
            seed(rows, args.size)
            asyncio.run(measure(header, rows, args.rounds))
        finally:
            db.close_kept_connections()


if __name__ == "__main__":
    main()
