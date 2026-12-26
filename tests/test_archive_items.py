"""封存 (2026-11-29 大整理): one meaning, archived_at. The 封存 button, E, a swipe, the bots,
MCP and rules archive (is_read follows), and so does the bulk 大整理 (archived_at only). An
archived item is kept, but left out of the lists, the search box, digests and pushes; the
封存 view lists it and a search finds it with 含封存. It comes back one by one or all at
once; a link sent again lands on the archived item without a new analysis; and
last_accessed_at records when an item was opened or found, for the list of archived items
nobody came back to."""
import json
import sqlite3
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from app import database
from app.config import settings
from app.database import (
    archived_ids_among,
    count_items,
    drop_archived,
    get_daily_review_deck,
    get_db_connection,
    get_item_by_id,
    get_items,
    get_pending_analysis_items,
    get_radar_items_updated_since,
    get_status_counts,
    get_swipe_deck,
    init_db,
    save_item,
    search_candidates,
    set_items_archived,
    touch_items,
)
from app.main import app

client = TestClient(app, headers={"Authorization": f"Bearer {settings.API_KEY}"})


@pytest.fixture
def case_dir():
    """The folder this test's isolated database lives in (conftest.isolated_runtime)."""
    from pathlib import Path
    return Path(settings.DATABASE_PATH).parent


def _item(slug, title=None, **extra):
    return save_item({"url": f"https://example.com/{slug}", "title_l1": title or f"項目 {slug}",
                      "summary_l1": "摘要", "source_type": "web", "tech_tags": [], **extra}, capture="public")


def _get(item_id):
    item = get_item_by_id(item_id)
    assert item is not None
    return item


def _row(item_id):
    with closing(get_db_connection()) as conn:
        return dict(conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone())


def _ids(rows):
    return sorted(r["id"] for r in rows)


# ── Schema ─────────────────────────────────────────────────────────

def test_the_migration_adds_both_columns_once_and_can_run_again(case_dir):
    db = case_dir / "old.db"
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE items (id TEXT PRIMARY KEY, url TEXT, title_l1 TEXT)")
        conn.execute("INSERT INTO items VALUES ('a', 'https://example.com/a', 'A')")
        for _ in range(3):  # every start runs it again
            database._ensure_archive_columns(conn.cursor())
        cols = [r[1] for r in conn.execute("PRAGMA table_info(items)")]
        indexes = [r[1] for r in conn.execute("PRAGMA index_list(items)")]
        row = conn.execute("SELECT archived_at, last_accessed_at FROM items").fetchone()
    assert cols.count("archived_at") == 1 and cols.count("last_accessed_at") == 1
    assert "idx_items_archived" in indexes
    assert row == (None, None)  # nothing is archived by the migration itself


def test_the_migration_gives_items_archived_the_old_way_an_archived_at_once(case_dir):
    db = case_dir / "old-read.db"
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE items (id TEXT PRIMARY KEY, url TEXT, is_read INTEGER DEFAULT 0,"
                     " is_starred INTEGER DEFAULT 0, created_at TEXT, updated_at TEXT)")
        conn.executemany("INSERT INTO items VALUES (?, ?, ?, ?, ?, ?)", [
            ("read", "https://example.com/r", 1, 0, "2026-01-01T00:00:00", "2026-02-01T00:00:00"),
            ("read-no-update", "https://example.com/n", 1, 0, "2026-01-05T00:00:00", ""),
            ("read-starred", "https://example.com/s", 1, 1, "2026-01-01T00:00:00", "2026-02-01T00:00:00"),
            ("unread", "https://example.com/u", 0, 0, "2026-01-01T00:00:00", "2026-02-01T00:00:00"),
        ])
        database._ensure_archive_columns(conn.cursor())
        # Read again later: the backfill ran with the column, and does not run on every start.
        conn.execute("UPDATE items SET is_read = 1 WHERE id = 'unread'")
        database._ensure_archive_columns(conn.cursor())
        rows = dict(conn.execute("SELECT id, archived_at FROM items").fetchall())
    # Starred stays in 加星, as it was.
    assert rows == {"read": "2026-02-01T00:00:00", "read-no-update": "2026-01-05T00:00:00",
                    "read-starred": None, "unread": None}


def test_init_db_runs_twice_on_the_same_database():
    init_db()
    init_db()
    keep = _item("kept")
    assert _get(keep)["archived_at"] is None


# ── Lists, search and counts ───────────────────────────────────────

