"""Multi-sink backup for the second brain (SQLite database + HTML snapshots).

Sinks (BACKUP_SINK in .env) — self-hosters pick what they have:
  local  rotating zip snapshots into BACKUP_DIR (default, zero deps)
  rclone one binary covers 40+ cloud backends (GDrive/OneDrive/Dropbox/S3/B2/WebDAV…)
  git    auto-commit the snapshot into a private repo clone (versioned history)
  off    disabled
The DB snapshot is taken via sqlite3's online-backup API so a live WAL
database is copied consistently without stopping the server. That copy
includes free pages, so run_backup() first merges the full-text index and
vacuums the database when a fifth of the file is free.

Archive layout (format 3): omnikeep.db, snapshots/<id>.html, diagrams/<id>.html, backup.json.
Format 1 archives hold only omnikeep.db. Format 2 adds snapshots.
"""
import asyncio
import json
import logging
import re
import shutil
import sqlite3
import subprocess
import zipfile
import zlib
import tempfile
from contextlib import closing
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Dict, Any, List, Optional

from app import __version__, restore_journal as journal
from app.config import settings
from app.database import (get_db_connection, initialize_schema, log_backup_run, no_kept_connections,
                          optimize_fts, vacuum_if_fragmented)
from app.restore_journal import DB_NAMES, RestoreError, RescueRequired
from app.file_lock import FileLock

logger = logging.getLogger("omnikeep.backup")

ARCHIVE_FORMAT = 3
# app/snapshot.py names each snapshot after its item id.
_SNAPSHOT_NAME = re.compile(r"^[A-Za-z0-9_-]+\.html$")
# VACUUM before the snapshot once this share of the database file is free pages.
VACUUM_FREE_PAGE_RATIO = 0.2


def _compact_database() -> None:
    """Shrink what the snapshot is about to copy: merge the full-text index, then give
    back free pages when they are a large share of the file. Neither step may stop the
    backup: a busy database (VACUUM needs the write lock) is left for the next run."""
    try:
        optimize_fts()
    except (sqlite3.Error, OSError) as exc:
        logger.warning("Could not optimize the full-text index before the backup: %s", exc)
    try:
        if vacuum_if_fragmented(VACUUM_FREE_PAGE_RATIO):
            logger.info("Vacuumed the database before the backup")
    except (sqlite3.Error, OSError) as exc:
        logger.warning("Could not vacuum the database before the backup: %s", exc)


def _snapshot_db(tmp_dir: Path) -> Path:
    """Consistent copy of a live WAL database via the sqlite3 backup API."""
    journal.recover_if_needed()
    if not Path(settings.DATABASE_PATH).is_file():
        raise RestoreError("找不到來源資料庫，已停止備份。")
    # Adopt files from before asset tracking. Never forget existing rows on a
    # directory scan: only the application's explicit deletion retires a name.
    files = _source_files()
    with closing(get_db_connection()) as db, db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='backup_assets'").fetchone():
            known = {row[0] for row in db.execute("SELECT name FROM backup_assets")}
            _require_assets(known, set(files))
            db.executemany("INSERT OR IGNORE INTO backup_assets VALUES (?)", [(n,) for n in files.keys() - known])
    snap = tmp_dir / "omnikeep.db"
    uri = Path(settings.DATABASE_PATH).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as src, closing(sqlite3.connect(str(snap))) as dst:
        with dst:
            src.backup(dst)
    return snap


def _snapshot_files(root: Path) -> List[Path]:
    try:
        root.stat()
    except FileNotFoundError:
        return []
    if not root.is_dir():
        raise RestoreError(f"快照或架構圖來源不是目錄：{root}")
    return sorted(path for path in root.iterdir()
                  if _SNAPSHOT_NAME.fullmatch(path.name) and path.is_file() and not path.is_symlink())


