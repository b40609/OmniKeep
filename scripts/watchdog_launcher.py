"""Run scripts/watchdog.ps1 with no window; the "OmniKeep Watchdog" task starts this with pythonw.exe.

Task Scheduler gives powershell.exe a console even with -WindowStyle Hidden, so a window would
flash every minute. pythonw.exe has no console, and CREATE_NO_WINDOW keeps PowerShell's hidden.

This replaces watchdog-hidden.vbs (wscript): on a Windows without VBScript, an optional feature
Microsoft plans to switch off by default, that task failed every minute and the service never
started (Windows Sandbox, 2026-12-08). The exit code is the watchdog's, as the task's last result.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def build_command(system_root: str, script_dir: Path) -> list[str]:
    """The same PowerShell command line watchdog-hidden.vbs ran."""
    powershell = Path(system_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    return [
        str(powershell), "-NoLogo", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden",
        "-ExecutionPolicy", "RemoteSigned", "-File", str(script_dir / "watchdog.ps1"),
    ]


def main() -> int:
    if sys.platform != "win32":
        print("watchdog_launcher.py is for Windows; Linux and macOS use systemd or launchd (install.sh).")
        return 2
    command = build_command(os.environ.get("SystemRoot") or r"C:\Windows", Path(__file__).resolve().parent)
    return subprocess.run(command, check=False, creationflags=subprocess.CREATE_NO_WINDOW).returncode


if __name__ == "__main__":
    raise SystemExit(main())
