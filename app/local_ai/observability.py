"""Structured observability, redaction, and role status lights for Local AI Runtime (LAR).

Never logs prompts, user notes, API keys, or full process command lines.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Deque, Dict, List

from app import ai_status
from app.local_ai.config import runtime_config, sidecar_dir

logger = logging.getLogger("omnikeep.local_ai.obs")

MAX_LOG_BYTES = 5 * 1024 * 1024
MAX_MEMORY_EVENTS = 200

# Status light taxonomy (color always paired with Traditional Chinese text):
# green | blue | yellow | orange | red | gray
VALID_LIGHTS = ("green", "blue", "yellow", "orange", "red", "gray")


@dataclass(frozen=True)
class RoleLight:
    role: str
    color: str
    text: str
    reason: str = ""
    updated_at: float = 0.0

    def as_dict(self) -> Dict[str, Any]:
        return {
            "role": self.role,
            "color": self.color,
            "text": self.text,
            "reason": self.reason,
            "updated_at": self.updated_at,
        }


_lock = threading.RLock()
_events: Deque[Dict[str, Any]] = deque(maxlen=MAX_MEMORY_EVENTS)
_lights: Dict[str, RoleLight] = {}


def _scrub_value(value: Any) -> Any:
    if isinstance(value, str):
        return ai_status.redact(value)
    if isinstance(value, dict):
        out: Dict[str, Any] = {}
        for k, v in value.items():
            kl = str(k).lower()
            if any(bad in kl for bad in ("key", "secret", "token", "auth", "prompt", "cmdline", "command")):
                continue
            out[str(k)] = _scrub_value(v)
        return out
    if isinstance(value, (list, tuple)):
        return [_scrub_value(item) for item in value[:30]]
    return value


def record_event(kind: str, reason: str, **fields: Any) -> Dict[str, Any]:
    """Record a redacted decision / state transition event."""
    entry = {
        "ts": round(time.time(), 3),
        "kind": str(kind),
        "reason": ai_status.redact(reason),
        "data": _scrub_value(fields),
    }
    with _lock:
        _events.append(entry)
    cfg = runtime_config()
    if cfg.state_store != "memory":
        _append_jsonl(entry)
    return entry


def _append_jsonl(entry: Dict[str, Any]) -> None:
    try:
        log_path = sidecar_dir() / "events.jsonl"
        if log_path.exists() and log_path.stat().st_size > MAX_LOG_BYTES:
            prev = log_path.with_suffix(".jsonl.prev")
            log_path.replace(prev)
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError as exc:
        logger.debug("[local_ai] event log write failed: %s", exc)


def recent_events(limit: int = 50) -> List[Dict[str, Any]]:
    with _lock:
        items = list(_events)
    return items[-max(1, min(limit, MAX_MEMORY_EVENTS)):]


def set_role_light(role: str, color: str, text: str, reason: str = "") -> RoleLight:
    safe_color = color if color in VALID_LIGHTS else "gray"
    light = RoleLight(
        role=role,
        color=safe_color,
        text=ai_status.redact(text),
        reason=ai_status.redact(reason),
        updated_at=time.time(),
    )
    with _lock:
        _lights[role] = light
    return light


def get_lights() -> Dict[str, Dict[str, Any]]:
    with _lock:
        return {role: light.as_dict() for role, light in _lights.items()}


def reset_observability() -> None:
    with _lock:
        _events.clear()
        _lights.clear()
