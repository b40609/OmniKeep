"""A write-ahead undo inventory for the files SQLite cannot transact together.

Before the first live change there is an immutable copy of every original, plus
an explicit record of absent files. Removing the adjacent journal commits the
restore. Recovery copies, never consumes, the originals and can itself restart.
"""
import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
from pathlib import Path

from app.config import settings
from app.file_lock import FileLock

DB_NAMES = ("omnikeep.db", "omnikeep.db-wal", "omnikeep.db-shm")
_ASSET = re.compile(r"(snapshots|diagrams)/([A-Za-z0-9_-]+\.html)")
_INVENTORY = "inventory.json"
_COMPLETE = "complete"


class RestoreError(RuntimeError):
    """A source or destination is unsafe."""


class RescueRequired(RestoreError):
    """Do not open SQLite until all originals have been recovered."""


def journal_path() -> Path:
    return Path(f"{settings.DATABASE_PATH}.restore.json")


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _write(path: Path, data: dict) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8") as f:
        tmp = Path(f.name)
        json.dump(data, f)
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(path)


def _regular(path: Path) -> bool:
    if path.is_symlink() or path.is_junction():
        raise RestoreError(f"Refusing linked file: {path}")
    try:
        path.stat()
    except FileNotFoundError:
        return False
    if not path.is_file():
        raise RestoreError(f"Not a regular file: {path}")
    return True


def target(name: str) -> Path:
    if name in DB_NAMES:
        return Path(settings.DATABASE_PATH + name.removeprefix("omnikeep.db"))
    match = _ASSET.fullmatch(name)
    if not match:
        raise RestoreError("Invalid restore inventory path")
    root = Path(settings.SNAPSHOT_DIR)
    folder = root if match[1] == "snapshots" else root / "diagrams"
    if any(p.is_symlink() or p.is_junction() for p in (root, folder)):
        raise RestoreError("Refusing linked asset directory")
    return folder / match[2]


def begin(keep: Path, assets: list[str], diagrams: bool) -> None:
    keep.mkdir(parents=True)
    inventory: dict[str, str | None] = {}
    for name in [*DB_NAMES, *assets]:
        live = target(name)
        if not _regular(live):
            inventory[name] = None
            continue
        saved = keep / name
        saved.parent.mkdir(exist_ok=True)
        shutil.copy2(live, saved)
        inventory[name] = _digest(saved)
        if inventory[name] != _digest(live):
            raise RestoreError(f"原檔在準備還原期間有變動，已停止：{name}")
    _write(keep / _INVENTORY, {"files": inventory, "diagrams": diagrams})
    _write(journal_path(), {"folder": keep.name, "inventory": _digest(keep / _INVENTORY),
                            "snapshots": str(Path(settings.SNAPSHOT_DIR).absolute())})


def _verify(keep: Path, checksum: str) -> dict:
    manifest = keep / _INVENTORY
    if keep.is_symlink() or keep.is_junction() or not _regular(manifest) or _digest(manifest) != checksum:
        raise RestoreError(f"復原資料夾清單不完整：{keep}")
    data = json.loads(manifest.read_text("utf-8"))
    files = data["files"]
    if not isinstance(files, dict) or not set(DB_NAMES).issubset(files) or type(data["diagrams"]) is not bool:
        raise RestoreError("Invalid restore inventory")
    for name, digest in files.items():
        if name not in DB_NAMES and not _ASSET.fullmatch(name):
            raise RestoreError("Invalid restore inventory path")
        saved = keep / name
        if saved.parent.is_symlink() or saved.parent.is_junction():
            raise RestoreError("Refusing linked recovery folder")
        if digest is None and _regular(saved):
            raise RestoreError(f"復原資料夾多出未記錄的檔案：{saved}")
        if digest is not None and (not _regular(saved) or _digest(saved) != digest):
            raise RestoreError(f"復原資料缺失或損壞：{saved}")
    return data