def _diagram_files(root: Path) -> List[Path]:
    if any(p.is_symlink() or p.is_junction() for p in (root.parent, root)):
        raise RestoreError("Refusing a linked diagrams directory")
    return [p for p in _snapshot_files(root) if len(p.stem) <= 100]


def _source_files() -> dict[str, Path]:
    root = Path(settings.SNAPSHOT_DIR)
    diagrams = _diagram_files(root / "diagrams")
    files = {f"snapshots/{p.name}": p for p in _snapshot_files(root)}
    files.update({f"diagrams/{p.name}": p for p in diagrams})
    for name, path in files.items():
        if not path.stat().st_size:
            raise RestoreError(f"快照或架構圖為零位元組，已停止備份：{name}")
    return files


def _require_assets(known: set[str], found: set[str]) -> None:
    missing = known - found
    if missing:
        raise RestoreError(f"缺少 {len(missing)} 份快照或架構圖（{min(missing)}），請確認來源目錄或磁碟是否可用。")


def _make_zip(snap_db: Path, zip_path: Path) -> int:
    files = _source_files()
    snapshots = sum(name.startswith("snapshots/") for name in files)
    # Both callers stage the database under BACKUP_DIR. Publish only a closed ZIP:
    # ZipFile.__exit__ can finish a readable but incomplete archive on an error.
    staged = snap_db.parent / zip_path.name
    with zipfile.ZipFile(staged, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.write(snap_db, "omnikeep.db")
        for name, path in files.items():
            try:
                zf.write(path, name)
            except FileNotFoundError as exc:
                raise RestoreError(f"備份期間來源檔案消失：{name}，請確認來源磁碟。") from exc
        zf.writestr("backup.json", json.dumps({
            "format": ARCHIVE_FORMAT,
            "app_version": __version__,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "snapshots": snapshots,
            "diagrams": len(files) - snapshots,
            "files": sorted(files),
        }, indent=2))
    # Validate the bytes just written, not the input DB or a still-open ZIP.
    info = inspect_backup(staged)
    if info["format"] != ARCHIVE_FORMAT or set(info["files"]) != set(files):
        raise RestoreError("壓縮檔的檔案清單與來源不符。")
    check = snap_db.parent / "verify"
    check.mkdir()
    _stage_database(staged, check, info)
    if set(_source_files()) != set(files):
        raise RestoreError("備份期間快照或架構圖清單變動，請重試。")
    size = staged.stat().st_size
    staged.replace(zip_path)
    return size


def _rotate_local(keep: int) -> None:
    backups = sorted(Path(settings.BACKUP_DIR).glob("omnikeep-backup-*.zip"))
    for old in backups[:-keep] if keep > 0 else []:
        old.unlink(missing_ok=True)


def _rclone_push(zip_path: Path) -> None:
    remote = settings.BACKUP_RCLONE_REMOTE
    if not remote:
        raise RuntimeError("BACKUP_RCLONE_REMOTE not configured")
    res = subprocess.run(["rclone", "copy", str(zip_path), remote],
                         capture_output=True, text=True, timeout=600)
    if res.returncode != 0:
        raise RuntimeError(f"rclone failed: {res.stderr[:400]}")


def _git_push(zip_path: Path) -> None:
    repo = settings.BACKUP_GIT_REPO_DIR
    if not repo:
        raise RuntimeError("BACKUP_GIT_REPO_DIR not configured")
    repo_dir = Path(repo)
    if not (repo_dir / ".git").exists():
        raise RuntimeError(f"{repo} is not a git clone")
    dst = repo_dir / zip_path.name
    shutil.copy2(zip_path, dst)
    for args in (["git", "-C", str(repo_dir), "add", "--", zip_path.name],
                 ["git", "-C", str(repo_dir), "commit", "--only", "-m", f"omnikeep backup {zip_path.stem}", "--", zip_path.name],
                 ["git", "-C", str(repo_dir), "push"]):
        res = subprocess.run(args, capture_output=True, text=True, timeout=300)
        if res.returncode != 0 and "nothing to commit" not in res.stdout:
            raise RuntimeError(f"git step failed: {res.stderr[:400]}")


def snapshot_archive(label: str) -> Path:
    """A restorable archive of the current data, taken before a bulk change. Named
    omnikeep-<label>-<stamp>.zip, so local rotation (omnikeep-backup-*) never removes it."""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    backup_dir = Path(settings.BACKUP_DIR)
    backup_dir.mkdir(parents=True, exist_ok=True)
    zip_path = backup_dir / f"omnikeep-{label}-{stamp}.zip"
    with tempfile.TemporaryDirectory(prefix="snapshot-", dir=backup_dir) as tmp_dir:
        _make_zip(_snapshot_db(Path(tmp_dir)), zip_path)
    return zip_path


def run_backup() -> Dict[str, Any]:
    sink = settings.BACKUP_SINK.lower()
    if sink == "off":
        return {"status": "skipped", "sink": sink}
    if sink not in ("local", "rclone", "git"):
        raise ValueError("Unsupported backup sink")
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    zip_path = Path(settings.BACKUP_DIR) / f"omnikeep-backup-{stamp}.zip"
    ownership = FileLock(Path(settings.BACKUP_DIR) / ".backup.lock")
    if not ownership.acquire():
        return {"status": "busy", "sink": sink}
    try:
        Path(settings.BACKUP_DIR).mkdir(parents=True, exist_ok=True)
        if not Path(settings.DATABASE_PATH).is_file():
            raise RestoreError("找不到來源資料庫，已停止備份。")
        _compact_database()
        with tempfile.TemporaryDirectory(prefix="snapshot-", dir=settings.BACKUP_DIR) as tmp_dir:
            snap = _snapshot_db(Path(tmp_dir))
            size = _make_zip(snap, zip_path)
        if sink == "rclone":
            _rclone_push(zip_path)
        elif sink == "git":
            _git_push(zip_path)
        # Retain the local snapshot; rotate only after remote delivery succeeded.
        _rotate_local(max(1, settings.BACKUP_KEEP))
        rec = log_backup_run(sink, "ok", str(zip_path), size)
        return {"status": "ok", **rec}
    except (OSError, sqlite3.Error, RuntimeError, ValueError, zipfile.BadZipFile, zipfile.LargeZipFile,
            subprocess.SubprocessError) as exc:
        error = str(exc) if isinstance(exc, RestoreError) else type(exc).__name__
        logger.error("備份失敗：%s", error)
        if Path(settings.DATABASE_PATH).is_file() and not isinstance(exc, RescueRequired):
            try:
                return log_backup_run(sink, "failed", str(zip_path), 0, error=error)
            except (sqlite3.Error, OSError, RestoreError):
                logger.exception("無法寫入備份紀錄")
        return {"status": "failed", "sink": sink, "error": error}
    finally:
        ownership.release()


# ── Restore ──────────────────────────────────────────────────────

def _check_archive(archive: zipfile.ZipFile) -> Dict[str, Any]:
    names = archive.namelist()
    if "omnikeep.db" not in names:
        raise RestoreError("Not an OmniKeep backup: omnikeep.db is missing")
    snapshots = []
    diagrams = []
    for name in names:
        if name in ("omnikeep.db", "backup.json"):
            continue
        folder, _, file = name.partition("/")
        # Anything else (absolute paths, "..", other folders) is refused, never extracted.
        if folder not in ("snapshots", "diagrams") or not _SNAPSHOT_NAME.fullmatch(file):
            raise RestoreError(f"Unexpected entry in backup: {name!r}")
        if folder == "diagrams":
            if len(file.removesuffix(".html")) > 100:
                raise RestoreError("Invalid diagram name")
            diagrams.append(file)
        else:
            snapshots.append(file)
    # Read every member to EOF before restore touches live files. Like testzip(),
    # but keep the member name even when decompression fails before the CRC check.
    for member in archive.infolist():
        if member.filename.endswith(".html") and not member.file_size:
            raise RestoreError(f"備份中有零位元組的檔案：{member.filename}")
        try:
            with archive.open(member) as stream:
                while stream.read(1024 * 1024):
                    pass
        except (zipfile.BadZipFile, zlib.error, EOFError, OSError, RuntimeError) as exc:
            raise RestoreError(f"無法讀取備份中的 {member.filename}，現有資料未變更。") from exc
    try:
        meta = json.loads(archive.read("backup.json")) if "backup.json" in names else {"format": 1}
    except ValueError as exc:
        raise RestoreError("backup.json is unreadable") from exc
    if not isinstance(meta, dict):
        raise RestoreError("Invalid backup manifest")
    if not isinstance(meta.get("created_at", ""), str):
        raise RestoreError("Invalid backup.json created_at")
    version = meta.get("format", 1)
    if type(version) is not int or version not in (1, 2, 3) or (version == 1 and snapshots):
        raise RestoreError("Invalid backup format or missing snapshot manifest")
    if len({n.casefold() for n in names}) != len(names):
        raise RestoreError("Duplicate backup entry")
    files = sorted(n for n in names if n not in ("omnikeep.db", "backup.json"))
    if "files" in meta and meta["files"] != files:
        raise RestoreError("Invalid backup file inventory")
    for field in ("snapshots", "diagrams"):
        if field in meta and type(meta[field]) is not int:
            raise RestoreError(f"Invalid {field} count")
    # Some legacy format 2 manifests omit the count.
    if (version == 3 or "snapshots" in meta) and meta.get("snapshots") != len(snapshots):
        raise RestoreError("Invalid snapshot inventory")
    if version == 3:
        if meta.get("diagrams") != len(diagrams):
            raise RestoreError("Invalid diagram inventory")
    elif diagrams:
        raise RestoreError("Unexpected diagrams in legacy backup")
    return {"format": version, "files": files, "app_version": meta.get("app_version", ""),
            "diagrams": sorted(diagrams) if version == 3 else None,
            "created_at": meta.get("created_at", ""), "snapshots": sorted(snapshots)}


def inspect_backup(source) -> Dict[str, Any]:
    """What a backup archive or set-aside folder holds, without touching any data."""
    source = Path(source)
    if source.is_dir():
        return journal.inspect_completed(source)
    with zipfile.ZipFile(source) as archive:
        return _check_archive(archive)


@lru_cache(maxsize=1)
def _required_schema() -> dict[str, set[str]]:
    # Use the real application schema as the contract instead of duplicating
    # every column in the backup code. Ignore SQLite and virtual shadow tables.
    with closing(sqlite3.connect(":memory:")) as db:
        initialize_schema(db)
        return {name: _columns(db, name) for _, name, kind, *_ in db.execute("PRAGMA table_list")
                if kind in ("table", "virtual") and not name.startswith("sqlite_")}


def _columns(db: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in db.execute(f'PRAGMA table_info("{table}")')}


def _validate_database(db: sqlite3.Connection, info: dict) -> int:
    result = db.execute("PRAGMA integrity_check").fetchall()
    if result != [("ok",)]:
        raise RestoreError(f"The backup's database failed integrity_check: {result[:3]}")
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"items", "categories"} <= tables or not {"id", "url", "category_name", "title_l1"} <= _columns(db, "items"):
        raise RestoreError("不是可用的 OmniKeep 資料庫，缺少收藏或分類欄位。")
    if info["format"] == 3:
        for name, expected in _required_schema().items():
            if name == "backup_assets" and name not in tables:  # early format 3
                continue
            if name not in tables or not expected <= _columns(db, name):
                raise RestoreError(f"OmniKeep 缺少必要資料表或欄位：{name}")
        if "backup_assets" in tables:
            _require_assets({r[0] for r in db.execute("SELECT name FROM backup_assets")}, set(info["files"]))
    # No live settings, connections or providers are loaded from the staged copy.
    db.execute("PRAGMA foreign_keys=ON")
    initialize_schema(db)
    for name, expected in _required_schema().items():
        if not expected <= _columns(db, name):
            raise RestoreError(f"OmniKeep 資料表缺少必要欄位：{name}")
    db.execute("INSERT INTO items_fts(items_fts) VALUES('integrity-check')")
    if info["format"] in (1, 2):
        db.execute("DELETE FROM backup_assets")
    if "files" in info:
        db.executemany("INSERT OR IGNORE INTO backup_assets VALUES (?)", [(n,) for n in info["files"]])
    db.commit()
    db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    return db.execute("SELECT COUNT(*) FROM items").fetchone()[0]


