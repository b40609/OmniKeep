"""The reads a screen waits on reuse an open connection (app.database.read_connection) and run
off the event loop. What must stay true when a connection outlives the request that opened it."""
import asyncio
import os
import sqlite3
import threading
from contextlib import closing
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from app import backup, database
from app.config import settings
from app.main import app


def _item(title, **more):
    return database.save_item({"url": f"https://example.com/{title}", "title_l1": title, **more})


def _titles():
    return sorted(item["title_l1"] for item in database.get_items())


def _one(item_id):
    item = database.get_item_by_id(item_id)
    assert item is not None
    return item


def _kept():
    return [conn for _file, conn in database._readers]


def test_the_next_read_uses_the_connection_the_last_one_left_open():
    _item("first")
    database.get_items()
    (kept,) = _kept()

    database.count_items()
    database.get_status_counts()
    database.get_all_categories()

    assert _kept() == [kept]


def test_a_kept_connection_sees_what_was_written_after_it_was_opened():
    assert _titles() == []
    first = _item("first")
    assert _titles() == ["first"]
    assert database.get_status_counts()["total"] == 1

    database.update_item_field(first, {"is_starred": 1})
    _item("second")
    database.set_items_archived([first], True)

    assert _titles() == ["second"]
    assert database.count_items(archived="only") == 1
    assert _one(first)["is_starred"] == 1
    assert database.get_status_counts() == {"inbox": 1, "starred": 0, "archived": 1, "radar": 0, "total": 1}


def test_reading_leaves_no_transaction_open_so_writers_are_never_kept_waiting():
    _item("first")
    database.get_items(query="first")
    database.get_status_counts()

    assert [conn.in_transaction for conn in _kept()] == [False]
    with closing(sqlite3.connect(settings.DATABASE_PATH, timeout=0)) as writer:
        writer.execute("BEGIN EXCLUSIVE")  # refused at once if any connection held a lock
        writer.execute("UPDATE items SET title_l1 = 'renamed'")
        writer.commit()
        # Nothing reads the old pages either: the whole log folds back into the file.
        busy, _log, _checkpointed = writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    assert busy == 0
    assert _titles() == ["renamed"]


def test_a_transaction_left_open_on_a_reader_is_rolled_back_before_it_is_kept():
    _item("first")
    with database.read_connection() as conn:
        conn.execute("UPDATE items SET title_l1 = 'changed by mistake'")
        assert conn.in_transaction

    assert [conn.in_transaction for conn in _kept()] == [False]
    assert _titles() == ["first"]


def test_a_connection_that_failed_is_closed_instead_of_kept():
    database.get_items()
    (kept,) = _kept()

    with pytest.raises(sqlite3.OperationalError):
        with database.read_connection() as conn:
            conn.execute("SELECT * FROM no_such_table")

    assert _kept() == []
    with pytest.raises(sqlite3.ProgrammingError):  # closed
        kept.execute("SELECT 1")
    assert _titles() == []  # and the next read opens another


def test_another_database_path_is_never_read_through_a_connection_to_the_old_one(isolated_runtime, monkeypatch):
    _item("in the first database")
    assert _titles() == ["in the first database"]
    (old,) = _kept()

    monkeypatch.setattr(settings, "DATABASE_PATH", str(isolated_runtime / "other.db"))
    database.init_db()
    _item("in the second database")

    assert _titles() == ["in the second database"]
    with pytest.raises(sqlite3.ProgrammingError):  # the connection to the first file was closed
        old.execute("SELECT 1")


@pytest.mark.skipif(os.name == "nt", reason="Windows refuses to delete a file that is open; there the file cannot change under a connection")
def test_a_database_made_again_at_the_same_path_is_read_afresh():
    _item("before")
    assert _titles() == ["before"]

    for suffix in ("", "-wal", "-shm"):
        Path(settings.DATABASE_PATH + suffix).unlink(missing_ok=True)
    database.init_db()
    _item("after")

    assert _titles() == ["after"]


