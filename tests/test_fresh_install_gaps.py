"""The gaps a fresh Windows install ran into (2026-12-08 review, L1 to L4).

L1  winget without --source fails when the msstore source cannot be reached.
L2  No agent on the computer made install.ps1 / install.sh end as a failed command.
L3  A keyless service that answers 401 to the model list alone was reported as a wrong key.
L4  "not set up yet" came with the hint of a failed connection.
"""
import asyncio
import importlib.util
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import openai
import pytest

from app import connection_checks

ROOT = Path(__file__).resolve().parents[1]
INSTALL_PS1 = ROOT / "scripts" / "install.ps1"
INSTALL_SH = ROOT / "scripts" / "install.sh"

_spec = importlib.util.spec_from_file_location("register_agents_gaps", ROOT / "scripts" / "register_agents.py")
assert _spec is not None and _spec.loader is not None
register_agents = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = register_agents  # dataclasses look the module up while building Context
_spec.loader.exec_module(register_agents)


# ── L1: every winget install names its source ───────────────────

def _texts_that_tell_people_what_to_run() -> list[Path]:
    # What a person or an agent reads and copies. docs/reports and docs/proposals are records
    # of what was run at the time and are left as they were.
    paths = [ROOT / "README.md", *sorted((ROOT / "docs").glob("*.md"))]
    paths += sorted((ROOT / "skills").rglob("*.md"))
    paths += sorted((ROOT / "app").rglob("*.py"))
    return paths


@pytest.mark.parametrize("path", _texts_that_tell_people_what_to_run(), ids=lambda p: p.relative_to(ROOT).as_posix())
def test_winget_commands_shown_to_people_name_a_source(path):
    for command in re.findall(r"winget install[^\n`\"']*", path.read_text(encoding="utf-8")):
        assert "--source" in command, f"{path.name}: {command!r} fails where msstore cannot be reached"


def _ps_function(name: str) -> str:
    """The text of one function in install.ps1, from its `function` line to the closing brace."""
    lines = INSTALL_PS1.read_text(encoding="utf-8-sig").splitlines()
    start = next(i for i, line in enumerate(lines) if line.lstrip().startswith(f"function {name}("))
    indent = lines[start][: len(lines[start]) - len(lines[start].lstrip())]
    end = next(i for i in range(start + 1, len(lines)) if lines[i] == indent + "}")
    return "\n".join(lines[start:end + 1])


def test_install_ps1_builds_every_winget_command_in_one_place():
    script = INSTALL_PS1.read_text(encoding="utf-8-sig")
    assert "'--source', 'winget'" in _ps_function("Get-WingetArgs")
    # No second, hand-written argument list or command line that could miss the source.
    assert script.count("'install', '--id'") == 1
    assert "winget install --id" not in script
    assert script.count("Invoke-Native 'winget' (Get-WingetArgs ") == 3


# Windows PowerShell 5.1 and PowerShell 7, whichever is here: people run install.ps1 in either,
# and the Linux CI image has pwsh. With neither, pytest skips the tests that take `shell`.
POWERSHELLS = [name for name in (["powershell"] if sys.platform == "win32" else []) + ["pwsh"]
               if shutil.which(name)]


def _ps_settings() -> str:
    """install.ps1's own settings: from Set-StrictMode to the blank line after them."""
    lines = INSTALL_PS1.read_text(encoding="utf-8-sig").splitlines()
    start = lines.index("Set-StrictMode -Version Latest")
    return "\n".join(lines[start:lines.index("", start)])


