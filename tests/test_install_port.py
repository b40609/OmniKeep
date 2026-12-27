"""Only use a listener owned by this test, never the default service."""
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from threading import Thread

import pytest

from scripts.install_port import choose_port, configured_port

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def listener():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

    body = {"status": "healthy", "service": "OmniKeep", "commit": "a" * 40}
    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield str(server.server_port), body
        finally:
            server.shutdown()
            thread.join()


def test_probe_checks_identity(listener):
    port, body = listener
    cmd = [sys.executable, str(ROOT / "scripts/install_port.py"), "health", port, "a" * 40]
    assert subprocess.run(cmd).returncode == 0
    for key, value in (("service", "other"), ("commit", "b" * 40), ("status", "degraded")):
        old, body[key] = body[key], value
        assert subprocess.run(cmd).returncode != 0
        body[key] = old


@pytest.mark.parametrize("shell", ["powershell", "bash"] if sys.platform == "win32" else ["bash"])
def test_busy_port_stops_before_setup(listener, isolated_runtime, shell):
    tmp_path = isolated_runtime / 'fresh'
    tmp_path.mkdir()
    port, _ = listener
    for name in ("run.py", "mcp_server.py"):
        (tmp_path / name).touch()
    if shell == "powershell":
        cmd = ["powershell", "-NoProfile", "-File", "scripts/install.ps1",
               "-InstallDir", str(tmp_path), "-Port", port, "-NoRegister", "-NoWatchdog"]
        option = "-Port"
    else:
        bash = "bash"
        if sys.platform == "win32":
            bash = r"C:\Program Files\Git\bin\bash.exe"
            if not Path(bash).exists():
                pytest.skip("Git Bash unavailable")
        cmd = [bash, "scripts/install.sh", "--dir", tmp_path.as_posix(), "--port", port,
               "--repo", str(tmp_path / "unused"),
               "--no-register", "--no-service"]
        option = "--port"
    (tmp_path / "scripts").mkdir()
    helper = ROOT / "scripts/install_port.py"
    shutil.copy(helper, tmp_path / "scripts")
    result = subprocess.run(cmd, cwd=ROOT, capture_output=True, timeout=35)
    output = result.stdout + result.stderr
    assert result.returncode != 0 and port.encode() in output
    other = "51828" if port == "51827" else "51827"
    assert (option + " " + other).encode() in output
    assert ("-NoRegister" if shell == "powershell" else "--no-register").encode() in output
    assert "安裝完成".encode() not in output
    assert not (tmp_path / ".venv").exists()
    assert not (tmp_path / ".env").exists()

    # The installer must leave the listener running even on failure.
    assert subprocess.run([sys.executable, str(helper), "health", port, "a" * 40]).returncode == 0


def test_port_precedence(isolated_runtime, monkeypatch):
    monkeypatch.delenv("PORT", raising=False)
    fixture = isolated_runtime / "port.ini"
    assert choose_port("", configured_port(fixture)) == 5000
    assert choose_port("51827", None) == 51827
    fixture.write_text('PORT = "51992" # local', encoding="utf-8")
    saved = configured_port(fixture)
    assert choose_port("", saved) == choose_port("51992", saved) == 51992
    with pytest.raises(ValueError, match="unchanged"):
        choose_port("51827", saved)


@pytest.mark.parametrize("value", ["0", "-1", "65536", "abc"])
def test_invalid_port(value):
    with pytest.raises(ValueError):
        choose_port(value, None)


def test_node_engine_boundaries():
    versions = ["20.19.0", "22.22.1", "22.22.2", "23.1.0", "24.14.9", "24.15.0", "25.0.0", "26.0.0"]
    expected = ["22.22.2", "24.15.0", "26.0.0"]
    if sys.platform == "win32":
        source = (ROOT / "scripts/install.ps1").read_text(encoding="utf-8-sig")
        function = source[source.index("function Test-NodeVersion"):source.index("function Get-Prerequisites")]
        cmd = ["powershell", "-NoProfile", "-Command", function +
               "foreach ($v in ('" + "','".join(versions) + "')) { if (Test-NodeVersion $v) { $v } }"]
    else:
        source = (ROOT / "scripts/install.sh").read_text(encoding="utf-8")
        function = source[source.index("node_ok()"):source.index("node_ok ||")]
        cmd = ["bash", "-c", function + 'node() { echo "v$v"; }; for v in "$@"; do '
               'if node_ok; then echo "$v"; fi; done', "test", *versions]
    assert subprocess.check_output(cmd, text=True).split() == expected