def test_archived_items_leave_the_list_search_and_counts_until_asked_for():
    shown = _item("shown", title="向量資料庫入門")
    hidden = _item("hidden", title="向量資料庫進階")
    assert set_items_archived([hidden], True) == 1

    assert _ids(get_items(limit=50)) == [shown]
    assert count_items() == 1
    assert _ids(get_items(query="向量資料庫", limit=50)) == [shown]
    assert count_items(query="向量資料庫") == 1
    assert [r["id"] for r in search_candidates("向量資料庫")] == [shown]

    assert _ids(get_items(limit=50, archived="include")) == sorted([shown, hidden])
    assert count_items(query="向量資料庫", archived="include") == 2
    assert _ids(get_items(query="向量資料庫", limit=50, archived="only")) == [hidden]
    assert _ids(search_candidates("向量資料庫", archived="include")) == sorted([shown, hidden])

    listed = get_items(limit=50, archived="include", include_body=False)
    assert {r["id"]: bool(r["archived_at"]) for r in listed} == {shown: False, hidden: True}


def test_an_unknown_archive_scope_is_refused():
    with pytest.raises(ValueError):
        get_items(archived="everything")


def test_counts_leave_archived_items_out_and_report_them_on_their_own():
    _item("unread")
    _item("saved-archived", is_read=1)  # a rule that archives: archived from the start
    _item("starred", is_starred=1)
    gone = _item("gone", is_starred=1)
    set_items_archived([gone], True)
    stats = get_status_counts()
    assert stats == {"inbox": 2, "starred": 1, "archived": 2, "radar": 0, "total": 2}


def test_category_counts_match_what_the_category_lists():
    from app.database import add_category, get_all_categories
    add_category("讀書")
    _item("kept", category_name="讀書")
    gone = _item("gone", category_name="讀書")
    set_items_archived([gone], True)
    counts = {c["name"]: c["item_count"] for c in get_all_categories()}
    assert counts["讀書"] == 1 == count_items(category="讀書")


def test_archiving_keeps_the_first_time_marks_it_read_and_leaves_the_row_otherwise_alone():
    item_id = _item("once")
    before = _row(item_id)
    set_items_archived([item_id], True, now="2026-11-29T00:00:00+00:00")
    assert set_items_archived([item_id], True, now="2026-12-01T00:00:00+00:00") == 0
    after = _row(item_id)
    assert after["archived_at"] == "2026-11-29T00:00:00+00:00" and after["is_read"] == 1
    # updated_at stays: the daily digest reads it as "newly analysed".
    assert after["updated_at"] == before["updated_at"]
    assert set_items_archived([item_id], False) == 1
    back = _row(item_id)
    assert back["archived_at"] is None and back["is_read"] == 0  # back in the inbox
    assert set_items_archived([item_id], False) == 0


def test_the_bulk_archive_can_leave_is_read_alone():
    item_id = _item("bulk-unread")
    set_items_archived([item_id], True, sync_read=False)
    row = _row(item_id)
    assert row["archived_at"] is not None and row["is_read"] == 0
    # Brought back by hand, it is 待讀 as it was.
    set_items_archived([item_id], False)
    assert _row(item_id)["is_read"] == 0


def test_marking_read_or_unread_archives_and_brings_back():
    """The bots, MCP and older clients send is_read: it means 封存, as in the app."""
    item_id = _item("bot")
    assert database.update_item_field(item_id, {"is_read": 1})
    first = _row(item_id)["archived_at"]
    assert first is not None and count_items() == 0
    database.update_item_field(item_id, {"is_read": 1})
    assert _row(item_id)["archived_at"] == first  # archived once, at the first time
    database.update_item_field(item_id, {"is_starred": 1})
    assert _row(item_id)["archived_at"] == first
    database.update_item_field(item_id, {"is_read": 0})
    assert _row(item_id)["archived_at"] is None and count_items() == 1
    assert not database.update_item_field("nope", {"is_read": 1})


def test_archiving_many_ids_goes_through_in_chunks():
    ids = [_item(f"bulk{i}") for i in range(1203)]
    assert set_items_archived(ids, True) == 1203
    assert count_items() == 0
    assert len(archived_ids_among(ids)) == 1203
    assert set_items_archived(ids, False) == 1203


def test_saving_an_archived_item_again_keeps_it_archived():
    item_id = _item("reanalysed")
    set_items_archived([item_id], True)
    save_item({"url": "https://example.com/reanalysed", "title_l1": "重新分析", "summary_l1": "新摘要",
               "source_type": "web", "tech_tags": []}, capture="public")
    assert _row(item_id)["archived_at"] is not None


