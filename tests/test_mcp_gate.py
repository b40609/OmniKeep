"""Single MCP access gate + check/gemini consent + unupgraded stdio detection."""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

from app import app_settings, connection_checks, database as db, mcp_server, outbound, providers
from app.config import settings
from app.main import app

ROOT = Path(__file__).resolve().parents[1]
HEADERS = {"Authorization": f"Bearer {settings.API_KEY}"}
SECRET_MARKERS = (
    "SYNTHETIC_SECRET_TITLE_991",
    "SYNTHETIC_SECRET_SUMMARY_992",
    "SYNTHETIC_SECRET_RAW_993",
    "https://private.example.test/secret-994",
    "SECRET_CAT_995",
)


@pytest.fixture(autouse=True)
def restore_mcp_profile():
    mcp_server.configure_mcp_profile("core")
    yield
    mcp_server.configure_mcp_profile("core")


def _seed_synthetic_library() -> tuple[str, str]:
    db.add_category("SECRET_CAT_995")
    item_id = db.save_item({
        "url": "https://private.example.test/secret-994",
        "source_type": "web",
        "category_name": "SECRET_CAT_995",
        "title_l1": "SYNTHETIC_SECRET_TITLE_991",
        "summary_l1": "SYNTHETIC_SECRET_SUMMARY_992",
        "deep_analysis": "## 架構\nSYNTHETIC_SECRET_SUMMARY_992",
        "content_raw": "SYNTHETIC_SECRET_RAW_993 " * 10,
        "tech_tags": ["SecretTag996"],
        "analysis_status": "private",
    }, capture="private")
    pub_id = db.save_item({
        "url": "https://public.example.test/open-1",
        "source_type": "web",
        "category_name": "文章",
        "title_l1": "PublicSyntheticArticle",
        "summary_l1": "Public summary",
        "deep_analysis": "## Public",
        "content_raw": "Public raw body",
        "tech_tags": ["PublicTag"],
        "analysis_status": "done",
    }, capture="public")
    return item_id, pub_id


def _args_for_tool(name: str, item_id: str) -> dict:
    sample_args = {
        "hybrid_search_brain": {"query": "SYNTHETIC_SECRET_TITLE_991"},
        "get_item_detail": {"item_id": item_id, "include_raw": True},
        "list_recent_items": {"limit": 10},
        "save_to_brain": {"content": "https://private.example.test/should-not-fetch"},
        "writeback_insight": {"title": "ShouldNotWrite", "summary": "s", "architecture_details": "d"},
        "update_item_status": {"item_id": item_id, "is_starred": True},
        "read_sql_query": {"query": "SELECT name FROM categories"},
        "list_agent_queue": {},
        "record_agent_decision": {"item_id": item_id, "decision": "reject"},
        "search_on_demand_tools": {"query": "Secret"},
        "mark_internalized": {"item_id": item_id, "summary": "digest"},
        "dismiss_with_evidence": {"item_id": item_id, "reason": "nope"},
        "omnikeep_scan": {},
        "omnikeep_peek": {"url": "https://private.example.test/peek"},
        "omnikeep_check_sources": {"candidates": [{"url": "https://private.example.test/feed"}]},
        "omnikeep_list_provider_options": {},
        "omnikeep_open_settings": {"tab": "general"},
        "omnikeep_test_provider": {"service": "gemini"},
        "omnikeep_preview_setup": {"answers": {"about_you": "demo"}},
        "omnikeep_apply_setup": {"answers": {"about_you": "demo"}, "confirm_code": "0000"},
        "omnikeep_ingest": {"url": "https://private.example.test/ingest"},
        "omnikeep_run_radar": {},
        "omnikeep_import": {"file_path": "nonexistent.html"},
        "list_proposals": {},
        "decide_proposal": {"proposal_id": "p1", "decision": "dismissed"},
        "scan_watch_target": {},
        "compile_topic_wiki": {"topic": "SECRET_CAT_995", "write_file": False},
        "lint_topic_knowledge": {"topic": "SECRET_CAT_995"},
        "search_brain": {"query": "SYNTHETIC_SECRET_TITLE_991"},
        "get_item_architecture": {"item_id": item_id},
        "get_item_raw": {"item_id": item_id},
        "ask_brain_synthesis": {"topic": "SYNTHETIC_SECRET_TITLE_991"},
        "attach_item_diagram": {"item_id": item_id, "mermaid": "graph TD; A-->B"},
    }
    assert set(sample_args) == set(mcp_server.ALL_TOOL_FUNCTIONS)
    return sample_args[name]


