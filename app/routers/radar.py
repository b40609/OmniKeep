from fastapi import APIRouter, HTTPException, BackgroundTasks, Query
from pydantic import BaseModel, HttpUrl
from typing import Annotated, Optional, List, Dict, Any
from app.database import (
    get_all_radar_sources,
    get_radar_source,
    save_radar_source,
    delete_radar_source,
    toggle_radar_source_active,
    get_radar_settings,
    update_radar_settings,
    get_all_topic_weights,
    tune_topic_signal,
    get_latest_radar_digests,
    get_interest_profile_record,
    set_interest_profile
)
from app.radar.scheduler import radar_scheduler
from app.radar.adapters import supported_source_types
from app.radar.recommender import tune_item_signal
from app.radar.scheduler import run_radar_cycle
from app.radar.digest import generate_radar_digest
from app.radar.metrics import compute_radar_metrics

router = APIRouter(prefix="/api/radar", tags=["Radar Intelligence Engine"])

# ── Pydantic Request Models ─────────────────────────────────

class SourceCreateRequest(BaseModel):
    name: str
    source_type: str  # any key of app.radar.adapters.supported_source_types()
    url: str
    tier: Optional[int] = 2
    check_interval_minutes: Optional[int] = 60

class FeedbackRequest(BaseModel):
    item_id: Optional[str] = None
    topic_tag: Optional[str] = None
    action: str  # 'boost' (Tune Up), 'dampen' (Tune Down), 'mute' (Shield), 'reset'

class ManualDigestRequest(BaseModel):
    item_ids: List[str]
    digest_type: Optional[str] = "custom"

class InterestProfileRequest(BaseModel):
    profile: str

class RadarSettingsUpdateRequest(BaseModel):
    enabled: Optional[bool] = None
    interval_minutes: Optional[int] = None
    max_analyze_per_cycle: Optional[int] = None
    notification_mode: Optional[str] = None  # 'silent', 'daily_digest', 'vip_alert'
    daily_digest_hour: Optional[int] = None
    vip_threshold: Optional[float] = None
    auto_digest_push: Optional[bool] = None
    auto_star_push: Optional[bool] = None

class SourceToggleRequest(BaseModel):
    is_active: Optional[bool] = None

# ── User Interest Profile Endpoints (Cruxwire/Brain pattern) ─

@router.get("/profile")
async def get_profile():
    """Retrieve user-written free-text interest profile woven into LLM prompts."""
    rec = get_interest_profile_record()
    return {"success": True, "profile": rec["profile"], "updated_at": rec["updated_at"]}

@router.put("/profile")
async def update_profile(req: InterestProfileRequest):
    """Update user interest profile (max 2000 chars, free-text prompt guidance)."""
    set_interest_profile(req.profile)
    rec = get_interest_profile_record()
    return {"success": True, "profile": rec["profile"], "updated_at": rec["updated_at"]}

# ── Dream Pass (Taste Self-Reflection) Endpoints ─────────────

@router.post("/profile/dreampass/run")
async def trigger_dreampass(days: int = Query(7, ge=1, le=30)):
    """Run a Dream Pass taste self-reflection cycle and return the generated proposal."""
    from app.radar.dreampass import run_dreampass_reflection
    prop = await run_dreampass_reflection(days=days)
    return {"success": True, "proposal": prop}

@router.get("/profile/dreampass/latest")
async def get_latest_dreampass(status: Optional[str] = Query(None)):
    """Retrieve the latest self-reflection proposal."""
    from app.database import get_latest_dreampass_proposal
    prop = get_latest_dreampass_proposal(status=status)
    return {"success": True, "proposal": prop}

@router.post("/profile/dreampass/{proposal_id}/apply")
async def apply_dreampass(proposal_id: int):
    """Approve and apply a Dream Pass reflection proposal into the user interest profile."""
    from app.database import apply_dreampass_proposal, get_interest_profile_record
    ok = apply_dreampass_proposal(proposal_id)
    if not ok:
        raise HTTPException(status_code=400, detail="Proposal not found or not in pending state")
    rec = get_interest_profile_record()
    return {"success": True, "message": "已成功採用自省建議並更新興趣畫像", "profile": rec["profile"]}

@router.post("/profile/dreampass/{proposal_id}/dismiss")
async def dismiss_dreampass(proposal_id: int):
    """Dismiss a Dream Pass reflection proposal."""
    from app.database import dismiss_dreampass_proposal
    ok = dismiss_dreampass_proposal(proposal_id)
    if not ok:
        raise HTTPException(status_code=400, detail="Proposal not found or already handled")
    return {"success": True, "message": "已忽略該自省建議"}

# ── Signal Tuning Feedback Endpoints ────────────────────────

@router.post("/feedback")
async def handle_signal_tuning(req: FeedbackRequest):
    """
    Precision signal tuning (YouTube-style feedback without tacky emojis).
    Supports tuning a single topic tag or all tags of an entire item.
    """
    if req.action not in ["boost", "dampen", "mute", "reset"]:
        raise HTTPException(status_code=400, detail="Action must be 'boost', 'dampen', 'mute', or 'reset'")

    if req.topic_tag:
        res = tune_topic_signal(req.topic_tag, req.action)
        return {"success": True, "result": res}
    elif req.item_id:
        try:
            res = tune_item_signal(req.item_id, req.action)
            return {"success": True, "result": res}
        except ValueError as e:
            raise HTTPException(status_code=404, detail=str(e))
    else:
        raise HTTPException(status_code=400, detail="Either 'topic_tag' or 'item_id' must be provided")

@router.get("/topics")
async def list_topics():
    """List all tracked tech tags and their current weights/mute status."""
    topics = get_all_topic_weights()
    return {"success": True, "topics": topics}

