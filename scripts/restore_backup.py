"""Restore an OmniKeep backup (database + HTML snapshots). Stop OmniKeep first.

  python scripts/restore_backup.py --list
  python scripts/restore_backup.py --latest
  python scripts/restore_backup.py backups/omnikeep-backup-20261104-040000-000000.zip
  python scripts/restore_backup.py backups/omnikeep-prerestore-20261104-101500-000000   (undo)

Paths come from .env / environment like the server's (DATABASE_PATH, SNAPSHOT_DIR,
BACKUP_DIR). Originals are copied and verified in
BACKUP_DIR/omnikeep-prerestore-<stamp>/.
"""
import argparse
from contextlib import closing
import sqlite3
import tempfile
from pathlib import Path
import sys
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.backup import RestoreError, _stage_database, inspect_backup, restore_backup  # noqa: E402
from app.config import settings  # noqa: E402
from app.restore_journal import RescueRequired  # noqa: E402


def _candidates():
    root = Path(settings.BACKUP_DIR)
    backups = sorted(root.glob("omnikeep-backup-*.zip"))
    undo = sorted(p for p in root.glob("omnikeep-prerestore-*") if p.is_dir() and (p / "complete").is_file())
    return backups, undo


def _describe(path: Path, *, verify=False) -> str:
    info = inspect_backup(path)
    if verify:
        with tempfile.TemporaryDirectory(prefix="verify-") as staging:
            _stage_database(path, Path(staging), info)
    size = f"{path.stat().st_size / 1024:,.0f} KiB" if path.is_file() else "folder"
    made = f", made {info['created_at'][:19]} by {info['app_version']}" if info["created_at"] else ""
    diagrams = "no diagram inventory" if info["diagrams"] is None else f"{len(info['diagrams'])} diagrams"
    return f"{path.name}  ({size}, format {info['format']}, {len(info['snapshots'])} snapshots, {diagrams}{made})"


def warn_if_key_mismatch() -> None:
    from app import secret_box
    from app.app_settings import META_FINGERPRINT

    with closing(sqlite3.connect(Path(settings.DATABASE_PATH).as_uri() + "?mode=ro", uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name = 'app_settings'").fetchone():
            return
        row = db.execute("SELECT value FROM app_settings WHERE key = ?", (META_FINGERPRINT,)).fetchone()
    if row:
        try:
            matches = secret_box.fingerprint(create=False) == row[0]
        except (OSError, secret_box.SecretUnavailable):
            matches = False
        if not matches:
            print("WARNING: original master key missing or mismatched. Check it before starting OmniKeep.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("source", nargs="?", type=Path, help="backup .zip or omnikeep-prerestore-* folder")
    parser.add_argument("--latest", action="store_true", help="restore the newest backup in BACKUP_DIR")
    parser.add_argument("--list", action="store_true", help="list backups in BACKUP_DIR and exit")
    parser.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    args = parser.parse_args()

    backups, undo = _candidates()
    if args.list:
        print(f"Backups in {settings.BACKUP_DIR}:")
        # Recovery archives are selected by name only. Keep --latest on daily backups.
        upgrades = sorted(Path(settings.BACKUP_DIR).glob("omnikeep-preupgrade-*.zip"))
        for path in backups + upgrades + undo:
            try:
                print("  " + _describe(path, verify=True))
            except (RestoreError, OSError, ValueError, zipfile.BadZipFile) as exc:
                print(f"  {path.name}  (unreadable: {exc})")
        if not backups and not upgrades and not undo:
            print("  (none)")
        return 0

    if args.latest == bool(args.source):
        parser.error("give either a backup path or --latest")
    if args.latest:
        if not backups:
            print(f"No omnikeep-backup-*.zip in {settings.BACKUP_DIR}")
            return 1
        args.source = backups[-1]

    try:
        print(f"Restore  {_describe(args.source)}")
        print(f"Into     {settings.DATABASE_PATH}  (snapshots: {settings.SNAPSHOT_DIR})")
        if not args.yes:
            print("OmniKeep must be stopped, and scripts/watchdog.ps1's scheduled task disabled so it cannot restart it.")
            if input("Type 'restore' to continue: ").strip() != "restore":
                print("Cancelled; nothing changed.")
                return 1
        result = restore_backup(args.source)
    except RescueRequired as exc:
        print(f"Restore failed: {exc}")
        return 1
    except (RestoreError, OSError, ValueError, zipfile.BadZipFile, KeyboardInterrupt) as exc:
        reverted = "已完整退回原資料" in getattr(exc, "__notes__", ())
        outcome = "已完整退回原資料" if reverted else "尚未替換現有資料"
        print(f"Restore failed: {exc}。{outcome}。")
        return 1
    if result["warning"]:
        print(result["warning"])
    print(f"Restored {result['items']} items and {result['snapshots']} snapshots "
          f"({result['snapshots_written']} written, the rest already identical).")
    if result["format"] in (1, 2) or result["diagrams"] is None:
        print("Legacy backup has no diagrams. Existing diagrams were left in place.")
    else:
        print(f"Restored {result['diagrams']} diagrams.")
    if result["set_aside"] and (Path(result["set_aside"]) / "complete").is_file():
        print(f"The replaced files are in {result['set_aside']}; restore that folder to undo.")
    print("Cross-machine restore: securely transfer the original omnikeep.secret.key separately "
          "or provide the same master key via the environment. The ZIP excludes it. "
          "Without it, saved connections cannot be decrypted.")
    warn_if_key_mismatch()
    print("Start OmniKeep again when ready.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
