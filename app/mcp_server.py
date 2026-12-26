"""
OmniKeep Model Context Protocol (MCP) Server
Allows external AI Agents (ChatGPT App, Claude, Cursor, Antigravity) to query,
retrieve, synthesize, and write back engineering intelligence into OmniKeep's Second Brain.
"""

import logging
import os
import sys
import json
import uuid
import sqlite3
import argparse
from contextlib import closing
from pathlib import Path
from typing import Optional, List, Dict, Any
from mcp.server.fastmcp import FastMCP
from mcp.server.lowlevel.helper_types import ReadResourceContents
from mcp.types import CallToolResult, GetPromptResult, PromptMessage, TextContent

from app import outbound
from app.config import settings
from app.database import (
    get_items,
    get_item_by_id,
    get_sub_entities_for_parent,
    save_item,
    save_citation,
    update_item_field,
    get_status_counts,
    get_all_categories,
    get_db_connection
)
from app.logging_setup import configure_logging

# The pipeline, the AI providers and the vector index are imported inside the tools
# that use them: a stdio server is started by every agent session and must come up
# in about a second (docs/agent_setup_skill_design.md §7).

# Single MCP access gate shared by stdio, SSE (/mcp) and Streamable HTTP (/mcp-http).
MCP_OPEN_WHEN_DISABLED = frozenset({"omnikeep_open_settings"})
MCP_DISABLED_MESSAGE = "外部 AI（MCP）目前尚未開啟。請先到 OmniKeep「設定 › 一般 › 外部 AI（MCP）」打開並確認後再試。"


def _query_one(conn: sqlite3.Connection, sql: str):
    try:
        return conn.execute(sql).fetchone()
    except sqlite3.Error:
        return None


def mcp_access_allowed() -> bool:
    """True when external AI (MCP) is enabled for this library; takes effect immediately."""
    from app import app_settings
    baseline = bool(app_settings.baseline_value(app_settings.SPEC_BY_KEY["MCP_ENABLED"]))
    try:
        with closing(get_db_connection()) as conn:
            row = _query_one(conn, "SELECT value FROM app_settings WHERE key = 'MCP_ENABLED'")
            if row is not None:
                return row[0] == "true"
            if baseline:
                return True
            if _query_one(conn, "SELECT 1 FROM ai_meta WHERE key = 'mcp_access_v1'"):
                return False
            return outbound.existing_library(conn)
    except sqlite3.Error:
        return baseline


class _GatedFastMCP(FastMCP):
    """Single entry gate covering every registered tool, resource and prompt."""

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:  # type: ignore[override]
        if name not in MCP_OPEN_WHEN_DISABLED and not mcp_access_allowed():
            return CallToolResult(content=[TextContent(type="text", text=MCP_DISABLED_MESSAGE)], isError=True)
        return await super().call_tool(name, arguments)

    async def read_resource(self, uri):
        if not mcp_access_allowed():
            return [ReadResourceContents(content=MCP_DISABLED_MESSAGE, mime_type="text/plain")]
        return await super().read_resource(uri)

    async def get_prompt(self, name: str, arguments: dict[str, Any] | None = None):
        if not mcp_access_allowed():
            msg = PromptMessage(role="user", content=TextContent(type="text", text=MCP_DISABLED_MESSAGE))
            return GetPromptResult(description=MCP_DISABLED_MESSAGE, messages=[msg])
        return await super().get_prompt(name, arguments)


# Initialize FastMCP Server
mcp = _GatedFastMCP(
    "OmniKeep",
    dependencies=["pydantic", "sqlite3"]
)

# ── 1. Search Tool (Lean & Fast) ────────────────────────────────


async def search_brain(
    query: str,
    category: Optional[str] = None,
    limit: int = 5,
    is_starred: Optional[bool] = None
) -> str:
    """
    Search your Second Brain using SQLite FTS5 unicode61 full-text search.
    Returns lean, token-efficient summary cards (Title, Tags, Plain Core) to avoid bloating Agent context.
    For deep architectural breakdown, follow up with get_item_architecture(item_id).
    """
    items = get_items(
        query=query,
        category=category,
        is_starred=is_starred,
        limit=min(limit, 20)
    )
    if not items:
        return f"OmniKeep 裡找不到和「{query}」有關的收藏。"

    results = []
    for item in items:
        status = "已讀" if item.get("is_read") else "待讀"
        star = " [⭐]" if item.get("is_starred") else ""
        tags = ", ".join(item.get("tech_tags", []))
        
        results.append(
            f"### [{item.get('id')}] {item.get('title_l1')}{star}\n"
            f"- **分類/狀態**: {item.get('category_name')} ({status})\n"
            f"- **技術標籤**: #{tags}\n"
            f"- **白話核心**: {item.get('summary_l1')}"
        )

    output = f"找到 {len(results)} 則相關的收藏：\n\n" + "\n\n".join(results)
    output += "\n\n---\n💡 提示：使用 `get_item_architecture(item_id)` 取得完整的重點分析；使用 `writeback_insight(...)` 可將對話結論寫回大腦。"
    return output


# ── 1b. Hybrid Search Tool (FTS5 + sqlite-vec via RRF) ──────────

async def hybrid_search_brain(
    query: str,
    category: Optional[str] = None,
    is_starred: Optional[bool] = None,
    is_read: Optional[bool] = None,
    limit: int = 5
) -> str:
    """
    Perform advanced Hybrid Search combining SQLite FTS5 keyword matching and
    vector semantic search (sqlite-vec) using Reciprocal Rank Fusion (RRF).
    Discovers conceptually related intelligence even when keywords do not match verbatim.
    """
    from app.vector import search_hybrid
    fetch_limit = min(limit * 3, 50)
    raw_results = await search_hybrid(query=query, limit=fetch_limit, usable_only=True)

    filtered = []
    for item in raw_results:
        if category and item.get("category_name", "").lower() != category.lower():
            continue
        if is_starred is not None and bool(item.get("is_starred")) != is_starred:
            continue
        if is_read is not None and bool(item.get("is_read")) != is_read:
            continue
        filtered.append(item)
        if len(filtered) >= limit:
            break

    # An agent must not read keyword-only results as "nothing related exists".
    from app.brain import retrieval_report
    notice = retrieval_report(raw_results)["notice"]
    notice_line = f"\n\n注意：{notice}" if notice else ""

    if not filtered:
        return f"OmniKeep 裡找不到和「{query}」語意相近的收藏。{notice_line}"

    results = []
    for item in filtered:
        status = "已讀" if item.get("is_read") else "待讀"
        star = " [⭐]" if item.get("is_starred") else ""
        tags_raw = item.get("tech_tags", [])
        if isinstance(tags_raw, str):
            try:
                tags = ", ".join(json.loads(tags_raw))
            except Exception:
                tags = tags_raw
        elif isinstance(tags_raw, list):
            tags = ", ".join(tags_raw)
        else:
            tags = ""

        rrf = item.get("rrf_score", 0.0)
        sim = item.get("similarity", 0.0)
        sim_str = f" · 語意分: {sim:.2f}" if sim > 0 else ""

        results.append(
            f"### [{item.get('id')}] {item.get('title_l1')}{star}\n"
            f"- **分類/狀態**: {item.get('category_name')} ({status}){sim_str} · RRF: {rrf}\n"
            f"- **技術標籤**: #{tags}\n"
            f"- **白話核心**: {item.get('summary_l1')}"
        )

    heading = "【關鍵字檢索】" if notice else "【混合檢索 (FTS5 + 向量)】"
    output = f"{heading}找到 {len(results)} 則相關的收藏：\n\n" + "\n\n".join(results) + notice_line
    output += "\n\n---\n💡 提示：使用 `get_item_detail(item_id)` 取得完整的重點分析（加 `include_raw=True` 看原文）；使用 `read_sql_query(...)` 進行結構化唯讀查詢。"
    return output