def test_restore_closes_the_kept_connections_before_it_moves_the_database(monkeypatch):
    monkeypatch.setattr(settings, "BACKUP_SINK", "local")
    _item("kept")
    archive = backup.run_backup()["file_path"]
    _item("saved after the backup")
    assert _titles() == ["kept", "saved after the backup"]  # a connection stays open here
    assert len(_kept()) == 1

    result = backup.restore_backup(archive)  # on Windows the move fails while a connection is open

    assert result["items"] == 1
    assert _titles() == ["kept"]


def test_readers_at_the_same_time_each_get_their_own_connection_and_only_a_few_are_kept():
    for n in range(5):
        _item(f"item {n}")
    database.get_items()  # one connection is already kept: it goes to one reader, not to all of them
    inside = threading.Barrier(8)
    seen, errors = [], []

    def read():
        try:
            with database.read_connection() as conn:
                seen.append(conn)
                inside.wait(timeout=10)  # all eight hold a connection at once
                assert conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 5
        except Exception as exc:  # noqa: BLE001 - reported by the assertion below
            errors.append(exc)

    threads = [threading.Thread(target=read) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)

    assert errors == []
    assert len({id(conn) for conn in seen}) == 8
    assert len(_kept()) == database._KEPT_READERS
    assert _titles() == [f"item {n}" for n in range(5)]


def test_close_kept_connections_closes_them_all():
    database.get_items()
    (kept,) = _kept()

    database.close_kept_connections()

    assert _kept() == []
    with pytest.raises(sqlite3.ProgrammingError):
        kept.execute("SELECT 1")


def _reading_until(let_go):
    """A thread inside read_connection() until `let_go` is set; returns it with its connection."""
    inside, held = threading.Event(), []

    def read():
        with database.read_connection() as conn:
            conn.execute("SELECT COUNT(*) FROM items").fetchone()
            held.append(conn)
            inside.set()
            let_go.wait(timeout=10)

    thread = threading.Thread(target=read)
    thread.start()
    assert inside.wait(timeout=10)
    return thread, held[0]


def test_a_connection_out_on_a_read_when_the_others_are_closed_is_closed_when_it_comes_back():
    """close_kept_connections() is called so that nothing holds the file. A read that was under
    way must not put its connection back among the kept ones afterwards."""
    let_go = threading.Event()
    thread, held = _reading_until(let_go)

    database.close_kept_connections()
    let_go.set()
    thread.join(timeout=10)

    assert _kept() == []
    with pytest.raises(sqlite3.ProgrammingError):
        held.execute("SELECT 1")
    assert _titles() == [] and len(_kept()) == 1  # and the next read keeps its connection as usual


def test_a_connection_to_the_old_file_is_closed_wherever_it_lies_among_the_kept_ones(isolated_runtime, monkeypatch):
    """A read that began before DATABASE_PATH changed comes back after it: its connection is
    not kept. And one that did get in under a connection to the new file is closed by the
    next read, not left there holding the old file."""
    _item("in the first database")
    first = settings.DATABASE_PATH
    let_go = threading.Event()
    thread, held = _reading_until(let_go)

    monkeypatch.setattr(settings, "DATABASE_PATH", str(isolated_runtime / "other.db"))
    database.init_db()
    _item("in the second database")
    assert _titles() == ["in the second database"]
    let_go.set()
    thread.join(timeout=10)

    assert [file[0] for file, _conn in database._readers] == [os.path.abspath(settings.DATABASE_PATH)]
    with pytest.raises(sqlite3.ProgrammingError):
        held.execute("SELECT 1")

    # However one got there: under a connection to the file in use, where the newest-first search stops.
    stale = sqlite3.connect(first, check_same_thread=False)
    database._readers.insert(0, ((os.path.abspath(first), 0, 0), stale))
    assert _titles() == ["in the second database"]
    assert [file[0] for file, _conn in database._readers] == [os.path.abspath(settings.DATABASE_PATH)]
    with pytest.raises(sqlite3.ProgrammingError):
        stale.execute("SELECT 1")


