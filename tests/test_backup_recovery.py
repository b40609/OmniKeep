"""Faults at the durable boundaries. Only synthetic libraries in isolated_runtime."""
import errno
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import zipfile
from contextlib import closing
from pathlib import Path

import pytest

from app import backup, database, restore_journal as journal
from app.config import settings
from app.deep_diagram import delete_diagram, save_diagram
from app.snapshot import delete_html_snapshot, save_html_snapshot
from scripts import restore_backup as cli


@pytest.fixture(autouse=True)
def local(monkeypatch):
    monkeypatch.setattr(settings, "BACKUP_SINK", "local")
    monkeypatch.setattr(settings, "BACKUP_KEEP", 1)


def _new(name):
    return database.save_item({"id": name, "url": f"https://example.invalid/{name}", "title_l1": name})


def _library():
    key = _new("one")
    save_html_snapshot(key, "<p>original</p>", "https://example.invalid/")
    save_diagram(key, "<html>original</html>")
    database.close_kept_connections()  # release save_diagram's reader before simulating an offline library
    result = backup.run_backup()
    assert result["status"] == "ok", result
    return Path(result["file_path"])


def _unchanged(good):
    data = good.read_bytes()
    result = backup.run_backup()
    assert result["status"] == "failed" and result["error"]
    assert list(good.parent.glob("*.zip")) == [good] and good.read_bytes() == data
    return result["error"]


def test_first_backup_after_upgrade_preserves_previous_zip_with_offline_assets(monkeypatch, isolated_runtime):
    good = _library()
    original = good.read_bytes()
    # Older databases have no asset inventory when upgraded.
    with closing(database.get_db_connection()) as db, db:
        db.execute("DELETE FROM backup_assets")
    monkeypatch.setattr(settings, "SNAPSHOT_DIR", str(isolated_runtime / "offline"))
    backup.run_backup()
    assert good.read_bytes() == original
    assert backup.inspect_backup(good)["snapshots"] == ["one.html"]


def test_damaged_sqlite_page_cannot_rotate_last_backup():
    good = _library()
    with closing(database.get_db_connection()) as db, db:
        db.execute("CREATE TABLE other(payload BLOB)")
        db.execute("INSERT INTO other VALUES(zeroblob(4000))")
        page = db.execute("SELECT rootpage FROM sqlite_master WHERE name='other'").fetchone()[0]
        size = db.execute("PRAGMA page_size").fetchone()[0]
    with Path(settings.DATABASE_PATH).open("r+b") as f:
        f.seek((page - 1) * size)
        f.write(b"\xff")
    _unchanged(good)


def test_truncated_after_zip_close_cannot_rotate_last_backup(monkeypatch):
    good = _library()
    close = zipfile.ZipFile.close

    def truncate(z):
        writing = z.mode == "w" and z.fp is not None
        close(z)
        if writing:
            with Path(z.filename).open("r+b") as stream:
                stream.truncate(100)

    monkeypatch.setattr(zipfile.ZipFile, "close", truncate)
    _unchanged(good)
    with pytest.raises(zipfile.BadZipFile):
        backup.snapshot_archive("preupgrade")


@pytest.mark.parametrize("kind", ["root", "diagrams", "snapshot", "diagram", "empty-root", "empty-diagrams"])
def test_lost_or_empty_source_preserves_last_good_copy(kind):
    good = _library()
    root = Path(settings.SNAPSHOT_DIR)
    folder = root / "diagrams" if kind.endswith("diagrams") else root
    if kind in ("snapshot", "diagram"):
        file = (root if kind == "snapshot" else root / "diagrams") / "one.html"
        file.write_bytes(b"")
    else:
        folder.rename(folder.with_name("offline"))
        if kind.startswith("empty"):
            folder.mkdir()
    assert "架構圖" in _unchanged(good)


def test_empty_install_and_intentional_delete_are_valid():
    assert backup.run_backup()["status"] == "ok"
    _library()
    assert delete_diagram("one") and delete_html_snapshot("one")
    assert backup.run_backup()["status"] == "ok"


