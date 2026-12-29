from fastapi import APIRouter, BackgroundTasks, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, Response, StreamingResponse
import asyncio
import io
import json
import logging
import sqlite3
import zipfile
import re
from datetime import datetime
from urllib.parse import quote
from pydantic import BaseModel, Field
from typing import List, Dict, Any, Literal, Optional
from app.database import (
    get_items,
    count_items,
    suggest_spelling,
    get_item_by_id,
    update_item_field,
    delete_item,
    get_status_counts,
    get_citations_for_target,
    get_sub_entities_for_parent,
    get_related_items,
    get_item_knowledge_graph,
    matching_item_ids,
    seed_demo_items,
    set_items_archived,
    touch_items,
)

logger = logging.getLogger("omnikeep.items")

router = APIRouter(prefix="/api/items", tags=["Items"])

class ItemUpdate(BaseModel):
    category_name: Optional[str] = None
    is_starred: Optional[int] = None
    is_read: Optional[int] = None
    title_l1: Optional[str] = None
    summary_l1: Optional[str] = None
    archived: Optional[bool] = None


ArchivedScope = Literal["exclude", "include", "only"]


class ArchiveRequest(BaseModel):
    """Archive (封存) or bring back items: the listed `ids`, or else every item the list
    filters (the same query parameters as GET /api/items) hold."""
    ids: Optional[List[str]] = Field(default=None, max_length=10000)
    category: Optional[str] = None
    q: Optional[str] = None
    starred: Optional[bool] = None
    read: Optional[bool] = None
    origin: Optional[str] = None
    kind: Optional[Literal["project", "post", "video", "article"]] = None


def _touch_quietly(item_ids: List[str]) -> None:
    """last_accessed_at is bookkeeping: a locked database must not fail the request."""
    try:
        touch_items(item_ids)
    except sqlite3.Error as exc:
        logger.warning("Could not record access to %d items: %s", len(item_ids), exc)

@router.post("/seed-demo")
async def seed_demo():
    items = seed_demo_items()
    return {
        "success": True,
        "count": len(items),
        "message": f"已成功注入 {len(items)} 個示範項目"
    }


# The read endpoints below are plain `def` on purpose: SQLite blocks, and FastAPI runs a
# plain function on a worker thread. As `async def` they ran on the event loop, so the
# requests a page opens with were answered one after another, each waiting for the rest.

@router.get("/stats", response_model=Dict[str, int])
def get_stats():
    return get_status_counts()

@router.get("/search/semantic")
async def search_semantic(
    q: str = Query(..., description="Semantic search query"),
    limit: int = Query(10, ge=1, le=50),
    archived: ArchivedScope = Query("exclude", description="exclude: leave archived items out; include: find them too; only: find nothing else"),
):
    from app.vector import search_hybrid
    results = await search_hybrid(q, limit=limit, include_archived=archived != "exclude")
    if archived == "only":
        results = [it for it in results if it.get("archived_at")]
    await asyncio.to_thread(_touch_quietly, [str(it.get("id")) for it in results if it.get("id")])
    return results

@router.get("", response_model=List[Dict[str, Any]])
def list_items(
    background: BackgroundTasks,
    category: Optional[str] = Query(None, description="Category filter"),
    q: Optional[str] = Query(None, description="Full-text search query"),
    starred: Optional[bool] = Query(None, description="Filter starred items only"),
    read: Optional[bool] = Query(None, description="Filter read status (False for unread/Inbox, True for archived)"),
    origin: Optional[str] = Query(None, description="Origin filter (manual | radar | all)"),
    kind: Optional[Literal["project", "post", "video", "article"]] = Query(
        None, description="Kind filter: project (a github.com address), post, video or article"),
    sort: Literal["newest", "oldest"] = Query(
        "newest", description="Order by the time saved; a search stays ranked by relevance"),
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    include_body: bool = Query(True, description="Include deep_analysis and content_raw; pass false for compact list views"),
    archived: ArchivedScope = Query("exclude", description="exclude: leave archived items out (the default); include: list them too; only: list nothing else (the 封存 view)"),
    response: Response = None,
):
    filters = dict(category=category, query=q, is_starred=starred, is_read=read, origin=origin, kind=kind)
    # The body stays a plain list for existing clients; the size of the whole result
    # (every page, same filters) travels in a header.
    response.headers["X-Total-Count"] = str(count_items(**filters, archived=archived))
    searching = bool(q and q.strip())
    if searching:
        # How many archived items the search matches, whatever `read` says (an item archived
        # by hand is read too): the "封存裡還有 N 張符合" hint, and what 全部取消封存 brings back.
        response.headers["X-Archived-Count"] = str(count_items(**{**filters, "is_read": None}, archived="only"))
    rows = get_items(**filters, sort=sort, limit=limit, offset=offset, include_body=include_body, archived=archived)
    if q and q.strip() and not offset and not rows and response.headers["X-Total-Count"] == "0":
        suggestion = suggest_spelling(q, category, starred, read, origin, kind, archived)
        if suggestion:
            response.headers["X-Search-Suggestion"] = quote(suggestion)
    if searching and rows:
        # Bookkeeping, written once the answer is on its way.
        background.add_task(_touch_quietly, [r["id"] for r in rows])
    return rows


