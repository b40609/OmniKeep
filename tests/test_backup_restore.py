"""Backups carry the database and HTML snapshots, and restore puts both back without deleting anything."""
import errno
import json
import os
import sqlite3
import subprocess
import sys
import zipfile
from contextlib import closing
from pathlib import Path

import pytest

from app import __version__, backup
from app.config import settings
from app.database import get_db_connection, save_item
from app.file_lock import FileLock
from app.snapshot import save_html_snapshot

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture
def local_sink(monkeypatch):
    monkeypatch.setattr(settings, "BACKUP_SINK", "local")


def _item(title):
    return save_item({"url": f"https://example.com/{title}", "title_l1": title})


def _titles(path=None):
    with closing(sqlite3.connect(path or settings.DATABASE_PATH)) as conn:
        return sorted(row[0] for row in conn.execute("SELECT title_l1 FROM items"))


def _snap_dir():
    return Path(settings.SNAPSHOT_DIR)


def _live_files():
    db = Path(settings.DATABASE_PATH)
    return [db, Path(f"{db}-wal"), Path(f"{db}-shm")]


def _stop_server_connections():
    """What a stopped server leaves behind: the WAL checkpointed into the file."""
    with closing(sqlite3.connect(settings.DATABASE_PATH)) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def test_backup_archive_holds_database_snapshots_and_manifest(local_sink):
    kept = _item("kept")
    save_html_snapshot(kept, "<html><body>原文快照</body></html>", "https://example.com/kept")
    (_snap_dir() / "notes.txt").write_text("not a snapshot")  # only <item id>.html is backed up

    result = backup.run_backup()

    with zipfile.ZipFile(result["file_path"]) as archive:
        assert sorted(archive.namelist()) == ["backup.json", "omnikeep.db", f"snapshots/{kept}.html"]
        manifest = json.loads(archive.read("backup.json"))
    assert manifest["format"] == 3 and manifest["app_version"] == __version__ and manifest["snapshots"] == 1


def test_backup_then_loss_then_restore_brings_everything_back(local_sink):
    kept = _item("kept")
    save_html_snapshot(kept, "<html><body>原文快照</body></html>", "https://example.com/kept")
    snapshot = (_snap_dir() / f"{kept}.html").read_bytes()
    archive = backup.run_backup()["file_path"]
    _stop_server_connections()

    for path in _live_files() + [_snap_dir() / f"{kept}.html"]:
        path.unlink(missing_ok=True)  # the disaster

    result = backup.restore_backup(archive)

    assert result["items"] == 1 and result["snapshots"] == 1 and result["snapshots_written"] == 1
    assert _titles() == ["kept"]
    assert (_snap_dir() / f"{kept}.html").read_bytes() == snapshot
    with closing(get_db_connection()) as conn:  # the app opens it normally
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("SELECT COUNT(*) FROM items_fts").fetchone()[0] == 1


def test_restore_refuses_while_the_server_owns_the_database(local_sink):
    _item("kept")
    archive = backup.run_backup()["file_path"]
    _item("newer")
    server = FileLock(f"{settings.DATABASE_PATH}.worker.lock")  # what task_worker holds while running
    assert server.acquire()
    try:
        with pytest.raises(backup.RestoreError, match="stop it"):
            backup.restore_backup(archive)
    finally:
        server.release()
    assert _titles() == ["kept", "newer"]
    assert not list(Path(settings.BACKUP_DIR).glob("omnikeep-prerestore-*"))


def test_replaced_files_are_set_aside_and_restoring_them_undoes_the_restore(local_sink):
    kept = _item("kept")
    save_html_snapshot(kept, "<html><body>舊版</body></html>", "https://example.com/kept")
    archive = backup.run_backup()["file_path"]
    _item("newer")
    save_html_snapshot(kept, "<html><body>新版</body></html>", "https://example.com/kept")
    newer_snapshot = (_snap_dir() / f"{kept}.html").read_bytes()
    _stop_server_connections()

    result = backup.restore_backup(archive)

    assert _titles() == ["kept"]
    aside = Path(result["set_aside"])
    assert _titles(aside / "omnikeep.db") == ["kept", "newer"]
    assert (aside / "snapshots" / f"{kept}.html").read_bytes() == newer_snapshot

    undone = backup.restore_backup(aside)
    assert undone["items"] == 2 and _titles() == ["kept", "newer"]
    assert (_snap_dir() / f"{kept}.html").read_bytes() == newer_snapshot