def _stage_database(source: Path, staging: Path, info: Optional[dict] = None) -> int:
    """Upgrade only a private copy. Do not initialize or read the destination."""
    staged = staging / "omnikeep.db"
    info = info or inspect_backup(source)
    if source.is_dir():
        for name in DB_NAMES[:2]:
            if (source / name).is_file():
                shutil.copy2(source / name, staging / name)
    else:
        with zipfile.ZipFile(source) as archive, archive.open("omnikeep.db") as src, staged.open("wb") as dst:
            shutil.copyfileobj(src, dst)
    try:
        with closing(sqlite3.connect(str(staged))) as conn:
            return _validate_database(conn, info)
    except sqlite3.DatabaseError as exc:
        raise RestoreError(f"The backup's database is unreadable ({exc})") from exc


def _stage_snapshots(source: Path, names: List[str], staging: Path) -> List[Path]:
    """Prepare changed snapshots before replacing any live file."""
    snap_dir = Path(settings.SNAPSHOT_DIR)
    staged = staging / "snapshots"
    staged.mkdir()
    changed = []
    archive = None if source.is_dir() else zipfile.ZipFile(source)
    try:
        for name in names:
            data = (source / "snapshots" / name).read_bytes() if archive is None \
                else archive.read(f"snapshots/{name}")
            target = snap_dir / name
            if target.is_file() and not target.is_symlink() and target.read_bytes() == data:
                continue
            (staged / name).write_bytes(data)
            changed.append(staged / name)
    finally:
        if archive is not None:
            archive.close()
    return changed