async def _set_archived(req: ArchiveRequest, archived: bool) -> Dict[str, Any]:
    if req.ids is not None:
        ids = req.ids
    else:
        ids = await asyncio.to_thread(
            matching_item_ids, category=req.category, query=req.q, is_starred=req.starred,
            is_read=req.read, origin=req.origin, kind=req.kind,
            archived="exclude" if archived else "only")
    changed = await asyncio.to_thread(set_items_archived, ids, archived)
    # The ids let a client undo it: archive what it just brought back, or the reverse.
    return {"success": True, "count": changed, "ids": ids}


@router.post("/archive")
async def archive_items(req: ArchiveRequest):
    """Archive (封存) items: kept, but out of the lists, search, digests and pushes."""
    return await _set_archived(req, True)


@router.post("/unarchive")
async def unarchive_items(req: ArchiveRequest):
    """Bring archived items back: the listed ids, or every archived item the filters hold."""
    return await _set_archived(req, False)

@router.get("/export")
async def export_items(
    format: str = Query("json", description="Export format: json or markdown (zip)"),
    starred_only: bool = Query(False, description="Export only starred items"),
    category: Optional[str] = Query(None, description="Filter by category")
):
    items = get_items(
        category=category,
        is_starred=True if starred_only else None,
        limit=100000,
        offset=0,
        archived="include",  # an export is a copy of everything kept, archived items too
    )
    now_str = datetime.now().strftime("%Y%m%d_%H%M%S")

    if format.lower() == "json":
        data = {
            "version": "1.0",
            "exported_at": datetime.now().isoformat(),
            "count": len(items),
            "items": items
        }
        json_bytes = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
        return Response(
            content=json_bytes,
            media_type="application/json",
            headers={
                "Content-Disposition": f'attachment; filename="omnikeep_export_{now_str}.json"'
            }
        )
    elif format.lower() in ("markdown", "zip", "md"):
        zip_buf = io.BytesIO()
        with zipfile.ZipFile(zip_buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
            for item in items:
                title = item.get("title_l1") or "untitled"
                safe_title = re.sub(r'[\/:*?"<>|]', "_", title)[:60].strip()
                date_prefix = (item.get("created_at") or "")[:10] or "nodate"
                filename = f"{date_prefix}_{safe_title}.md"

                tags_list = item.get("tech_tags") or "[]"
                if isinstance(tags_list, str):
                    try:
                        tags_list = json.loads(tags_list)
                    except Exception:
                        tags_list = [t.strip() for t in tags_list.split(",") if t.strip()]
                tags_yaml = ", ".join([f'"{t}"' for t in tags_list])

                md_content = f"""---
title: "{title.replace('"', '\"')}"
url: "{item.get('url', '')}"
category: "{item.get('category_name', 'Inbox')}"
tags: [{tags_yaml}]
starred: {str(bool(item.get('is_starred'))).lower()}
read: {str(bool(item.get('is_read'))).lower()}
created_at: "{item.get('created_at', '')}"
---

# {title}

> **核心摘要與痛點**  
> {item.get('summary_l1', '')}

## 深度技術架構解構 (Architecture Details)
{item.get('deep_analysis') or '（無深入分析）'}

---
## 原文收錄內容 (Raw Content)
{item.get('content_raw') or '（無原文內容）'}
"""
                zf.writestr(filename, md_content.encode("utf-8"))

        zip_buf.seek(0)
        return StreamingResponse(
            zip_buf,
            media_type="application/zip",
            headers={
                "Content-Disposition": f'attachment; filename="omnikeep_markdown_{now_str}.zip"'
            }
        )
    else:
        raise HTTPException(status_code=400, detail="Unsupported export format. Use 'json' or 'markdown'")


@router.get("/{item_id}/snapshot")
async def get_snapshot(item_id: str):
    from app.snapshot import get_snapshot_for_response
    served = get_snapshot_for_response(item_id)
    if not served:
        raise HTTPException(status_code=404, detail="No HTML snapshot available for this item")
    content, headers = served
    return HTMLResponse(content=content, media_type="text/html; charset=utf-8", headers=headers)

@router.get("/{item_id}/cover")
async def get_cover(item_id: str):
    """The item's cover through this origin (app/cover_proxy.py): 200 image, or 204 with none.

    Never 4xx for a cover that cannot be shown: the browser would log every one as an error.
    """
    import asyncio
    from app.cover_proxy import RESPONSE_HEADERS, fetch_cover
    from app.database import get_item_cover
    raw = await asyncio.to_thread(get_item_cover, item_id)
    result = await fetch_cover(raw)
    if result.found:
        return Response(content=result.data, media_type=result.media, headers=dict(RESPONSE_HEADERS))
    headers = {"X-Content-Type-Options": "nosniff"}
    if result.retry_after is not None:
        headers["Retry-After"] = str(max(1, int(result.retry_after)))
    return Response(status_code=204, headers=headers)

@router.get("/{item_id}/snapshot/status")
async def get_snapshot_status(item_id: str):
    from app.snapshot import get_snapshot_info
    return get_snapshot_info(item_id)

@router.get("/{item_id}/diagram")
async def get_deep_diagram(item_id: str):
    """The architecture diagram the user's agent drew (app/deep_diagram.py), sandboxed."""
    from app.deep_diagram import DIAGRAM_HEADERS, load_diagram
    html = load_diagram(item_id)
    if html is None:
        raise HTTPException(status_code=404, detail="這則收藏還沒有 agent 畫的架構圖")
    return HTMLResponse(content=html, media_type="text/html; charset=utf-8", headers=DIAGRAM_HEADERS)


@router.get("/{item_id}/diagram/status")
async def get_deep_diagram_status(item_id: str, request: Request):
    from app.deep_diagram import agent_prompt, diagram_info
    item = get_item_by_id(item_id)
    if not item:
        raise HTTPException(status_code=404, detail="Item not found")
    return {**diagram_info(item_id), "prompt": agent_prompt(item, str(request.base_url))}


@router.put("/{item_id}/diagram")
async def put_deep_diagram(item_id: str, request: Request):
    from app.deep_diagram import MAX_BYTES, DiagramError, save_diagram
    body = await request.body()
    if len(body) > MAX_BYTES:
        raise HTTPException(status_code=413, detail="架構圖太大")
    try:
        return save_diagram(item_id, body.decode("utf-8", errors="replace"))
    except DiagramError as exc:
        raise HTTPException(status_code=404 if "找不到" in str(exc) else 400, detail=str(exc)) from exc


@router.delete("/{item_id}/diagram")
async def delete_deep_diagram(item_id: str):
    from app.deep_diagram import delete_diagram
    if not delete_diagram(item_id):
        raise HTTPException(status_code=404, detail="這則收藏沒有 agent 畫的架構圖")
    return {"success": True}


@router.get("/{item_id}")
def get_item(
    item_id: str,
    background: BackgroundTasks,
    related: bool = Query(True, description="Include related_items and graph. Each takes a vector search and tag "
                                            "searches; the web reader passes false and asks /related for them"),
):
    item = get_item_by_id(item_id)
    if not item:
        raise HTTPException(status_code=404, detail="Item not found")
    background.add_task(_touch_quietly, [item_id])  # bookkeeping, written once the answer is on its way

    # Enrich with citations, sub_entities, semantic related items & knowledge graph
    item["citations"] = get_citations_for_target(item_id)
    item["sub_entities"] = get_sub_entities_for_parent(item_id)
    if related:
        item["related_items"] = get_related_items(item_id, limit=4)
        item["graph"] = get_item_knowledge_graph(item_id)
    from app.eval.store import get_latest_evaluation_for_item
    item["latest_evaluation"] = get_latest_evaluation_for_item(item_id)
    return item

@router.get("/{item_id}/related")
def get_item_related(item_id: str):
    """What the reader shows beside an item, asked for apart from it so that the item does not wait.
    A plain def: both parts search the database, in a worker thread."""
    if not get_item_by_id(item_id):
        raise HTTPException(status_code=404, detail="Item not found")
    return {"related_items": get_related_items(item_id, limit=4), "graph": get_item_knowledge_graph(item_id)}


@router.patch("/{item_id}")
async def update_item(item_id: str, payload: ItemUpdate):
    updates = {k: v for k, v in payload.model_dump().items() if v is not None}
    archived = updates.pop("archived", None)
    if not updates and archived is None:
        raise HTTPException(status_code=400, detail="No fields to update")
    if archived is not None:
        if not get_item_by_id(item_id):
            raise HTTPException(status_code=404, detail="Item not found")
        set_items_archived([item_id], archived)
    if updates and not update_item_field(item_id, updates):
        raise HTTPException(status_code=404, detail="Item not found")
    return {"success": True, "item_id": item_id}

@router.post("/{item_id}/analyze")
async def analyze_item(item_id: str):
    """Analyse an item that was kept while no AI was connected ("尚未分析")."""
    from app.error_translate import failure_message
    from app.pipeline import analyse_saved_item, is_not_analysed
    from app.providers import ai_connected
    from app.routers.ingest import _failure_status
    item = get_item_by_id(item_id)
    if not item:
        raise HTTPException(status_code=404, detail="Item not found")
    if not is_not_analysed(item):
        raise HTTPException(status_code=409, detail="這則收藏已經分析過了。")
    if not ai_connected():
        raise HTTPException(status_code=409, detail="還沒有接上 AI：先到「設定 › AI」新增一條 AI 連線。")
    try:
        await analyse_saved_item(item)
    except Exception as exc:
        raise HTTPException(status_code=_failure_status(exc), detail=failure_message(exc)) from exc
    return {"success": True, "item": get_item_by_id(item_id)}


class InternalizeItemRequest(BaseModel):
    target_project: str = Field(min_length=1, max_length=100)
    spec_or_commit_ref: str = Field(min_length=1, max_length=300)
    purge: bool = True
    note: str = Field(default="", max_length=300)


class DismissItemRequest(BaseModel):
    evidence: str = Field(min_length=1, max_length=300)
    target_project: str = Field(default="", max_length=100)
    purge: bool = True
    note: str = Field(default="", max_length=300)


@router.delete("/{item_id}")
def remove_item(item_id: str):
    try:
        ok = delete_item(item_id)
    except sqlite3.OperationalError as exc:
        raise HTTPException(status_code=503, detail="Database is temporarily busy; please retry") from exc
    if not ok:
        raise HTTPException(status_code=404, detail="Item not found")
    return {"success": True, "message": "Item deleted"}


@router.post("/{item_id}/internalize")
def internalize_item_endpoint(item_id: str, req: InternalizeItemRequest):
    from app.digest_burn import mark_internalized

    try:
        res = mark_internalized(
            item_id=item_id,
            target_project=req.target_project,
            spec_or_commit_ref=req.spec_or_commit_ref,
            purge=req.purge,
            note=req.note,
        )
    except ValueError as exc:
        msg = str(exc)
        code = 404 if "找不到" in msg else 400
        raise HTTPException(status_code=code, detail=msg) from exc
    except sqlite3.OperationalError as exc:
        raise HTTPException(status_code=503, detail="Database is temporarily busy; please retry") from exc
    return {"success": True, **res}


@router.post("/{item_id}/dismiss")
def dismiss_item_endpoint(item_id: str, req: DismissItemRequest):
    from app.digest_burn import dismiss_with_evidence

    try:
        res = dismiss_with_evidence(
            item_id=item_id,
            evidence=req.evidence,
            target_project=req.target_project,
            purge=req.purge,
            note=req.note,
        )
    except ValueError as exc:
        msg = str(exc)
        code = 404 if "找不到" in msg else 400
        raise HTTPException(status_code=code, detail=msg) from exc
    except sqlite3.OperationalError as exc:
        raise HTTPException(status_code=503, detail="Database is temporarily busy; please retry") from exc
    return {"success": True, **res}


@router.post("/import/bookmarks")
async def import_bookmarks_endpoint(request: Request):
    """Import bookmarks from Netscape HTML, Chrome/Pocket JSON, or CSV."""
    content_type = request.headers.get("content-type", "")
    content = ""
    filename = ""
    enqueue_ai = False
    default_category = "Inbox"

    if "multipart/form-data" in content_type:
        form = await request.form()
        uploaded_file = form.get("file")
        if uploaded_file and hasattr(uploaded_file, "read"):
            content_bytes = await uploaded_file.read()
            content = content_bytes.decode("utf-8", errors="replace")
            filename = getattr(uploaded_file, "filename", "") or ""
        else:
            content = str(form.get("content") or form.get("raw_content") or "")

        enqueue_ai = str(form.get("enqueue_ai", "")).lower() in ("true", "1", "yes")
        default_category = str(form.get("default_category") or "Inbox")
    else:
        try:
            body = await request.json()
        except Exception:
            body = {}
        content = body.get("content") or ""
        filename = body.get("filename") or ""
        enqueue_ai = bool(body.get("enqueue_ai", False))
        default_category = body.get("default_category") or "Inbox"

    if not content.strip():
        raise HTTPException(status_code=400, detail="請提供書籤檔案內容 (Bookmark content or file is required)")

    from app.parsers.bookmarks import parse_bookmarks
    from app.network import is_safe_url
    from app.database import save_item_if_new, create_ingest_task
    from app.rules import apply_rules_to_item

    parsed_items = parse_bookmarks(content, filename=filename)
    if not parsed_items:
        return {
            "success": True,
            "total_parsed": 0,
            "imported_count": 0,
            "queued_count": 0,
            "skipped_count": 0,
            "existing_count": 0,
            "errors": [],
            "sample_ids": [],
        }

    imported_count = 0
    queued_count = 0
    skipped_count = 0
    existing_count = 0  # already stored; also part of skipped_count
    errors: List[str] = []
    saved_ids: List[str] = []

    for item in parsed_items:
        url = item.get("url", "").strip()
        if not url or not is_safe_url(url):
            skipped_count += 1
            continue

        if enqueue_ai:
            try:
                task = create_ingest_task(url=url, source="import")
                queued_count += 1
                saved_ids.append(task["id"])
            except Exception as e:
                errors.append(f"{url}: {str(e)}")
                skipped_count += 1
        else:
            try:
                item_rec = {
                    "url": url,
                    "source_type": "web",
                    "category_name": default_category,
                    "title_l1": item.get("title") or url,
                    "summary_l1": f"自書籤匯入（分類/資料夾：{item.get('folder', 'Bookmarks')}）",
                    "tech_tags": item.get("tags") or [],
                    "deep_analysis": "",
                    "origin": "import",
                }
                item_rec = apply_rules_to_item(item_rec)
                # Never save_item() here: it would blank the analysis and raw content of
                # an item the user already has under this link.
                item_id = save_item_if_new(item_rec)
                if item_id is None:
                    existing_count += 1
                    skipped_count += 1
                else:
                    imported_count += 1
                    saved_ids.append(item_id)
            except Exception as e:
                errors.append(f"{url}: {str(e)}")
                skipped_count += 1

    return {
        "success": True,
        "total_parsed": len(parsed_items),
        "imported_count": imported_count,
        "queued_count": queued_count,
        "skipped_count": skipped_count,
        "existing_count": existing_count,
        "errors": errors[:10],
        "sample_ids": saved_ids[:10],
    }