@pytest.mark.asyncio
async def test_every_registered_tool_resource_and_prompt_is_gated_by_single_switch(monkeypatch):
    from app import pipeline, setup_flow

    item_id, _ = _seed_synthetic_library()
    mcp_server.configure_mcp_profile("full")

    # Guard against any web fetch or write happening while MCP is disabled.
    boom = AsyncMock(side_effect=AssertionError("blocked tool must never run"))
    monkeypatch.setattr(pipeline, "run_pipeline", boom)
    monkeypatch.setattr(pipeline, "parse_url", boom)
    monkeypatch.setattr(setup_flow, "peek", boom)
    monkeypatch.setattr(setup_flow, "check_sources", boom)
    monkeypatch.setattr(setup_flow, "scan", boom)

    # Dynamic tool & prompt prove newly added MCP capabilities default to blocked.
    dynamic_ran = {"tool": False, "prompt": False}

    def dynamic_new_tool() -> str:
        dynamic_ran["tool"] = True
        return "DYNAMIC_TOOL_LEAK"

    def dynamic_new_prompt() -> str:
        dynamic_ran["prompt"] = True
        return "DYNAMIC_PROMPT_LEAK"

    mcp_server.mcp.add_tool(dynamic_new_tool, name="dynamic_new_tool")
    mcp_server.mcp.prompt(name="dynamic_new_prompt")(dynamic_new_prompt)
    try:
        assert not mcp_server.mcp_access_allowed()
        registered_tools = [t.name for t in await mcp_server.mcp.list_tools()]
        assert len(registered_tools) == len(mcp_server.ALL_TOOL_FUNCTIONS) + 1

        for name in registered_tools:
            args = {} if name == "dynamic_new_tool" else _args_for_tool(name, item_id)
            raw = str(await mcp_server.mcp.call_tool(name, args))
            if name in mcp_server.MCP_OPEN_WHEN_DISABLED:
                assert mcp_server.MCP_DISABLED_MESSAGE not in raw
                assert "settings=general" in raw
            else:
                assert mcp_server.MCP_DISABLED_MESSAGE in raw, f"{name} was not blocked"
            for secret in (*SECRET_MARKERS, item_id, "DYNAMIC_TOOL_LEAK"):
                assert secret not in raw, f"{name} leaked {secret}"

        resources = await mcp_server.mcp.list_resources()
        assert len(resources) == 4
        for res in resources:
            contents = list(await mcp_server.mcp.read_resource(str(res.uri)))
            text = "\n".join(str(c.content) for c in contents)
            assert mcp_server.MCP_DISABLED_MESSAGE in text, f"{res.uri} was not blocked"
            for secret in (*SECRET_MARKERS, item_id):
                assert secret not in text, f"{res.uri} leaked {secret}"

        prompts = await mcp_server.mcp.list_prompts()
        assert any(p.name == "dynamic_new_prompt" for p in prompts)
        for p in prompts:
            got = await mcp_server.mcp.get_prompt(p.name)
            text = str(got)
            assert mcp_server.MCP_DISABLED_MESSAGE in text
            assert "DYNAMIC_PROMPT_LEAK" not in text

        assert not dynamic_ran["tool"] and not dynamic_ran["prompt"]
        saved_item = db.get_item_by_id(item_id)
        assert saved_item is not None
        assert saved_item["is_starred"] == 0
        assert saved_item["agent_status"] == "none"

        # Enable via settings -> immediately effective for tools, resources, prompts and all tables.
        app_settings.save({"MCP_ENABLED": True})
        assert mcp_server.mcp_access_allowed()

        sql_cats = str(await mcp_server.mcp.call_tool("read_sql_query", {"query": "SELECT name FROM categories"}))
        assert "SECRET_CAT_995" in sql_cats
        detail = str(await mcp_server.mcp.call_tool("get_item_detail", {"item_id": item_id, "include_raw": True}))
        assert "SYNTHETIC_SECRET_TITLE_991" in detail and "SYNTHETIC_SECRET_RAW_993" in detail
        cats_res = "\n".join(str(c.content) for c in await mcp_server.mcp.read_resource("omnikeep://categories"))
        assert "SECRET_CAT_995" in cats_res
        dyn_tool_out = str(await mcp_server.mcp.call_tool("dynamic_new_tool", {}))
        assert "DYNAMIC_TOOL_LEAK" in dyn_tool_out
        dyn_prompt_out = str(await mcp_server.mcp.get_prompt("dynamic_new_prompt"))
        assert "DYNAMIC_PROMPT_LEAK" in dyn_prompt_out

        # Disable via settings -> immediately blocked again.
        app_settings.save({"MCP_ENABLED": False})
        assert not mcp_server.mcp_access_allowed()
        assert mcp_server.MCP_DISABLED_MESSAGE in str(
            await mcp_server.mcp.call_tool("read_sql_query", {"query": "SELECT name FROM categories"})
        )
        assert mcp_server.MCP_DISABLED_MESSAGE in "\n".join(
            str(c.content) for c in await mcp_server.mcp.read_resource("omnikeep://categories")
        )
        assert mcp_server.MCP_DISABLED_MESSAGE in str(await mcp_server.mcp.get_prompt("dynamic_new_prompt"))
    finally:
        mcp_server.mcp.remove_tool("dynamic_new_tool")
        mcp_server.mcp._prompt_manager._prompts.pop("dynamic_new_prompt", None)


