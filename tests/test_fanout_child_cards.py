"""A link named inside a saved page opens a card of its own only when it is a GitHub or Hugging Face
repository, and that card is marked as opened by OmniKeep, not as something the user saved.

On 2026-11-29 the production library had 8 cards the user never saved (vercel.com, netlify.com, cursor.sh,
openai.com/codex, tailscale.com, docs.anthropic.com, nixos.org, workers.cloudflare.com), all opened from
mentions in other cards and all labelled origin = manual."""
from __future__ import annotations

from contextlib import closing
from unittest.mock import AsyncMock

import pytest

from app import pipeline
from app.database import get_db_connection, get_item_by_id, save_item


@pytest.mark.parametrize("url", [
    "https://github.com/acme/agent-kit",
    "https://github.com/acme/agent-kit/tree/main/docs",
    "https://huggingface.co/acme/tiny-model",
    "https://huggingface.co/datasets/acme/tickets",
    "https://huggingface.co/spaces/acme/demo",
])
def test_repositories_open_their_own_card(url):
    assert pipeline.opens_own_card(url)


@pytest.mark.parametrize("url", [
    "https://vercel.com",
    "https://netlify.com",
    "https://cursor.sh",
    "https://openai.com/codex",
    "https://tailscale.com",
    "https://docs.anthropic.com",
    "https://nixos.org",
    "https://workers.cloudflare.com",
    "https://github.com/acme",
    "https://github.com/acme/agent-kit/issues/12",
    "https://huggingface.co/docs/transformers",
    "https://huggingface.co/acme",
    "ftp://github.com/acme/agent-kit",
    "",
])
def test_product_sites_and_non_repository_pages_do_not(url):
    assert not pipeline.opens_own_card(url)


SUB_ENTITIES = [
    {"name": "Vercel", "canonical_url": "https://vercel.com", "reason": "部署平台", "status": "verified"},
    {"name": "NixOS", "canonical_url": "https://nixos.org", "reason": "系統設定", "status": "verified"},
    {"name": "acme/agent-kit", "canonical_url": "https://github.com/acme/agent-kit", "reason": "文中的開源專案",
     "status": "verified"},
    {"name": "acme/tiny-model", "canonical_url": "https://huggingface.co/acme/tiny-model", "reason": "文中的模型",
     "status": "verified"},
]


class FakeProvider:
    async def generate_json(self, prompt, system_prompt):
        return {
            "category": "開源專案",
            "title_l1": "我的 agent 中台：本機長輪詢接單",
            "summary_l1": "作者用開源工具與一個小模型搭出 agent 自動化中台。",
            "tech_tags": ["Agent"],
            "deep_analysis": "## 最重要的 3 件事\n- **架構**：長輪詢\n- **部署**：Vercel\n- **模型**：小模型",
            "is_composite": True,
            "sub_entities": SUB_ENTITIES,
        }


@pytest.mark.asyncio
async def test_only_repositories_mentioned_in_a_saved_page_are_opened_and_marked_fanout(monkeypatch):
    page = {
        "url": "https://blog.example.com/agent-hub",
        "title": "我的 agent 中台",
        "author": "someone",
        "content_raw": "部署在 Vercel，系統用 NixOS，程式在 https://github.com/acme/agent-kit ，"
                       "模型是 https://huggingface.co/acme/tiny-model 。",
        "cover_image": "",
        "raw_html": "",
        "http_status": 200,
    }
    submitted = []
    monkeypatch.setattr(pipeline, "parse_web_page", AsyncMock(return_value=page))
    monkeypatch.setattr(pipeline, "get_primary_provider", lambda: FakeProvider())
    monkeypatch.setattr("app.research.competitor_detector.detect_competitors_and_alternatives", AsyncMock())
    monkeypatch.setattr(
        "app.research.tool_resolver.verify_explicit_url",
        AsyncMock(side_effect=lambda u, **kw: {"ok": True, "canonical_url": u}),
    )
    monkeypatch.setattr("app.background.follow_up_pool.submit", lambda fn: submitted.append(fn) or True)

    parent = await pipeline.run_pipeline("https://blog.example.com/agent-hub")

    with closing(get_db_connection()) as conn:
        cites = {r["target_canonical_url"]: r["target_item_id"] for r in conn.execute(
            "SELECT target_canonical_url, target_item_id FROM item_citations WHERE source_parent_id = ?",
            (parent["id"],))}
    # Every mention stays on the parent card ...
    assert set(cites) == {"https://vercel.com", "https://nixos.org", "https://github.com/acme/agent-kit",
                          "https://huggingface.co/acme/tiny-model"}
    # ... but only the two repositories are sent off to become cards of their own.
    assert len(submitted) == 2

    opened = []

    async def fake_run_pipeline(url, **kwargs):
        opened.append((url, kwargs.get("origin")))
        child_id = save_item({"url": url, "source_type": "web", "title_l1": url, "summary_l1": "",
                              "tech_tags": [], "origin": kwargs.get("origin", "manual")})
        return get_item_by_id(child_id)

    monkeypatch.setattr(pipeline, "run_pipeline", fake_run_pipeline)
    for factory in submitted:
        await factory()

    assert sorted(opened) == [("https://github.com/acme/agent-kit", "fanout"),
                              ("https://huggingface.co/acme/tiny-model", "fanout")]
    with closing(get_db_connection()) as conn:
        children = conn.execute(
            "SELECT i.url, i.origin FROM item_citations c JOIN items i ON i.id = c.target_item_id "
            "WHERE c.source_parent_id = ?", (parent["id"],)).fetchall()
    assert sorted((r["url"], r["origin"]) for r in children) == [
        ("https://github.com/acme/agent-kit", "fanout"), ("https://huggingface.co/acme/tiny-model", "fanout")]


@pytest.mark.asyncio
async def test_the_background_worker_itself_refuses_a_product_site(monkeypatch):
    run = AsyncMock()
    monkeypatch.setattr(pipeline, "run_pipeline", run)
    await pipeline._spawn_child_entity_background("parent", "cit_x", "Tailscale", "https://tailscale.com", "VPN")
    run.assert_not_awaited()