# ── 2. Get Architecture Breakdown Tool (Token Optimized) ───────

async def get_item_architecture(item_id: str) -> str:
    """
    Retrieve high-density L1 takeaway and L2 deep architectural breakdown for an item.
    Excludes verbose raw page snapshots to conserve context tokens for deep technical discussion.
    """
    item = get_item_by_id(item_id)
    if not item:
        return f"錯誤：找不到 ID 為「{item_id}」的收藏。"

    tags = ", ".join(item.get("tech_tags", []))
    status = "已封存" if item.get("archived_at") or item.get("is_read") else "待讀 (Inbox)"
    star = "已加星" if item.get("is_starred") else "未加星"
    agent_st = item.get("agent_status") or "none"

    output = [
        f"# {item.get('title_l1')}",
        f"- **ID**: {item.get('id')} | **分類**: {item.get('category_name')} ({status}, {star}, agent={agent_st})",
        f"- **原始連結**: {item.get('url')}",
        f"- **技術標籤**: #{tags}",
    ]
    if item.get("user_note"):
        output.append(f"- **使用者備註**: {item.get('user_note')}")

    from app.eval.store import get_latest_evaluation_for_item
    latest_ev = get_latest_evaluation_for_item(item_id)
    if latest_ev:
        badge_lbl = (latest_ev.get("security_badge_meta") or {}).get("label") or latest_ev.get("security_badge") or "未掃描"
        output.append(f"- **評估狀態**: {latest_ev.get('status')} (`{latest_ev.get('id')}`) | **安全徽章**: {badge_lbl}")

    output.extend([
        "\n## ⚡ L1 白話核心痛點與價值",
        item.get("summary_l1") or "",
        "\n## 📊 L2 深度技術架構與規格解構",
        item.get("deep_analysis") or "無深入分析內容。",
    ])

    counterpoints = item.get("community_counterpoints") or []
    if counterpoints:
        output.append("\n## 💬 社群實測與反例")
        for cp in counterpoints[:8]:
            output.append(f"- [{cp.get('category', 'limitation')}] {cp.get('point', '')}")

    subs = get_sub_entities_for_parent(item_id)
    if subs:
        output.append("\n## 📦 相關子項目")
        for s in subs[:10]:
            output.append(
                f"- {s.get('target_name') or s.get('title_l1') or '未命名'} "
                f"({s.get('target_canonical_url') or ''}) — {s.get('mention_context') or ''}"
            )
    return "\n".join(output)


# ── 3. Get Raw Content Snapshot Tool ────────────────────────────

async def get_item_raw(item_id: str, max_chars: int = 2500) -> str:
    """
    Retrieve the raw text or source code snapshot of an item.
    Only call this when you need exact code snippets, implementation details, or verbatim quotes.
    """
    item = get_item_by_id(item_id)
    if not item:
        return f"錯誤：找不到 ID 為「{item_id}」的收藏。"

    raw = item.get("content_raw", "")
    if not raw:
        return f"項目 [{item_id}] 沒有原始內容快照。"

    preview = raw[:max_chars]
    if len(raw) > max_chars:
        preview += f"\n...(原文超過 {max_chars} 字已截斷)..."

    return f"# [{item_id}] 原文節錄快照 ({item.get('title_l1')})\n\n{preview}"


# ── 4. Backward-Compatible Full Detail Tool ─────────────────────

async def get_item_detail(item_id: str, include_raw: bool = False, raw_limit: int = 8000) -> str:
    """
    Retrieve item details. By default excludes raw snapshots to prevent context explosion.
    Set include_raw=True if raw text is explicitly required (adjust raw_limit as needed).
    """
    base = await get_item_architecture(item_id)
    if not include_raw or base.startswith("錯誤："):
        return base

    item = get_item_by_id(item_id)
    raw = item.get("content_raw", "") if item else ""
    if raw:
        limit = max(500, min(int(raw_limit or 8000), 50000))
        preview = raw[:limit] + (f"\n...(原文超過 {limit} 字已截斷)..." if len(raw) > limit else "")
        return base + f"\n\n## 📖 原文節錄快照\n{preview}"
    return base


# ── 5. Write Back Insight Tool (Agent Memory Loop) ──────────────

async def writeback_insight(
    title: str,
    summary: str,
    architecture_details: str,
    category: Optional[str] = "Insight",
    tech_tags: Optional[List[str]] = None,
    related_item_id: Optional[str] = None
) -> str:
    """
    Write back architectural decisions, syntheses, or technical conclusions discussed with the Agent into OmniKeep.
    Creates a new first-class item in the Second Brain with source_type='insight'.
    If related_item_id is provided, automatically establishes a citation link to the referenced project.

    Idempotency: insights carry synthetic URLs (omnikeep://insight/<uuid>), so
    the URL cache can't dedupe them. Same title within the last 7 days updates
    the existing item instead of piling up duplicates (agents retry, humans
    re-run the same conversation — neither should spam the archive).
    """
    title = title.strip()[:60]

    existing = None
    try:
        conn = get_db_connection()
        row = conn.execute(
            """SELECT id, updated_at FROM items
               WHERE source_type = 'insight' AND title_l1 = ?
               AND julianday(updated_at) > julianday('now', '-7 days')
               ORDER BY updated_at DESC LIMIT 1""",
            (title,),
        ).fetchone()
        conn.close()
        existing = row["id"] if row else None
    except Exception:
        existing = None

    tags = list(tech_tags) if tech_tags else ["AgentInsight"]
    if "AgentInsight" not in tags:
        tags.append("AgentInsight")

    if existing:
        update_item_field(existing, {
            "summary_l1": summary.strip(),
            "deep_analysis": architecture_details.strip(),
            "content_raw": f"# {title}\n\n{summary}\n\n{architecture_details}",
            "tech_tags": json.dumps(tags, ensure_ascii=False),
        })
        saved_id = existing
        mode = "🔄 已更新既有的同名 Insight（7 天內冪等去重），未產生重複項目"
    else:
        item_id = f"ins_{uuid.uuid4().hex[:10]}"
        item_data = {
            "id": item_id,
            "url": f"omnikeep://insight/{item_id}",
            "source_type": "insight",
            "category_name": category or "Insight",
            "title_l1": title,
            "summary_l1": summary.strip(),
            "tech_tags": tags,
            "deep_analysis": architecture_details.strip(),
            "content_raw": f"# {title}\n\n{summary}\n\n{architecture_details}",
            "author": "AI Assistant (Remote MCP)",
            "is_starred": 1,  # Agent 提煉的成果預設星標
            "is_read": 0
        }
        saved_id = save_item(item_data)
        mode = "✅ 已把這次的結論存進 OmniKeep。"

    try:
        cit_msg = ""
        if related_item_id:
            parent_item = get_item_by_id(related_item_id)
            if parent_item:
                save_citation({
                    "source_parent_id": related_item_id,
                    "target_item_id": saved_id,
                    "target_canonical_url": f"omnikeep://insight/{saved_id}",
                    "target_name": title,
                    "mention_context": "Agent 深度探討與架構決策成果"
                })
                cit_msg = f"\n- **關聯專案**: [{related_item_id}] {parent_item.get('title_l1')}"

        return (
            f"{mode}\n"
            f"- **ID**: {saved_id}\n"
            f"- **標題**: {title}\n"
            f"- **分類**: {category}\n"
            f"- **標籤**: #{', #'.join(tags)}{cit_msg}"
        )
    except Exception as e:
        return f"❌ 回寫失敗：{str(e)}"