@pytest.mark.parametrize("fault", ["wrong-db", "column", "table", "name", "bool", "collision", "zero"])
def test_unusable_archive_never_replaces_library(fault, isolated_runtime, monkeypatch, capsys):
    good = _library()
    _new("later")
    wrong = isolated_runtime / "wrong.zip"
    with zipfile.ZipFile(good) as src:
        files = {n: src.read(n) for n in src.namelist()}
    if fault in ("wrong-db", "column", "table"):
        other = isolated_runtime / "other.db"
        if fault != "wrong-db":
            other.write_bytes(files["omnikeep.db"])
        with closing(sqlite3.connect(other)) as db, db:
            if fault == "wrong-db":
                db.executescript("CREATE TABLE items(note TEXT); INSERT INTO items VALUES ('fake');")
            elif fault == "column":
                db.execute("ALTER TABLE categories RENAME COLUMN icon TO not_icon")
            else:
                db.execute("DROP TABLE user_settings")
        files["omnikeep.db"] = other.read_bytes()
    elif fault == "bool":
        meta = json.loads(files["backup.json"])
        meta["snapshots"] = True
        files["backup.json"] = json.dumps(meta).encode()
    elif fault == "collision":
        files["snapshots/ONE.html"] = b"duplicate"
    elif fault == "zero":
        files["diagrams/one.html"] = b""
    else:
        files["snapshots/other.html"] = files.pop("snapshots/one.html")
    with zipfile.ZipFile(wrong, "w") as dst:
        for name, data in files.items():
            dst.writestr(name, data)
    before = Path(settings.DATABASE_PATH).read_bytes()
    monkeypatch.setattr(sys, "argv", ["restore_backup.py", str(wrong), "--yes"])
    assert cli.main() == 1
    assert "Start OmniKeep again" not in capsys.readouterr().out
    assert Path(settings.DATABASE_PATH).read_bytes() == before
    assert not list(good.parent.glob("omnikeep-prerestore-*"))


@pytest.mark.parametrize("version", [1, 2])
def test_legacy_is_migrated_on_a_copy(version, isolated_runtime):
    good = _library()
    old = isolated_runtime / "old.db"
    with zipfile.ZipFile(good) as src:
        old.write_bytes(src.read("omnikeep.db"))
        html = src.read("snapshots/one.html")
    with closing(sqlite3.connect(old)) as db, db:
        db.executescript("DROP TABLE backup_assets; DROP TABLE burn_outbox; ALTER TABLE items DROP COLUMN user_note;")
    legacy = isolated_runtime / "legacy.zip"
    with zipfile.ZipFile(legacy, "w") as z:
        z.write(old, "omnikeep.db")
        if version == 2:
            z.writestr("snapshots/one.html", html)
            z.writestr("backup.json", '{"format":2,"snapshots":1}')
    before = legacy.read_bytes()
    _new("later")
    assert backup.restore_backup(legacy)["items"] == 1
    with closing(database.get_db_connection()) as db:
        assert db.execute("SELECT user_note FROM items").fetchone()[0] == ""
        assert db.execute("SELECT count(*) FROM burn_outbox").fetchone()[0] == 0
    assert before == legacy.read_bytes()


def _live():
    good = _library()
    _new("two")
    root = Path(settings.SNAPSHOT_DIR)
    (root / "one.html").write_bytes(b"live")
    (root / "diagrams/one.html").write_bytes(b"live diagram")
    (root / "diagrams/two.html").write_bytes(b"second")
    # Recreate the on-disk state of a committed update that only exists in WAL.
    path = Path(settings.DATABASE_PATH)
    wal = Path(f"{path}-wal")
    with closing(database.get_db_connection()) as db:
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        db.execute("PRAGMA wal_autocheckpoint=0")
        original = path.read_bytes()
        db.execute("UPDATE items SET title_l1='committed in WAL' WHERE id='two'")
        db.commit()
        frames = wal.read_bytes()
    path.write_bytes(original)
    wal.write_bytes(frames)
    return good


_CHILD = """
import sys, time, shutil
from pathlib import Path
from app import backup, restore_journal as journal
step, ready, archive = sys.argv[1:]
def stop(point):
    if step == point:
        Path(ready).touch()
        time.sleep(120)
unlink, move, copy, stage = Path.unlink, shutil.move, shutil.copy2, backup._stage_snapshots
def remove(p, **kw):
    unlink(p, **kw)
    for name in ('omnikeep.db-wal','omnikeep.db','snapshots/one.html','diagrams/one.html'):
        if p == journal.target(name):
            stop('removed-' + name)
    if p == journal.journal_path():
        stop('committed')
def install(src, dst):
    result = move(src,dst)
    if dst == journal.target('snapshots/one.html'):
        stop('snapshot')
    return result
def put(src, dst):
    result = copy(src,dst)
    if dst == journal.target('omnikeep.db'):
        stop('database')
    return result
def prepare(*args):
    changed = stage(*args)
    stop('staging')
    return changed
Path.unlink, shutil.move, shutil.copy2, backup._stage_snapshots = remove, install, put, prepare
backup.restore_backup(archive)
"""