def test_a_connection_opened_while_the_database_path_changes_is_used_once_and_not_kept(isolated_runtime, monkeypatch):
    """Opened on one file and labelled with the next, it would answer every later read from the
    old file. Which file it is on is unclear, so it is not kept."""
    _item("in the first database")
    first = settings.DATABASE_PATH
    second = str(isolated_runtime / "other.db")
    monkeypatch.setattr(settings, "DATABASE_PATH", second)
    database.init_db()
    _item("in the second database")
    monkeypatch.setattr(settings, "DATABASE_PATH", first)
    database.close_kept_connections()
    opened = database.get_db_connection
    switched = []

    def open_then_switch():
        conn = opened()
        if not switched:  # the path changes between this open and the read's label for it
            switched.append(conn)
            settings.DATABASE_PATH = second
        return conn

    monkeypatch.setattr(database, "get_db_connection", open_then_switch)

    assert _titles() == ["in the first database"]  # the read it was opened for
    assert _kept() == []
    with pytest.raises(sqlite3.ProgrammingError):
        switched[0].execute("SELECT 1")
    assert _titles() == ["in the second database"]


def test_the_first_read_of_a_file_that_its_own_open_made_is_not_kept(isolated_runtime, monkeypatch):
    monkeypatch.setattr(settings, "DATABASE_PATH", str(isolated_runtime / "made-by-the-read.db"))
    with database.read_connection() as conn:
        conn.execute("SELECT 1").fetchone()
    assert _kept() == []
    with database.read_connection() as conn:
        conn.execute("SELECT 1").fetchone()
    assert len(_kept()) == 1  # the next read knows the file, and keeps its connection


def test_a_read_that_began_while_connections_were_held_off_is_not_kept_when_it_ends_after(isolated_runtime):
    _item("kept")
    let_go = threading.Event()
    with database.no_kept_connections():
        thread, held = _reading_until(let_go)
    let_go.set()
    thread.join(timeout=10)

    assert _kept() == []
    with pytest.raises(sqlite3.ProgrammingError):
        held.execute("SELECT 1")


def test_no_connection_is_kept_while_the_database_file_is_being_replaced():
    database.get_items()
    (kept,) = _kept()

    with database.no_kept_connections():
        with pytest.raises(sqlite3.ProgrammingError):  # closed as the block began
            kept.execute("SELECT 1")
        assert _titles() == [] and _kept() == []  # a read in here opens and closes its own
        with database.no_kept_connections():
            pass
        assert _titles() == [] and _kept() == []  # still held off: the outer block has not ended

    assert _titles() == [] and len(_kept()) == 1


def test_restore_succeeds_when_this_process_reads_the_database_while_the_backup_is_unpacked(monkeypatch):
    """On Windows the move fails while any connection is open on the file."""
    monkeypatch.setattr(settings, "BACKUP_SINK", "local")
    _item("kept")
    archive = backup.run_backup()["file_path"]
    _item("saved after the backup")
    let_go = threading.Event()
    thread, _held = _reading_until(let_go)  # under way when the restore begins
    unpack = backup._stage_database

    def unpack_while_read(source, staging):
        staged = unpack(source, staging)
        let_go.set()
        thread.join(timeout=10)
        assert _titles() == ["kept", "saved after the backup"]  # and one more read, start to finish
        return staged

    monkeypatch.setattr(backup, "_stage_database", unpack_while_read)

    result = backup.restore_backup(archive)

    assert result["items"] == 1
    assert _titles() == ["kept"]


def _client():
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                       headers={"Authorization": f"Bearer {settings.API_KEY}"})


@pytest.mark.parametrize("path, target, answer", [
    ("/api/items/stats", "app.routers.items.get_status_counts", 200),
    ("/api/items?limit=5", "app.routers.items.get_items", 200),
    ("/api/categories", "app.routers.categories.get_all_categories", 200),
    ("/api/items/no-such-item/related", "app.routers.items.get_item_by_id", 404),
    ("/api/settings/status", "app.routers.settings._needs_setup", 200),
    # The check of the login browser's port: a blocking connect, here one that finds nothing.
    ("/api/session/status", "app.routers.session._cdp_reachable", 200),
])
async def test_a_slow_read_does_not_hold_up_the_other_requests(path, target, answer, monkeypatch):
    """The read blocks until the second request has been answered. Run on the event loop it
    would block the loop itself: the second request would be answered only after the read
    gave up waiting."""
    reading, release = threading.Event(), threading.Event()
    released_in_time = []
    module, _, name = target.rpartition(".")
    original = getattr(__import__(module, fromlist=[name]), name)

    def slow(*args, **kwargs):
        reading.set()
        released_in_time.append(release.wait(timeout=5))
        return False if name == "_cdp_reachable" else original(*args, **kwargs)

    monkeypatch.setattr(target, slow)
    async with _client() as client:
        blocked = asyncio.create_task(client.get(path))
        # Not a guess at how long the request takes to get there: the second request is sent once
        # the read has begun. Waited for off the loop, where a read on the loop can begin as well.
        assert await asyncio.to_thread(reading.wait, 10)
        try:
            other = await asyncio.wait_for(client.get("/health"), timeout=10)
            still_reading = not blocked.done()
        finally:
            release.set()
        slow_answer = await blocked

    assert other.status_code == 200 and still_reading
    assert slow_answer.status_code == answer
    assert released_in_time == [True]  # the read was let go by the other request's answer, not by its timeout