@pytest.mark.asyncio
async def test_existing_library_mcp_matches_main_including_all_tables_and_stdio_before_web_init():
    # Populate a library, remove migration markers to simulate a pre-upgrade DB before Web runs init_db().
    item_id, _ = _seed_synthetic_library()
    with closing(db.get_db_connection()) as conn, conn:
        conn.execute("DROP TABLE ai_meta")
        conn.execute("DELETE FROM app_settings WHERE key = 'MCP_ENABLED'")

    # Even before init_db() creates ai_meta, existing_library and mcp_access_allowed recognise populated DB.
    assert outbound.existing_library()
    assert mcp_server.mcp_access_allowed()

    # After init_db(), MCP_ENABLED is persisted as true and read_sql_query sees every table (categories, etc.).
    db.init_db()
    assert settings.MCP_ENABLED is True
    assert settings.PROTECT_CLOUD_INPUTS is False
    cats = str(await mcp_server.mcp.call_tool("read_sql_query", {"query": "SELECT name FROM categories"}))
    assert "SECRET_CAT_995" in cats
    detail = str(await mcp_server.mcp.call_tool("get_item_detail", {"item_id": item_id, "include_raw": True}))
    assert "SYNTHETIC_SECRET_TITLE_991" in detail and "SYNTHETIC_SECRET_RAW_993" in detail
    cat_res = "\n".join(str(c.content) for c in await mcp_server.mcp.read_resource("omnikeep://categories"))
    assert "SECRET_CAT_995" in cat_res


@pytest.mark.asyncio
@pytest.mark.parametrize("populated", [True, False])
async def test_stdio_transport_recognises_unupgraded_library_before_web_starts(tmp_path, populated):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    db_path = Path(settings.DATABASE_PATH)
    db.add_category("LEGACY_CAT_777")
    if populated:
        db.save_item({"id": "old1", "url": "https://example.test/old", "title_l1": "OLD_TITLE_777"})
    # Strip upgrade markers so this DB matches a pre-upgrade library before Web has ever started.
    with closing(db.get_db_connection()) as conn, conn:
        conn.execute("DROP TABLE ai_meta")
        conn.execute("DELETE FROM app_settings WHERE key IN ('MCP_ENABLED', 'PROTECT_CLOUD_INPUTS')")

    env = {
        **os.environ,
        "OMNIKEEP_TESTING": "1",
        "OMNIKEEP_TEST_ROOT": str(db_path.parent),
        "DATABASE_PATH": str(db_path),
        "OMNIKEEP_MCP_PROFILE": "setup",
    }
    env.pop("MCP_ENABLED", None)
    params = StdioServerParameters(
        command=sys.executable,
        args=[str(ROOT / "mcp_server.py"), "--profile", "setup"],
        env=env,
        cwd=str(ROOT),
    )

    async def run():
        with open(os.devnull, "w") as quiet:
            async with stdio_client(params, errlog=quiet) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    sql_res = await session.call_tool("read_sql_query", {"query": "SELECT name FROM categories"})
                    peek_res = await session.call_tool("omnikeep_peek", {"url": "ftp://example.test/x"})
                    open_res = await session.call_tool("omnikeep_open_settings", {"tab": "general"})
                    def _text(res) -> str:
                        return "\n".join(getattr(block, "text", str(block)) for block in res.content)

                    return (
                        _text(sql_res),
                        _text(peek_res),
                        _text(open_res),
                    )

    sql_text, peek_text, open_text = await asyncio.wait_for(run(), timeout=60)
    assert "settings=general" in open_text
    if populated:
        assert "LEGACY_CAT_777" in sql_text
        assert json.loads(peek_text)["ok"] is False and "http" in peek_text
    else:
        assert mcp_server.MCP_DISABLED_MESSAGE in sql_text
        assert "LEGACY_CAT_777" not in sql_text
        assert mcp_server.MCP_DISABLED_MESSAGE in peek_text


