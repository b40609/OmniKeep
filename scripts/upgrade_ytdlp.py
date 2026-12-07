"""Keep yt-dlp current: YouTube changes often, and an old yt-dlp fails quietly (F9, 2026-11-29).

yt-dlp and its YouTube challenge solver yt-dlp-ejs are released as a pair: each yt-dlp release pins
one yt-dlp-ejs version in its "default" extra, so both are installed at the versions that release
names. Deno (the runtime the solver runs in) is installed separately (winget install DenoLand.Deno).

  python scripts/upgrade_ytdlp.py --check     exit 10 when PyPI has a newer pair, 0 when current
  python scripts/upgrade_ytdlp.py --install   install that pair into this interpreter (exit 0 / 1)

Each run prints one JSON line. scripts/watchdog.ps1 runs --check once a week and, when it exits 10,
stops run.py first (the running service has yt_dlp imported; files swapped under it could mix two
versions), runs --install, and starts the service again.
"""
from __future__ import annotations

import argparse
import importlib.metadata
import json
import re
import subprocess
import sys
import urllib.request
from typing import Optional, Sequence

PYPI_URL = "https://pypi.org/pypi/yt-dlp/json"
UPGRADE_AVAILABLE = 10
EJS_PIN = re.compile(r"^yt-dlp-ejs\s*==\s*([^\s;]+)\s*;.*extra\s*==\s*[\"']default[\"']")


def installed(name: str) -> str:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return ""


def latest_release(timeout: float = 15) -> dict:
    """{"yt-dlp": version, "yt-dlp-ejs": the version that release pins, "" if it names none}."""
    request = urllib.request.Request(PYPI_URL, headers={"Accept": "application/json",
                                                        "User-Agent": "OmniKeep-upgrade-ytdlp"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        info = json.load(response)["info"]
    ejs = ""
    for requirement in info.get("requires_dist") or []:
        found = EJS_PIN.match(requirement)
        if found:
            ejs = found.group(1)
            break
    return {"yt-dlp": info["version"], "yt-dlp-ejs": ejs}


def wanted(latest: dict) -> list[str]:
    """Packages to install: yt-dlp at the latest version, and its pinned solver (or the newest)."""
    pins = [f"yt-dlp=={latest['yt-dlp']}"]
    pins.append(f"yt-dlp-ejs=={latest['yt-dlp-ejs']}" if latest["yt-dlp-ejs"] else "yt-dlp-ejs")
    return pins


def normalize_version(version: str) -> str:
    """Normalize PEP 440 / zero-padded CalVer strings so 2026.12.06 equals 2026.12.6."""
    raw = (version or "").strip()
    if not raw:
        return ""
    try:
        from packaging.version import InvalidVersion, Version
        return str(Version(raw))
    except (ImportError, InvalidVersion):
        return re.sub(r"(^|\.)0+(\d)", r"\1\2", raw)


def outdated(latest: dict, current: dict) -> bool:
    if normalize_version(current["yt-dlp"]) != normalize_version(latest["yt-dlp"]):
        return True
    return bool(latest["yt-dlp-ejs"]) and (
        normalize_version(current["yt-dlp-ejs"]) != normalize_version(latest["yt-dlp-ejs"])
    )


def current_versions() -> dict:
    return {"yt-dlp": installed("yt-dlp"), "yt-dlp-ejs": installed("yt-dlp-ejs")}


def pip_install(packages: list[str], timeout: float = 600) -> subprocess.CompletedProcess:
    command = [sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "--no-input", *packages]
    return subprocess.run(command, capture_output=True, text=True, timeout=timeout)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Keep yt-dlp and its YouTube solver current.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="exit 10 when an upgrade is available")
    mode.add_argument("--install", action="store_true", help="install the latest yt-dlp and its solver")
    args = parser.parse_args(argv)

    before = current_versions()
    try:
        latest = latest_release()
    except (OSError, ValueError, KeyError) as exc:  # offline, PyPI down or odd: try another day
        print(json.dumps({"ok": False, "error": f"PyPI: {type(exc).__name__}: {exc}"[:300], "installed": before}))
        return 1
    result = {"installed": before, "latest": latest, "outdated": outdated(latest, before)}
    if args.check:
        print(json.dumps({"ok": True, **result}))
        return UPGRADE_AVAILABLE if result["outdated"] else 0
    if not result["outdated"]:
        print(json.dumps({"ok": True, **result, "changed": False}))
        return 0
    try:
        done = pip_install(wanted(latest))
    except subprocess.TimeoutExpired:
        print(json.dumps({"ok": False, **result, "error": "pip timed out"}))
        return 1
    after = current_versions()
    ok = done.returncode == 0 and not outdated(latest, after)
    tail = (done.stderr or done.stdout or "").strip().splitlines()[-3:]
    print(json.dumps({"ok": ok, **result, "after": after, "changed": after != before,
                      **({} if ok else {"pip": tail})}))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
