"""What the radar finds stays in the radar until the owner keeps it (2026-11-29, D1).

The main inbox is get_items(origin="curated"). A radar card, and any card that comes out of one, is
not in it until the owner stars it or chooses 想看 (swipe_up) in the deck. Three older changes had
let the radar's own picks through: child cards for mentioned repositories (39b32ed, from before the
radar), the radar starring its high scorers (535bf77), and the inbox being "not radar, or starred"
(02c093a). In production that came to about 470 child cards nobody swiped."""
from __future__ import annotations

from contextlib import closing
from unittest.mock import AsyncMock

import pytest

from app import pipeline
from app.database import (get_db_connection, get_item_by_id, get_items, get_status_counts, record_swipe,
                          save_item)
from app.radar import scheduler


def _ids(**filters) -> set:
    return {row["id"] for row in get_items(limit=500, **filters)}


def _radar_card(title: str = "雷達找到的文章", **extra) -> str:
    return save_item({"url": f"https://radar.example.com/{title}", "source_type": "web", "category_name": "AI",
                      "title_l1": title, "summary_l1": "摘要", "tech_tags": ["Agent"], "origin": "radar",
                      "analysis_status": "done", **extra})


class MentionsARepository:
    async def generate_json(self, prompt, system_prompt):
        return {
            "category": "開源專案",
            "title_l1": "某個 agent 框架發表新版",
            "summary_l1": "文章介紹一個開源 agent 框架。",
            "tech_tags": ["Agent"],
            "deep_analysis": "## 重點\n- **專案**：acme/agent-kit\n- **模型**：acme/tiny-model\n- **其他**：無",
            "is_composite": True,
            "sub_entities": [
                {"name": "acme/agent-kit", "canonical_url": "https://github.com/acme/agent-kit",
                 "reason": "文中的開源專案", "status": "verified"},
                {"name": "acme/tiny-model", "canonical_url": "https://huggingface.co/acme/tiny-model",
                 "reason": "文中的模型", "status": "verified"},
            ],
        }


@pytest.mark.asyncio
async def test_a_radar_card_naming_a_repository_opens_no_child_card(monkeypatch):
    page = {"url": "https://radar.example.com/agent-kit-release", "title": "agent-kit 新版",
            "author": "someone", "content_raw": "新版在 https://github.com/acme/agent-kit ，模型 "
            "https://huggingface.co/acme/tiny-model 。", "cover_image": "", "raw_html": "", "http_status": 200}
    submitted = []
    monkeypatch.setattr(pipeline, "parse_web_page", AsyncMock(return_value=page))
    monkeypatch.setattr(pipeline, "get_primary_provider", lambda: MentionsARepository())
    monkeypatch.setattr("app.research.competitor_detector.detect_competitors_and_alternatives", AsyncMock())
    monkeypatch.setattr(
        "app.research.tool_resolver.verify_explicit_url",
        AsyncMock(side_effect=lambda u, **kw: {"ok": True, "canonical_url": u}),
    )
    monkeypatch.setattr("app.background.follow_up_pool.submit", lambda fn: submitted.append(fn) or True)

    card = await pipeline.run_pipeline("https://radar.example.com/agent-kit-release", origin="radar")

    assert card["origin"] == "radar"
    with closing(get_db_connection()) as conn:
        cites = conn.execute("SELECT target_canonical_url, target_item_id FROM item_citations "
                             "WHERE source_parent_id = ?", (card["id"],)).fetchall()
        total = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
    # The mentions are kept on the card, as citations ...
    assert sorted((r["target_canonical_url"], r["target_item_id"]) for r in cites) == [
        ("https://github.com/acme/agent-kit", None), ("https://huggingface.co/acme/tiny-model", None)]
    # ... and nothing is sent off to become a card of its own.
    assert submitted == [] and total == 1
    assert card["id"] not in _ids(origin="curated")
    assert get_status_counts()["inbox"] == 0
    assert card["id"] in _ids(origin="radar", is_read=False)


@pytest.mark.asyncio
async def test_the_same_page_saved_by_hand_still_opens_its_repositories(monkeypatch):
    """The rule is about the radar only: a page the owner saves keeps its child cards."""
    page = {"url": "https://blog.example.com/agent-kit", "title": "agent-kit", "author": "someone",
            "content_raw": "https://github.com/acme/agent-kit", "cover_image": "", "raw_html": "",
            "http_status": 200}
    submitted = []
    monkeypatch.setattr(pipeline, "parse_web_page", AsyncMock(return_value=page))
    monkeypatch.setattr(pipeline, "get_primary_provider", lambda: MentionsARepository())
    monkeypatch.setattr("app.research.competitor_detector.detect_competitors_and_alternatives", AsyncMock())
    monkeypatch.setattr(
        "app.research.tool_resolver.verify_explicit_url",
        AsyncMock(side_effect=lambda u, **kw: {"ok": True, "canonical_url": u}),
    )
    monkeypatch.setattr("app.background.follow_up_pool.submit", lambda fn: submitted.append(fn) or True)

    await pipeline.run_pipeline("https://blog.example.com/agent-kit")
    assert len(submitted) == 2


@pytest.mark.asyncio
async def test_a_high_scoring_radar_card_is_not_starred_into_the_inbox(monkeypatch):
    card_id = _radar_card("高分雷達卡")
    monkeypatch.setattr(scheduler, "run_pipeline", AsyncMock(return_value=get_item_by_id(card_id)))
    monkeypatch.setattr(scheduler, "score_item_detailed",
                        lambda tags, tier=2: {"score": 9.5, "reasons": ["主題加權"], "blocked": False})
    monkeypatch.setattr(scheduler, "cluster_item_to_event", lambda item: None)

    item = await scheduler._analyze_candidate("https://radar.example.com/高分雷達卡", tier=1)

    assert item is not None and item["high_score"] is True                     # the radar's pick still shows as a flag ...
    saved = get_item_by_id(card_id)
    assert saved is not None
    assert saved["is_starred"] == 0 and saved["is_read"] == 0   # ... but nothing is starred for the owner
    assert card_id not in _ids(origin="curated")
    assert card_id in _ids(origin="radar", is_read=False)
    with closing(get_db_connection()) as conn:
        assert conn.execute("SELECT COUNT(*) FROM behavior_events WHERE item_id = ?", (card_id,)).fetchone()[0] == 0


def test_kept_in_the_deck_the_card_moves_to_the_inbox():
    kept, starred, skipped, untouched = (_radar_card(t) for t in ("想看", "加星", "略過", "沒動"))
    manual = save_item({"url": "https://blog.example.com/mine", "source_type": "web", "title_l1": "我收的",
                        "summary_l1": "", "tech_tags": [], "origin": "manual"})
    record_swipe("swipe_up", kept)
    record_swipe("swipe_star", starred)
    record_swipe("swipe_down", skipped)

    inbox = _ids(origin="curated", is_read=False)
    assert inbox == {manual, kept}                       # 想看: unread, in the inbox
    assert starred in _ids(origin="curated") and starred in _ids(is_starred=True)
    assert skipped not in _ids(origin="curated") and untouched not in _ids(origin="curated")
    assert _ids(origin="radar", is_read=False) == {untouched}
    assert (get_item_by_id(kept) or {})["kept_by_owner"] == 1
    assert (get_item_by_id(untouched) or {})["kept_by_owner"] == 0
    counts = get_status_counts()
    assert counts["inbox"] == 2 and counts["radar"] == 1
