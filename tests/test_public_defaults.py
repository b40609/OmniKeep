"""First-run defaults should not apply one developer's preferences to others."""

from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient

from app import llm_gateway, security
from app.config import Settings, settings
from app.main import app
from app.database import (
    add_category,
    get_all_categories,
    get_all_radar_sources,
    get_db_connection,
    get_radar_settings,
    init_db,
)


def test_new_install_starts_local_with_radar_opt_in():
    assert Settings.model_fields["HOST"].default == "127.0.0.1"
    # The browser on the same machine goes straight in; other devices still need the key.
    assert Settings.model_fields["LOCAL_AUTO_LOGIN"].default is True
    assert Settings.model_fields["RADAR_ENABLED"].default is False


def test_new_install_offers_neutral_categories_and_disabled_sources(isolated_runtime):
    assert [cat["name"] for cat in get_all_categories()] == ["文章", "影片", "工具", "筆記"]
    sources = get_all_radar_sources()
    assert len(sources) == 4
    assert all(not src["is_active"] for src in sources)
    assert get_radar_settings()["enabled"] is False  # background scans are opt-in


def test_restart_preserves_user_deleted_defaults(isolated_runtime):
    with closing(get_db_connection()) as conn, conn:
        conn.execute("DELETE FROM categories")
        conn.execute("DELETE FROM radar_sources")
    init_db()
    assert get_all_categories() == []
    assert get_all_radar_sources() == []

    add_category("我的分類")
    init_db()
    assert [cat["name"] for cat in get_all_categories()] == ["我的分類"]


