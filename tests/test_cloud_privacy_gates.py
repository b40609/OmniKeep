"""Regression tests for cloud AI consent and private-item exclusion gates.

Covers the 3 review blockers plus same-class cloud AI entry points:
1. POST /api/ai/test and POST /api/ai/connections require explicit cloud_consent
   for no_signup third-party cards, while existing saved connections keep editing/testing as before.
2. Short video reels with browser-provided page_title/page_description under PROTECT_CLOUD_INPUTS=True
   must set cloud_ok=False before calling parse_url / parse_video_reel so frames/audio are never
   uploaded to cloud Vision/STT; PROTECT_CLOUD_INPUTS=False (legacy) preserves existing behavior.
3. generate_radar_digest, competitor_detector, watch relevance, analyse_saved_item and evaluations
   must exclude analysis_status == 'private' items.
"""
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient

from app import ai_connections, pipeline, provider_catalog
from app.config import settings
from app.database import add_watch_target, get_db_connection, save_item, update_watch_target
from app.eval import adapter as eval_adapter
from app.eval import runner as eval_runner
from app.main import app
from app.parsers import reel as reel_parser
from app.radar import digest as radar_digest
from app.research import competitor_detector
from app.routers import ai as ai_router
from app.watch import relevance as watch_relevance

HEADERS = {"X-API-Key": settings.API_KEY}


# ── Blocker 1: no_signup explicit consent gate on backend API ───────────────


def test_no_signup_cards_require_explicit_consent_for_test_and_create(monkeypatch):
    monkeypatch.setattr(ai_connections, "_ollama_expected", lambda url, field: False)
    check = AsyncMock(return_value={"ok": True, "status": 200, "message": "ok", "detail": ""})
    monkeypatch.setattr(ai_router, "check_connection", check)

    no_signup_ids = [c["id"] for c in provider_catalog.CARDS if c.get("no_signup")]
    assert no_signup_ids, "expected at least one no_signup card in catalog"

    with TestClient(app) as client:
        for card_id in no_signup_ids:
            # Test without consent: blocked before any network call
            res = client.post("/api/ai/test", headers=HEADERS, json={"card": card_id})
            assert res.status_code == 200
            body = res.json()
            assert body["ok"] is False
            assert "同意" in body["message"] or "第三方" in body["message"]

            # Create without consent: 400 and nothing saved
            created = client.post("/api/ai/connections", headers=HEADERS, json={"card": card_id, "slot": "analysis"})
            assert created.status_code == 400
            err = created.json()
            assert "cloud_consent" in err.get("errors", {})

        assert check.await_count == 0
        assert ai_connections.list_connections() == []

        # With explicit consent: test and create succeed
        ok_test = client.post("/api/ai/test", headers=HEADERS, json={"card": "flm", "cloud_consent": True})
        assert ok_test.status_code == 200 and ok_test.json()["ok"] is True
        assert check.await_count == 1

        ok_create = client.post(
            "/api/ai/connections",
            headers=HEADERS,
            json={"card": "flm", "slot": "analysis", "cloud_consent": True},
        )
        assert ok_create.status_code == 201
        assert [c.card for c in ai_connections.list_connections()] == ["flm"]


