"""Weekly yt-dlp upgrade (F9, 2026-11-29): scripts/upgrade_ytdlp.py and its watchdog.ps1 hook."""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import upgrade_ytdlp

REPO = Path(__file__).resolve().parents[1]

REQUIRES = [
    'curl-cffi<0.18,>=0.5.10; implementation_name == "cpython" and extra == "curl-cffi"',
    'yt-dlp-ejs==0.8.0; extra == "default"',
    'deno>=2.9.8; extra == "deno"',
    'yt-dlp-ejs==0.8.0; extra == "pin"',
]


class _Body:
    def __init__(self, payload):
        self._raw = json.dumps(payload).encode()

    def read(self, *args):
        raw, self._raw = self._raw, b""
        return raw

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_latest_release_reads_the_pinned_solver(monkeypatch):
    monkeypatch.setattr(upgrade_ytdlp.urllib.request, "urlopen", lambda request, timeout: _Body(
        {"info": {"version": "2026.12.1", "requires_dist": REQUIRES}}))
    assert upgrade_ytdlp.latest_release() == {"yt-dlp": "2026.12.1", "yt-dlp-ejs": "0.8.0"}


def test_wanted_and_outdated():
    latest = {"yt-dlp": "2026.12.1", "yt-dlp-ejs": "0.9.0"}
    assert upgrade_ytdlp.wanted(latest) == ["yt-dlp==2026.12.1", "yt-dlp-ejs==0.9.0"]
    assert upgrade_ytdlp.wanted({"yt-dlp": "2026.12.1", "yt-dlp-ejs": ""}) == ["yt-dlp==2026.12.1", "yt-dlp-ejs"]
    assert upgrade_ytdlp.outdated(latest, {"yt-dlp": "2026.11.23", "yt-dlp-ejs": "0.9.0"})
    assert upgrade_ytdlp.outdated(latest, {"yt-dlp": "2026.12.1", "yt-dlp-ejs": "0.8.0"})   # solver behind
    assert not upgrade_ytdlp.outdated(latest, dict(latest))
    assert not upgrade_ytdlp.outdated({"yt-dlp": "2026.12.1", "yt-dlp-ejs": ""},
                                      {"yt-dlp": "2026.12.1", "yt-dlp-ejs": "0.8.0"})