# ── Radar, digests, decks and pushes ───────────────────────────────

def test_radar_backfill_digest_and_decks_leave_archived_items_out():
    stub = save_item({"url": "https://example.com/stub", "title_l1": "待分析", "summary_l1": "",
                      "source_type": "rss", "tech_tags": [], "origin": "radar", "analysis_status": "pending"}, capture="public")
    live_stub = save_item({"url": "https://example.com/stub2", "title_l1": "待分析 2", "summary_l1": "",
                           "source_type": "rss", "tech_tags": [], "origin": "radar", "analysis_status": "pending"}, capture="public")
    done = save_item({"url": "https://example.com/done", "title_l1": "已分析", "summary_l1": "摘要",
                      "source_type": "rss", "tech_tags": [], "origin": "radar"}, capture="public")
    live = save_item({"url": "https://example.com/live", "title_l1": "雷達新卡", "summary_l1": "摘要",
                      "source_type": "rss", "tech_tags": [], "origin": "radar"}, capture="public")
    set_items_archived([stub, done], True)

    assert [r["id"] for r in get_pending_analysis_items(10)] == [live_stub]
    assert _ids(get_radar_items_updated_since("2000-01-01T00:00:00+00:00")) == [live]
    assert done not in {c["id"] for c in get_swipe_deck(50)}
    assert live in {c["id"] for c in get_swipe_deck(50)}
    assert done not in {c["id"] for c in get_daily_review_deck(50)}


def test_drop_archived_keeps_order_and_items_without_an_id():
    a, b, c = _item("a"), _item("b"), _item("c")
    set_items_archived([b], True)
    kept = drop_archived([{"id": c}, {"id": b}, {"title_l1": "no id"}, {"id": a}])
    assert [it.get("id") for it in kept] == [c, None, a]


async def test_pushes_never_announce_an_archived_item(monkeypatch):
    from app.radar import scheduler
    sent = []

    async def capture(items, *args, **kwargs):
        sent.append([it["id"] for it in items])

    monkeypatch.setattr(scheduler, "_push_items_to_telegram", capture)
    monkeypatch.setattr(scheduler, "_push_items_to_web", capture)
    monkeypatch.setattr(scheduler, "_push_items_to_line", capture)
    shown, hidden = _item("vip"), _item("vip-archived")
    set_items_archived([hidden], True)
    await scheduler._announce_vip([{"id": shown, "title_l1": "x"}, {"id": hidden, "title_l1": "y"}])
    assert sent == [[shown], [shown], [shown]]


async def test_a_radar_cycle_leaves_an_archived_pending_stub_alone(monkeypatch):
    from app.radar import scheduler
    from app.radar.adapters.base import RawFeedItem
    from app.database import update_radar_settings
    raw = RawFeedItem(url="https://example.com/old-stub", title="Old", content="text",
                      source_id="s1", source_type="rss")
    stub = scheduler._save_deferred_stub(raw)
    set_items_archived([stub], True)
    analysed = []

    class Adapter:
        async def fetch_latest(self, src):
            return [raw]

    async def fake_pipeline(content_input, **kwargs):
        analysed.append(content_input)
        raise AssertionError("an archived stub must not be analysed")

    monkeypatch.setattr(scheduler, "get_all_radar_sources",
                        lambda only_active=False: [{"id": "s1", "name": "feed", "source_type": "rss", "tier": 2}])
    monkeypatch.setattr(scheduler, "get_adapter", lambda source_type: Adapter())
    monkeypatch.setattr(scheduler, "run_pipeline", fake_pipeline)
    monkeypatch.setattr("app.background.follow_up_pool.submit", lambda factory: True)
    update_radar_settings(max_analyze_per_cycle=5, notification_mode="silent")
    result = await scheduler.run_radar_cycle(force=True, auto_digest=False)
    assert analysed == [] and result["new_items_count"] == 0 and result["deferred_count"] == 0
    assert _row(stub)["archived_at"] is not None


def test_a_digest_skips_archived_ids(monkeypatch):
    import asyncio
    from app.radar import digest
    prompts = []

    class Provider:
        async def generate_text(self, prompt, *args, **kwargs):
            prompts.append(prompt)
            return "# 精選\n內容"

    shown, hidden = _item("digest-shown", title="留下的卡"), _item("digest-hidden", title="封存的卡")
    set_items_archived([hidden], True)
    monkeypatch.setattr(digest, "radar_provider", lambda: Provider())
    asyncio.run(digest.generate_radar_digest([shown, hidden], digest_type="custom"))
    assert prompts and "留下的卡" in prompts[0] and "封存的卡" not in prompts[0]


