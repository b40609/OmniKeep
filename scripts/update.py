"""Offline Windows upgrade. Never stop an unknown process or change scheduled tasks."""
from __future__ import annotations

import argparse
from contextlib import closing
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.backup import _stage_database, snapshot_archive  # noqa: E402
from app.config import settings  # noqa: E402
from app.file_lock import FileLock  # noqa: E402
from app.digest_burn import ledger_path  # noqa: E402

TAG = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")


def git(*args: str) -> str:
    return subprocess.check_output(["git", "-c", "gc.auto=0", *args], cwd=ROOT, text=True).strip()


def stable_release(refs: str, requested: str | None) -> str:
    releases = {}
    for line in refs.splitlines():
        _, _, ref = line.partition("\t")
        tag = ref.removeprefix("refs/tags/")
        if match := TAG.fullmatch(tag):
            releases[tag] = tuple(map(int, match.groups()))
    if not releases or (requested is not None and requested not in releases):
        raise ValueError("Expected a published vMAJOR.MINOR.PATCH tag on origin")
    return requested or max(releases, key=releases.__getitem__)


def build(constraints: Path | None = None) -> None:
    # Keep bootstrap files, local configuration and task registrations untouched.
    args = ["-c", str(constraints)] if constraints else []
    subprocess.run([sys.executable, "-m", "pip", "install", "--disable-pip-version-check",
                    "-q", "-r", "requirements.txt", *args], cwd=ROOT, check=True)
    npm = "npm.cmd" if os.name == "nt" else "npm"
    for args in (["ci", "--no-audit", "--no-fund"], ["run", "build"]):
        subprocess.run([npm, *args], cwd=ROOT / "frontend", check=True)


def check_health(expected: str) -> None:
    # A fresh interpreter loads the target code, applies migrations under our
    # worker lock and exercises /health without listening on the user's port.
    probe = """
import sys
from fastapi.testclient import TestClient
from app.main import app
with TestClient(app) as client:
    data = client.get('/health').json()
    if data.get('status') != 'healthy' or data.get('commit') != sys.argv[1]:
        raise RuntimeError('Unexpected /health response')
"""
    subprocess.run([sys.executable, "-c", probe, expected], cwd=ROOT, check=True, timeout=120,
                   env={**os.environ, "BACKGROUND_SERVICES_ENABLED": "false", "OMNIKEEP_COMMIT": ""})


class ReleaseRestored(RuntimeError):
    """Previous release passed its health check after rollback."""


def apply_release(target: str, previous: str, database: Path, staged: Path) -> None:
    constraints = staged.with_name("installed.txt")
    # Freeze version numbers only. Never persist package URLs or registry settings.
    import importlib.metadata
    constraints.write_text("".join(f"{d.name}=={d.version}\n" for d in importlib.metadata.distributions()
                                   if d.name), encoding="utf-8")
    git("switch", "--detach", target)
    checking = False
    try:
        build()
        checking = True
        check_health(target)
    except (OSError, subprocess.SubprocessError, RuntimeError, KeyboardInterrupt):
        print("Upgrade failed. Reverting to", previous, flush=True)
        if checking:
            # SQLite backup replaces the database transactionally, including WAL mode.
            with closing(sqlite3.connect(staged)) as src, closing(sqlite3.connect(database)) as dst:
                src.backup(dst)
        git("switch", "--detach", previous)
        build(constraints)
        check_health(previous)
        print("Previous release restored.", flush=True)
        raise ReleaseRestored("升級失敗，已退回舊版。請重啟並核對收藏。") from None


def upgrade(requested: str | None) -> None:
    if git("status", "--porcelain", "--untracked-files=normal"):
        raise RuntimeError("Uncommitted or untracked files. Preserve them before upgrading.")
    previous = git("rev-parse", "HEAD")
    tag = stable_release(git("ls-remote", "--refs", "--tags", "origin"), requested)
    git("fetch", "--no-tags", "origin", "refs/tags/" + tag)
    target = git("rev-parse", "--verify", "FETCH_HEAD^{commit}")
    if previous == target:
        print("Already at", tag)
        return
    git("merge-base", "--is-ancestor", previous, target)
    database = Path(settings.DATABASE_PATH)
    if not database.is_file():
        raise RuntimeError("Start the installation once before upgrading.")
    lock = FileLock(f"{database}.worker.lock")
    if not lock.acquire():
        raise RuntimeError("OmniKeep is running. Stop this installation before upgrading.")
    try:
        archive = snapshot_archive("preupgrade")
        print("Recovery archive:", archive, "Previous commit:", previous, flush=True)
        ledger = ledger_path()
        if ledger.is_file() and not ledger.is_symlink():
            shutil.copyfile(ledger, archive.with_suffix(".ledger.jsonl"))
        with tempfile.TemporaryDirectory(dir=archive.parent) as folder:
            stage = Path(folder)
            _stage_database(archive, stage)
            apply_release(target, previous, database, stage / "omnikeep.db")
        print("Verified", tag, target, "Start OmniKeep again.")
    finally:
        lock.release()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version", nargs="?", help="exact release tag (default: latest stable)")
    try:
        upgrade(parser.parse_args().version)
    except ReleaseRestored as exc:
        print(exc, file=sys.stderr)
        raise SystemExit(3) from None
