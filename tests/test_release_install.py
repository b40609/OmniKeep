"""Release selection and rollback use an isolated installation and synthetic data."""
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock

import pytest

from scripts import restore_backup, update


def test_release_selection():
    refs = "a\trefs/tags/v1.9.0\nb\trefs/tags/v1.10.1\nc\trefs/tags/v2.0.0-rc1"
    assert update.stable_release(refs, None) == "v1.10.1"
    assert update.stable_release(refs, "v1.9.0") == "v1.9.0"
    for ref in ("main", "v1.10.2", "--help"):
        with pytest.raises(ValueError):
            update.stable_release(refs, ref)


def test_pinned_installers_check_deno():
    for script in ("install.ps1", "install.sh"):
        text = (Path(__file__).parents[1] / "scripts" / script).read_text(encoding="utf-8-sig")
        assert "deno" in text and "v1.6.1" in text and "/main/scripts/" not in text
        assert "Get-Command deno" in text or "command -v deno" in text


def test_failed_probe_restores_data_and_old_release(tmp_path, monkeypatch):
    db, snapshot = tmp_path / "example.db", tmp_path / "copy.db"
    with closing(sqlite3.connect(db)) as live, closing(sqlite3.connect(snapshot)) as snap:
        live.execute("CREATE TABLE example (name TEXT)")
        live.execute("INSERT INTO example VALUES ('original')")
        live.commit()
        live.backup(snap)
    switch = Mock()
    build = Mock()
    monkeypatch.setattr(update, "git", switch)
    monkeypatch.setattr(update, "build", build)

    def health(commit):
        if commit == "next":
            with closing(sqlite3.connect(db)) as live, live:
                live.execute("UPDATE example SET name = 'changed'")
            raise subprocess.CalledProcessError(1, "probe")

    monkeypatch.setattr(update, "check_health", health)
    with pytest.raises(update.ReleaseRestored, match="已退回舊版"):
        update.apply_release("next", "stable", db, snapshot)
    assert switch.call_args.args == ("switch", "--detach", "stable")
    assert build.call_count == 2
    with closing(sqlite3.connect(db)) as live:
        assert live.execute("SELECT name FROM example").fetchone()[0] == "original"


def test_restore_warns_without_printing_fingerprints(monkeypatch, capsys):
    from app import secret_box
    from app.app_settings import META_FINGERPRINT
    from app.database import get_db_connection

    with closing(get_db_connection()) as db, db:
        db.execute("INSERT INTO app_settings (key, value, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP)",
                   (META_FINGERPRINT, "synthetic-a"))
    monkeypatch.setattr(secret_box, "fingerprint", lambda create: "synthetic-b")
    restore_backup.warn_if_key_mismatch()
    output = capsys.readouterr().out
    assert "mismatched" in output and "synthetic" not in output
