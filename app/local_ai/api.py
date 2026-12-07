"""FastAPI router for Local AI Runtime observability, rediscovery, overrides, and FG intent signals."""
from __future__ import annotations

import asyncio
from typing import Any, Dict

from fastapi import APIRouter
from pydantic import BaseModel

from app.local_ai.capabilities import CapabilityLedger
from app.local_ai.canary import active_vector_space, is_writes_frozen
from app.local_ai.config import INSTANCE_NONCE, runtime_config
from app.local_ai.managed_connections import list_tombstones
from app.local_ai.observability import get_lights, recent_events
from app.local_ai.quota import QuotaLedger
from app.local_ai.resources import probe_hardware
from app.local_ai.slot_gate import CrossProcessSlotGate

router = APIRouter(prefix="/api/local-ai", tags=["Local AI Runtime"])


class OverrideBody(BaseModel):
    endpoint_id: str
    model_key: str
    model_fp: str
    name: str
    value: Any


class IntentBody(BaseModel):
    lane_key: str = "local_chat"
    state: str = "HOLD"
    ttl_s: float = 45.0


@router.get("/status")
async def get_local_ai_status() -> Dict[str, Any]:
    cfg = runtime_config()
    hw = await asyncio.to_thread(probe_hardware)
    gate = CrossProcessSlotGate()
    quota = QuotaLedger()
    fg_active, inflight, frozen, space, q_snap = await asyncio.to_thread(
        lambda: (
            gate.is_fg_active("local_chat"),
            gate.active_inflight_count("local_chat"),
            is_writes_frozen(),
            active_vector_space(),
            quota.status_snapshot(),
        )
    )
    return {
        "enabled": cfg.enabled,
        "shadow_mode": cfg.shadow_mode,
        "testing": cfg.testing,
        "lights": get_lights(),
        "hardware": {
            "total_vram_mb": hw.total_vram_mb,
            "free_vram_mb": hw.free_vram_mb,
            "total_ram_mb": hw.total_ram_mb,
            "free_ram_mb": hw.free_ram_mb,
            "physical_cores": hw.physical_cores,
            "source": hw.source,
        },
        "embedding": {
            "writes_frozen": frozen,
            "active_space": space,
        },
        "fg_active": fg_active,
        "inflight": inflight,
        "quota": q_snap,
    }


@router.post("/rediscover")
async def rediscover_local_engines() -> Dict[str, Any]:
    cfg = runtime_config()
    if not cfg.enabled or not cfg.discovery_enabled:
        return {"ok": True, "discovered": [], "reason": "自動發現已停用或處於測試隔離模式"}
    from app.local_ai.managed_connections import bootstrap_local_runtime

    return await bootstrap_local_runtime(trigger="api_rediscover")


@router.post("/overrides")
async def set_capability_override(body: OverrideBody) -> Dict[str, Any]:
    ledger = CapabilityLedger()
    fact = await asyncio.to_thread(
        ledger.record,
        body.endpoint_id,
        body.model_key,
        body.model_fp,
        body.name,
        body.value,
        source="user_override",
        confidence=1.0,
    )
    return {"ok": True, "fact": {"name": fact.name, "value": fact.value, "source": fact.source}}


@router.post("/intent")
async def signal_foreground_intent(body: IntentBody) -> Dict[str, Any]:
    """Frontend Ask Brain panel calls this on open/focus to trigger HOLD and yield background units."""
    gate = CrossProcessSlotGate()
    lease_id = await asyncio.to_thread(gate.signal_fg_intent, body.lane_key, state=body.state, ttl_s=body.ttl_s)
    return {"ok": True, "lease_id": lease_id, "lane_key": body.lane_key}


@router.get("/diagnostics/export")
async def export_diagnostics() -> Dict[str, Any]:
    """Redacted diagnostic export (zero prompts, keys, or command lines)."""
    cfg = runtime_config()
    tomb_cnt, q_snap = await asyncio.to_thread(lambda: (len(list_tombstones()), QuotaLedger().status_snapshot()))
    return {
        "instance_nonce_prefix": INSTANCE_NONCE[:8],
        "config": {
            "enabled": cfg.enabled,
            "shadow_mode": cfg.shadow_mode,
            "testing": cfg.testing,
        },
        "lights": get_lights(),
        "tombstone_count": tomb_cnt,
        "recent_events": recent_events(50),
        "quota": q_snap,
    }