@pytest.mark.asyncio
async def test_mcp_enabled_still_enforces_cloud_ai_gate_in_ask_brain_synthesis(monkeypatch):
    _seed_synthetic_library()
    app_settings.save({"MCP_ENABLED": True})
    provider = AsyncMock()
    provider.generate_text = AsyncMock(return_value="ok")
    monkeypatch.setattr(providers, "get_provider", lambda slot: provider)

    mcp_server.configure_mcp_profile("full")
    # Private item is readable via MCP, but must NOT be sent to cloud AI in a strict library.
    res = str(await mcp_server.mcp.call_tool("ask_brain_synthesis", {"topic": "SYNTHETIC_SECRET_TITLE_991"}))
    provider.generate_text.assert_not_awaited()
    assert "SYNTHETIC_SECRET_RAW_993" not in res

    # Public item still goes through outbound.run -> provider.generate_text.
    res_pub = str(await mcp_server.mcp.call_tool("ask_brain_synthesis", {"topic": "PublicSyntheticArticle"}))
    provider.generate_text.assert_awaited_once()
    assert "PublicSyntheticArticle" in provider.generate_text.await_args.args[0]
    assert "SYNTHETIC_SECRET_TITLE_991" not in provider.generate_text.await_args.args[0]
    assert "ok" in res_pub


@pytest.mark.asyncio
async def test_settings_check_gemini_requires_consent_and_outbound_gate(monkeypatch):
    hits = []

    async def fake_get(url, headers, secrets):
        hits.append(url)
        return httpx.Response(200, json={"models": []}), None

    monkeypatch.setattr(connection_checks, "_get", fake_get)
    fake_key = "test-gem-" + "k" * 16

    # 1. Direct call to _check_gemini without outbound.run is blocked by the shared gate.
    with pytest.raises(outbound.Blocked):
        await connection_checks._check_gemini({"GEMINI_API_KEYS": fake_key})
    assert not hits

    # 2. POST /api/settings/check/gemini without cloud_consent is blocked with 0 outbound calls.
    client = TestClient(app, headers=HEADERS)
    denied = client.post("/api/settings/check/gemini", json={"values": {"GEMINI_API_KEYS": fake_key}})
    assert denied.status_code == 200
    assert denied.json()["ok"] is False
    assert outbound.CONSENT in denied.json()["message"]
    assert not hits

    # 3. With explicit cloud_consent=True it succeeds.
    allowed = client.post(
        "/api/settings/check/gemini",
        json={"values": {"GEMINI_API_KEYS": fake_key}, "cloud_consent": True},
    )
    assert allowed.status_code == 200
    assert allowed.json()["ok"] is True
    assert len(hits) == 1

    # 4. Once saved with consent (pinned), re-testing works without re-consenting.
    app_settings.save({"GEMINI_API_KEYS": fake_key}, cloud_consent=True)
    retest = client.post("/api/settings/check/gemini", json={"values": {}})
    assert retest.status_code == 200
    assert retest.json()["ok"] is True
    assert len(hits) == 2