def test_failure_windows(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(security, "monotonic", lambda: now[0])
    client = TestClient(app)
    for n in range(10):
        assert client.get("/api/items", headers={"X-Forwarded-For": str(n)}).status_code == 401
    assert client.get("/api/items").status_code == 429
    assert client.get("/api/items", headers={"X-API-Key": settings.API_KEY}).status_code == 429
    for _ in range(5):
        assert client.post("/api/session/pair", json={"code": "bad"}).status_code == 400
    assert client.post("/api/session/pair", json={"code": "bad"}).status_code == 429
    other = TestClient(app, client=("192.0.2.1", 1234))
    assert other.get("/api/items").status_code == 401
    now[0] += 61
    assert client.get("/api/items").status_code == 401
    assert client.post("/api/session/pair", json={"code": "bad"}).status_code == 400


def test_experimental_routes_closed_but_backup_independent(tmp_path):
    client = TestClient(app, headers={"X-API-Key": settings.API_KEY})
    for path in ("/api/watch/targets", "/api/watch/proposals", "/api/evaluations"):
        assert client.get(path).status_code == 404
    assert client.post("/api/items/example/evaluate").status_code == 404
    assert client.post("/api/ingest", json={"text": "demo", "intent": "agent_eval"}).status_code == 404
    assert client.get("/api/watch/backup/status").status_code == 200
    config = tmp_path / "gateway.json"
    gateway = TestClient(llm_gateway.create_app(config))
    assert not llm_gateway.load_config(config)["connections"]
    assert gateway.get("/v1/models").status_code == 404
    for invalid in ("12", {"1": True}, [True], [0], [-1]):
        assert not llm_gateway.check_config({"connections": invalid})["connections"]
    config.write_text('{"connections":[1]}', encoding="utf-8")
    assert gateway.get("/v1/models").status_code == 401
    assert gateway.post("/v1/chat/completions").status_code == 401


def test_watchdog_default_matches_service():
    script = (Path(__file__).parents[1] / "scripts/watchdog.ps1").read_text(encoding="utf-8")
    host = script.split("function Get-ServiceHost")[1].split("function Get-Conflicting")[0]
    assert "return '127.0.0.1'" in host and "0.0.0.0" not in host


def test_legacy_cloud_policy_persists_across_restart_and_explicit_reset():
    from app import app_settings
    from app.database import save_item

    # Empty library upgrade keeps both strict protections aligned with capture_v1='strict'.
    assert settings.PROTECT_CLOUD_INPUTS
    assert not settings.MCP_ENABLED
    with closing(get_db_connection()) as conn, conn:
        conn.execute("DELETE FROM ai_meta WHERE key IN ('capture_v1', 'cloud_privacy_v1', 'mcp_access_v1')")
    init_db()
    assert settings.PROTECT_CLOUD_INPUTS
    assert not settings.MCP_ENABLED

    # A pre-existing populated library preserves previous cloud + MCP behaviour once on upgrade.
    save_item({"url": "https://example.org/preexisting", "title_l1": "Legacy Item"})
    with closing(get_db_connection()) as conn, conn:
        conn.execute("DELETE FROM ai_meta WHERE key IN ('capture_v1', 'cloud_privacy_v1', 'mcp_access_v1')")
    init_db()
    assert not settings.PROTECT_CLOUD_INPUTS
    assert settings.MCP_ENABLED
    init_db()
    assert not settings.PROTECT_CLOUD_INPUTS
    assert settings.MCP_ENABLED
    app_settings.save(reset=["PROTECT_CLOUD_INPUTS", "MCP_ENABLED"])
    init_db()
    assert settings.PROTECT_CLOUD_INPUTS
    assert not settings.MCP_ENABLED


async def test_cloud_template_omits_profile_even_for_video(monkeypatch):
    from app import pipeline

    monkeypatch.setattr(settings, "USER_BACKGROUND", "example-background")
    monkeypatch.setattr(settings, "LOCAL_HARDWARE", "example-device")
    send = AsyncMock(return_value={})
    monkeypatch.setattr(pipeline, "generate_structured_intelligence", send)
    for enabled in (True, False):
        monkeypatch.setattr(settings, "PROTECT_CLOUD_INPUTS", enabled)
        for template in (None, pipeline._video_analysis_system_prompt()):
            await pipeline._analyze_with_guardrails(object(), "page", system_prompt=template)
            system = send.await_args.args[2]
            assert ("example-background" in system) != enabled
            assert ("example-device" in system) != enabled


async def test_authenticated_post_never_reaches_analysis_or_reindex(monkeypatch):
    from datetime import datetime, timezone
    from app import pipeline, refetch, reindex
    from app.parsers.cookie_manager import mark_authenticated_fetch

    async def page(url):
        mark_authenticated_fetch()
        return {"title": "Synthetic", "url": url, "content_raw": "private test post", "http_status": 200}

    send = AsyncMock(side_effect=AssertionError("unexpected external processing"))
    monkeypatch.setattr(pipeline, "parse_web_page", page)
    monkeypatch.setattr(pipeline, "_analyze_with_guardrails", send)
    monkeypatch.setattr(reindex, "generate_embedding_with_model", send)
    monkeypatch.setattr(pipeline, "get_primary_provider", object)
    monkeypatch.setenv("OMNIKEEP_LOCAL_AI", "off")
    row = await pipeline.run_pipeline("https://example.org/post")
    assert row["analysis_status"] == "private"
    assert row["content_raw"] == "private test post"
    assert not refetch.candidates(datetime.now(timezone.utc))
    await reindex.reembed([row["id"]])
    send.assert_not_awaited()


async def test_synthesis_and_taste_prompts_exclude_private_items(monkeypatch):
    from app import mcp_server, providers
    from app.database import get_recent_taste_signals, log_behavior_event, save_item

    for status in ("private", "done"):
        item_id = save_item({"url": "https://example.org/" + status, "analysis_status": status,
                             "title_l1": "Orchid " + status, "source_type": "web"},
                            capture="public" if status == "done" else "private")
        for event in ("boost", "dampen"):
            log_behavior_event(event, item_id=item_id)
    signals = get_recent_taste_signals()
    for group in ("positive_items", "negative_items"):
        assert [item["title_l1"] for item in signals[group]] == ["Orchid done"]

    provider = AsyncMock()
    monkeypatch.setattr(providers, "get_provider", lambda slot: provider)
    await mcp_server.ask_brain_synthesis("Orchid")
    prompt = provider.generate_text.await_args.args[0]
    assert "Orchid done" in prompt and "Orchid private" not in prompt
    await mcp_server.ask_brain_synthesis("private")
    provider.generate_text.assert_awaited_once()