# ── 6. Ingest URL / Note Tool ───────────────────────────────────

async def save_to_brain(
    content_or_url: str,
    category: Optional[str] = None
) -> str:
    """
    Ingest a new item into OmniKeep Second Brain.
    Accepts:
    1. A web/YouTube/Reel URL (e.g. 'https://github.com/...')
    2. A technical text snippet, note, markdown summary, or code discussion.
    The item will be automatically parsed, tagged, and structured into L1/L2 format.
    """
    clean_input = content_or_url.strip()
    if not clean_input:
        return "錯誤：內容不能為空。"

    from app.pipeline import run_pipeline
    try:
        item = await run_pipeline(clean_input, manual_category=category, origin="agent")
        if item.get("analysis_status") == "pending":
            # No AI is connected: the content is stored, nothing was analysed.
            return (
                f"✅ 已存入 OmniKeep（尚未分析）。\n"
                f"- **ID**: {item.get('id')}\n"
                f"- **標題**: {item.get('title_l1')}\n"
                f"- 還沒有接上 AI，所以只存了標題、網址與原文。到「設定 › AI」接上 AI 連線後會自動補分析。"
            )
        tags = ", ".join(item.get("tech_tags", []))
        return (
            f"✅ 已存入 OmniKeep。\n"
            f"- **ID**: {item.get('id')}\n"
            f"- **標題**: {item.get('title_l1')}\n"
            f"- **自動分類**: {item.get('category_name')}\n"
            f"- **技術標籤**: #{tags}\n"
            f"- **白話重點**: {item.get('summary_l1')}\n"
            f"- **詳情可透過 get_item_detail('{item.get('id')}') 查看**"
        )
    except Exception as e:
        return f"❌ 存入失敗：{str(e)}"


# ── 7. List Recent Items Tool ───────────────────────────────────

async def list_recent_items(
    triage_status: str = "inbox",
    category: Optional[str] = None,
    limit: int = 5
) -> str:
    """
    List recent items from OmniKeep.
    triage_status options:
    - 'inbox': unread/unprocessed items waiting for triage
    - 'starred': favorite/starred items
    - 'archived': processed/read items
    - 'all': all items regardless of status
    """
    is_read = None
    is_starred = None

    status_lower = triage_status.lower()
    if status_lower == "inbox":
        is_read = False
    elif status_lower == "archived":
        is_read = True
    elif status_lower == "starred":
        is_starred = True

    items = get_items(
        category=category,
        is_read=is_read,
        is_starred=is_starred,
        limit=min(limit, 30)
    )

    if not items:
        return f"「{triage_status}」裡沒有收藏。"

    lines = [f"### OmniKeep 最近的收藏（{triage_status}）："]
    for i, item in enumerate(items, 1):
        star = " ⭐" if item.get("is_starred") else ""
        tags = " ".join([f"#{t}" for t in item.get("tech_tags", [])[:3]])
        extras = []
        if item.get("agent_status") and item.get("agent_status") != "none":
            extras.append(f"評估: {item.get('agent_status')}")
        if (item.get("sub_entities_count") or 0) > 0:
            extras.append(f"子項目: {item.get('sub_entities_count')}")
        extra_str = f" | {' · '.join(extras)}" if extras else ""
        note_line = f"\n   備註: {item.get('user_note')}" if item.get("user_note") else ""
        lines.append(
            f"{i}. [{item.get('id')}] **{item.get('title_l1')}**{star}\n"
            f"   分類: {item.get('category_name')} | {tags}{extra_str}\n"
            f"   連結: {item.get('url')}{note_line}\n"
            f"   重點: {item.get('summary_l1')[:80]}..."
        )
    return "\n".join(lines)


# ── 8. Update Status Tool ───────────────────────────────────────

async def update_item_status(
    item_id: str,
    is_read: Optional[bool] = None,
    is_starred: Optional[bool] = None
) -> str:
    """
    Update triage status of an item in OmniKeep (mark read/archived, or star).
    """
    updates: Dict[str, Any] = {}
    if is_read is not None:
        updates["is_read"] = 1 if is_read else 0
    if is_starred is not None:
        updates["is_starred"] = 1 if is_starred else 0

    if not updates:
        return "未提供要更新的狀態欄位 (is_read 或 is_starred)。"

    ok = update_item_field(item_id, updates)
    if not ok:
        return f"錯誤：找不到 ID 為「{item_id}」的項目。"

    status_str = []
    if is_read is not None:
        status_str.append("已封存" if is_read else "設為待讀 Inbox")
    if is_starred is not None:
        status_str.append("已加星" if is_starred else "已取消加星")

    return f"✅ 項目 [{item_id}] 狀態已更新為：{', '.join(status_str)}"


# ── 8b. Attach an agent-drawn architecture diagram ──────────────

async def attach_item_diagram(item_id: str, path: str = "", html: str = "") -> str:
    """
    Keep an architecture diagram you drew for an OmniKeep item (usually a GitHub project) with
    the Archify skill: give the absolute path of the finished standalone HTML file on this
    computer, or its content as html. OmniKeep shows it in the item's analysis, sandboxed and
    offline. Replaces the item's earlier diagram. Limit 8 MB.
    """
    from app.deep_diagram import DiagramError, save_diagram, save_diagram_file
    try:
        info = save_diagram_file(item_id, path) if path else save_diagram(item_id, html)
    except DiagramError as exc:
        return f"錯誤：{exc}"
    return f"✅ 已把架構圖存進收藏 [{item_id}]（{info['size_bytes'] // 1024} KB），在分析頁的「agent 架構圖」可以看。"


# ── 8c. Mobile Agent Evaluation Closed-Loop Tools ───────────────

async def list_agent_queue(
    status: str = "needs_decision",
    limit: int = 20,
) -> str:
    """
    List OmniKeep items queued for desktop Agent action or mobile decision review.
    status: 'needs_decision' | 'approved_l2' | 'evaluating' | 'on_demand' | 'adopted' | 'rejected' | 'failed'
    """
    from app.eval.store import get_evaluation_counts, list_evaluations

    rows = list_evaluations(status=status, limit=min(max(1, limit), 50))
    counts = get_evaluation_counts()
    if not rows:
        return (
            f"目前「{status}」佇列沒有項目。"
            f"（待拍板: {counts['needs_decision']}，待 L2 實測: {counts['approved_l2']}，情境備案: {counts['on_demand']}）"
        )

    out = [
        f"### OmniKeep Agent 評估佇列（{status}，共 {len(rows)} 筆｜待拍板 {counts['needs_decision']} · 待 L2 實測 {counts['approved_l2']}）"
    ]
    for idx, ev in enumerate(rows, 1):
        l1 = ev.get("l1") or {}
        badge = (ev.get("security_badge_meta") or {}).get("label") or ev.get("security_badge") or "待掃描"
        claims = l1.get("claims") or []
        claims_text = "；".join(str(c.get("claim") or "") for c in claims[:3]) if claims else "（無）"
        note = ev.get("user_note") or ev.get("decision_note") or ""
        out.append(
            f"{idx}. **[{ev.get('item_id')}] {ev.get('item_title')}** (`{ev.get('id')}`)\n"
            f"   目標: {ev.get('target_repo') or ev.get('target_url') or ev.get('item_url')} | 安全: {badge}\n"
            + (f"   使用者備註: {note}\n" if note else "")
            + f"   L1 判讀: {l1.get('summary') or ev.get('item_summary') or '（無）'}\n"
            + f"   待驗證點: {claims_text}"
        )
    return "\n\n".join(out)


