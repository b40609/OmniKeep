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
    }, capture="public")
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

    # 真實走到寫檔路徑驗證路徑穿越防禦（不是無項目假綠燈）
    trav_tag = "../../etc/passwd"
    _save_topic_item(topic_tag=trav_tag, title="路徑穿越防禦實測", summary="測試 slug 淨化")
    safe_res = compile_topic_wiki(trav_tag, min_items=1, write_file=True)
    assert safe_res["success"] is True
    safe_out = Path(safe_res["output_path"]).resolve()
    expected_wiki_dir = (Path(settings.DATABASE_PATH).resolve().parent / "wiki").resolve()
    assert safe_out.is_file() and safe_out.is_relative_to(expected_wiki_dir)

    # C++ 與 C# 不得因淨化成同一個 slug 而互覆
    _save_topic_item(topic_tag="C++", title="C++ 指南", summary="系統語言")
    _save_topic_item(topic_tag="C#", title="C# 指南", summary="託管語言")
    res_cpp = compile_topic_wiki("C++", min_items=1, write_file=True)
    res_cs = compile_topic_wiki("C#", min_items=1, write_file=True)
    assert res_cpp["output_path"] != res_cs["output_path"]

    # P1-5 回歸測試：純否定句（「不建議採用」「不穩定」「不推薦」）絕不可誤報矛盾；且全域上限嚴格 <= 12 組
    neg_items = [
        {"id": "n1", "title_l1": "工具甲實測", "summary_l1": "目前不建議採用且極不穩定", "url": "https://example.com/1"},
        {"id": "n2", "title_l1": "工具甲追蹤", "summary_l1": "整體不推薦導入，踩雷風險高", "url": "https://example.com/2"},
    ]
    neg_lint = lint_topic_items("NegOnly", neg_items)
    assert neg_lint["contradictions"] == [], f"純負面不應誤報矛盾: {neg_lint['contradictions']}"

    many_items = []
    for k in range(20):
        many_items.append({"id": f"p{k}", "title_l1": f"Repo {k}", "summary_l1": "推薦採用非常穩定", "url": f"https://github.com/org/repo-{k}"})
        many_items.append({"id": f"m{k}", "title_l1": f"Repo {k}", "summary_l1": "嚴重閃退棄用", "url": f"https://github.com/org/repo-{k}"})
    cap_lint = lint_topic_items("CapCheck", many_items)
    assert len(cap_lint["contradictions"]) == 12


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
        # 2026-12-10 退役：/api/brain/wiki/* 無呼叫者，路由已移除，改由 MCP labs 工具提供
        assert client.get("/api/brain/wiki/topics?min_items=3").status_code == 404
        assert client.post("/api/brain/wiki/compile", json={"topic": tag}).status_code in (404, 405)
        assert client.get(f"/api/brain/wiki/lint?topic={tag}").status_code == 404

    from app.topic_wiki import compile_topic_wiki, list_compile_topics

    assert any(t["topic"] == tag for t in list_compile_topics(min_items=3))
    body = compile_topic_wiki(tag, min_items=3, write_file=True)
    assert body["success"] is True and body["item_count"] == 3 and Path(body["output_path"]).is_file()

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