def _stage_diagrams(source: Path, names: list[str], staging: Path) -> list[str]:
    """Stage the entire diagram set, including the empty set, before opening the journal."""
    root = Path(settings.SNAPSHOT_DIR) / "diagrams"
    current = _diagram_files(root)
    staged = staging / "diagrams"
    staged.mkdir()
    if source.is_dir():
        for name in names:
            shutil.copy2(source / "diagrams" / name, staged / name)
    else:
        with zipfile.ZipFile(source) as archive:
            for name in names:
                (staged / name).write_bytes(archive.read(f"diagrams/{name}"))
    return sorted({f"diagrams/{path.name}" for path in current} | {f"diagrams/{n}" for n in names})


def _install(staging: Path, assets: list[str], remove: set[str]) -> None:
    # Originals have already been copied and verified, including the WAL. A
    # restart replays that same inventory even if interrupted between two calls.
    for name in reversed(DB_NAMES):
        journal.target(name).unlink(missing_ok=True)
    shutil.copy2(staging / DB_NAMES[0], journal.target(DB_NAMES[0]))
    for name in assets:
        target = journal.target(name)
        target.unlink(missing_ok=True)
        staged = staging / name
        if name not in remove:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(staged), target)


def restore_backup(source) -> Dict[str, Any]:
    """Validate and stage everything before committing a restartable restore."""
    source = Path(source).resolve()
    info = inspect_backup(source)
    journal.recover_if_needed(for_restore=True)
    ownership = FileLock(f"{settings.DATABASE_PATH}.worker.lock")
    if not ownership.acquire():
        raise RestoreError("OmniKeep is running on this database; stop it before restoring")
    try:
        backup_dir = Path(settings.BACKUP_DIR)
        backup_dir.mkdir(parents=True, exist_ok=True)
        keep = backup_dir / f"omnikeep-prerestore-{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}"
        temp = tempfile.TemporaryDirectory(prefix="restore-", dir=backup_dir)
        staging = Path(temp.name)
        committed = False
        warning = ""
        undo = None
        try:
            with no_kept_connections():
                items = _stage_database(source, staging)
                changed = _stage_snapshots(source, info["snapshots"], staging)
                assets = [f"snapshots/{p.name}" for p in changed]
                remove: set[str] = set()
                if info["diagrams"] is not None:
                    diagrams = _stage_diagrams(source, info["diagrams"], staging)
                    remove = set(diagrams) - {f"diagrams/{n}" for n in info["diagrams"]}
                    assets.extend(diagrams)
                journal.begin(keep, assets, info["diagrams"] is not None)
                try:
                    _install(staging, assets, remove)
                    journal.journal_path().unlink()
                except BaseException as exc:
                    journal.rollback()
                    exc.add_note("已完整退回原資料")
                    raise
                committed = True
                if (keep / DB_NAMES[1]).is_file() and not (keep / DB_NAMES[0]).is_file():
                    undo = str(keep)
                    warning = f"舊資料只留下 WAL，請保留 {keep}，此資料夾不能直接撤銷還原。"
                if (keep / DB_NAMES[0]).is_file():
                    try:
                        journal.mark_complete(keep)
                        undo = str(keep)
                    except OSError as exc:
                        warning = f"還原成功，但無法標記撤銷資料夾 {keep}，請保留原檔。{exc}"
        finally:
            try:
                temp.cleanup()
            except OSError as exc:
                if committed:
                    warning += f"還原成功，僅暫存清理失敗，請稍後檢查 {staging}。{exc}"
                else:
                    logger.warning("無法清理還原暫存目錄 %s", staging)
        return {"status": "ok", "source": str(source), **info, "snapshots": len(info["snapshots"]),
                "items": items, "snapshots_written": len(changed), "diagrams": len(info["diagrams"] or []),
                "set_aside": undo, "warning": warning}
    finally:
        ownership.release()