# ── Subscriptions Management ────────────────────────────────

@router.get("/sources")
async def list_sources():
    """List all configured intelligence sources with their learned rhythm and status."""
    sources = get_all_radar_sources()
    return {"success": True, "sources": sources}

@router.post("/sources")
async def create_or_update_source(req: SourceCreateRequest):
    """Add a new tracked source (YouTube channel, GitHub repo/trending, RSS feed,
    Google News keyword, or web-change watch). Accepted types are exactly the
    ones that have a registered adapter, so the whitelist can't drift again."""
    valid_types = supported_source_types()
    if req.source_type.lower() not in valid_types:
        raise HTTPException(status_code=400, detail=f"source_type must be one of {valid_types}")

    source_id = save_radar_source({
        "name": req.name,
        "source_type": req.source_type.lower(),
        "url": req.url,
        "tier": req.tier or 2,
        "check_interval_minutes": req.check_interval_minutes or 60
    })
    return {"success": True, "source_id": source_id}

@router.delete("/sources/{source_id}")
async def remove_source(source_id: str):
    ok = delete_radar_source(source_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Source not found")
    return {"success": True, "message": "Source removed"}

@router.patch("/sources/{source_id}/toggle")
async def toggle_source(source_id: str, req: Optional[SourceToggleRequest] = None):
    is_act = req.is_active if req else None
    src = toggle_radar_source_active(source_id, is_active=is_act)
    if not src:
        raise HTTPException(status_code=404, detail="Source not found")
    return {"success": True, "source": src}

# ── Radar Scheduler & Notification Settings ─────────────────

MAX_INTERVAL_MINUTES = 10080   # one week between scheduled scans
MAX_ANALYZE_PER_CYCLE = 50     # the settings page offers 1 to 10
MAX_VIP_THRESHOLD = 12.5       # upper bound accepted by the settings UI (topic weight 10 x tier-1 1.25; embedding-boosted scores > 12.5 still pass)


def _settings_with_state(saved: Dict[str, Any]) -> Dict[str, Any]:
    # The toggle only takes effect while the scheduler task runs (background services on).
    return {**saved, "scheduler_running": radar_scheduler.is_running}


@router.get("/settings")
async def get_settings():
    return {"success": True, "settings": _settings_with_state(get_radar_settings())}

@router.put("/settings")
async def update_settings(req: RadarSettingsUpdateRequest):
    valid_modes = ["silent", "daily_digest", "vip_alert"]
    if req.notification_mode is not None and req.notification_mode not in valid_modes:
        raise HTTPException(status_code=400, detail=f"notification_mode must be one of {valid_modes}")
    # Range checks: a value outside these is stored as it is and breaks the scheduler later
    # (daily_digest_hour 24 made every digest check raise, so no digest was ever sent).
    # `not low <= x <= high` also refuses NaN.
    if req.interval_minutes is not None and not 0 <= req.interval_minutes <= MAX_INTERVAL_MINUTES:
        raise HTTPException(status_code=400,
                            detail=f"interval_minutes 必須在 0 到 {MAX_INTERVAL_MINUTES} 之間（0 是只手動巡檢）")
    if req.max_analyze_per_cycle is not None and not 1 <= req.max_analyze_per_cycle <= MAX_ANALYZE_PER_CYCLE:
        raise HTTPException(status_code=400,
                            detail=f"max_analyze_per_cycle 必須在 1 到 {MAX_ANALYZE_PER_CYCLE} 之間")
    if req.daily_digest_hour is not None and not 0 <= req.daily_digest_hour <= 23:
        raise HTTPException(status_code=400, detail="daily_digest_hour 必須在 0 到 23 之間")
    if req.vip_threshold is not None and not 0 <= req.vip_threshold <= MAX_VIP_THRESHOLD:
        raise HTTPException(status_code=400, detail=f"vip_threshold 必須在 0 到 {MAX_VIP_THRESHOLD} 之間")

    updated = update_radar_settings(
        enabled=req.enabled,
        interval_minutes=req.interval_minutes,
        max_analyze_per_cycle=req.max_analyze_per_cycle,
        notification_mode=req.notification_mode,
        daily_digest_hour=req.daily_digest_hour,
        vip_threshold=req.vip_threshold,
        auto_digest_push=req.auto_digest_push,
        auto_star_push=req.auto_star_push,
    )
    radar_scheduler.wake()
    return {"success": True, "settings": _settings_with_state(updated)}

# ── Scanning & Digest Endpoints ─────────────────────────────

@router.post("/scan")
async def trigger_radar_scan(
    background_tasks: BackgroundTasks,
    force: bool = Query(False, description="Force scan regardless of schedule or interval"),
    async_mode: bool = Query(True, description="Run scan in background")
):
    """
    Triggers an adaptive radar scan cycle across all active sources.
    Respects learned hot publication windows unless force=True.
    """
    if async_mode:
        background_tasks.add_task(run_radar_cycle, force=force)
        return {"success": True, "status": "queued", "message": "Adaptive radar scan started in background"}
    else:
        res = await run_radar_cycle(force=force)
        return {"success": True, "status": "completed", "result": res}

@router.get("/digests")
async def list_digests(limit: int = 10):
    digests = get_latest_radar_digests(limit=limit)
    return {"success": True, "digests": digests}

@router.post("/digest/generate")
async def create_custom_digest(req: ManualDigestRequest):
    res = await generate_radar_digest(req.item_ids, req.digest_type or "custom")
    return res

@router.get("/metrics")
def get_radar_metrics(days: Annotated[int, Query(ge=1, le=90)] = 7):
    """Weekly observability metrics: secondary preemption rate, digest precision, pending health."""
    return {"success": True, "metrics": compute_radar_metrics(days=days)}
