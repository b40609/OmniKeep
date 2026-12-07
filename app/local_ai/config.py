"""Runtime configuration, global kill switch, and strict test isolation for Local AI Runtime (LAR)."""
from __future__ import annotations

import os
import secrets
from dataclasses import dataclass
from pathlib import Path

from app.config import settings

# Per-process random 128-bit nonce emitted on every FastAPI response as X-OmniKeep-Instance
# so loopback engine discovery never probes or adopts ourselves or a Vite dev proxy.
INSTANCE_NONCE: str = secrets.token_hex(16)
INSTANCE_HEADER: str = "X-OmniKeep-Instance"


class ProbeDisabledInTests(RuntimeError):
    """Raised whenever real loopback probing or hardware inspection is attempted under OMNIKEEP_TESTING=1."""


@dataclass(frozen=True)
class RuntimeConfig:
    enabled: bool
    testing: bool
    discovery_enabled: bool
    hardware_probe: str  # "real" | "fake"
    state_store: str  # "kv+sidecar" | "memory"
    pollers_enabled: bool
    workers: str  # "subprocess" | "inprocess_fake"
    shadow_mode: bool

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "RuntimeConfig":
        src = os.environ if env is None else env
        raw_switch = (src.get("OMNIKEEP_LOCAL_AI") or "").strip().lower()
        enabled = raw_switch not in ("off", "0", "false", "no", "disabled")
        shadow = raw_switch == "shadow"
        testing = (src.get("OMNIKEEP_TESTING") or "").strip() == "1"
        if not enabled:
            return cls(
                enabled=False,
                testing=testing,
                discovery_enabled=False,
                hardware_probe="fake" if testing else "off",
                state_store="memory" if testing else "kv+sidecar",
                pollers_enabled=False,
                workers="inprocess_fake" if testing else "off",
                shadow_mode=False,
            )
        if testing:
            return cls(
                enabled=True,
                testing=True,
                discovery_enabled=False,
                hardware_probe="fake",
                state_store="memory",
                pollers_enabled=False,
                workers="inprocess_fake",
                shadow_mode=shadow,
            )
        return cls(
            enabled=True,
            testing=False,
            discovery_enabled=True,
            hardware_probe="real",
            state_store="kv+sidecar",
            pollers_enabled=True,
            workers="subprocess",
            shadow_mode=shadow,
        )


def runtime_config() -> RuntimeConfig:
    """Read current runtime configuration from environment (respects monkeypatch in tests)."""
    return RuntimeConfig.from_env()


def is_enabled() -> bool:
    """True unless OMNIKEEP_LOCAL_AI=off."""
    return runtime_config().enabled


def is_testing() -> bool:
    return runtime_config().testing


def sidecar_dir() -> Path:
    """Directory for disposable sidecar cache, event logs, and canary anchors."""
    db_path = Path(settings.DATABASE_PATH)
    base = db_path.parent / "local_ai"
    base.mkdir(parents=True, exist_ok=True)
    return base