def test_orphaned_wal_is_moved_aside_instead_of_replayed(local_sink):
    _item("kept")
    archive = backup.run_backup()["file_path"]
    _stop_server_connections()
    # A WAL holding frames the database file never received (e.g. a crash mid-session).
    writer = sqlite3.connect(settings.DATABASE_PATH)
    writer.execute("PRAGMA wal_autocheckpoint = 0")
    writer.execute("UPDATE items SET title_l1 = 'from a stale WAL'")
    writer.commit()
    wal = Path(f"{settings.DATABASE_PATH}-wal")
    stale = wal.read_bytes()
    writer.close()  # checkpoints and removes the WAL
    Path(settings.DATABASE_PATH).unlink()
    wal.write_bytes(stale)  # the database file is gone, its WAL is not

    result = backup.restore_backup(archive)

    assert _titles() == ["kept"]
    assert (Path(result["set_aside"]) / "omnikeep.db-wal").read_bytes() == stale
    with closing(sqlite3.connect(settings.DATABASE_PATH)) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_a_corrupt_live_database_is_set_aside_and_replaced(local_sink):
    _item("kept")
    archive = backup.run_backup()["file_path"]
    _stop_server_connections()
    Path(settings.DATABASE_PATH).write_bytes(b"this is not a database" * 100)

    result = backup.restore_backup(archive)

    assert _titles() == ["kept"]
    assert (Path(result["set_aside"]) / "omnikeep.db").read_bytes().startswith(b"this is not a database")


def test_bad_archives_are_refused_before_anything_is_touched(local_sink, isolated_runtime):
    _item("kept")
    good = backup.run_backup()["file_path"]
    _stop_server_connections()
    db_before = Path(settings.DATABASE_PATH).read_bytes()

    traversal = isolated_runtime / "traversal.zip"
    with zipfile.ZipFile(good) as src, zipfile.ZipFile(traversal, "w") as dst:
        dst.writestr("omnikeep.db", src.read("omnikeep.db"))
        dst.writestr("snapshots/../../escaped.html", "<html></html>")
    not_db = isolated_runtime / "not-db.zip"
    with zipfile.ZipFile(not_db, "w") as dst:
        dst.writestr("omnikeep.db", b"garbage" * 200)
    empty = isolated_runtime / "empty.zip"
    with zipfile.ZipFile(empty, "w") as dst:
        dst.writestr("readme.txt", "hi")

    for bad, reason in ((traversal, "Unexpected entry"), (not_db, "unreadable"), (empty, "omnikeep.db is missing")):
        with pytest.raises(backup.RestoreError, match=reason):
            backup.restore_backup(bad)
    assert Path(settings.DATABASE_PATH).read_bytes() == db_before
    assert not (isolated_runtime / "escaped.html").exists()
    assert not list(Path(settings.BACKUP_DIR).glob("omnikeep-prerestore-*"))


def test_database_only_archives_from_before_format_2_still_restore(local_sink, isolated_runtime):
    kept = _item("kept")
    save_html_snapshot(kept, "<html><body>留著</body></html>", "https://example.com/kept")
    current = backup.run_backup()["file_path"]
    old_style = isolated_runtime / "omnikeep-backup-old.zip"
    with zipfile.ZipFile(current) as src, zipfile.ZipFile(old_style, "w") as dst:
        dst.writestr("omnikeep.db", src.read("omnikeep.db"))
    _item("newer")
    _stop_server_connections()

    result = backup.restore_backup(old_style)

    assert result["format"] == 1 and result["snapshots"] == 0
    assert _titles() == ["kept"]
    assert (_snap_dir() / f"{kept}.html").is_file()  # snapshots the archive lacks are left alone


