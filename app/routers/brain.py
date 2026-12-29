from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from typing import List, Optional

from app.brain import ask_brain, get_brain_status
from app.brain_citations import source
from app.database import get_item_by_id

router = APIRouter(prefix="/api/brain", tags=["Ask Brain"])


class ChatMessage(BaseModel):
    role: str
    content: str


class AskBrainRequest(BaseModel):
    question: str
    history: Optional[List[ChatMessage]] = None
    limit: Optional[int] = 5
    force_cloud: Optional[bool] = False
    session_id: Optional[str] = None


@router.post("/ask")
async def ask_endpoint(req: AskBrainRequest):
    if not req.question or not req.question.strip():
        raise HTTPException(status_code=400, detail="問題內容不能為空")

    history_dicts = None
    if req.history:
        history_dicts = [{"role": m.role, "content": m.content} for m in req.history]

    res = await ask_brain(
        question=req.question.strip(),
        history=history_dicts,
        limit=req.limit or 5,
        force_cloud=req.force_cloud or False,
        session_id=req.session_id,
    )
    return res


@router.get("/status")
async def status_endpoint():
    return get_brain_status()


@router.get("/source/{item_id}")
def citation_source(item_id: str):
    # Read the current saved text without relying on a wall cache or touching read state.
    item = get_item_by_id(item_id)
    return source(item) if item and (item.get("content_raw") or "").strip() else None