def test_related_items_leave_archived_items_out():
    from app.database import get_related_items
    base = _item("base", title="Rust 非同步", tech_tags=["Rust"])
    shown = _item("rel-shown", title="Rust 入門", tech_tags=["Rust"])
    hidden = _item("rel-hidden", title="Rust 進階", tech_tags=["Rust"])
    set_items_archived([hidden], True)
    related = {r["id"] for r in get_related_items(base, limit=4)}
    assert shown in related and hidden not in related


def test_hybrid_search_leaves_archived_items_out_unless_asked():
    from app.vector import _merge_hybrid_results
    shown, hidden = _item("h-shown"), _item("h-hidden")
    set_items_archived([hidden], True)
    fts = [_get(hidden), _get(shown)]
    zero = [0.0] * 8
    assert [r["id"] for r in _merge_hybrid_results(fts, zero)] == [shown]
    assert [r["id"] for r in _merge_hybrid_results(fts, zero, include_archived=True)] == [hidden, shown]


# ── API ────────────────────────────────────────────────────────────

def test_the_api_lists_archived_items_only_when_asked_and_counts_them_for_a_search():
    shown = _item("api-shown", title="排程工具比較")
    hidden = _item("api-hidden", title="排程工具清單")
    set_items_archived([hidden], True)

    assert "X-Archived-Count" not in client.get("/api/items").headers  # no search, no hint
    plain = client.get("/api/items", params={"q": "排程工具"})
    assert plain.status_code == 200
    assert [r["id"] for r in plain.json()] == [shown]
    assert plain.headers["X-Total-Count"] == "1"
    assert plain.headers["X-Archived-Count"] == "1"  # 封存裡還有 1 張符合

    # The inbox asks for unread items; the hint counts the archived match all the same
    # (archived by hand, it is read).
    inbox = client.get("/api/items", params={"q": "排程工具", "read": "false", "origin": "curated"})
    assert inbox.headers["X-Archived-Count"] == "1"

    wide = client.get("/api/items", params={"q": "排程工具", "archived": "include"})
    assert sorted(r["id"] for r in wide.json()) == sorted([shown, hidden])
    assert wide.headers["X-Total-Count"] == "2"
    assert wide.headers["X-Archived-Count"] == "1"

    only = client.get("/api/items", params={"archived": "only"})  # the 封存 view
    assert [r["id"] for r in only.json()] == [hidden]
    assert client.get("/api/items", params={"archived": "everything"}).status_code == 422
    assert client.get("/api/items/stats").json()["archived"] == 1


def test_semantic_search_takes_the_same_archive_scope(monkeypatch):
    import app.vector
    shown, hidden = _item("sem-shown"), _item("sem-hidden")
    set_items_archived([hidden], True)
    asked = []

    async def fake_hybrid(q, limit=10, include_archived=False):
        asked.append(include_archived)
        rows = [_get(shown), _get(hidden)]
        return rows if include_archived else rows[:1]

    monkeypatch.setattr(app.vector, "search_hybrid", fake_hybrid)
    assert [r["id"] for r in client.get("/api/items/search/semantic", params={"q": "x"}).json()] == [shown]
    assert [r["id"] for r in client.get("/api/items/search/semantic", params={"q": "x", "archived": "only"}).json()] == [hidden]
    assert asked == [False, True]


def test_one_item_is_archived_and_brought_back_with_patch():
    item_id = _item("patch")
    assert client.patch(f"/api/items/{item_id}", json={"archived": True}).status_code == 200
    assert _row(item_id)["archived_at"] is not None
    assert client.get("/api/items").json() == []
    assert client.patch(f"/api/items/{item_id}", json={"archived": False}).status_code == 200
    assert _row(item_id)["archived_at"] is None
    assert client.patch("/api/items/nope", json={"archived": True}).status_code == 404
    # Archive and another field in one request
    assert client.patch(f"/api/items/{item_id}", json={"archived": True, "is_starred": 1}).status_code == 200
    row = _row(item_id)
    assert row["archived_at"] is not None and row["is_starred"] == 1