def test_completion_requires_verified_start_and_respects_registration_choice():
    ps = (ROOT / "scripts/install.ps1").read_text(encoding="utf-8-sig")
    sh = (ROOT / "scripts/install.sh").read_text(encoding="utf-8")
    assert "if ($serviceUp) {\n        Write-Host '安裝完成。'" in ps
    assert 'if [ "$SERVICE_UP" -eq 1 ]; then\n    echo "安裝完成。"' in sh
    assert ps.index('throw "啟動驗證失敗') < ps.index("安裝完成。")
    assert "exit 1" in sh.split("90 秒內", 1)[1].split("安裝完成。", 1)[0]
    assert ps.index("if ($NoRegister) { return }") < ps.index("下一步：開一個新的 agent")
    assert sh.index('if [ "$NO_REGISTER" -eq 1 ]; then exit 0; fi') < sh.index("下一步：開一個新的 agent")


@pytest.mark.parametrize(("source", "inherited", "expected"), [
    ("", None, 5000),
    ("", "51994", 51994),
    ("PORT=51992\nPORT=51993", None, 51993),
    ("export PORT=51993", None, 51993),
    ("PORT=51993", "51994", 51994),
])
def test_watchdog_matches_settings(source, inherited, expected, isolated_runtime, monkeypatch):
    from app.config import Settings

    fixture = isolated_runtime / "ports.ini"
    fixture.write_text(source, encoding="utf-8")
    monkeypatch.delenv("PORT", raising=False)
    if inherited:
        monkeypatch.setenv("PORT", inherited)
    monkeypatch.setitem(Settings.model_config, "env_file", fixture)
    assert Settings().PORT == expected
    assert configured_port(fixture) == expected
    script = (ROOT / "scripts/watchdog.ps1").read_text(encoding="utf-8")
    assert "$env:PORT =" not in script
    if sys.platform == "win32":
        function = script[script.index("function Get-ServicePort"):script.index("function Get-ServiceHost")]
        url = next(line for line in script.splitlines() if line.startswith("$healthUrl ="))
        command = (function + '\n$pythonExe = $env:TEST_PYTHON\n$portTool = $env:TEST_TOOL\n'
                   '$port = Get-ServicePort $env:TEST_CONFIG\n' + url + '\nWrite-Output $healthUrl')
        env = dict(os.environ, TEST_PYTHON=sys.executable, TEST_CONFIG=str(fixture),
                   TEST_TOOL=str(ROOT / "scripts/install_port.py"))
        result = subprocess.check_output(["powershell", "-NoProfile", "-Command", command],
                                         env=env, text=True, timeout=20)
        assert result.strip() == f"http://127.0.0.1:{expected}/health"


def test_invalid_saved_port_stops_without_fallback(isolated_runtime, monkeypatch):
    monkeypatch.delenv("PORT", raising=False)
    fixture = isolated_runtime / "ports.ini"
    fixture.write_text("PORT=invalid", encoding="utf-8")
    result = subprocess.run([sys.executable, str(ROOT / "scripts/install_port.py"), "resolve",
                             str(fixture)], capture_output=True, text=True, timeout=15)
    assert result.returncode != 0 and not result.stdout
    assert "Cannot determine PORT" in result.stderr
    assert fixture.read_text(encoding="utf-8") == "PORT=invalid"


def test_shell_uses_resolved_port_and_quotes_service_paths():
    script = (ROOT / "scripts/install.sh").read_text(encoding="utf-8")
    assert 'ExecStart="$VENV_PYTHON" -B "$INSTALL_DIR/run.py"' in script
    assert 'health "$SERVICE_PORT" "$EXPECTED_COMMIT"' in script
    assert '127.0.0.1:$SERVICE_PORT/health' in script
    assert 'UnsetEnvironment=PORT' not in script
