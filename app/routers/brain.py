from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel
from typing import List, Dict, Any, Optional

from app.brain import ask_brain, get_brain_status
from app.topic_wiki import compile_topic_wiki, fetch_topic_items, lint_topic_items, list_compile_topics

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


class TopicCompileRequest(BaseModel):
    topic: str
    min_items: int = 1
    max_items: int = 25
    include_archived: bool = False
    write_file: bool = True


@router.get("/wiki/topics")
async def wiki_topics_endpoint(
    min_items: int = Query(3, ge=1, le=50),
    limit: int = Query(30, ge=1, le=100),
):
    """列出收錄數達門檻（預設 >= 3 筆）的可編譯主題清單。"""
    topics = list_compile_topics(min_items=min_items, limit=limit)
    return {"success": True, "min_items": min_items, "count": len(topics), "topics": topics}


@router.post("/wiki/compile")
async def wiki_compile_endpoint(req: TopicCompileRequest):
    """按需編譯指定主題維基頁並執行確定性矛盾與時效 Lint（0 付費 API 成本）。"""
    if not req.topic or not req.topic.strip():
        raise HTTPException(status_code=400, detail="主題名稱不能為空")
    try:
        res = compile_topic_wiki(
            req.topic.strip(),
            min_items=req.min_items,
            max_items=req.max_items,
            include_archived=req.include_archived,
            write_file=req.write_file,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return res


@router.get("/wiki/lint")
async def wiki_lint_endpoint(
    topic: str = Query(..., min_length=1),
    max_items: int = Query(25, ge=1, le=60),
):
    """對指定主題執行唯讀矛盾與時效檢查（不寫檔）。"""
    items = fetch_topic_items(topic.strip(), max_items=max_items)
    lint = lint_topic_items(topic.strip(), items)
    return {"success": True, **lint}