def test_cli_lists_and_restores_the_latest_backup(local_sink, isolated_runtime):
    kept = _item("kept")
    save_html_snapshot(kept, "<html><body>原文</body></html>", "https://example.com/kept")
    backup.run_backup()
    _item("after-daily-backup")
    before_upgrade = backup.snapshot_archive("preupgrade")
    _stop_server_connections()
    for path in _live_files():
        path.unlink(missing_ok=True)
    env = {**os.environ, "DATABASE_PATH": settings.DATABASE_PATH, "SNAPSHOT_DIR": settings.SNAPSHOT_DIR,
           "BACKUP_DIR": settings.BACKUP_DIR}
    script = [sys.executable, str(REPO / "scripts/restore_backup.py")]

    listing = subprocess.run(script + ["--list"], env=env, capture_output=True, text=True, timeout=60)
    restored = subprocess.run(script + ["--latest", "--yes"], env=env, capture_output=True, text=True, timeout=60)
    cancelled = subprocess.run(script + ["--latest"], env=env, input="no\n", capture_output=True, text=True, timeout=60)

    assert listing.returncode == 0 and "format 3, 1 snapshots" in listing.stdout
    assert before_upgrade.name in listing.stdout
    assert restored.returncode == 0, restored.stdout + restored.stderr
    assert "Restored 1 items and 1 snapshots" in restored.stdout
    assert _titles() == ["kept"]
    assert cancelled.returncode == 1 and "nothing changed" in cancelled.stdout


def test_diagram_restore_and_undo(local_sink):
    kept = _item("diagram")
    root = _snap_dir() / "diagrams"
    root.mkdir(parents=True, exist_ok=True)
    diagram = root / f"{kept}.html"
    diagram.write_bytes(b"original")
    archive = backup.snapshot_archive("preupgrade")
    assert backup.inspect_backup(archive)["diagrams"] == [diagram.name]
    diagram.write_bytes(b"changed")
    extra = root / "later.html"
    extra.write_bytes(b"later")
    _stop_server_connections()
    result = backup.restore_backup(archive)
    assert diagram.read_bytes() == b"original" and not extra.exists()
    backup.restore_backup(result["set_aside"])
    assert diagram.read_bytes() == b"changed" and extra.read_bytes() == b"later"
    diagram.unlink()
    backup.restore_backup(archive)
    assert diagram.read_bytes() == b"original"


@pytest.mark.parametrize("entry", ["diagrams/../escaped.html", "diagrams/nested/a.html", "diagrams/a.txt"])
def test_invalid_diagram_entry_refused_before_restore(local_sink, entry):
    _item("original")
    archive = backup.snapshot_archive("preupgrade")
    with zipfile.ZipFile(archive, "a") as dst:
        dst.writestr(entry, b"invalid")
    _item("later")
    _stop_server_connections()
    with pytest.raises(backup.RestoreError, match="Unexpected entry"):
        backup.restore_backup(archive)
    assert _titles() == ["later", "original"]


def test_diagram_install_failure_rolls_back_database_and_diagrams(local_sink, monkeypatch):
    kept = _item("original")
    diagram = _snap_dir() / "diagrams" / f"{kept}.html"
    diagram.parent.mkdir(parents=True, exist_ok=True)
    diagram.write_bytes(b"original")
    archive = backup.snapshot_archive("preupgrade")
    _item("later")
    diagram.write_bytes(b"later")
    _stop_server_connections()
    move = backup.shutil.move

    def fail_install(src, dst):
        if dst == diagram and Path(src).parent.parent.name.startswith("restore-"):
            raise OSError("disk full")
        return move(src, dst)

    monkeypatch.setattr(backup.shutil, "move", fail_install)
    with pytest.raises(OSError, match="disk full"):
        backup.restore_backup(archive)
    assert diagram.read_bytes() == b"later" and _titles() == ["later", "original"]