def test_the_archive_button_sends_is_read_and_the_item_leaves_the_lists():
    item_id = _item("button")
    assert client.patch(f"/api/items/{item_id}", json={"is_read": 1}).status_code == 200
    assert client.get("/api/items").json() == []
    assert [r["id"] for r in client.get("/api/items", params={"archived": "only"}).json()] == [item_id]
    assert client.patch(f"/api/items/{item_id}", json={"is_read": 0}).status_code == 200
    assert [r["id"] for r in client.get("/api/items").json()] == [item_id]


def test_items_are_brought_back_by_id_or_all_at_once_by_the_search():
    a = _item("bulk-a", title="封存測試 甲")
    b = _item("bulk-b", title="封存測試 乙")
    other = _item("bulk-other", title="不相干")
    set_items_archived([a, b, other], True)

    by_id = client.post("/api/items/unarchive", json={"ids": [a]})
    assert by_id.json() == {"success": True, "count": 1, "ids": [a]}
    assert _row(a)["archived_at"] is None and _row(a)["is_read"] == 0

    set_items_archived([a], True)
    by_search = client.post("/api/items/unarchive", json={"q": "封存測試"})
    body = by_search.json()
    assert body["count"] == 2 and sorted(body["ids"]) == sorted([a, b])
    assert _row(a)["archived_at"] is None and _row(b)["archived_at"] is None
    assert _row(other)["archived_at"] is not None  # not in the search: left archived

    # 復原: the ids it answered with archive them again.
    again = client.post("/api/items/archive", json={"ids": body["ids"]})
    assert again.json()["count"] == 2
    assert _row(a)["archived_at"] is not None and _row(b)["archived_at"] is not None


def test_search_hits_and_opening_record_last_accessed_at():
    found = _item("touch-found", title="壓測工具比較")
    other = _item("touch-other", title="不相干")
    client.get("/api/items", params={"q": "壓測工具"})
    assert _row(found)["last_accessed_at"] is not None
    assert _row(other)["last_accessed_at"] is None
    client.get("/api/items")  # listing without a search is not a hit
    assert _row(other)["last_accessed_at"] is None
    client.get(f"/api/items/{other}")
    assert _row(other)["last_accessed_at"] is not None


def test_an_archived_item_found_with_include_archived_counts_as_found():
    hidden = _item("touch-archived", title="冷門題目")
    set_items_archived([hidden], True)
    client.get("/api/items", params={"q": "冷門題目"})
    assert _row(hidden)["last_accessed_at"] is None  # not shown, so not found
    client.get("/api/items", params={"archived": "only"})
    assert _row(hidden)["last_accessed_at"] is None  # browsing 封存 is not a search hit
    client.get("/api/items", params={"q": "冷門題目", "archived": "include"})
    assert _row(hidden)["last_accessed_at"] is not None


def test_an_export_still_holds_archived_items():
    _item("exp-shown")
    hidden = _item("exp-hidden")
    set_items_archived([hidden], True)
    data = client.get("/api/items/export", params={"format": "json"}).json()
    assert hidden in {it["id"] for it in data["items"]}


# ── A link sent again ──────────────────────────────────────────────

