"""Shared installer checks, before dependencies or startup tasks are installed."""
import http.client
import json
from pathlib import Path
import re
import socket
import sys


def configured_port(lines: list[str]) -> int:
    port = 5000
    for line in lines:
        if re.match(r"^\s*(?:export\s+)?PORT\s*=", line):
            match = re.fullmatch(r"""\s*PORT\s*=\s*["']?(\d{1,5})["']?\s*(?:#.*)?""", line)
            if not match:
                raise ValueError("Invalid PORT setting")
            port = int(match[1])
    return port


def choose_port(request: str, existing: int | None) -> int:
    port = int(request) if request else (5000 if existing is None else existing)
    if not 1 <= port <= 65535:
        raise ValueError("Port must be 1-65535")
    if existing is not None and port != existing:
        raise ValueError(f"Existing PORT={existing}. Settings unchanged. Use the original port.")
    return port


def healthy(port: int, commit: str) -> bool:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        connection.request("GET", "/health")
        response = connection.getresponse()
        if response.status != 200:
            return False
        data = json.loads(response.read(16384))
        return (isinstance(data, dict) and data.get("service") == "OmniKeep"
                and data.get("status") == "healthy" and data.get("commit") == commit)
    except (OSError, http.client.HTTPException, ValueError):
        return False
    finally:
        connection.close()


def main() -> int:
    action, *args = sys.argv[1:]
    if action == "health":
        return int(not healthy(int(args[0]), args[1]))
    env = Path(__file__).resolve().parents[1] / ".env"
    existing = configured_port(env.read_text(encoding="utf-8-sig").splitlines()) if env.exists() else None
    port = choose_port(args[0] if args else "", existing)
    if action == "check":
        with socket.socket() as probe:
            if sys.platform == "win32":
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            try:
                probe.bind(("127.0.0.1", port))
            except OSError:
                print(port)
                return 2
    print(port)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError) as exc:
        raise SystemExit(str(exc)) from None