async def record_agent_decision(
    item_id: str,
    decision: str,
    note: str = "",
    trigger_when: str = "",
) -> str:
    """
    Record a human or post-L2 Agent evaluation verdict on an OmniKeep item.
    decision: 'approve_l2' | 'adopted' | 'on_demand' | 'rejected' (or 'reject') | 'defer'
    """
    from app.eval.runner import decide_item_latest_evaluation

    try:
        updated, writeback = await decide_item_latest_evaluation(
            item_id=item_id,
            decision=decision,
            note=note,
            trigger_when=trigger_when,
        )
    except ValueError as exc:
        return f"錯誤：{exc}"

    if not updated:
        return f"錯誤：找不到 ID 為「{item_id}」的收藏。"

    sync_note = "已同步回寫 OmniKit" if writeback.get("synced") else f"已儲存於 OmniKeep（OmniKit 回寫：{writeback.get('reason', 'local')}）"
    extra = f" · 觸發情境：{updated.get('trigger_when')}" if updated.get("trigger_when") else ""
    return (
        f"✅ 已記錄 [{item_id}] 評估決策為 `{updated.get('agent_status')}`（{updated.get('id')}）{extra}。\n"
        f"- 狀態：{sync_note}"
    )


async def search_on_demand_tools(query: str = "", limit: int = 5) -> str:
    """
    Progressive Disclosure lookup: search tools saved as 'on_demand' (0-token dormant) by
    trigger condition, domain keywords, or problem scenario when a specific need arises.
    """
    from app.eval.store import search_on_demand_items

    rows = search_on_demand_items(query=query, limit=min(max(1, limit), 20))
    if not rows:
        return f"找不到符合「{query}」的情境備案工具（on_demand）。" if query else "目前尚未收錄任何情境備案工具（on_demand）。"

    out = [f"找到 {len(rows)} 個情境備案工具（on_demand）："]
    for idx, ev in enumerate(rows, 1):
        out.append(
            f"{idx}. **[{ev.get('item_id')}] {ev.get('item_title')}**\n"
            f"   網址: {ev.get('target_url') or ev.get('item_url')}\n"
            f"   何時啟用: {ev.get('trigger_when') or '（未填寫觸發條件）'}\n"
            + (f"   備註: {ev.get('decision_note')}\n" if ev.get("decision_note") else "")
            + f"   摘要: {(ev.get('l1') or {}).get('summary') or ev.get('item_summary') or ''}"
        )
    return "\n\n".join(out)


async def mark_internalized(
    item_id: str,
    target_project: str,
    spec_or_commit_ref: str,
    purge: bool = True,
    note: str = "",
) -> str:
    """
    Digest-and-Burn: record that an OmniKeep item has been internalized into a target project's
    spec, decision doc, report, or commit, append a one-line receipt to internalized_ledger.jsonl,
    and automatically burn the raw item/vectors/HTML snapshot (DB Zero when purge=True).
    """
    import asyncio
    import sqlite3
    from app.digest_burn import mark_internalized as _mark_internalized

    try:
        res = await asyncio.to_thread(
            _mark_internalized,
            item_id=item_id,
            target_project=target_project,
            spec_or_commit_ref=spec_or_commit_ref,
            purge=purge,
            note=note,
        )
    except (ValueError, sqlite3.Error) as exc:
        return f"錯誤：{exc}"

    entry = res["entry"]
    ref_val = entry.get("spec_or_commit_ref") or entry.get("ref") or ""
    title_val = entry.get("title") or entry.get("title_l1") or ""
    if res.get("already_burned"):
        return (
            f"ℹ️ 項目 [{item_id}] 先前已記錄於吸收帳本（冪等略過）："
            f"`{entry.get('target_project')}` → `{ref_val}`"
        )
    action_desc = "已銷毀原始卡片、向量與離線快照（DB Zero）" if res["purged"] else "已清空原文與向量並轉封存留殼"
    return (
        f"🔥 已完成內化登記並執行消化爐清理：[{item_id}] {title_val}\n"
        f"- **目標專案**: {entry.get('target_project')}\n"
        f"- **落點憑證**: `{ref_val}`\n"
        f"- **清理動作**: {action_desc}"
    )


async def dismiss_with_evidence(
    item_id: str,
    evidence: str,
    target_project: str = "",
    purge: bool = True,
    note: str = "",
) -> str:
    """
    Digest-and-Burn: dismiss an OmniKeep item with concrete counter-evidence (e.g. license block,
    benchmark failure, duplicate of stronger tool), append a tombstone receipt so radar/fanout
    will not re-ingest it, and automatically burn the raw item/vectors/HTML snapshot.
    """
    import asyncio
    import sqlite3
    from app.digest_burn import dismiss_with_evidence as _dismiss_with_evidence

    try:
        res = await asyncio.to_thread(
            _dismiss_with_evidence,
            item_id=item_id,
            evidence=evidence,
            target_project=target_project,
            purge=purge,
            note=note,
        )
    except (ValueError, sqlite3.Error) as exc:
        return f"錯誤：{exc}"

    entry = res["entry"]
    ev_val = entry.get("evidence") or entry.get("spec_or_commit_ref") or entry.get("ref") or ""
    title_val = entry.get("title") or entry.get("title_l1") or ""
    if res.get("already_burned"):
        return f"ℹ️ 項目 [{item_id}] 先前已記錄淘汰於帳本（冪等略過）：`{ev_val}`"
    action_desc = "已銷毀原始卡片、向量與離線快照（DB Zero）" if res["purged"] else "已清空原文與向量並標記 rejected"
    return (
        f"🗑️ 已記錄反證淘汰並清理：[{item_id}] {title_val}\n"
        f"- **淘汰證據**: {ev_val}\n"
        f"- **清理動作**: {action_desc}"
    )


# ── 9. Ask Brain Synthesis Tool (Cross-Article Report) ───────────

async def ask_brain_synthesis(topic: str, top_k: int = 5) -> str:
    """
    Cross-reference multiple items in your brain related to a topic and generate
    a synthesized architectural comparison using AGNES 3.0's massive context window.
    """
    items = [i for i in get_items(query=topic, limit=min(top_k, 10)) if outbound.visible(i)]
    if not items:
        return f"OmniKeep 裡沒有和「{topic}」有關的收藏，沒辦法寫跨篇綜述。"

    context_blocks = []
    for item in items:
        context_blocks.append(
            f"=== 專案/文章: {item.get('title_l1')} (ID: {item.get('id')}) ===\n"
            f"連結: {item.get('url')}\n"
            f"標籤: {', '.join(item.get('tech_tags', []))}\n"
            f"白話重點: {item.get('summary_l1')}\n"
            f"L2 架構解構:\n{item.get('deep_analysis')}\n"
            f"=== 項目結束 ===\n"
        )

    full_context = "\n".join(context_blocks)
    from app.providers import get_provider
    primary = get_provider("brain")

    system_prompt = (
        "你是一位頂尖的資深系統架構師與技術情報分析官。"
        "請根據使用者大腦庫存中的多篇技術情報，進行跨篇橫向技術綜述與架構對比。"
        "嚴格使用繁體中文（台灣習慣用語），以高密度工程乾貨格式呈現，條列共通點、架構差異、落地建議與注意事項。"
    )

    prompt = (
        f"分析主題：{topic}\n\n"
        f"以下是使用者 OmniKeep 第二大腦庫存中與此主題相關的 {len(items)} 篇完整架構剖析：\n\n"
        f"{full_context}\n\n"
        f"請針對「{topic}」提供一份結構化的跨篇技術情報綜述與架構選型對比報告。"
    )

    try:
        report = await outbound.run(items, primary.generate_text, prompt, system_prompt=system_prompt)
        return f"## OmniKeep 跨篇綜述：{topic}\n\n{report}"
    except Exception as e:
        return f"跨篇合成失敗：{str(e)}"