def test_a_link_sent_again_from_the_web_brings_the_archived_item_back_without_analysis(monkeypatch):
    item_id = _item("resent", title="舊卡")
    set_items_archived([item_id], True)

    async def no_pipeline(*args, **kwargs):
        raise AssertionError("an archived item sent again must not be analysed again")

    monkeypatch.setattr("app.routers.ingest.run_pipeline", no_pipeline)
    resp = client.post("/api/ingest", json={"content": "https://example.com/resent"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["unarchived"] is True and body["item"]["id"] == item_id
    row = _row(item_id)
    assert row["archived_at"] is None and row["last_accessed_at"] is not None
    assert row["title_l1"] == "舊卡"


async def test_a_link_sent_again_through_the_queue_lands_on_the_archived_item(monkeypatch):
    from app.queue.worker import TaskWorker
    item_id = _item("queued", title="佇列舊卡")
    set_items_archived([item_id], True)

    async def no_pipeline(*args, **kwargs):
        raise AssertionError("no new analysis")

    monkeypatch.setattr("app.queue.worker.run_pipeline", no_pipeline)
    await TaskWorker()._process_task({"id": "t1", "url": "https://example.com/queued", "source": "telegram"})
    assert _row(item_id)["archived_at"] is None

    # A bookmark import is not a link sent again: the item stays archived.
    set_items_archived([item_id], True)
    await TaskWorker()._process_task({"id": "t2", "url": "https://example.com/queued", "source": "import"})
    assert _row(item_id)["archived_at"] is not None


def test_touch_items_only_changes_the_listed_rows():
    a, b = _item("ta"), _item("tb")
    assert touch_items([a, a, ""]) == 1
    assert _row(a)["last_accessed_at"] is not None and _row(b)["last_accessed_at"] is None


# ── The bulk script ────────────────────────────────────────────────

def test_the_cleanup_script_archives_all_but_the_kept_items_and_lists_untouched_ones(case_dir, capsys):
    from scripts import archive_cleanup
    keep, old, older = _item("keep"), _item("old"), _item("older")
    keep_file = case_dir / "keep.json"
    keep_file.write_text(json.dumps({"keep_ids": [keep, "not-an-item"]}), encoding="utf-8")
    db = settings.DATABASE_PATH

    assert archive_cleanup.main(["apply", "--keep", str(keep_file), "--db", db]) == 0
    dry = json.loads(capsys.readouterr().out)
    assert dry["dry_run"] is True and dry["to_archive"] == 2 and dry["kept_found"] == 1
    assert count_items() == 3  # a dry run changes nothing

    receipt = case_dir / "receipt.json"
    assert archive_cleanup.main(["apply", "--keep", str(keep_file), "--db", db, "--yes",
                                 "--receipt", str(receipt)]) == 0
    capsys.readouterr()
    assert _ids(get_items(limit=50)) == [keep]
    saved = json.loads(receipt.read_text(encoding="utf-8"))
    assert saved["archived"] == 2 and keep in saved["keep_ids"]
    assert saved["archived_ids"] == sorted([old, older])  # what an undo would bring back
    assert _row(old)["is_read"] == 0  # the bulk archive leaves is_read as it was

    by_hand = _item("by-hand")
    set_items_archived([by_hand], True)  # archived by hand later: not part of the 大整理
    client.get(f"/api/items/{old}")  # opened after archiving: came back to
    assert archive_cleanup.main(["untouched", "--db", db, "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["archived"] == 3 and report["untouched"] == 2 and report["came_back_to"] == 1
    assert archive_cleanup.main(["untouched", "--db", db, "--json", "--batch", saved["applied_at"]]) == 0
    batch = json.loads(capsys.readouterr().out)
    assert batch["in_scope"] == 2 and batch["untouched"] == 1 and batch["came_back_to"] == 1
    assert [r["id"] for r in batch["sample"]] == [older]


def test_the_cleanup_script_leaves_items_saved_after_the_cutoff(case_dir, capsys):
    from scripts import archive_cleanup
    early, late = _item("early"), _item("late")
    with closing(get_db_connection()) as conn, conn:
        conn.execute("UPDATE items SET created_at = '2026-11-01 00:00:00' WHERE id = ?", (early,))
        conn.execute("UPDATE items SET created_at = '2026-12-01T00:00:00+00:00' WHERE id = ?", (late,))
    keep_file = case_dir / "keep.json"
    keep_file.write_text("[]", encoding="utf-8")
    assert archive_cleanup.main(["apply", "--keep", str(keep_file), "--db", settings.DATABASE_PATH,
                                 "--cutoff", "2026-11-29T00:00:00+00:00", "--yes"]) == 0
    capsys.readouterr()
    assert _row(early)["archived_at"] is not None
    assert _row(late)["archived_at"] is None


def test_an_archived_item_is_not_fetched_or_analysed_again():
    """The fetch retry and the "kept while no AI was connected" queue leave archived items
    alone: they would spend quota on what was put away."""
    from datetime import datetime, timezone
    from app import refetch
    from tests.test_refetch import X_PAGE, _save
    now = datetime.now(timezone.utc)
    _save("2119000000000000101", X_PAGE, now)
    _save("2119000000000000102", X_PAGE, now)
    set_items_archived(["2119000000000000102"], True)
    assert [i["id"] for i in refetch.candidates(now)] == ["2119000000000000101"]

    waiting = save_item({"url": "https://example.com/waiting", "title_l1": "等分析", "summary_l1": "",
                         "source_type": "web", "tech_tags": [], "analysis_status": "pending"}, capture="public")
    put_away = save_item({"url": "https://example.com/put-away", "title_l1": "等分析 2", "summary_l1": "",
                          "source_type": "web", "tech_tags": [], "analysis_status": "pending"}, capture="public")
    set_items_archived([put_away], True, sync_read=False)
    assert [i["id"] for i in refetch.waiting_for_analysis()] == [waiting]