def test_list_skips_broken_upgrade_archive(local_sink, monkeypatch, capsys):
    from scripts import restore_backup

    good = backup.snapshot_archive("preupgrade")
    broken = good.with_name("omnikeep-preupgrade-000.zip")
    broken.write_bytes(b"PK")
    monkeypatch.setattr(sys, "argv", ["restore_backup.py", "--list"])
    assert restore_backup.main() == 0
    listing = capsys.readouterr().out
    assert broken.name in listing and "unreadable" in listing and good.name in listing


def test_legacy_format_two_keeps_diagrams_and_empty_new_backup_restores_none(local_sink, isolated_runtime):
    kept = _item("legacy")
    current = backup.snapshot_archive("preupgrade")
    legacy = isolated_runtime / "legacy.zip"
    with zipfile.ZipFile(current) as src, zipfile.ZipFile(legacy, "w") as dst:
        dst.writestr("omnikeep.db", src.read("omnikeep.db"))
        dst.writestr("backup.json", json.dumps({"format": 2}))
        dst.writestr(f"snapshots/{kept}.html", b"snapshot")
    diagram = _snap_dir() / "diagrams" / f"{kept}.html"
    diagram.parent.mkdir(parents=True, exist_ok=True)
    diagram.write_bytes(b"later")
    _stop_server_connections()
    assert backup.restore_backup(legacy)["format"] == 2
    assert diagram.read_bytes() == b"later" and (_snap_dir() / diagram.name).read_bytes() == b"snapshot"
    backup.restore_backup(current)
    assert not diagram.exists()


def test_corrupt_snapshot_preserves_live_library(local_sink):
    kept = _item("original")
    diagram = _snap_dir() / "diagrams" / f"{kept}.html"
    diagram.parent.mkdir(parents=True, exist_ok=True)
    snapshot = _snap_dir() / diagram.name
    snapshot.write_bytes(b"unique snapshot payload")
    diagram.write_bytes(b"original diagram")
    archive = backup.snapshot_archive("preupgrade")
    _item("later")
    diagram.write_bytes(b"later diagram")
    snapshot.write_bytes(b"later snapshot")
    _stop_server_connections()
    database = Path(settings.DATABASE_PATH)
    before = database.read_bytes()

    # Store the snapshot uncompressed so one changed byte reliably causes a CRC failure.
    damaged = archive.with_name("damaged.zip")
    with zipfile.ZipFile(archive) as src, zipfile.ZipFile(damaged, "w") as dst:
        for name in src.namelist():
            dst.writestr(name, src.read(name))
    damaged.write_bytes(damaged.read_bytes().replace(b"unique snapshot payload", b"broken snapshot payload"))
    with zipfile.ZipFile(damaged) as check:
        assert check.testzip() == f"snapshots/{snapshot.name}"

    with pytest.raises(backup.RestoreError) as error:
        backup.restore_backup(damaged)
    assert snapshot.name in str(error.value)
    assert database.read_bytes() == before
    assert _titles() == ["later", "original"]
    assert diagram.read_bytes() == b"later diagram"
    assert snapshot.read_bytes() == b"later snapshot"
    assert not list(archive.parent.glob("omnikeep-prerestore-*"))
    assert "現有資料未變更" in str(error.value)


def test_list_marks_numeric_created_at_unreadable(local_sink, monkeypatch, capsys):
    from scripts import restore_backup

    good = backup.snapshot_archive("preupgrade")
    broken = good.with_name("omnikeep-preupgrade-000.zip")
    with zipfile.ZipFile(good) as src, zipfile.ZipFile(broken, "w") as dst:
        dst.writestr("omnikeep.db", src.read("omnikeep.db"))
        dst.writestr("backup.json", json.dumps({"format": 3, "diagrams": 0, "created_at": 123}))
    monkeypatch.setattr(sys, "argv", ["restore_backup.py", "--list"])
    assert restore_backup.main() == 0
    listing = capsys.readouterr().out
    assert f"{broken.name}  (unreadable:" in listing and good.name in listing