def _ps_quote(value: object) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _run_powershell(shell: str, isolated_runtime: Path, body: str) -> subprocess.CompletedProcess:
    script = isolated_runtime / "case.ps1"
    # With a BOM, as install.ps1 has: Windows PowerShell 5.1 reads Chinese text only then.
    # The first line is what a PowerShell 7 profile may hold when the one-line install runs.
    script.write_text("$PSNativeCommandUseErrorActionPreference = $true\n"
                      "[Console]::OutputEncoding = [Text.Encoding]::UTF8\n"
                      + _ps_settings() + "\n" + body, encoding="utf-8-sig")
    return subprocess.run([shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
                          capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=120, check=False)


@pytest.mark.parametrize("shell", POWERSHELLS)
def test_install_ps1_winget_arguments_as_powershell_builds_them(shell, isolated_runtime):
    result = _run_powershell(shell, isolated_runtime, _ps_function("Get-WingetArgs") + """
'winget ' + ((Get-WingetArgs 'Git.Git') -join ' ')
""")
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == (
        "winget install --id Git.Git -e --source winget --accept-source-agreements --accept-package-agreements")


# ── L2: no agent on this computer is not a failed install ───────

def test_register_agents_has_its_own_exit_code_for_no_agent(isolated_runtime, monkeypatch, capsys):
    home = isolated_runtime / "home"
    home.mkdir()
    monkeypatch.setattr(register_agents, "detect_agents", lambda ctx: [])
    code = register_agents.main(["--home", str(home), "--dry-run"])
    assert code == register_agents.EXIT_NO_AGENTS == 3
    assert "沒有偵測到" in capsys.readouterr().out
    # A real failure keeps 1 and a bad argument 2: the install scripts tell the three apart.
    assert register_agents.main(["--home", str(home), "--agents", "cursor", "--dry-run"]) == 2


@pytest.mark.parametrize("shell", POWERSHELLS)
def test_install_ps1_goes_on_when_no_agent_was_found(shell, isolated_runtime):
    exit_with = isolated_runtime / "exit_with.py"
    exit_with.write_text("import sys\nsys.exit(int(sys.argv[1]))\n", encoding="utf-8")
    # The script's own Invoke-Action and Invoke-Register, run the way the install runs them.
    # The exit code is read where the install ends: what the caller of a one-line install sees.
    result = _run_powershell(shell, isolated_runtime, f"""
$DryRun = $false
$python = {_ps_quote(sys.executable)}
$exitWith = {_ps_quote(exit_with)}
$RegisterResult = @{{ NoAgent = $false }}
function Write-Note([string]$message) {{ }}
""" + _ps_function("Invoke-Action") + "\n" + _ps_function("Invoke-Register") + """
try { Invoke-Register $python @($exitWith, '1'); 'failure=ignored' } catch { 'failure=thrown' }
Invoke-Action 'register' { Invoke-Register $python @($exitWith, '0') }
"registered: noagent=$($RegisterResult.NoAgent) exit=$LASTEXITCODE"
Invoke-Action 'register' { Invoke-Register $python @($exitWith, '3') }
"none: noagent=$($RegisterResult.NoAgent) exit=$LASTEXITCODE"
""")
    assert result.stdout.splitlines() == [
        "failure=thrown",
        "registered: noagent=False exit=0",
        "none: noagent=True exit=0",
    ], result.stderr
    assert result.returncode == 0


def test_install_ps1_says_what_to_do_without_an_agent():
    script = INSTALL_PS1.read_text(encoding="utf-8-sig")
    # Both the real run and the dry run go through the function that knows exit 3.
    calls = [line.strip() for line in script.splitlines() if "$registerScript," in line]
    assert len(calls) == 2 and all(call.startswith("Invoke-Register $") for call in calls), calls
    done = script[script.index("Write-Host '安裝完成。'"):]
    assert "if ($RegisterResult.NoAgent)" in done and "網頁照常可以用" in done


@pytest.mark.skipif(sys.platform != "win32", reason="install.ps1 builds a Windows path")
@pytest.mark.parametrize("shell", POWERSHELLS)
def test_install_ps1_prints_a_command_that_powershell_runs(shell, isolated_runtime):
    install_dir = isolated_runtime / "Omni Keep"  # a space, as in C:\Users\First Last
    (install_dir / "scripts").mkdir(parents=True)
    (install_dir / "scripts" / "register_agents.py").write_text("print('registered')\n", encoding="utf-8")
    [line] = [line.strip() for line in INSTALL_PS1.read_text(encoding="utf-8-sig").splitlines()
              if "之後裝了 agent" in line]
    printed = _run_powershell(shell, isolated_runtime, f"""
$VenvPython = {_ps_quote(sys.executable)}
$InstallDir = {_ps_quote(install_dir)}
{line}
""")
    assert printed.returncode == 0, printed.stderr
    command = printed.stdout.strip().partition("：")[2]
    # Pasted into the PowerShell window the install ran in.
    ran = subprocess.run([shell, "-NoProfile", "-Command", command],
                         capture_output=True, text=True, encoding="utf-8", errors="replace",
                         timeout=120, check=False)
    assert (ran.returncode, ran.stdout.strip()) == (0, "registered"), (command, ran.stderr)


def _sh_function(name: str) -> str:
    lines = INSTALL_SH.read_text(encoding="utf-8").splitlines()
    start = lines.index(f"{name}() {{")
    end = next(i for i in range(start + 1, len(lines)) if lines[i] == "}")
    return "\n".join(lines[start:end + 1])


@pytest.mark.skipif(sys.platform == "win32", reason="bash on Windows may be WSL; CI runs this on Linux")
def test_install_sh_goes_on_when_no_agent_was_found(isolated_runtime):
    script = isolated_runtime / "case.sh"
    script.write_text("""set -euo pipefail
REGISTER=register.py; INSTALL_DIR=/opt/omnikeep; VENV_PYTHON=python; NO_AGENT_FOUND=0
REGISTER_ARGS=()
fake() { return "$FAKE"; }
""" + _sh_function("run_register") + """
FAKE=3; run_register fake; echo "noagent=$NO_AGENT_FOUND"
NO_AGENT_FOUND=0; FAKE=0; run_register fake --dry-run; echo "registered-noagent=$NO_AGENT_FOUND"
FAKE=1; ( run_register fake ) || echo "failure=$?"
""", encoding="utf-8", newline="\n")
    result = subprocess.run(["bash", str(script)], capture_output=True, text=True, timeout=60, check=False)
    assert result.stdout.split() == ["noagent=1", "registered-noagent=0", "failure=1"], result.stderr
    assert result.returncode == 0


def test_install_sh_says_what_to_do_without_an_agent():
    script = INSTALL_SH.read_text(encoding="utf-8")
    assert script.count("run_register \"$") == 2  # the real run and the dry run
    done = script[script.index('echo "安裝完成。"'):]
    assert '[ "$NO_AGENT_FOUND" -eq 1 ]' in done and "網頁照常可以用" in done


# ── L3: a 401 on the model list alone does not fail a keyless service ──

def _status_error(cls, status: int, message: str, path: str = "/v1/models"):
    request = httpx.Request("GET", "https://keyless.test" + path)
    return cls(message, response=httpx.Response(status, request=request), body=None)


class _ListDenied:
    """The model list answers 401; chat answers as `chat_error` says (None: a good reply)."""
    chat_error: Exception | None = None
    chat_calls = 0

    def __init__(self, *, base_url, timeout, max_retries, **auth):
        self.base_url = base_url
        self.models = SimpleNamespace(list=self._list)
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _list(self):
        raise _status_error(openai.AuthenticationError, 401, "Error code: 401 - Invalid token")

    async def _create(self, **kwargs):
        type(self).chat_calls += 1
        if error := type(self).chat_error:
            raise error
        reply = '{"回覆": "連線成功", "數字": 42}'
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=reply))])

    async def close(self):
        pass


