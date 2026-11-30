from fastapi import APIRouter, Query, HTTPException
from pydantic import BaseModel, Field, StrictInt
from typing import Optional, Dict, Any, Literal

from app.database import (
    log_behavior_event,
    get_behavior_stats,
    get_swipe_deck,
    get_daily_review_deck,
    get_inbox_triage_deck,
    get_approvals_deck,
    get_item_by_id,
    update_item_field,
    record_swipe,
    undo_swipe_event,
    reopen_proposal,
    SWIPE_LABEL_EVENTS,
)
from app.intent_lens import add_intent_lens

router = APIRouter(prefix="/api/behavior", tags=["Behavior & Deck"])

VALID_EVENTS = {
    # training labels (swipes)
    "swipe_up", "swipe_down", "swipe_star",
    # non-label interactions
    "snooze", "view", "click", "star", "unstar", "archive", "unarchive",
    "share", "search", "proposal_approve", "proposal_dismiss", "inbox_triage",
}


class BehaviorEvent(BaseModel):
    event_type: str
    item_id: Optional[str] = None
    proposal_id: Optional[str] = None
    source: str = "pwa"
    meta: Optional[Dict[str, Any]] = None


class InboxTriageRequest(BaseModel):
    item_id: str
    action: str  # lens_method | lens_tool | lens_ui | lens_must | archive | snooze
    source: str = "pwa"


class PrevItemState(BaseModel):
    model_config = {"extra": "ignore"}
    intent: Optional[str] = Field(default=None, max_length=120)
    is_read: Optional[Literal[0, 1]] = None
    is_starred: Optional[Literal[0, 1]] = None


class UndoRequest(BaseModel):
    event_id: Optional[StrictInt] = None
    proposal_id: Optional[str] = Field(default=None, max_length=64)
    item_id: Optional[str] = Field(default=None, max_length=64)
    prev_state: Optional[PrevItemState] = None


@router.post("/event")
async def record_event(req: BehaviorEvent):
    if req.event_type not in VALID_EVENTS:
        return {"success": False, "error": f"unknown event_type '{req.event_type}'"}
    if req.event_type in (*SWIPE_LABEL_EVENTS, "snooze"):
        if not req.item_id:
            raise HTTPException(422, "item_id is required for swipe events")
        try:
            rec = record_swipe(req.event_type, req.item_id, req.source, req.meta)
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc
    else:
        try:
            rec = log_behavior_event(req.event_type, req.item_id, req.proposal_id,
                                     req.source, req.meta)
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc
    return {"success": True, **rec}


@router.post("/inbox-triage")
async def inbox_triage(req: InboxTriageRequest):
    """手動收錄滑卡 1-tap 意圖分流（冪等設定關注角度、封存或稍後），回傳 prev_state 支援單步 Undo。"""
    item = get_item_by_id(req.item_id)
    if not item:
        raise HTTPException(404, "Unknown item")
    prev_state = {
        "intent": item.get("intent") or "read",
        "is_read": int(item.get("is_read") or 0),
        "is_starred": int(item.get("is_starred") or 0),
    }
    act = (req.action or "").strip().lower()
    if act == "snooze":
        rec = record_swipe("snooze", req.item_id, req.source, {"mode": "inbox"})
        ev_id = None if rec.get("duplicate") else rec.get("id")
        return {"success": True, "action": act, "event_id": ev_id, "prev_state": prev_state}
    if act == "archive":
        update_item_field(req.item_id, {"is_read": 1})
        log_behavior_event("inbox_triage", item_id=req.item_id, source=req.source, meta={"action": act})
        return {"success": True, "action": act, "item_id": req.item_id, "prev_state": prev_state}
    if act.startswith("lens_"):
        lens_key = act[5:]
        try:
            next_intent, added = add_intent_lens(prev_state["intent"], lens_key)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        updates: Dict[str, Any] = {"intent": next_intent}
        if lens_key == "must":
            updates["is_starred"] = 1
        update_item_field(req.item_id, updates)
        log_behavior_event("inbox_triage", item_id=req.item_id, source=req.source, meta={"action": act, "intent": next_intent})
        return {"success": True, "action": act, "item_id": req.item_id, "intent": next_intent, "enabled": True, "added": added, "prev_state": prev_state}
    raise HTTPException(400, f"Unsupported triage action: {req.action}")


@router.post("/undo")
async def undo_action(req: UndoRequest):
    """單步撤銷滑卡、手動分流或提案審批（嚴格型別驗證）。"""
    if req.event_id is not None:
        res = undo_swipe_event(req.event_id)
        if not res:
            raise HTTPException(404, "Swipe event not found or not reversible")
        return {"success": True, **res}
    if req.proposal_id:
        prop = reopen_proposal(req.proposal_id)
        if not prop:
            raise HTTPException(404, "Proposal not found")
        return {"success": True, "undone": True, "proposal_id": req.proposal_id, "proposal": prop}
    if req.item_id and req.prev_state is not None:
        updates = req.prev_state.model_dump(exclude_none=True)
        if not updates:
            raise HTTPException(400, "No reversible fields in prev_state")
        ok = update_item_field(req.item_id, updates)
        if not ok:
            raise HTTPException(404, "Unknown item")
        return {"success": True, "undone": True, "item_id": req.item_id, "restored": updates}
    raise HTTPException(422, "Provide event_id, proposal_id, or item_id + prev_state")


@router.get("/deck")
async def deck(
    mode: str = Query("radar", description="deck mode: radar (default), daily, inbox, or approvals"),
    limit: int = Query(10, ge=1, le=50)
):
    """Multi-mode swipe deck: radar (default), daily review, manual inbox intent triage, or pending proposal approvals."""
    m = (mode or "radar").strip().lower()
    if m == "daily":
        items = get_daily_review_deck(limit=limit)
    elif m == "inbox":
        items = get_inbox_triage_deck(limit=limit)
    elif m == "approvals":
        items = get_approvals_deck(limit=limit)
    else:
        items = get_swipe_deck(limit=limit)
    return {"mode": m, "count": len(items), "items": items}


@router.get("/stats")
async def stats(days: int = Query(7, ge=1, le=90)):
    return get_behavior_stats(days=days)