# ── 10. Watch & Proposal Tools (Local Proposal Engine) ──────────

async def list_proposals(status: str = "pending", limit: int = 10) -> str:
    """List OmniKeep proposal cards (default: pending ones).

    Each proposal is a glass-box suggestion for the user's own machine — e.g. a
    risk finding from the desktop L0 scan, or an improvement idea for a watched
    project. Returns verdict sentence + scores (impact/confidence/effort)
    + item_id so the card body can be fetched with get_item_architecture.
    """
    from app.database import get_proposals
    rows = get_proposals(status=status, limit=limit)
    if not rows:
        return f"沒有狀態為 {status} 的提案。"
    out = []
    for p in rows:
        item = get_item_by_id(p["item_id"]) or {}
        out.append(
            f"- [{p['proposal_type']}] {item.get('title_l1', '(無標題)')}\n"
            f"  分數: 影響{p['impact']}/信心{p['confidence']}/成本{p['effort']} · "
            f"狀態:{p['status']} · id:{p['id']} · item:{p['item_id']}\n"
            f"  {item.get('summary_l1', '')}"
        )
    return "\n".join(out)

async def decide_proposal(
    proposal_id: str,
    approve: bool,
    user_impact: Optional[float] = None,
    user_confidence: Optional[float] = None,
    user_effort: Optional[float] = None,
    reason: str = "",
) -> str:
    """Approve or dismiss a proposal; optionally correct any score dimension (0-10).

    Corrections are stored as user ground-truth labels alongside the AI prior —
    they immediately re-rank the card and later train the local preference model.
    """
    from app.database import decide_proposal as db_decide
    corrections = {k: v for k, v in {
        "impact": user_impact, "confidence": user_confidence,
        "effort": user_effort}.items() if v is not None}
    result = db_decide(proposal_id, "approved" if approve else "dismissed",
                       corrections, reason)
    if not result:
        return f"找不到提案 {proposal_id}"
    return f"提案 {proposal_id} 已標為 {result['status']}。" + (
        f"（已記錄用戶修正：{corrections}）" if corrections else "")

async def scan_watch_target(target_id: str = "") -> str:
    """Trigger a scan of watch targets (risk check + fingerprint refresh).

    Leave target_id empty to scan ALL active targets. Fingerprints honor each
    target's two permission axes; anything sent to the cloud LLM is
    secret-redacted first.
    """
    import asyncio
    from app.database import get_watch_targets
    from app.watch.scanner import scan_target
    targets = get_watch_targets(active_only=True)
    if target_id:
        targets = [t for t in targets if t["id"] == target_id]
    if not targets:
        return "沒有可掃描的監看目標（或 id 不符）。"
    results = await asyncio.gather(*(scan_target(t) for t in targets),
                                   return_exceptions=True)
    lines = []
    for t, r in zip(targets, results):
        if isinstance(r, Exception):
            lines.append(f"- {t['name']}: ❌ {r}")
        else:
            risk = "🚨 已產生風險提案" if r.get("risk_proposal") else "無新風險"
            fp = "指紋已更新" if r.get("fingerprint_updated") else "指紋未變"
            lines.append(f"- {t['name']}: {risk} · {fp} · {r.get('file_count', '?')} 檔")
    return "\n".join(lines)


# ── 10b. Read-Only SQL Query Tool ──────────────────────────────