@pytest.mark.parametrize("interrupt", [False, True])
def test_partial_zip_never_becomes_latest(local_sink, monkeypatch, interrupt):
    kept = _item("kept")
    save_html_snapshot(kept, "<p>original</p>", "https://example.com/kept")
    good = Path(backup.run_backup()["file_path"])
    write = zipfile.ZipFile.write

    def fail_snapshot(archive, path, name):
        if name.startswith("snapshots/"):
            if interrupt:
                raise KeyboardInterrupt
            raise OSError(errno.ENOSPC, "disk full")
        return write(archive, path, name)

    monkeypatch.setattr(zipfile.ZipFile, "write", fail_snapshot)
    if interrupt:
        with pytest.raises(KeyboardInterrupt):
            backup.run_backup()
    else:
        assert backup.run_backup()["status"] == "failed"
    with pytest.raises(KeyboardInterrupt if interrupt else OSError):
        backup.snapshot_archive("preupgrade")
    assert list(good.parent.glob("omnikeep-*.zip")) == [good]
    assert backup.inspect_backup(good)["snapshots"] == [f"{kept}.html"]


@pytest.mark.parametrize("manifest", [None, {"format": 2, "snapshots": 2},
                                      {"format": 3, "snapshots": 2, "diagrams": 0},
                                      {"format": 3, "diagrams": 0}])
def test_incomplete_snapshot_inventory_refused_before_restore(local_sink, isolated_runtime, manifest):
    _item("before")
    good = backup.snapshot_archive("preupgrade")
    broken = isolated_runtime / "partial.zip"
    with zipfile.ZipFile(good) as src, zipfile.ZipFile(broken, "w") as dst:
        dst.writestr("omnikeep.db", src.read("omnikeep.db"))
        dst.writestr("snapshots/first.html", b"first")
        if manifest is not None:
            dst.writestr("backup.json", json.dumps(manifest))
    _item("later")
    with pytest.raises(backup.RestoreError, match="snapshot"):
        backup.restore_backup(broken)
    assert _titles() == ["before", "later"]
    assert not (_snap_dir() / "first.html").exists()
    assert not list(good.parent.glob("omnikeep-prerestore-*"))


@pytest.mark.parametrize("fail_at", ["staging", "snapshot", "diagram"])
def test_failed_restore_preserves_entire_library(local_sink, monkeypatch, fail_at):
    _item("before")
    root = _snap_dir()
    diagrams = root / "diagrams"
    diagrams.mkdir(parents=True)
    first, second, last = (root / name for name in ("a.html", "b.html", "c.html"))
    diagram, extra = diagrams / "a.html", diagrams / "extra.html"
    for path in (first, second, last, diagram, extra):
        path.write_bytes(b"from backup")
    good = backup.snapshot_archive("preupgrade")
    _item("later")
    _stop_server_connections()
    first.write_bytes(b"live")
    second.unlink()
    last.write_bytes(b"also live")
    diagram.write_bytes(b"live diagram")
    extra.unlink()
    write, move = Path.write_bytes, backup.shutil.move

    def fail_staging(path, data):
        if fail_at == "staging" and path.name == last.name and path.parent.name == "snapshots":
            raise OSError(errno.ENOSPC, "disk full")
        return write(path, data)

    def fail_install(src, dst):
        if Path(src).parent.parent.name.startswith("restore-"):
            if fail_at == "snapshot" and dst == last:
                last.write_bytes(b"partial copy")
                raise OSError(errno.ENOSPC, "disk full")
            if fail_at == "diagram" and dst == extra:
                extra.write_bytes(b"partial diagram")
                raise KeyboardInterrupt
        return move(src, dst)

    monkeypatch.setattr(Path, "write_bytes", fail_staging)
    monkeypatch.setattr(backup.shutil, "move", fail_install)
    with pytest.raises(KeyboardInterrupt if fail_at == "diagram" else OSError):
        backup.restore_backup(good)
    assert _titles() == ["before", "later"]
    assert first.read_bytes() == b"live" and not second.exists()
    assert last.read_bytes() == b"also live" and diagram.read_bytes() == b"live diagram"
    assert not extra.exists()