_RESTART = """
from app.database import init_db, get_db_connection
init_db()
with get_db_connection() as db:
    print([r[0] for r in db.execute("SELECT title_l1 FROM items ORDER BY id")])
"""


def _env(root):
    return {**os.environ, "OMNIKEEP_TESTING": "1", "OMNIKEEP_TEST_ROOT": str(root),
            "DATABASE_PATH": settings.DATABASE_PATH, "BACKUP_DIR": settings.BACKUP_DIR,
            "SNAPSHOT_DIR": settings.SNAPSHOT_DIR, "PYTHONUTF8": "1"}


def _kill(step, root, good):
    ready = root / f"ready-{time.monotonic_ns()}"
    proc = subprocess.Popen([sys.executable, "-c", _CHILD, step, str(ready), str(good)], env=_env(root))
    try:
        end = time.monotonic() + 45
        while not ready.exists() and time.monotonic() < end:
            assert proc.poll() is None, f"child exited before {step}"
            time.sleep(0.02)
        assert ready.exists()
    finally:
        proc.kill()
        proc.wait(timeout=15)


@pytest.mark.parametrize("step", ["staging", "removed-omnikeep.db-wal", "removed-omnikeep.db", "database",
                                   "removed-snapshots/one.html", "snapshot", "removed-diagrams/one.html", "committed"])
def test_killed_restore_restarts_consistently(step, isolated_runtime, monkeypatch, capsys):
    good = _live()
    _kill(step, isolated_runtime, good)
    if step not in ("staging", "committed"):
        assert journal.journal_path().is_file()
        keep = next(good.parent.glob("omnikeep-prerestore-*"))
        monkeypatch.setattr(sys, "argv", ["restore_backup.py", "--list"])
        assert cli.main() == 0 and keep.name not in capsys.readouterr().out
        with pytest.raises(backup.RestoreError):
            backup.restore_backup(keep)
    result = subprocess.run([sys.executable, "-c", _RESTART], env=_env(isolated_runtime),
                            capture_output=True, text=True, encoding="utf8", timeout=45, check=True)
    root = Path(settings.SNAPSHOT_DIR)
    if step == "committed":
        assert "['one']" in result.stdout
        assert b"original" in (root / "one.html").read_bytes()
        assert not (root / "diagrams/two.html").exists()
    else:
        assert "['one', 'committed in WAL']" in result.stdout
        assert (root / "one.html").read_bytes() == b"live"
        assert (root / "diagrams/one.html").read_bytes() == b"live diagram"
        assert (root / "diagrams/two.html").read_bytes() == b"second"
    assert not journal.journal_path().exists()


def test_missing_undo_data_refuses_to_create_empty_db(isolated_runtime):
    good = _live()
    _kill("removed-omnikeep.db", isolated_runtime, good)
    keep = next(good.parent.glob("omnikeep-prerestore-*"))
    (keep / "diagrams/two.html").unlink()
    with pytest.raises(journal.RescueRequired, match="禁止啟動"):
        database.init_db()
    assert not Path(settings.DATABASE_PATH).exists()
    assert journal.journal_path().exists()


def test_interrupt_after_wal_removal_preserves_committed_update(monkeypatch):
    good = _live()
    unlink = Path.unlink

    def interrupt(path, **kwargs):
        unlink(path, **kwargs)
        if path == journal.target("omnikeep.db-wal"):
            raise KeyboardInterrupt

    monkeypatch.setattr(Path, "unlink", interrupt)
    with pytest.raises(KeyboardInterrupt):
        backup.restore_backup(good)
    row = database.get_item_by_id("two")
    assert row and row["title_l1"] == "committed in WAL"


@pytest.mark.parametrize("blocked", ["omnikeep.db", "snapshots/one.html", None])
def test_cli_rollback_outcome(monkeypatch, capsys, blocked):
    good = _live()
    install = backup._install
    copy = shutil.copy2

    def fail(*args):
        install(*args)
        raise OSError(errno.ENOSPC, "disk full")

    def refuse(src, dst):
        if blocked and Path(src).as_posix().endswith("/" + blocked) and "omnikeep-prerestore-" in str(src):
            raise PermissionError("test recovery only")
        return copy(src, dst)

    monkeypatch.setattr(backup, "_install", fail)
    monkeypatch.setattr(shutil, "copy2", refuse)
    monkeypatch.setattr(sys, "argv", ["restore_backup.py", str(good), "--yes"])
    assert cli.main() == 1
    output = capsys.readouterr().out
    assert ("禁止啟動" if blocked else "已完整退回") in output
    assert journal.journal_path().exists() == bool(blocked)
    monkeypatch.setattr(shutil, "copy2", copy)
    database.init_db()
    row = database.get_item_by_id("two")
    assert row and row["title_l1"] == "committed in WAL"