async def test_the_list_answers_as_before_through_the_worker_thread():
    first = _item("alpha", is_starred=1)
    _item("beta")
    async with _client() as client:
        listed = await client.get("/api/items?limit=1&sort=oldest&include_body=false")
        searched = await client.get("/api/items?q=alpha")
        stats = await client.get("/api/items/stats")
        categories = await client.get("/api/categories")

    assert [item["title_l1"] for item in listed.json()] == ["alpha"]
    assert listed.headers["X-Total-Count"] == "2" and "X-Archived-Count" not in listed.headers
    assert [item["id"] for item in searched.json()] == [first]
    assert searched.headers["X-Total-Count"] == "1" and searched.headers["X-Archived-Count"] == "0"
    assert _one(first)["last_accessed_at"]  # a search still records the access
    assert stats.json() == {"inbox": 2, "starred": 1, "archived": 0, "radar": 0, "total": 2}
    assert [c["name"] for c in categories.json()] == ["文章", "影片", "工具", "筆記"]


async def test_one_item_comes_without_what_is_related_when_asked_so():
    """The web reader passes related=false and asks /related for related_items and graph at the same
    time: they cost a vector search and tag searches each, and the item is not held up by them.
    Every other client gets them in the item as before."""
    parent = _item("parent", tech_tags=["sqlite"])
    child = _item("child", tech_tags=["sqlite"])
    database.save_citation({"source_parent_id": parent, "target_item_id": child, "target_name": "child"})
    async with _client() as client:
        lean = (await client.get(f"/api/items/{parent}?related=false")).json()
        full = (await client.get(f"/api/items/{parent}")).json()
        missing = await client.get("/api/items/no-such-item?related=false")

    assert "related_items" not in lean and "graph" not in lean
    assert [sub["target_item_id"] for sub in lean["sub_entities"]] == [child]
    assert lean["citations"] == [] and lean["latest_evaluation"] is None
    assert lean["title_l1"] == "parent" and "deep_analysis" in lean
    same = [key for key in lean if key != "last_accessed_at"]  # stamped by the first request, after it answered
    assert lean["last_accessed_at"] is None
    assert {key: full[key] for key in same} == {key: lean[key] for key in same}
    assert [node["id"] for node in full["graph"]["nodes"]][:2] == [parent, child]
    assert isinstance(full["related_items"], list)
    assert missing.status_code == 404
    assert _one(parent)["last_accessed_at"]  # opening an item still records the access


async def test_what_is_related_to_an_item_can_be_asked_for_apart_from_it():
    """The web reader shows 相關收藏 and 關聯圖 from this answer; it is the same as in the item's own."""
    parent = _item("parent", tech_tags=["sqlite"])
    child = _item("child", tech_tags=["sqlite"])
    database.save_citation({"source_parent_id": parent, "target_item_id": child, "target_name": "child"})
    async with _client() as client:
        related = await client.get(f"/api/items/{parent}/related")
        full = (await client.get(f"/api/items/{parent}")).json()
        missing = await client.get("/api/items/no-such-item/related")

    assert related.status_code == 200 and set(related.json()) == {"related_items", "graph"}
    assert related.json() == {"related_items": full["related_items"], "graph": full["graph"]}
    assert [item["id"] for item in related.json()["related_items"]] == [child]
    assert [node["id"] for node in related.json()["graph"]["nodes"]][:2] == [parent, child]
    assert missing.status_code == 404