def inspect_completed(keep: Path) -> dict:
    try:
        marker = keep / _COMPLETE
        if not _regular(marker):
            raise RestoreError(f"未完成或缺少完成標記，請勿直接還原：{keep}")
        data = _verify(keep, marker.read_text("ascii"))
        files = data["files"]
        if not files[DB_NAMES[0]]:
            raise RestoreError("No original database to restore")
        saved = [name for name, digest in files.items() if digest is not None]
        return {"format": "set-aside folder", "app_version": "", "created_at": "",
                "snapshots": sorted(n.split("/")[1] for n in saved if n.startswith("snapshots/")),
                "diagrams": sorted(n.split("/")[1] for n in saved if n.startswith("diagrams/"))
                if data["diagrams"] else None}
    except (KeyError, ValueError, TypeError, OSError) as exc:
        raise RestoreError(f"無法驗證復原資料夾：{keep}") from exc


def mark_complete(keep: Path) -> None:
    (keep / _COMPLETE).write_text(_digest(keep / _INVENTORY), "ascii")


def _restore_file(saved: Path, live: Path, digest: str | None) -> None:
    exists = _regular(live)
    if digest is None:
        if exists:
            live.unlink()
        return
    if exists and _digest(live) == digest:
        return
    live.parent.mkdir(parents=True, exist_ok=True)
    # Copy locally before replace: BACKUP_DIR can be on another volume.
    with tempfile.NamedTemporaryFile(dir=live.parent, delete=False) as f:
        tmp = Path(f.name)
    try:
        shutil.copy2(saved, tmp)
        if _digest(tmp) != digest:
            raise RestoreError(f"復原複製驗證失敗：{live}")
        tmp.replace(live)
    finally:
        tmp.unlink(missing_ok=True)


def install_database(staged: Path) -> None:
    """Only commit a copy identical to the validated, checkpointed database."""
    live = target(DB_NAMES[0])
    expected = _digest(staged)
    shutil.copy2(staged, live)
    if _digest(live) != expected:
        raise RestoreError("還原後的資料庫與已驗證的副本不符。")


def rollback(*, retry: bool = False) -> None:
    """Called under the worker lock. Leave the journal intact on *any* failure."""
    journal = journal_path()
    keep = Path(settings.BACKUP_DIR)
    try:
        if retry and not _regular(journal):
            return
        record = json.loads(journal.read_text("utf-8"))
        if not re.fullmatch(r"omnikeep-prerestore-\d{8}-\d{6}-\d{6}", record["folder"]):
            raise RestoreError("Invalid restore folder")
        keep = keep / record["folder"]
        if record["snapshots"] != str(Path(settings.SNAPSHOT_DIR).absolute()):
            raise RestoreError("SNAPSHOT_DIR 已變更")
        files = _verify(keep, record["inventory"])["files"]
        for name, digest in files.items():
            _restore_file(keep / name, target(name), digest)
        if files[DB_NAMES[0]] is None:
            # No safe database to boot. Only begin() may atomically replace this
            # guard on retry, and only a successful install may remove it.
            if retry:
                return
            raise RestoreError("還原前沒有資料庫，請先用 restore_backup.py 重新還原已驗證的備份。")
        journal.unlink()
    except (RestoreError, OSError, KeyError, TypeError, ValueError, KeyboardInterrupt) as exc:
        raise RescueRequired(f"還原未完成，需要人工救援，禁止啟動或另建空庫。請保留 {journal} 和 {keep}，"
                             f"確認原備份磁碟已掛載、路徑、空間與寫入權限正常後再啟動以重試復原。原因：{exc}") from exc


def recover_if_needed() -> None:
    """Never let sqlite3.connect create or open a mixed library."""
    try:
        journal_path().lstat()
    except FileNotFoundError:
        return
    ownership = FileLock(f"{settings.DATABASE_PATH}.worker.lock")
    if not ownership.acquire():
        raise RescueRequired("還原尚在進行，拒絕開啟資料庫。請等還原結束後再啟動。")
    try:
        if _regular(journal_path()):
            rollback()
            logging.getLogger("omnikeep.backup").warning("偵測到中斷的還原，已完整退回原資料。")
    finally:
        ownership.release()