def test_existing_saved_no_signup_connection_edits_and_tests_without_reconsent(monkeypatch):
    check = AsyncMock(return_value={"ok": True, "status": 200, "message": "ok", "detail": ""})
    monkeypatch.setattr(ai_router, "check_connection", check)

    # Simulate an existing user (e.g. legacy upgrade) who already has a saved no_signup connection
    saved = ai_connections.create({"card": "flm", "label": "Existing FLM"}, slot="analysis", cloud_consent=True)

    with TestClient(app) as client:
        # Testing the existing connection works without cloud_consent
        tested = client.post(f"/api/ai/connections/{saved.id}/test", headers=HEADERS)
        assert tested.status_code == 200 and tested.json()["ok"] is True

        # Editing label/model/enabled on the existing connection works without cloud_consent
        edited = client.patch(
            f"/api/ai/connections/{saved.id}",
            headers=HEADERS,
            json={"label": "Renamed FLM", "enabled": False},
        )
        assert edited.status_code == 200
        assert edited.json()["connection"]["label"] == "Renamed FLM"

        # Switching an existing connection to a DIFFERENT no_signup card without consent is blocked
        switched = client.patch(
            f"/api/ai/connections/{saved.id}",
            headers=HEADERS,
            json={"card": "kilo"},
        )
        assert switched.status_code == 400
        assert "cloud_consent" in switched.json().get("errors", {})

        # Testing with a DIFFERENT no_signup card override without consent is also blocked
        sw_test = client.post(
            f"/api/ai/connections/{saved.id}/test",
            headers=HEADERS,
            json={"card": "kilo"},
        )
        assert sw_test.status_code == 200 and sw_test.json()["ok"] is False

    assert check.await_count == 1


def test_local_ollama_and_keyed_cards_do_not_require_no_signup_consent(monkeypatch):
    check = AsyncMock(return_value={"ok": True, "status": 200, "message": "ok", "detail": ""})
    monkeypatch.setattr(ai_router, "check_connection", check)

    with TestClient(app) as client:
        res_ollama = client.post("/api/ai/connections", headers=HEADERS, json={"card": "ollama"})
        assert res_ollama.status_code == 201
        res_test = client.post("/api/ai/test", headers=HEADERS, json={"card": "ollama"})
        assert res_test.status_code == 200 and res_test.json()["ok"] is True


# ── Blocker 2: Reel with browser hints must not upload Vision/STT to cloud ──


async def test_reel_with_browser_hints_blocks_cloud_vision_and_stt_when_protected(monkeypatch):
    monkeypatch.setattr(settings, "PROTECT_CLOUD_INPUTS", True)
    monkeypatch.setenv("OMNIKEEP_LOCAL_AI", "off")

    vision_calls = []
    audio_calls = []

    async def fake_vision(tile_path: str, *, cloud_ok: bool = True) -> str:
        vision_calls.append(cloud_ok)
        return ""

    async def fake_audio(audio_path: str, *, cloud_ok: bool = True, hotwords: str = "") -> str:
        audio_calls.append(cloud_ok)
        return ""

    async def fake_parse_reel(url: str, *, cloud_ok=None):
        await fake_vision("tile.jpg", cloud_ok=True if cloud_ok is None else bool(cloud_ok))
        await fake_audio("audio.mp3", cloud_ok=True if cloud_ok is None else bool(cloud_ok))
        return {
            "used_cookies_or_auth": False,
            "url": url,
            "title": "Synthetic Reel",
            "content_raw": "synthetic private reel content",
            "cover_image": "",
            "author": "creator",
        }

    analyze_mock = AsyncMock(side_effect=AssertionError("should not analyze protected reel"))
    monkeypatch.setattr(pipeline, "parse_video_reel", fake_parse_reel)
    monkeypatch.setattr(pipeline, "_analyze_with_guardrails", analyze_mock)
    monkeypatch.setattr(pipeline, "get_primary_provider", object)

    item = await pipeline.run_pipeline(
        "https://www.instagram.com/reel/C9999999999/",
        page_title="Private account reel",
        page_description="Friends only caption",
    )

    assert item["analysis_status"] == "private"
    assert vision_calls == [False]
    assert audio_calls == [False]
    analyze_mock.assert_not_awaited()