def last_successful_date() -> Optional[str]:
    with closing(get_db_connection()) as conn:
        row = conn.execute("SELECT created_at FROM backup_runs WHERE status = 'ok' ORDER BY julianday(created_at) DESC LIMIT 1").fetchone()
    if row:
        stamp = datetime.fromisoformat(row["created_at"].replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return stamp.astimezone().date().isoformat()
    return None


async def run_backup_async():
    # Cancelling to_thread does not stop SQLite/file I/O; join it before shutdown.
    task = asyncio.create_task(asyncio.to_thread(run_backup))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.gather(task, return_exceptions=True)
        raise


async def backup_loop(interval_seconds: int = 1800) -> None:
    """Daily scheduler: fire on the first tick at/after BACKUP_HOUR local time."""
    from app.main import logger  # avoid import cycle at module load
    done_for = None
    while True:
        try:
            done_for = last_successful_date() or done_for
            now = datetime.now()
            today = now.strftime("%Y-%m-%d")
            if now.hour >= settings.BACKUP_HOUR and done_for != today and settings.BACKUP_SINK != "off":
                logger.info("Backup window reached (%s >= %02d) — running %s backup",
                            today, settings.BACKUP_HOUR, settings.BACKUP_SINK)
                result = await run_backup_async()
                if result.get("status") == "ok":
                    done_for = today
                else:
                    done_for = None  # retry next tick
                    await asyncio.sleep(600)
                    continue
        except Exception:
            logger.exception("Backup loop iteration failed")
        await asyncio.sleep(interval_seconds)
