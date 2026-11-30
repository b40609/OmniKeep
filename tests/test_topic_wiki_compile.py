"""③B：按需主題維基編譯（Topic Compile）與確定性矛盾 Lint 測試（核心函式 + REST API + MCP）。"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.database import get_db_connection, init_db, save_item
from app.topic_wiki import compile_topic_wiki, lint_topic_items, list_compile_topics


def _save_topic_item(
    *,
    topic_tag: str,
    title: str,
    summary: str,
    url: str = "",
    counterpoints: list | None = None,
    age_days: int = 0,
) -> str:
    seed = uuid.uuid4().hex[:8]
    item_id = save_item({
        "url": url or f"https://github.com/acme/demo-agent?s={seed}",
        "source_type": "web",
        "category_name": "AI工程",
        "title_l1": title,
        "summary_l1": summary,
        "tech_tags": [topic_tag, "Agent"],
        "origin": "manual",
        "is_read": 0,
        "deep_analysis": "核心架構分析內容",
        "community_counterpoints": counterpoints or [],
    })
    if age_days > 0:
        old_iso = (datetime.now(timezone.utc) - timedelta(days=age_days)).isoformat()
        conn = get_db_connection()
        conn.execute("UPDATE items SET created_at = ?, updated_at = ? WHERE id = ?", (old_iso, old_iso, item_id))
        conn.commit()
        conn.close()
    return item_id


def test_topic_wiki_compile_contradictions_stale_and_path_safety():
    init_db()
    tag = f"WikiTest_{uuid.uuid4().hex[:6]}"
    pos_id = _save_topic_item(
        topic_tag=tag,
        title="DemoAgent 實測推薦：穩定高效的本地代理",
        summary="推薦優先採用 github.com/acme/demo-agent 作為日常工具。",
        url="https://github.com/acme/demo-agent",
    )
    neg_id = _save_topic_item(
        topic_tag=tag,
        title="DemoAgent Windows 閃退踩雷紀錄",
        summary="目前在 Windows 存在嚴重閃退風險，不建議直接導入。",
        url="https://github.com/acme/demo-agent/issues/42",
        counterpoints=[{"category": "limitation", "point": "Windows 環境頻繁閃退"}],
    )
    old_id = _save_topic_item(
        topic_tag=tag,
        title="半年前的早期架構草稿",
        summary="早期實驗紀錄",
        url="https://example.com/old-draft",
        age_days=120,
    )

    topics = list_compile_topics(min_items=3, limit=50)
    assert any(t["topic"] == tag and t["count"] == 3 for t in topics)

    res = compile_topic_wiki(tag, min_items=3, write_file=True)
    assert res["success"] is True
    assert res["item_count"] == 3
    assert set(res["item_ids"]) == {pos_id, neg_id, old_id}

    lint = res["lint"]
    assert lint["healthy"] is False
    assert any(
        c["entity"] == "acme/demo-agent"
        and c["positive_item_id"] == pos_id
        and c["negative_item_id"] == neg_id
        for c in lint["contradictions"]
    )
    assert any(s["item_id"] == old_id and s["age_days"] >= 119 for s in lint["stale_items"])
    assert any(cp["item_id"] == neg_id for cp in lint["counterpoints"])

    md = res["markdown"]
    assert f"[{pos_id}]" in md and f"[{neg_id}]" in md
    assert "acme/demo-agent" in md
    assert "$$" not in md

    out_path = Path(res["output_path"])
    assert out_path.is_file()
    assert out_path.parent.name == "wiki"

    # 路徑穿越字元必須被安全淨化在 wiki 目錄內
    safe_res = compile_topic_wiki("../../etc/passwd", min_items=1, write_file=True)
    assert safe_res["success"] is False  # 無符合項目且絕不寫出外部路徑


@pytest.mark.asyncio
async def test_topic_wiki_rest_api_and_mcp_labs_wiring():
    init_db()
    tag = f"ApiWiki_{uuid.uuid4().hex[:6]}"
    for i in range(3):
        _save_topic_item(
            topic_tag=tag,
            title=f"條目 {i}",
            summary="推薦採用此工程模式" if i == 0 else "補充實測觀察",
        )

    from app.main import app

    with TestClient(app, headers={"Authorization": f"Bearer {settings.API_KEY}"}) as client:
        r_topics = client.get("/api/brain/wiki/topics?min_items=3")
        assert r_topics.status_code == 200
        assert any(t["topic"] == tag for t in r_topics.json()["topics"])

        r_compile = client.post("/api/brain/wiki/compile", json={"topic": tag, "min_items": 3, "write_file": True})
        assert r_compile.status_code == 200
        body = r_compile.json()
        assert body["success"] is True and body["item_count"] == 3 and Path(body["output_path"]).is_file()

        r_lint = client.get(f"/api/brain/wiki/lint?topic={tag}")
        assert r_lint.status_code == 200 and r_lint.json()["item_count"] == 3

    # MCP labs profile 必須納入且不汙染 core profile
    from app import mcp_server

    core_tools = mcp_server.resolve_tool_names("core")
    labs_tools = mcp_server.resolve_tool_names("labs")
    assert "compile_topic_wiki" not in core_tools
    assert "compile_topic_wiki" in labs_tools and "lint_topic_knowledge" in labs_tools

    md_out = await mcp_server.compile_topic_wiki(topic=tag, min_items=3, write_file=False)
    assert f"# 主題維基：{tag}" in md_out
    lint_json = json.loads(await mcp_server.lint_topic_knowledge(topic=tag))
    assert lint_json["item_count"] == 3