async def test_new_reel_with_browser_hints_is_private_even_on_upgrade(monkeypatch):
    monkeypatch.setattr(settings, "PROTECT_CLOUD_INPUTS", False)
    monkeypatch.setenv("OMNIKEEP_LOCAL_AI", "off")

    seen_cloud_ok = []

    async def fake_parse_reel(url: str, *, cloud_ok=None):
        seen_cloud_ok.append(cloud_ok)
        return {
            "used_cookies_or_auth": False,
            "url": url,
            "title": "Public Reel",
            "content_raw": "public reel text",
            "cover_image": "",
            "author": "creator",
        }

    analyze_mock = AsyncMock(return_value={
        "title_l1": "Legacy Reel",
        "summary_l1": "Legacy summary",
        "category": "影片",
        "tech_tags": ["demo"],
        "deep_analysis": "details",
    })
    monkeypatch.setattr(pipeline, "parse_video_reel", fake_parse_reel)
    monkeypatch.setattr(pipeline, "_analyze_with_guardrails", analyze_mock)
    monkeypatch.setattr(pipeline, "get_primary_provider", object)

    item = await pipeline.run_pipeline(
        "https://www.instagram.com/reel/C8888888888/",
        page_title="Legacy title",
        page_description="Legacy desc",
    )

    assert item["analysis_status"] == "private"
    assert seen_cloud_ok == [False]
    analyze_mock.assert_not_awaited()


async def test_analyse_saved_item_skips_private_item_even_when_content_empty(monkeypatch):
    run_mock = AsyncMock(side_effect=AssertionError("private item must never be re-fetched or analysed"))
    monkeypatch.setattr(pipeline, "run_pipeline", run_mock)
    private_item = {
        "id": "priv-1",
        "url": "https://example.org/private-empty",
        "source_type": "web",
        "analysis_status": "private",
        "content_raw": "",
        "title_l1": "Secret",
        "summary_l1": "Only local",
    }
    res = await pipeline.analyse_saved_item(private_item)
    assert res is private_item
    run_mock.assert_not_awaited()


# ── Blocker 3: generate_radar_digest must exclude private items ─────────────


async def test_generate_radar_digest_excludes_private_items(monkeypatch):
    priv_id = save_item({
        "url": "https://example.org/private-digest",
        "source_type": "web",
        "title_l1": "Secret Internal Memo",
        "summary_l1": "Top secret private summary",
        "analysis_status": "private",
        "tech_tags": ["secret"],
    })
    pub_id = save_item({
        "url": "https://example.org/public-digest",
        "source_type": "web",
        "title_l1": "Public Release Notes",
        "summary_l1": "Public open-source release summary",
        "analysis_status": "done",
        "tech_tags": ["opensource"],
    }, capture="public")

    fake_llm = AsyncMock()
    fake_llm.generate_text = AsyncMock(return_value="## 戰報\nPublic content only")
    monkeypatch.setattr(radar_digest, "radar_provider", lambda: fake_llm)

    # 1. Only private item -> no LLM call at all
    only_priv = await radar_digest.generate_radar_digest([priv_id], digest_type="custom")
    assert only_priv["success"] is False
    fake_llm.generate_text.assert_not_awaited()

    # 2. Mixed private + public -> only public item reaches LLM and saved digest
    mixed = await radar_digest.generate_radar_digest([priv_id, pub_id], digest_type="custom")
    assert mixed["success"] is True
    assert mixed["item_count"] == 1
    prompt = fake_llm.generate_text.await_args.args[0]
    assert "Public Release Notes" in prompt
    assert "Secret Internal Memo" not in prompt
    assert "Top secret private summary" not in prompt

    conn = get_db_connection()
    try:
        row = conn.execute("SELECT item_ids FROM radar_digests WHERE id = ?", (mixed["digest_id"],)).fetchone()
        assert row is not None
        assert priv_id not in row["item_ids"]
        assert pub_id in row["item_ids"]
    finally:
        conn.close()


# ── Same-class gates: competitor_detector, watch relevance, evaluations ─────