@pytest.fixture
def list_denied(monkeypatch):
    _ListDenied.chat_error, _ListDenied.chat_calls = None, 0
    monkeypatch.setattr(connection_checks, "AsyncOpenAI", _ListDenied)
    return _ListDenied


def test_keyless_service_that_refuses_only_the_model_list_passes(list_denied):
    from app import outbound
    source = outbound.Source("測試", draft="https://keyless.test/v1")
    result = asyncio.run(outbound.run(source, connection_checks.check_chat, source.draft, "", "some-model"))
    assert result["ok"] is True and "連線成功" in result["message"]
    assert result["models"] == [] and list_denied.chat_calls == 1
    assert "金鑰" not in result["message"]


def test_a_key_that_is_really_wrong_still_fails_on_the_chat_request(list_denied):
    list_denied.chat_error = _status_error(openai.AuthenticationError, 401,
                                           "Error code: 401 - Incorrect API key provided", "/v1/chat/completions")
    from app import outbound
    source = outbound.Source("測試", draft="https://keyless.test/v1")
    result = asyncio.run(outbound.run(source, connection_checks.check_chat, source.draft, "sk-wrong-key-123", "some-model"))
    assert result["ok"] is False and result["status"] == 401
    assert "金鑰錯誤" in result["hint"] and "sk-wrong-key-123" not in str(result)
    assert list_denied.chat_calls == 1


# ── L4: "not set up yet" is not a failed connection ─────────────

@pytest.mark.parametrize("service, field, expected", [
    ("telegram", "TELEGRAM_BOT_TOKEN", "還沒有設定機器人權杖"),
    ("line", "LINE_CHANNEL_ACCESS_TOKEN", "還沒有設定 Channel Access Token"),
    ("github", "GITHUB_TOKEN", "還沒有設定 GitHub Token"),
    ("gemini", "GEMINI_API_KEYS", "還沒有設定 Gemini API 金鑰"),
])
def test_a_credential_that_is_not_set_is_not_explained_as_a_failed_connection(service, field, expected):
    result = asyncio.run(connection_checks.run_check(service, {field: ""}))
    assert result["ok"] is False and result["status"] is None
    assert result["message"] == expected
    assert result["hint"] == expected and "連不上" not in result["hint"]


def test_a_request_that_could_not_connect_keeps_the_connection_hint():
    result = connection_checks._fail(None, "ConnectError: [Errno 111] Connection refused")
    assert "連不上服務商" in result["hint"]