def test_streamable_http_shares_same_single_mcp_gate():
    _seed_synthetic_library()
    mcp_headers = {
        "Authorization": f"Bearer {settings.API_KEY}",
        "Accept": "application/json, text/event-stream",
    }
    init_body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "1.0"},
        },
    }
    with TestClient(app, base_url="http://127.0.0.1:5000") as client:
        init = client.post("/mcp-http", json=init_body, headers=mcp_headers)
        assert init.status_code == 200, init.text
        session_id = init.headers.get("mcp-session-id")
        call_headers = {**mcp_headers, **({"mcp-session-id": session_id} if session_id else {})}

        def call_sql(req_id: int) -> str:
            resp = client.post(
                "/mcp-http",
                json={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": "tools/call",
                    "params": {"name": "read_sql_query", "arguments": {"query": "SELECT name FROM categories"}},
                },
                headers=call_headers,
            )
            assert resp.status_code == 200, resp.text
            return resp.text

        # Default off -> blocked over HTTP.
        before = call_sql(2)
        assert mcp_server.MCP_DISABLED_MESSAGE in before and "SECRET_CAT_995" not in before

        # Enable via settings API -> immediately takes effect on the live HTTP MCP session.
        en = client.put("/api/settings", headers=HEADERS, json={"values": {"MCP_ENABLED": True}})
        assert en.status_code == 200, en.text
        opened = call_sql(3)
        assert "SECRET_CAT_995" in opened

        # Disable via settings API -> immediately blocked again.
        dis = client.put("/api/settings", headers=HEADERS, json={"values": {"MCP_ENABLED": False}})
        assert dis.status_code == 200, dis.text
        closed = call_sql(4)
        assert mcp_server.MCP_DISABLED_MESSAGE in closed and "SECRET_CAT_995" not in closed