def test_successful_restore_reports_cleanup_failure(monkeypatch, capsys):
    good = _live()
    cleanup = tempfile.TemporaryDirectory.cleanup

    def fail(t):
        cleanup(t)
        if Path(t.name).name.startswith("restore-"):
            raise OSError("test cleanup")

    monkeypatch.setattr(tempfile.TemporaryDirectory, "cleanup", fail)
    monkeypatch.setattr(sys, "argv", ["restore_backup.py", str(good), "--yes"])
    assert cli.main() == 0
    assert "還原成功，僅暫存清理失敗" in capsys.readouterr().out
    assert database.get_item_by_id("two") is None


def test_ten_thousand_items_round_trip():
    root = Path(settings.SNAPSHOT_DIR)
    (root / "diagrams").mkdir(parents=True)
    with closing(database.get_db_connection()) as db, db:
        for i in range(10000):
            database._save_item(db, {"id": str(i), "url": f"https://example.invalid/{i}",
                                     "title_l1": f"收藏 {i}", "category_name": f"分類{i%4}",
                                     "tech_tags": ["中文", "C++"], "user_note": f"🚲 # {i} 50%_",
                                     "content_raw": f"test {i} <&> 單車"})
        before = db.execute("SELECT * FROM items ORDER BY id").fetchall()
    files = [root / f"{i}.html" for i in range(250)] + [root / "diagrams" / f"{i}.html" for i in range(50)]
    originals = {f: f.as_posix().encode() for f in files}
    for path, data in originals.items():
        path.write_bytes(data)
    good = backup.run_backup()
    assert good["status"] == "ok"
    _new("later")
    for path in files:
        path.write_bytes(b"later")
    assert backup.restore_backup(good["file_path"])["items"] == 10000
    with closing(database.get_db_connection()) as db:
        assert before == db.execute("SELECT * FROM items ORDER BY id").fetchall()
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert originals == {f: f.read_bytes() for f in files}


@pytest.mark.parametrize("retry", ["corrupt", "killed", "incomplete_copy"])
def test_interrupted_first_restore_does_not_boot_an_empty_library(isolated_runtime, monkeypatch, retry):
    good = _library()
    Path(settings.DATABASE_PATH).unlink()
    _kill("database", isolated_runtime, good)
    with pytest.raises(journal.RescueRequired, match="還原前沒有資料庫"):
        database.init_db()
    assert journal.journal_path().exists() and not Path(settings.DATABASE_PATH).exists()
    if retry == "corrupt":
        broken = isolated_runtime / "broken.zip"
        with zipfile.ZipFile(broken, "w") as archive:
            archive.writestr("omnikeep.db", b"not a sqlite database")
        with pytest.raises(backup.RestoreError, match="unreadable"):
            backup.restore_backup(broken)
    elif retry == "killed":
        _kill("staging", isolated_runtime, good)
    else:
        copy = shutil.copy2

        def partial(src, dst):
            if dst == Path(settings.DATABASE_PATH):
                return dst.write_bytes(b"short copy")
            return copy(src, dst)

        with monkeypatch.context() as mp:
            mp.setattr(shutil, "copy2", partial)
            with pytest.raises(journal.RescueRequired, match="還原前沒有資料庫"):
                backup.restore_backup(good)
    restart = subprocess.run([sys.executable, "-c", _RESTART], env=_env(isolated_runtime),
                             capture_output=True, text=True, encoding="utf8", timeout=45)
    assert restart.returncode != 0 and "還原前沒有資料庫" in restart.stderr
    assert journal.journal_path().exists() and not Path(settings.DATABASE_PATH).exists()
    assert backup.restore_backup(good)["items"] == 1
    assert not journal.journal_path().exists()
    database.init_db()
    assert database.get_item_by_id("one") is not None


def test_damaged_undo_inventory_rejected_before_replacement():
    good = _live()
    keep = Path(backup.restore_backup(good)["set_aside"])
    (keep / "diagrams/two.html").unlink()
    with pytest.raises(backup.RestoreError, match="缺失"):
        backup.restore_backup(keep)
    assert database.get_item_by_id("two") is None