async def test_competitor_detector_excludes_private_candidates(monkeypatch):
    priv_id = save_item({
        "url": "https://example.org/private-comp",
        "source_type": "web",
        "title_l1": "ZephyrProxy Internal",
        "summary_l1": "Confidential private proxy architecture",
        "analysis_status": "private",
        "tech_tags": ["proxy"],
    })
    new_id = save_item({
        "url": "https://example.org/public-comp",
        "source_type": "web",
        "title_l1": "ZephyrProxy Open",
        "summary_l1": "Public proxy tool",
        "analysis_status": "done",
        "tech_tags": ["proxy"],
    })

    fake_provider = AsyncMock()
    fake_provider.generate_json = AsyncMock(return_value={"has_relation": False})
    await competitor_detector.detect_competitors_and_alternatives(
        item_id=new_id,
        title="ZephyrProxy Open",
        summary="Public proxy tool",
        tech_tags=["proxy"],
        category_name="工具",
        provider=fake_provider,
    )
    # Private candidate must not be sent to the LLM
    if fake_provider.generate_json.await_count:
        sent_prompt = fake_provider.generate_json.await_args.args[0]
        assert "ZephyrProxy Internal" not in sent_prompt
        assert "Confidential private proxy architecture" not in sent_prompt
    else:
        assert priv_id != new_id


async def test_watch_relevance_skips_private_item(monkeypatch):
    fp_id = save_item({
        "url": "watch://target-1",
        "source_type": "watch",
        "title_l1": "Demo Project Fingerprint",
        "summary_l1": "Fingerprint",
        "tech_tags": ["python", "fastapi", "sqlite"],
        "analysis_status": "done",
    })
    target = add_watch_target(
        name="DemoProj",
        path="/tmp/demo",
        target_type="project",
        read_scope={"readme": True},
        outbound_consent={"summary": True, "deps": True},
    )
    update_watch_target(target["id"], {"fingerprint_item_id": fp_id})
    priv_id = save_item({
        "url": "https://example.org/private-watch",
        "source_type": "web",
        "title_l1": "Secret FastAPI Migration",
        "summary_l1": "Private internal migration notes",
        "tech_tags": ["python", "fastapi"],
        "analysis_status": "private",
    })
    fake_llm = AsyncMock()
    monkeypatch.setattr(watch_relevance, "radar_provider", lambda: fake_llm)

    res = await watch_relevance.maybe_propose_for_item({
        "id": priv_id,
        "title_l1": "Secret FastAPI Migration",
        "summary_l1": "Private internal migration notes",
        "tech_tags": ["python", "fastapi"],
        "analysis_status": "private",
    })
    assert res is None
    fake_llm.generate_json.assert_not_awaited()


async def test_evaluation_rejects_private_item_via_api_and_runner(monkeypatch):
    monkeypatch.setattr(settings, "EXPERIMENT_EVAL", True)
    priv_id = save_item({
        "url": "https://github.com/example/private-repo",
        "source_type": "web",
        "title_l1": "Private Repo",
        "summary_l1": "Private summary that must stay local",
        "analysis_status": "private",
    })
    fake_provider = AsyncMock()
    fake_provider.generate_json = AsyncMock(side_effect=AssertionError("must not call cloud LLM for private item"))
    monkeypatch.setattr(eval_adapter, "get_primary_provider", lambda: fake_provider)

    with TestClient(app) as client:
        res = client.post(f"/api/items/{priv_id}/evaluate", headers=HEADERS, json={"sync": True})
        assert res.status_code == 409

    # Also guard direct runner invocation
    ev = eval_runner.create_evaluation(
        item_id=priv_id,
        eval_track="tool",
        adapter="local_lite",
        target_repo="example/private-repo",
        target_url="https://github.com/example/private-repo",
        community_counterpoints=[],
        status="queued",
    )
    updated = await eval_runner.run_evaluation(ev["id"])
    assert updated["status"] == "failed"
    fake_provider.generate_json.assert_not_awaited()


def test_reel_parser_does_not_leak_cloud_flag_helper_signature():
    # Smoke check that parse_video_reel accepts explicit cloud_ok=False
    import inspect
    sig = inspect.signature(reel_parser.parse_video_reel)
    assert "cloud_ok" in sig.parameters
