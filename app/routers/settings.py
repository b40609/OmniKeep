"""Settings page API: read, save, test and import settings without touching .env.

Credentials are write-only: responses carry "configured" and the last four
characters, never the value. Every route sits behind the API key gate.
"""
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, StrictBool

from app import ai_status, app_settings, services, vapid
from app.connection_checks import CHECKS, run_check

router = APIRouter(prefix="/api/settings", tags=["Settings"])


class SettingsUpdate(BaseModel):
    values: Dict[str, Any] = Field(default_factory=dict)
    cloud_consent: StrictBool = False
    reset: List[str] = Field(default_factory=list)


class CheckRequest(BaseModel):
    values: Dict[str, Any] = Field(default_factory=dict)
    cloud_consent: StrictBool = False


async def _after_change(changed: List[str]) -> None:
    if "TELEGRAM_BOT_TOKEN" in changed:
        await services.restart_telegram()


@router.get("")
async def read_settings():
    # Pick up values saved by another process (a separately run bot, the MCP server).
    await _after_change(app_settings.apply_overrides())
    return app_settings.describe()


@router.put("")
async def update_settings(body: SettingsUpdate):
    try:
        changed = app_settings.save(body.values, body.reset, cloud_consent=body.cloud_consent)
    except app_settings.SettingsError as exc:
        first = next(iter(exc.errors.values()), "設定有誤")
        return JSONResponse(status_code=400, content={"detail": first, "errors": exc.errors})
    await _after_change(changed)
    return {**app_settings.describe(), "changed": changed}


@router.post("/import-env")
async def import_env_values():
    imported = app_settings.import_env()
    return {**app_settings.describe(), "imported": imported}


@router.get("/audit")
async def settings_audit(limit: int = Query(50, ge=1, le=200), before: Optional[int] = Query(None, ge=1)):
    """Which setting changed, how and when; values are never recorded."""
    return app_settings.audit_log(limit, before)


@router.post("/push/regenerate")
async def regenerate_push_keys():
    """New Web Push key pair; every device has to switch push on again."""
    removed = vapid.regenerate()
    return {**app_settings.describe(), "removed_subscriptions": removed}


@router.post("/check/{service}")
async def check_connection(service: str, body: CheckRequest):
    if service not in CHECKS:
        raise HTTPException(404, "Unknown service")
    from app import outbound
    from app.config import settings
    key = "llm" if service == "embeddings" else service
    if key == "gemini":
        url = outbound.GEMINI
        previous = url if (settings.gemini_keys and outbound.is_pinned("gemini", url)) else None
        try:
            outbound.confirm(url, body.cloud_consent, previous)
        except ValueError as exc:
            return {"ok": False, "status": None, "message": str(exc), "detail": ""}
        return await outbound.run(outbound.Source("設定測試", draft=url), run_check, service, body.values)
    if key not in outbound.LEGACY:
        return await run_check(service, body.values)
    field = outbound.LEGACY[key]
    old = getattr(settings, field)
    try:
        url = outbound.endpoint(body.values.get(field, old))
        first_key = key == "llm" and body.values.get("OPENAI_API_KEY") and not settings.OPENAI_API_KEY
        outbound.confirm(url, body.cloud_consent, None if first_key else old)
    except ValueError as exc:
        return {"ok": False, "status": None, "message": str(exc), "detail": ""}
    return await outbound.run(outbound.Source("設定測試", draft=url), run_check, service, body.values)


def _needs_setup() -> bool:
    from app.ai_connections import needs_setup
    return needs_setup()


@router.get("/status")
def service_status():  # plain `def`: several blocking reads, run on a worker thread
    from app.ai_connections import undecryptable
    return {
        # Keyed by connection ("c<id>"), plus the older names while no connection replaces them.
        "services": ai_status.snapshot(),
        "needs_setup": _needs_setup(),
        "undecryptable": app_settings.describe()["secret_key"]["undecryptable"] + undecryptable(),
    }