def test_outdated_normalizes_zero_padded_calver(monkeypatch, capsys):
    """PyPI normalizes CalVer (2026.12.6) while installed metadata keeps zero padding (2026.12.06)."""
    latest = {"yt-dlp": "2026.12.6", "yt-dlp-ejs": "0.9.0"}
    assert not upgrade_ytdlp.outdated(latest, {"yt-dlp": "2026.12.06", "yt-dlp-ejs": "0.9.0"})
    assert not upgrade_ytdlp.outdated(
        {"yt-dlp": "2026.1.5", "yt-dlp-ejs": "0.9.0"},
        {"yt-dlp": "2026.01.05", "yt-dlp-ejs": "0.9.0"},
    )
    assert upgrade_ytdlp.outdated(latest, {"yt-dlp": "2026.11.23", "yt-dlp-ejs": "0.8.0"})

    state = {"versions": {"yt-dlp": "2026.11.23", "yt-dlp-ejs": "0.8.0"}}
    monkeypatch.setattr(upgrade_ytdlp, "latest_release", lambda: latest)
    monkeypatch.setattr(upgrade_ytdlp, "current_versions", lambda: dict(state["versions"]))

    def fake_pip(packages, timeout=600):
        state["versions"] = {"yt-dlp": "2026.12.06", "yt-dlp-ejs": "0.9.0"}
        return SimpleNamespace(returncode=0, stdout="Successfully installed yt-dlp-2026.12.6", stderr="")

    monkeypatch.setattr(upgrade_ytdlp, "pip_install", fake_pip)
    assert upgrade_ytdlp.main(["--install"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is True and report["changed"] is True


def _fake(monkeypatch, latest, versions, pip_result=None):
    state = {"versions": dict(versions), "pip": []}
    monkeypatch.setattr(upgrade_ytdlp, "latest_release", lambda: latest)
    monkeypatch.setattr(upgrade_ytdlp, "current_versions", lambda: dict(state["versions"]))

    def pip_install(packages, timeout=600):
        state["pip"].append(packages)
        if pip_result is None:
            state["versions"] = dict(latest)
            return SimpleNamespace(returncode=0, stdout="Successfully installed", stderr="")
        return pip_result
    monkeypatch.setattr(upgrade_ytdlp, "pip_install", pip_install)
    return state


def test_check_exits_10_only_when_behind(monkeypatch, capsys):
    latest = {"yt-dlp": "2026.12.1", "yt-dlp-ejs": "0.9.0"}
    _fake(monkeypatch, latest, {"yt-dlp": "2026.11.23", "yt-dlp-ejs": "0.8.0"})
    assert upgrade_ytdlp.main(["--check"]) == upgrade_ytdlp.UPGRADE_AVAILABLE
    assert json.loads(capsys.readouterr().out)["outdated"] is True
    _fake(monkeypatch, latest, latest)
    assert upgrade_ytdlp.main(["--check"]) == 0


def test_install_installs_the_pair_and_reports(monkeypatch, capsys):
    latest = {"yt-dlp": "2026.12.1", "yt-dlp-ejs": "0.9.0"}
    state = _fake(monkeypatch, latest, {"yt-dlp": "2026.11.23", "yt-dlp-ejs": "0.8.0"})
    assert upgrade_ytdlp.main(["--install"]) == 0
    assert state["pip"] == [["yt-dlp==2026.12.1", "yt-dlp-ejs==0.9.0"]]
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] and report["changed"] and report["after"] == latest


def test_install_does_nothing_when_current(monkeypatch, capsys):
    latest = {"yt-dlp": "2026.12.1", "yt-dlp-ejs": "0.9.0"}
    state = _fake(monkeypatch, latest, latest)
    assert upgrade_ytdlp.main(["--install"]) == 0
    assert state["pip"] == [] and json.loads(capsys.readouterr().out)["changed"] is False


def test_failed_pip_or_pypi_exits_1(monkeypatch, capsys):
    latest = {"yt-dlp": "2026.12.1", "yt-dlp-ejs": "0.9.0"}
    _fake(monkeypatch, latest, {"yt-dlp": "2026.11.23", "yt-dlp-ejs": "0.8.0"},
          pip_result=SimpleNamespace(returncode=1, stdout="", stderr="ERROR: no matching distribution"))
    assert upgrade_ytdlp.main(["--install"]) == 1
    assert json.loads(capsys.readouterr().out)["pip"] == ["ERROR: no matching distribution"]

    def offline():
        raise OSError("no network")
    monkeypatch.setattr(upgrade_ytdlp, "latest_release", offline)
    assert upgrade_ytdlp.main(["--check"]) == 1
    assert "no network" in json.loads(capsys.readouterr().out)["error"]


# ── watchdog.ps1 hook ─────────────────────────────────────────────────────────

def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


HEALTHY_RUN = """import json, os, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
with open({pids!r}, "a", encoding="utf-8") as fh:
    fh.write(f"{{os.getpid()}}\\n")
class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({{"status": "healthy", "service": "OmniKeep"}}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, format, *args):
        pass
HTTPServer(("127.0.0.1", {port}), Handler).serve_forever()
"""

FAKE_UPGRADE = """import json, sys
from pathlib import Path
calls = Path({calls!r})
with calls.open("a", encoding="utf-8") as fh:
    fh.write(sys.argv[1] + "\\n")
behind = Path({behind!r}).exists()
if sys.argv[1] == "--check":
    print(json.dumps({{"ok": True, "outdated": behind}}))
    sys.exit(10 if behind else 0)
Path({behind!r}).unlink()
print(json.dumps({{"ok": True, "changed": True}}))
"""


@pytest.mark.skipif(sys.platform != "win32", reason="watchdog.ps1 is Windows-only")
def test_watchdog_upgrades_weekly_restarting_the_service(tmp_path):
    """Due + behind: run.py is stopped before --install and started again; then not due for 7 days."""
    ps_exe = shutil.which("powershell.exe")
    if not ps_exe:
        pytest.skip("Windows PowerShell 5.1 not available")
    port = _free_port()
    proj, logs = tmp_path / "proj", tmp_path / "logs"
    (proj / "scripts").mkdir(parents=True)
    logs.mkdir()
    (proj / ".env").write_text(f"PORT={port}\n", encoding="utf-8")
    pids, calls, behind = tmp_path / "pids.txt", tmp_path / "calls.txt", tmp_path / "behind.flag"
    behind.write_text("1", encoding="utf-8")
    (proj / "run.py").write_text(HEALTHY_RUN.format(pids=str(pids), port=port), encoding="utf-8")
    (proj / "scripts" / "upgrade_ytdlp.py").write_text(
        FAKE_UPGRADE.format(calls=str(calls), behind=str(behind)), encoding="utf-8")

    first = subprocess.Popen([sys.executable, "-B", str(proj / "run.py")], cwd=str(proj),
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    env = os.environ.copy()
    env.update({
        "OMNIKEEP_WATCHDOG_ROOT": str(proj),
        "OMNIKEEP_WATCHDOG_LOG_DIR": str(logs),
        "OMNIKEEP_WATCHDOG_PYTHON": sys.executable,
        "OMNIKEEP_WATCHDOG_MUTEX_NAME": f"Local\\OmniKeep-YtDlp-Test-{port}",
        "OMNIKEEP_WATCHDOG_STARTUP_GRACE_SECONDS": "0",
        "OMNIKEEP_WATCHDOG_HEALTH_TIMEOUT_SECONDS": "2",
        "OMNIKEEP_WATCHDOG_STARTUP_WAIT_ATTEMPTS": "15",
        "OMNIKEEP_WATCHDOG_SKIP_OLLAMA": "1",
        "OMNIKEEP_WATCHDOG_YTDLP_HOUR": "-1",
    })

    def run_watchdog():
        # Files, not pipes: the service the watchdog starts would hold a pipe open after it exits.
        err = tmp_path / "watchdog.ps.err"
        with err.open("wb") as err_f:
            res = subprocess.run([ps_exe, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                                  "-File", str(REPO / "scripts" / "watchdog.ps1")],
                                 env=env, stdout=subprocess.DEVNULL, stderr=err_f, timeout=90, check=False)
        assert res.returncode == 0, err.read_text(encoding="utf-8", errors="replace")

    def state():
        return json.loads((logs / "watchdog-state.json").read_text(encoding="utf-8"))

    started: list[int] = []
    try:
        deadline = time.time() + 10
        while not pids.exists() and time.time() < deadline:
            time.sleep(0.1)
        run_watchdog()
        assert first.wait(timeout=10) is not None                     # stopped for the upgrade
        assert calls.read_text(encoding="utf-8").split() == ["--check", "--install"]
        started = [int(p) for p in pids.read_text(encoding="utf-8").split()]
        assert len(started) == 2                                       # and started again
        log = (logs / "watchdog.log").read_text(encoding="utf-8")
        assert "yt-dlp upgrade: stopped OmniKeep" in log and "OmniKeep healthy" in log
        checked = datetime.fromisoformat(state()["ytdlp"]["checked_at"][:19])
        assert abs((datetime.now() - checked).total_seconds()) < 120

        run_watchdog()                                                 # checked just now: not due
        assert calls.read_text(encoding="utf-8").split() == ["--check", "--install"]

        stale = state()
        stale["ytdlp"]["checked_at"] = (datetime.now() - timedelta(days=8)).isoformat()
        (logs / "watchdog-state.json").write_text(json.dumps(stale), encoding="utf-8")
        run_watchdog()                                                 # due, already current
        assert calls.read_text(encoding="utf-8").split() == ["--check", "--install", "--check"]
        assert len(pids.read_text(encoding="utf-8").split()) == 2      # no restart
    finally:
        if first.poll() is None:
            first.kill()
        if pids.exists():
            started = [int(p) for p in pids.read_text(encoding="utf-8").split()]
        for pid in started:
            if pid != first.pid:
                subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True, check=False)