def _read_only_connection() -> sqlite3.Connection:
    """A connection that cannot write: the file is opened read-only and query_only is on."""
    db_uri = Path(settings.DATABASE_PATH).resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(db_uri, uri=True, timeout=10.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA query_only = ON")
    return conn


async def read_sql_query(query: str, limit: int = 50) -> str:
    """
    Execute a read-only SQL query against omnikeep.db (SELECT, PRAGMA, EXPLAIN, WITH only).
    Write operations (INSERT, UPDATE, DELETE, DROP, ALTER) are strictly rejected.
    """
    clean = query.strip()
    first_word = clean.split()[0].upper() if clean.split() else ""
    if first_word not in ("SELECT", "PRAGMA", "EXPLAIN", "WITH"):
        return "錯誤：僅允許唯讀查詢（SELECT, PRAGMA, EXPLAIN, WITH）。"

    if first_word in ("SELECT", "WITH") and "LIMIT" not in clean.upper():
        clean = f"{clean} LIMIT {min(limit, 100)}"

    # The first-word check is only a hint: `WITH x AS (...) DELETE ...` and
    # `PRAGMA user_version = 1` pass it. The connection itself refuses writes.
    try:
        conn = _read_only_connection()
    except sqlite3.Error as e:
        return f"SQL 執行錯誤: {str(e)}"
    try:
        cursor = conn.cursor()
        cursor.execute(clean)
        rows = cursor.fetchall()
        if not rows:
            return "查詢結果為空 (0 rows)。"
        results = [dict(row) for row in rows]
        return json.dumps(results, ensure_ascii=False, indent=2, default=str)
    except Exception as e:
        return f"SQL 執行錯誤: {str(e)}"
    finally:
        conn.close()


# ── 10c. Setup Tools (agent-driven first run) ───────────────────
# docs/agent_setup_skill_design.md §2–§4; the logic lives in app/setup_flow.py.
# Every tool returns JSON. None of them returns a credential: keys show only
# "configured" and the last four characters. Tools that write go through the
# running service so the change applies at once.

def _setup_json(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2, default=str)


async def _setup_call(fn, *args, **kwargs) -> str:
    from app import setup_flow
    try:
        result = fn(*args, **kwargs)
        if hasattr(result, "__await__"):
            result = await result
        return _setup_json(result)
    except setup_flow.SetupError as exc:
        return _setup_json({"ok": False, "error": str(exc)})


async def omnikeep_scan() -> str:
    """Setup step 1. Scan this machine and OmniKeep without reading personal content:
    CPU/RAM/GPU, OmniKeep version and whether its service runs, item and radar-source
    counts, AI settings in effect (keys only as configured + last four), local Ollama,
    the last setup answers, OmniKit profile locations, and how many Chrome/Edge bookmarks
    and GitHub stars exist (counts only). Ask only about what the scan cannot tell."""
    from app import setup_flow
    return await _setup_call(setup_flow.scan)


async def omnikeep_peek(url: str, max_chars: int = 3000) -> str:
    """Fetch and parse one link with OmniKeep's parsers (Threads, YouTube, Bilibili, web
    pages) and return its title, author and text excerpt. No AI call and nothing is saved:
    use it on the user's seed links to refine the drafted topics."""
    from app import setup_flow
    return await _setup_call(setup_flow.peek, url, max_chars)


async def omnikeep_check_sources(sources: List[Dict[str, Any]], recent: int = 3) -> str:
    """Verify candidate radar sources before offering them. Each source is
    {"url": ..., "source_type"?: youtube|github|rss|google_news|web_change, "name"?: ...};
    a site's home page finds its RSS automatically, and a bare keyword is a Google News query.
    Returns per source: ok, resolved feed URL, latest date, posts per week and the latest
    titles. Trial fetch only: nothing is saved. Offer only sources with ok=true (max 20 per call)."""
    from app import setup_flow
    return await _setup_call(setup_flow.check_sources, sources, recent)


async def omnikeep_list_provider_options() -> str:
    """AI service options for the user to choose from (address, suggested model, limits,
    signup link, date checked), plus what is configured now. Explain the trade-offs and
    let the user decide; no option uses Claude, Antigravity or ChatGPT subscriptions."""
    from app import setup_flow
    return await _setup_call(setup_flow.list_provider_options)


async def omnikeep_open_settings(card: str = "", tab: str = "ai") -> str:
    """Link to OmniKeep's settings page on the given tab (ai, telegram, line, push, ...).
    Give it to the user to paste a key there themselves: never ask for a key in chat.
    Then call omnikeep_test_provider."""
    from app import setup_flow
    return await _setup_call(setup_flow.open_settings, card, tab)


async def omnikeep_test_provider(service: str = "analysis", connection_id: str = "") -> str:
    """Test a saved credential with a small real request (a Chinese JSON reply for chat).
    connection_id: one AI connection from omnikeep_list_provider_options "current".
    Otherwise service: a task slot (analysis, brain, radar, embeddings, video: tests the
    first connection in it) or telegram, line, github. Returns ok and a message that says
    what to fix; never the key."""
    from app import setup_flow
    return await _setup_call(setup_flow.test_provider, service, connection_id)


async def omnikeep_preview_setup(answers: Dict[str, Any]) -> str:
    """Validate the setup answers and return what would change (before/after), with a
    confirm_code. Nothing is written. answers (JSON):
    first run: {"stage": "first", "about_you", "interest_profile", "topics": [...],
      "seed_links": [...], "sources": [{"name","source_type","url","pack"}],
      "radar": {"enabled", "interval_minutes"},
      "ai_order": [connection ids for analysis, primary first, then fallbacks]};
    second run (after the first analysis and digest): {"stage": "followup",
      "analysis_depth": standard|concise|technical|actionable,
      "notifications": {"mode": silent|daily_digest|vip_alert, "daily_digest_hour": 0-23,
      "channels": [web_push|telegram|line]}}.
    Show the changes to the user as they are and ask before applying."""
    from app import setup_flow

    async def run():
        try:
            return await setup_flow.call_service("POST", "/api/setup/preview", json_body={"answers": answers})
        except setup_flow.ServiceUnavailable:
            result = setup_flow.preview(answers)
            result["note"] = "OmniKeep 服務沒在跑：這是直接讀資料庫的預覽；套用前要先啟動服務"
            return result
        except setup_flow.ServiceError as exc:
            raise setup_flow.SetupError(str(exc)) from exc
    return await _setup_call(run)


async def omnikeep_apply_setup(answers: Dict[str, Any], confirm_code: str) -> str:
    """Apply the setup the user approved: the same answers plus the confirm_code from
    omnikeep_preview_setup. Refused if the answers or the settings changed since the preview."""
    from app import setup_flow
    return await _setup_call(setup_flow.call_service, "POST", "/api/setup/apply",
                             json_body={"answers": answers, "confirm_code": confirm_code})


async def omnikeep_ingest(url: str) -> str:
    """Analyze one link and save it to OmniKeep (the first success: show the result and ask
    about analysis depth). Takes as long as one AI analysis."""
    from app import setup_flow
    return await _setup_call(setup_flow.ingest, url)


async def omnikeep_run_radar() -> str:
    """Run one radar scan now and build a radar digest of what it found; returns the digest
    Markdown. Can take minutes: it fetches every active source and analyzes a few items."""
    from app import setup_flow
    return await _setup_call(setup_flow.call_service, "POST", "/api/setup/run-radar", timeout=900.0)


async def omnikeep_import(kind: str, path: str = "", browser: str = "", profile: str = "",
                          enqueue_ai: bool = False, limit: int = 1000) -> str:
    """Import old data. kind: "bookmarks" (path to an export file, or browser="chrome"/"edge"
    for this machine's bookmarks; Pocket CSV works too), "github_stars" (needs `gh auth login`),
    or "opml" (path; feeds become radar sources). Saves only title and URL unless
    enqueue_ai=true, which queues every link for AI analysis and uses quota."""
    from app import setup_flow
    return await _setup_call(setup_flow.import_data, kind, path, browser, profile, enqueue_ai, limit)


# ── 10d. Tiered Tool Profiles (Lean Default: 7 Core Tools) ──────
# Keep every tool function importable at module level for tests and direct callers,
# while registering only the active profile on `mcp` so everyday agent sessions do
# not pay schema token overhead for one-time setup or disabled experimental tools.

CORE_TOOL_NAMES = (
    "hybrid_search_brain",
    "get_item_detail",
    "list_recent_items",
    "save_to_brain",
    "writeback_insight",
    "update_item_status",
    "read_sql_query",
)
REVIEW_TOOL_NAMES = (
    "list_agent_queue",
    "record_agent_decision",
    "search_on_demand_tools",
    "mark_internalized",
    "dismiss_with_evidence",
)
SETUP_TOOL_NAMES = (
    "omnikeep_scan",
    "omnikeep_peek",
    "omnikeep_check_sources",
    "omnikeep_list_provider_options",
    "omnikeep_open_settings",
    "omnikeep_test_provider",
    "omnikeep_preview_setup",
    "omnikeep_apply_setup",
    "omnikeep_ingest",
    "omnikeep_run_radar",
    "omnikeep_import",
)
async def compile_topic_wiki(
    topic: str,
    min_items: int = 1,
    max_items: int = 25,
    write_file: bool = True,
) -> str:
    """按需把指定主題（標籤／分類）的多筆收藏編譯成含 [item_id] 溯源引用的主題維基 Markdown，並執行確定性矛盾 Lint（零付費 API 成本）。"""
    from app.topic_wiki import compile_topic_wiki as _compile_topic_wiki

    res = _compile_topic_wiki(topic, min_items=min_items, max_items=max_items, write_file=write_file)
    if not res.get("success"):
        return str(res.get("error") or "主題編譯未達門檻")
    out_note = f"\n\n---\n已寫出衍生維基頁：`{res['output_path']}`" if res.get("output_path") else ""
    return f"{res['markdown']}{out_note}"


async def lint_topic_knowledge(
    topic: Optional[str] = None,
    min_items: int = 3,
) -> str:
    """不指定 topic 時列出達編譯門檻（預設 >= 3 筆）的主題清單；指定 topic 時執行確定性矛盾、反例與時效 Lint。"""
    from app.topic_wiki import fetch_topic_items, lint_topic_items, list_compile_topics

    if not topic or not topic.strip():
        topics = list_compile_topics(min_items=min_items, limit=25)
        return json.dumps({"min_items": min_items, "topics": topics}, ensure_ascii=False, indent=2)
    items = fetch_topic_items(topic.strip(), max_items=30)
    lint = lint_topic_items(topic.strip(), items)
    return json.dumps(lint, ensure_ascii=False, indent=2)


LABS_TOOL_NAMES = (
    "list_proposals",
    "decide_proposal",
    "scan_watch_target",
    "compile_topic_wiki",
    "lint_topic_knowledge",
)
LEGACY_TOOL_NAMES = (
    "search_brain",
    "get_item_architecture",
    "get_item_raw",
    "ask_brain_synthesis",
    "attach_item_diagram",
)

ALL_TOOL_FUNCTIONS = {
    "hybrid_search_brain": hybrid_search_brain,
    "get_item_detail": get_item_detail,
    "list_recent_items": list_recent_items,
    "save_to_brain": save_to_brain,
    "writeback_insight": writeback_insight,
    "update_item_status": update_item_status,
    "read_sql_query": read_sql_query,
    "list_agent_queue": list_agent_queue,
    "record_agent_decision": record_agent_decision,
    "search_on_demand_tools": search_on_demand_tools,
    "mark_internalized": mark_internalized,
    "dismiss_with_evidence": dismiss_with_evidence,
    "omnikeep_scan": omnikeep_scan,
    "omnikeep_peek": omnikeep_peek,
    "omnikeep_check_sources": omnikeep_check_sources,
    "omnikeep_list_provider_options": omnikeep_list_provider_options,
    "omnikeep_open_settings": omnikeep_open_settings,
    "omnikeep_test_provider": omnikeep_test_provider,
    "omnikeep_preview_setup": omnikeep_preview_setup,
    "omnikeep_apply_setup": omnikeep_apply_setup,
    "omnikeep_ingest": omnikeep_ingest,
    "omnikeep_run_radar": omnikeep_run_radar,
    "omnikeep_import": omnikeep_import,
    "list_proposals": list_proposals,
    "decide_proposal": decide_proposal,
    "scan_watch_target": scan_watch_target,
    "compile_topic_wiki": compile_topic_wiki,
    "lint_topic_knowledge": lint_topic_knowledge,
    "search_brain": search_brain,
    "get_item_architecture": get_item_architecture,
    "get_item_raw": get_item_raw,
    "ask_brain_synthesis": ask_brain_synthesis,
    "attach_item_diagram": attach_item_diagram,
}

PROFILE_GROUPS = {
    "core": CORE_TOOL_NAMES,
    "review": CORE_TOOL_NAMES + REVIEW_TOOL_NAMES,
    "setup": CORE_TOOL_NAMES + SETUP_TOOL_NAMES,
    "labs": CORE_TOOL_NAMES + LABS_TOOL_NAMES,
    "legacy": CORE_TOOL_NAMES + LEGACY_TOOL_NAMES,
    "full": tuple(ALL_TOOL_FUNCTIONS.keys()),
    "all": tuple(ALL_TOOL_FUNCTIONS.keys()),
}

_active_profile = "core"
_logger = logging.getLogger("omnikeep.mcp")


def _parse_profile_tokens(profile: Optional[str] = None) -> List[str]:
    raw = (
        profile
        if profile is not None
        else (os.environ.get("OMNIKEEP_MCP_PROFILE") or settings.MCP_PROFILE or "core")
    )
    tokens = [part.strip().lower() for part in str(raw).split(",") if part.strip()]
    if not tokens:
        tokens = ["core"]
    unknown = [t for t in tokens if t not in PROFILE_GROUPS]
    if unknown:
        valid = ", ".join(sorted(PROFILE_GROUPS))
        raise ValueError(f"不認得的 MCP profile：{', '.join(unknown)}（可用：{valid}）")
    return list(dict.fromkeys(tokens))


def resolve_tool_names(profile: Optional[str] = None) -> List[str]:
    """Resolve a profile name (or comma-separated profile list) into ordered tool names."""
    tokens = _parse_profile_tokens(profile)
    selected = set()
    for token in tokens:
        selected.update(PROFILE_GROUPS[token])
    return [name for name in ALL_TOOL_FUNCTIONS if name in selected]


def configure_mcp_profile(profile: Optional[str] = None) -> List[str]:
    """Re-register tools on the shared FastMCP instance for the requested profile."""
    global _active_profile
    tokens = _parse_profile_tokens(profile)
    selected = set()
    for token in tokens:
        selected.update(PROFILE_GROUPS[token])
    tool_names = [name for name in ALL_TOOL_FUNCTIONS if name in selected]
    for existing in [t.name for t in mcp._tool_manager.list_tools()]:
        mcp.remove_tool(existing)
    for name in tool_names:
        mcp.add_tool(ALL_TOOL_FUNCTIONS[name])
    _active_profile = ",".join(tokens)
    return tool_names


def active_mcp_profile() -> str:
    return _active_profile


try:
    configure_mcp_profile()
except ValueError as exc:
    _logger.warning("無效的 MCP profile 設定，已自動退回 core：%s", exc)
    configure_mcp_profile("core")


# ── 11. Resources ───────────────────────────────────────────────

@mcp.resource("omnikeep://stats")
async def get_stats_resource() -> str:
    """Returns current real-time counts across Inbox, Starred, Archived, and Total."""
    stats = get_status_counts()
    return json.dumps(stats, ensure_ascii=False, indent=2)

@mcp.resource("omnikeep://schema")
async def get_schema_resource() -> str:
    """Returns database schema definition and semantic data dictionary for OmniKeep."""
    schema_dict = {
        "database": "omnikeep.db (SQLite WAL mode with FTS5 and sqlite-vec)",
        "tables": {
            "items": {
                "description": "核心知識庫情報項目（文章、影音、技術規格、筆記）",
                "columns": {
                    "id": "TEXT PRIMARY KEY - 唯一代碼",
                    "url": "TEXT UNIQUE - 原始收錄網址",
                    "source_type": "TEXT - 來源類型 (youtube, bilibili, web, reel, twitter, note)",
                    "category_name": "TEXT - 所屬分類 (預設 'Inbox')",
                    "title_l1": "TEXT - L1 直擊本質的精煉標題",
                    "summary_l1": "TEXT - L1 白話核心痛點與解法 (1-2 句話)",
                    "tech_tags": "TEXT (JSON Array) - 技術標籤清單",
                    "deep_analysis": "TEXT - L2 深度技術架構、規格解構與詳細 Markdown",
                    "content_raw": "TEXT - 清洗後的原始純淨文本或字幕全文",
                    "author": "TEXT - 作者或頻道名稱",
                    "published_date": "TEXT - 原文發布日期",
                    "is_starred": "INTEGER - 1: ⭐ 星標收藏, 0: 一般未加星",
                    "is_read": "INTEGER - 1: 已封存/已讀 (Archive), 0: 待讀 (Inbox)",
                    "archived_at": "TEXT - 封存時間（ISO，UTC）；NULL 表示沒封存。封存的卡留著，但列表、搜尋、摘要與推播預設不列出；查詢一般收藏請加 archived_at IS NULL",
                    "last_accessed_at": "TEXT - 最後被打開或被搜尋命中的時間（ISO，UTC）",
                    "origin": "TEXT - 'manual': 手動收錄, 'radar': 情報雷達主動捕獲, 'fanout': 收藏內提到的 GitHub／Hugging Face 專案自動開的子卡",
                    "analysis_status": "TEXT - 'done': 解析完成, 'processing', 'failed'",
                    "user_note": "TEXT - 使用者收錄時的備註或提問",
                    "intent": "TEXT - 'read' | 'agent_eval' | 'project_ref'",
                    "eval_track": "TEXT - 'tool' | 'rule' | 'project'",
                    "agent_status": "TEXT - 'none' | 'queued' | 'evaluating' | 'needs_decision' | 'approved_l2' | 'on_demand' | 'adopted' | 'rejected' | 'eval_failed'",
                    "merged_into_id": "TEXT - 若被單卡合併則指向主卡 ID",
                    "community_counterpoints": "TEXT (JSON Array) - 社群留言萃取之實測限制與反例",
                    "created_at": "DATETIME - 建立時間",
                    "updated_at": "DATETIME - 更新時間"
                }
            },
            "item_evaluations": {
                "description": "手機端觸發的 Agent 工具評估報告與拍板紀錄 (L0/L1/L2)",
                "columns": {
                    "id": "TEXT PRIMARY KEY",
                    "item_id": "TEXT - 關聯收藏 ID",
                    "eval_track": "TEXT - 'tool' | 'rule' | 'project'",
                    "adapter": "TEXT - 'omnikit' | 'local_lite'",
                    "status": "TEXT - 'queued' | 'running_l0' | 'running_l1' | 'ready' | 'failed'",
                    "target_repo": "TEXT - GitHub owner/repo",
                    "security_badge": "TEXT - 'skill_scan_pass' | 'executable_needs_review' | 'risk_flagged'",
                    "decision": "TEXT - 'approve_l2' | 'on_demand' | 'reject' | 'defer' | 'adopted'",
                    "trigger_when": "TEXT - on_demand 情境備案觸發條件"
                }
            },
            "categories": {
                "description": "知識庫分類清單",
                "columns": {
                    "id": "INTEGER PRIMARY KEY",
                    "name": "TEXT UNIQUE - 分類名稱",
                    "icon": "TEXT - UI 圖標名稱",
                    "sort_order": "INTEGER - 排序權重"
                }
            },
            "proposals": {
                "description": "自主情報雷達產生的決策與架構提案",
                "columns": {
                    "id": "TEXT PRIMARY KEY",
                    "item_id": "TEXT - 關聯的情報項目 ID",
                    "target_id": "TEXT - 關聯的監控目標 ID",
                    "proposal_type": "TEXT - 'risk': 風險警示, 'architectural': 架構升級建議",
                    "impact": "REAL (0-10) - 影響力評分",
                    "confidence": "REAL (0-10) - 信心度",
                    "effort": "REAL (0-10) - 實施成本",
                    "status": "TEXT - 'pending': 待決策, 'approved': 已採納, 'dismissed': 已忽略",
                    "created_at": "DATETIME"
                }
            },
            "watch_targets": {
                "description": "自主監看目標目錄與程式庫",
                "columns": {
                    "id": "TEXT PRIMARY KEY",
                    "name": "TEXT - 監控目標名稱",
                    "path": "TEXT - 本機路徑",
                    "preset": "TEXT - 監控預設策略 ('balanced', 'strict')",
                    "is_active": "INTEGER - 1: 啟用中, 0: 暫停",
                    "last_scan_at": "TEXT - 最後掃描時間",
                    "fingerprint_version": "TEXT - 程式庫指紋版本"
                }
            },
            "items_fts": {
                "description": "SQLite FTS5 全文索引虛擬表（trigram 分詞：任何 3 字以上的子字串都查得到，中文也可以；少於 3 字請改用 LIKE）。用 id 欄位對回 items.id",
                "indexed_columns": ["title_l1", "summary_l1", "tech_tags", "deep_analysis", "content_raw"]
            }
        }
    }
    return json.dumps(schema_dict, ensure_ascii=False, indent=2)


@mcp.resource("omnikeep://golden-queries")
async def get_golden_queries_resource() -> str:
    """Returns verified golden Text-to-SQL query templates (Few-Shot examples) for AI Agents."""
    golden_queries = [
        {
            "scenario": "查詢待讀 (Inbox) 且已加星標 (Starred) 的高價值精華情報",
            "sql": "SELECT id, title_l1, category_name, tech_tags, summary_l1, created_at FROM items WHERE is_read = 0 AND is_starred = 1 ORDER BY created_at DESC LIMIT 10;"
        },
        {
            "scenario": "統計各分類下的情報總數、待讀數與星標數",
            "sql": "SELECT category_name, COUNT(*) AS total_count, SUM(CASE WHEN is_read = 0 THEN 1 ELSE 0 END) AS unread_count, SUM(CASE WHEN is_starred = 1 THEN 1 ELSE 0 END) AS starred_count FROM items GROUP BY category_name ORDER BY total_count DESC;"
        },
        {
            "scenario": "依特定技術標籤（例如 AI、Agent 或 Quant）篩選情報",
            "sql": "SELECT id, title_l1, category_name, tech_tags, summary_l1 FROM items WHERE tech_tags LIKE '%Agent%' OR tech_tags LIKE '%AI%' ORDER BY created_at DESC LIMIT 10;"
        },
        {
            "scenario": "查詢最近 7 天由情報雷達（Radar）自主捕獲的項目",
            "sql": "SELECT id, title_l1, category_name, origin, created_at FROM items WHERE origin = 'radar' AND created_at >= datetime('now', '-7 days') ORDER BY created_at DESC LIMIT 10;"
        },
        {
            "scenario": "查詢待決策 (pending) 且影響力大於 7 分的高優先級提案",
            "sql": "SELECT p.id, p.proposal_type, p.impact, p.confidence, p.effort, i.title_l1 FROM proposals p JOIN items i ON p.item_id = i.id WHERE p.status = 'pending' AND p.impact >= 7.0 ORDER BY p.impact DESC LIMIT 10;"
        },
        {
            "scenario": "統計各情報來源（YouTube, Bilibili, Web 等）的數量與百分比佔比",
            "sql": "SELECT source_type, COUNT(*) AS count, ROUND(COUNT(*) * 100.0 / (SELECT COUNT(*) FROM items), 1) AS percentage FROM items GROUP BY source_type ORDER BY count DESC;"
        },
        {
            "scenario": "使用 SQLite FTS5 全文索引檢索特定關鍵字",
            "sql": "SELECT i.id, i.title_l1, i.category_name, i.summary_l1 FROM items_fts fts JOIN items i ON fts.id = i.id WHERE items_fts MATCH '\"FastAPI\" OR \"向量檢索\"' ORDER BY rank LIMIT 10;"
        },
        {
            "scenario": "查詢目前活躍的監看目標及其指紋更新狀態",
            "sql": "SELECT id, name, target_type, path, preset, last_scan_at, fingerprint_version FROM watch_targets WHERE is_active = 1 ORDER BY last_scan_at DESC;"
        },
        {
            "scenario": "查看最近的備份紀錄與檔案大小 (MB)",
            "sql": "SELECT id, sink, status, file_path, ROUND(size_bytes / 1024.0 / 1024.0, 2) AS size_mb, created_at FROM backup_runs ORDER BY created_at DESC LIMIT 10;"
        },
        {
            "scenario": "查詢特定情報項目的關聯引用 (Citations)",
            "sql": "SELECT c.id, c.target_name, c.target_canonical_url, c.mention_context FROM item_citations c WHERE c.source_parent_id = 'YOUR_ITEM_ID';"
        }
    ]
    return json.dumps(golden_queries, ensure_ascii=False, indent=2)


@mcp.resource("omnikeep://categories")
async def get_categories_resource() -> str:
    """Returns all configured categories and item counts."""
    cats = get_all_categories()
    return json.dumps(cats, ensure_ascii=False, indent=2)


# ── CLI Entrypoint ──────────────────────────────────────────────

def _preload_before_stdin() -> None:
    """Load numpy before the stdio transport starts reading stdin.

    On Windows, importing numpy while another thread is blocked reading the stdin
    pipe hangs for good (measured 2026-11-05: numpy and sqlite_vec, which loads it;
    psutil, lxml, cryptography, openai and the parsers do not). The stdio reader is
    such a thread, and the pipeline and the vector index import numpy lazily, so the
    first tool that needs them would never answer. Costs about 0.1 s.
    """
    if sys.platform != "win32":
        return
    try:
        import numpy  # noqa: F401
    except ImportError:
        pass


def main():
    parser = argparse.ArgumentParser(description="OmniKeep MCP Server")
    parser.add_argument("--transport", choices=["stdio", "sse"], default="stdio", help="MCP transport mode")
    parser.add_argument(
        "--profile",
        default=None,
        help="MCP tool profile (core, review, setup, labs, full, or comma-separated; default: OMNIKEEP_MCP_PROFILE or core)",
    )
    args = parser.parse_args()
    configure_logging()  # stderr; stdout belongs to the stdio transport
    if args.profile is not None:
        configure_mcp_profile(args.profile)

    if args.transport == "sse":
        import uvicorn
        from app.config import settings
        uvicorn.run("app.main:app", host=settings.HOST, port=settings.PORT)
    else:
        # A separate process from the web service: run the same DB/settings/outbound
        # migration as web startup so an unupgraded library works before Web starts.
        from app.database import init_db
        from app.app_settings import apply_overrides
        from app.ai_connections import migrate_legacy
        init_db()
        apply_overrides()
        migrate_legacy()
        _preload_before_stdin()
        mcp.run(transport="stdio")

if __name__ == "__main__":
    main()
