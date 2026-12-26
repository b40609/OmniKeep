"""The bookmarklet's page title/description reach the pipeline instead of being dropped."""
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from app import pipeline
from app.config import settings
from app.database import get_item_by_id
from app.main import app
from app.routers import ingest

# What parse_web_page returns when the server only reaches a login wall (app/parsers/web.py).
LOGIN_WALL = {"title": "未知標題", "content_raw": "（未能擷取到網頁內文）", "cover_image": "",
              "author": "", "published_date": "", "raw_html": ""}


def _client():
    return TestClient(app, headers={"Authorization": f"Bearer {settings.API_KEY}"})


def test_ingest_api_hands_normalised_page_hints_to_the_pipeline(monkeypatch):
    run = AsyncMock(return_value={"id": "x"})
    monkeypatch.setattr(ingest, "run_pipeline", run)
    with _client() as client:
        res = client.post("/api/ingest", json={
            "content": "https://example.com/members/post",
            "page_title": "  會員限定\n文章  標題 ",
            "page_description": "長" * 5000,
        })
        assert res.status_code == 200
        client.post("/api/ingest", json={"content": "https://example.com/plain"})
    first, second = run.await_args_list
    assert first.kwargs == {"page_title": "會員限定 文章 標題", "page_description": "長" * 1000}
    assert second.kwargs == {"page_title": "", "page_description": ""}


async def _run(provider_result, **hints):
    provider = AsyncMock()
    provider.generate_json = AsyncMock(return_value=provider_result)
    with patch.object(pipeline, "get_primary_provider", return_value=provider), \
         patch.object(pipeline, "parse_web_page", AsyncMock(return_value=dict(LOGIN_WALL))):
        item = await pipeline.run_pipeline("https://example.com/members/post", **hints)
    return item, provider.generate_json


# The server got no text, so the analysis may only use what the browser saw, and says so
# (app/parsers/blocked.py, 2026-11-07).
async def test_legacy_browser_view_rescues_a_login_walled_page(monkeypatch):
    monkeypatch.setattr(settings, "PROTECT_CLOUD_INPUTS", False)
    item, generate = await _run({}, page_title="會員限定：Rust 非同步實戰", page_description="從 Tokio 到 io_uring 的效能比較")
    prompt = generate.await_args.args[0]
    saved = get_item_by_id(item["id"])
    assert saved["title_l1"] == "會員限定：Rust 非同步實戰"
    assert saved["summary_l1"] == pipeline.METADATA_ONLY_TAG + "從 Tokio 到 io_uring 的效能比較"
    assert "標題：會員限定：Rust 非同步實戰" in prompt
    assert "描述：從 Tokio 到 io_uring 的效能比較" in prompt
    assert "未能擷取到網頁內文" not in prompt


async def test_legacy_ai_analysis_still_wins_over_the_hints(monkeypatch):
    monkeypatch.setattr(settings, "PROTECT_CLOUD_INPUTS", False)
    item, _ = await _run({"title_l1": "AI 標題", "summary_l1": "AI 摘要"}, page_title="瀏覽器標題",
                         page_description="瀏覽器描述")
    assert (item["title_l1"], item["summary_l1"]) == ("AI 標題", pipeline.METADATA_ONLY_TAG + "AI 摘要")


async def test_without_hints_there_is_nothing_to_analyse():
    item, generate = await _run({})
    generate.assert_not_awaited()  # no AI analysis made up from an empty page
    assert item["title_l1"] == "example.com/members/post"
    assert item["summary_l1"].startswith(pipeline.FETCH_FAILED_TAG)


# The 新增 panel: text the owner chose to keep as a note stays a note, even when it is
# short and holds one address (which is otherwise read as a shared link).
def test_ingest_api_passes_the_note_choice_on_and_does_not_treat_the_text_as_an_address(monkeypatch):
    run = AsyncMock(return_value={"id": "x"})
    monkeypatch.setattr(ingest, "run_pipeline", run)
    with _client() as client:
        res = client.post("/api/ingest", json={"content": "http://127.0.0.1/admin 這個位址要記得關", "as_note": True})
        assert res.status_code == 200
        # Without the choice the same text is an address to fetch, and a private one is refused.
        assert client.post("/api/ingest", json={"content": "http://127.0.0.1/admin 這個位址要記得關"}).status_code == 400
    assert run.await_count == 1
    assert run.await_args.kwargs["as_note"] is True


async def test_a_note_with_one_address_is_saved_as_the_note_not_as_that_page():
    text = "這篇值得再看 https://example.com/members/post"
    provider = AsyncMock()
    provider.generate_json = AsyncMock(return_value={"title_l1": "值得再看的文章", "summary_l1": "一則筆記"})
    fetch = AsyncMock(return_value=dict(LOGIN_WALL))
    with patch.object(pipeline, "get_primary_provider", return_value=provider), \
         patch.object(pipeline, "parse_web_page", fetch):
        assert pipeline.extract_target_url(text) == "https://example.com/members/post"
        item = await pipeline.run_pipeline(text, as_note=True)
    fetch.assert_not_awaited()
    saved = get_item_by_id(item["id"])
    assert saved["source_type"] == "snippet"
    assert saved["content_raw"] == text


async def test_new_browser_capture_is_kept_off_cloud():
    item, generate = await _run({}, page_title="Synthetic private title", page_description="synthetic description")
    generate.assert_not_awaited()
    assert item["analysis_status"] == "private"
    assert item["title_l1"] == "Synthetic private title"
    assert "synthetic description" in item["summary_l1"]