@pytest.mark.asyncio
async def test_stdio_reset_and_restore_take_effect_immediately_without_restart(tmp_path):
    """Issue 1: resetting MCP_ENABLED (or restoring a strict backup) must block an already-open stdio session."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    db_path = Path(settings.DATABASE_PATH)
    item_id, _ = _seed_synthetic_library()
    # Start from a strict install where the owner turned MCP_ENABLED on.
    app_settings.save({"MCP_ENABLED": True})

    env = {
        **os.environ,
        "OMNIKEEP_TESTING": "1",
        "OMNIKEEP_TEST_ROOT": str(db_path.parent),
        "DATABASE_PATH": str(db_path),
        "OMNIKEEP_MCP_PROFILE": "core",
    }
    env.pop("MCP_ENABLED", None)
    params = StdioServerParameters(
        command=sys.executable,
        args=[str(ROOT / "mcp_server.py"), "--profile", "core"],
        env=env,
        cwd=str(ROOT),
    )

    def _text(res) -> str:
        return "\n".join(getattr(block, "text", str(block)) for block in res.content)

    # Keep a backup snapshot of a strict DB with MCP_ENABLED unset (simulating restore).
    strict_backup = tmp_path / "strict_unset.db"
    with closing(sqlite3.connect(db_path)) as src, closing(sqlite3.connect(strict_backup)) as dst:
        src.backup(dst)
    with closing(sqlite3.connect(strict_backup)) as dst, dst:
        dst.execute("DELETE FROM app_settings WHERE key = 'MCP_ENABLED'")

    async def run():
        with open(os.devnull, "w") as quiet:
            async with stdio_client(params, errlog=quiet) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()

                    # 1. Started with MCP_ENABLED=true -> reads private raw content.
                    r1 = _text(await session.call_tool("get_item_detail", {"item_id": item_id, "include_raw": True}))
                    assert "SYNTHETIC_SECRET_RAW_993" in r1

                    # 2. Settings page clicks "重設" -> deletes row from app_settings (UI now reports False).
                    app_settings.save(reset=["MCP_ENABLED"])
                    r2 = _text(await session.call_tool("get_item_detail", {"item_id": item_id, "include_raw": True}))

                    # 3. Re-enable, verify readable, then restore a strict backup without MCP_ENABLED row.
                    app_settings.save({"MCP_ENABLED": True})
                    r3 = _text(await session.call_tool("get_item_detail", {"item_id": item_id, "include_raw": True}))
                    with closing(sqlite3.connect(strict_backup)) as src, closing(sqlite3.connect(db_path)) as dst:
                        src.backup(dst)
                    r4 = _text(await session.call_tool("get_item_detail", {"item_id": item_id, "include_raw": True}))
                    return r2, r3, r4

    after_reset, after_reenable, after_restore = await asyncio.wait_for(run(), timeout=60)
    assert mcp_server.MCP_DISABLED_MESSAGE in after_reset
    assert "SYNTHETIC_SECRET_RAW_993" not in after_reset
    assert "SYNTHETIC_SECRET_RAW_993" in after_reenable
    assert mcp_server.MCP_DISABLED_MESSAGE in after_restore
    assert "SYNTHETIC_SECRET_RAW_993" not in after_restore


@pytest.mark.asyncio
async def test_stdio_unupgraded_legacy_db_runs_ask_brain_synthesis_without_reconsent(tmp_path):
    """Issue 2: an upgraded legacy DB (populated + saved FLM connection) works via stdio before Web ever starts."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from app import ai_connections as ac

    db_path = Path(settings.DATABASE_PATH)
    db.save_item({
        "url": "https://example.test/shared-topic",
        "source_type": "web",
        "title_l1": "SharedTopic Legacy Note",
        "summary_l1": "Legacy summary",
        "deep_analysis": "## SharedTopic analysis",
        "content_raw": "SharedTopic body",
        "analysis_status": "done",
    })
    conn = ac.create({"card": "flm"}, slot="analysis", cloud_consent=True)
    # Strip post-upgrade markers so this DB matches a pre-upgrade main DB before Web runs init_db/migrate_legacy.
    with closing(db.get_db_connection()) as sql, sql:
        sql.execute(
            "DELETE FROM ai_meta WHERE key IN ('capture_v1', 'cloud_privacy_v1', 'mcp_access_v1', 'outbound_v1', ?)",
            ("outbound:" + conn.status_key,),
        )
        sql.execute("DELETE FROM app_settings WHERE key IN ('MCP_ENABLED', 'PROTECT_CLOUD_INPUTS')")

    # Child script stubs only the final OpenAI HTTP call (after outbound.authorize) and launches real mcp_server.main().
    launcher = tmp_path / "run_stdio_mock_llm.py"
    launcher.write_text(
        "import sys\n"
        "from types import SimpleNamespace\n"
        "from app.providers.openai_compatible import OpenAICompatibleProvider\n"
        "async def _fake_create(self, **kwargs):\n"
        "    return SimpleNamespace(\n"
        "        choices=[SimpleNamespace(message=SimpleNamespace(content='MOCK_VENDOR_REPLY'))],\n"
        "        usage=None,\n"
        "    )\n"
        "orig_init = OpenAICompatibleProvider.__init__\n"
        "def _patched_init(self, *a, **kw):\n"
        "    orig_init(self, *a, **kw)\n"
        "    self.client.chat.completions.create = lambda **k: _fake_create(self, **k)\n"
        "OpenAICompatibleProvider.__init__ = _patched_init\n"
        "from app.mcp_server import main\n"
        "sys.argv = ['mcp_server.py', '--profile', 'full']\n"
        "main()\n",
        encoding="utf-8",
    )

    env = {
        **os.environ,
        "OMNIKEEP_TESTING": "1",
        "OMNIKEEP_TEST_ROOT": str(db_path.parent),
        "DATABASE_PATH": str(db_path),
        "OMNIKEEP_MCP_PROFILE": "full",
        "PYTHONPATH": str(ROOT),
    }
    env.pop("MCP_ENABLED", None)
    params = StdioServerParameters(command=sys.executable, args=[str(launcher)], env=env, cwd=str(ROOT))

    async def run():
        with open(os.devnull, "w") as quiet:
            async with stdio_client(params, errlog=quiet) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    res = await session.call_tool("ask_brain_synthesis", {"topic": "SharedTopic"})
                    return "\n".join(getattr(block, "text", str(block)) for block in res.content)

    out = await asyncio.wait_for(run(), timeout=60)
    assert "## OmniKeep 跨篇綜述：SharedTopic" in out
    assert "MOCK_VENDOR_REPLY" in out
    assert outbound.CONSENT not in out


