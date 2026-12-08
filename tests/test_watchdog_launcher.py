"""The "OmniKeep Watchdog" task must not need VBScript.

It used to run wscript.exe with scripts/watchdog-hidden.vbs. Windows Sandbox has no VBScript,
and Microsoft plans to stop installing it by default: there the task failed every minute and
OmniKeep never started (fresh-install check, 2026-12-08). The task now runs
.venv/Scripts/pythonw.exe with scripts/watchdog_launcher.py.
"""

import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
LAUNCHER = ROOT / "scripts" / "watchdog_launcher.py"
INSTALL_PS1 = ROOT / "scripts" / "install.ps1"
_spec = importlib.util.spec_from_file_location("watchdog_launcher", LAUNCHER)
watchdog_launcher = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(watchdog_launcher)

POWERSHELL_FLAGS = ["-NoLogo", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden",
                    "-ExecutionPolicy", "RemoteSigned", "-File"]


def test_command_is_the_powershell_line_the_vbs_ran():
    command = watchdog_launcher.build_command(r"C:\Windows", ROOT / "scripts")
    assert Path(command[0]).parts[-4:] == ("System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    assert command[0].startswith("C:\\Windows")
    assert command[1:-1] == POWERSHELL_FLAGS
    assert command[-1] == str(ROOT / "scripts" / "watchdog.ps1")
    assert Path(command[-1]).is_file()


def test_main_hides_powershell_and_hands_back_its_exit_code(monkeypatch):
    calls = []

    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, 3)

    monkeypatch.setattr(watchdog_launcher.sys, "platform", "win32")
    monkeypatch.setattr(watchdog_launcher.subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setattr(watchdog_launcher.subprocess, "run", fake_run)
    monkeypatch.setenv("SystemRoot", r"D:\Win")

    assert watchdog_launcher.main() == 3  # Task Scheduler shows it as the last run result
    [(command, kwargs)] = calls
    assert kwargs == {"check": False, "creationflags": 0x08000000}
    assert command[0].startswith("D:\\Win")
    assert command[-1] == str(ROOT / "scripts" / "watchdog.ps1")


def test_main_does_nothing_outside_windows(monkeypatch, capsys):
    monkeypatch.setattr(watchdog_launcher.sys, "platform", "linux")
    monkeypatch.setattr(watchdog_launcher.subprocess, "run", lambda *a, **k: pytest.fail("ran PowerShell"))
    assert watchdog_launcher.main() == 2
    assert "install.sh" in capsys.readouterr().out


@pytest.mark.skipif(sys.platform != "win32", reason="runs the real powershell.exe")
def test_launcher_runs_a_real_watchdog_ps1_next_to_it(isolated_runtime):
    # A copy next to a stand-in watchdog.ps1, so the real watchdog (and the running service) is never touched.
    scripts = isolated_runtime / "scripts"
    scripts.mkdir()
    shutil.copy2(LAUNCHER, scripts / LAUNCHER.name)
    marker = isolated_runtime / "ran.txt"
    (scripts / "watchdog.ps1").write_text(
        f"Set-Content -LiteralPath '{marker}' -Value 'ran' -Encoding ascii\nexit 7\n", encoding="ascii")

    result = subprocess.run([sys.executable, "-I", str(scripts / LAUNCHER.name)],
                            capture_output=True, text=True, timeout=120, check=False)

    assert result.returncode == 7, result.stdout + result.stderr
    assert marker.read_text(encoding="ascii").strip() == "ran"


def test_install_ps1_registers_the_launcher_not_wscript():
    text = INSTALL_PS1.read_text(encoding="utf-8-sig")
    assert "$VenvPythonw = Join-Path $InstallDir '.venv\\Scripts\\pythonw.exe'" in text
    assert "$LauncherPath = Join-Path $InstallDir 'scripts\\watchdog_launcher.py'" in text
    assert "New-ScheduledTaskAction -Execute $VenvPythonw -Argument \"-I `\"$LauncherPath`\"\"" in text
    assert "wscript.exe" not in text.lower() and "WScript.Shell" not in text
    assert "$VbsContent" not in text  # the .vbs is no longer written


def test_install_ps1_moves_an_old_wscript_task_over_without_force():
    text = INSTALL_PS1.read_text(encoding="utf-8-sig")
    # A task left by an older install of this folder still runs the .vbs; rerunning install.ps1 must
    # replace it, while a task that points at some other folder is still left alone without -Force.
    assert "$LegacyVbsPath = Join-Path $InstallDir 'scripts\\watchdog-hidden.vbs'" in text
    assert "} elseif ($existing -and -not $legacyHere -and -not $Force) {" in text


def test_install_ps1_matches_the_task_path_ignoring_case():
    # $InstallDir keeps the case the user typed (cd omnikeep); String.Contains is case-sensitive, so a
    # rerun from the same folder spelled differently took the old task for another folder's.
    text = INSTALL_PS1.read_text(encoding="utf-8-sig")
    start = text.index("$taskArgs = @($existing.Actions")
    block = text[start:text.index("if ($existing -and $pointsHere)", start)]
    assert ".Contains(" not in block
    for path in ("$LauncherPath", "$LegacyVbsPath"):
        assert f".IndexOf({path}, [StringComparison]::OrdinalIgnoreCase) -ge 0" in block


def test_install_ps1_shows_the_task_result_when_the_service_does_not_come_up():
    text = INSTALL_PS1.read_text(encoding="utf-8-sig")
    start = text.index("90 秒內沒等到")
    assert "Get-ScheduledTaskInfo -TaskName $TaskName" in text[start:]
    assert "LastTaskResult" in text[start:]
