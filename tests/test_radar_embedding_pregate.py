"""Tests for Step 2: batch embeddings, embedding-assisted radar pre-gate,
corpus-aware ranking, weekly radar metrics, and gold.jsonl evaluation."""

from __future__ import annotations

import math
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from app.config import settings
from app.database import (
    get_item_by_id,
    record_swipe,
    save_citation,
    save_item,
    save_radar_digest,
    save_radar_source,
    set_interest_profile,
    update_radar_settings,
)
from app.radar import pregate, scheduler
from app.radar.adapters.base import RawFeedItem
from app.radar.metrics import (
    compute_radar_metrics,
    evaluate_gold_dataset,
    format_radar_metrics_markdown,
)
from app.radar.pregate import (
    InterestCorpus,
    combine_pregate_score,
    infer_source_tier,
    load_interest_corpus,
    load_interest_corpus_async,
    score_candidates_with_embeddings,
)
from app.radar.recommender import rank_items_with_exploration, score_item_detailed
from app.vector import (
    LOCAL_EMBEDDING_MODEL,
    generate_embeddings_batch,
    store_item_embedding,
)


def _unit_vec(hot_idx: int, dim: int = 8) -> list[float]:
    v = [0.0] * dim
    v[hot_idx] = 1.0
    return v


# ── 1. Batch Embeddings ───────────────────────────────────────


@pytest.mark.asyncio
async def test_generate_embeddings_batch_preserves_order_and_blanks():
    vecs, model = await generate_embeddings_batch(["Claude Code MCP", "", "Rust async runtime"])
    assert model == LOCAL_EMBEDDING_MODEL
    assert len(vecs) == 3
    assert any(x != 0.0 for x in vecs[0])
    assert all(x == 0.0 for x in vecs[1])
    assert any(x != 0.0 for x in vecs[2])


@pytest.mark.asyncio
async def test_ollama_batch_embeddings_normalizes_and_chunks(monkeypatch):
    from app import vector

    monkeypatch.setattr(vector, "EMBED_BATCH_SIZE", 2)
    calls: list[list[str]] = []

    async def fake_post(self, url, json=None, **kwargs):
        assert json is not None
        inputs = json["input"]
        calls.append(inputs)
        # Return 6-dim raw vectors that should be sliced to dim=4 and unit-normalized
        embs = [[float(i + 1), 0.0, 0.0, 0.0, 9.0, 9.0] for i in range(len(inputs))]
        return httpx.Response(200, json={"embeddings": embs})

    with patch("httpx.AsyncClient.post", new=fake_post):
        from app import outbound
        out = await outbound.run(outbound.Source("測試"), vector._ollama_embeddings_batch, ["a", "b", "c"], dim=4, is_query=False, model="qwen3-embedding:8b")

    assert len(calls) == 2
    assert calls == [["a", "b"], ["c"]]
    assert out is not None and len(out) == 3
    for vec in out:
        assert len(vec) == 4
        assert math.isclose(vec[0], 1.0, rel_tol=1e-5)


@pytest.mark.asyncio
async def test_remote_batch_embeddings_sorts_by_index():
    from app import vector

    async def fake_post(self, url, headers=None, json=None, **kwargs):
        return httpx.Response(
            200,
            json={
                "data": [
                    {"index": 1, "embedding": [0.0, 3.0, 0.0, 0.0]},
                    {"index": 0, "embedding": [4.0, 0.0, 0.0, 0.0]},
                ]
            },
        )

    with patch("httpx.AsyncClient.post", new=fake_post):
        from app import outbound
        source = outbound.Source("測試", draft="https://api.example.com/v1")
        out = await outbound.run(source, vector._remote_embeddings_batch,
            ["first", "second"],
            dim=4,
            api_url="https://api.example.com/v1/embeddings",
            api_key="test-key",
            model="text-embedding-3-small",
        )

    assert out is not None and len(out) == 2
    assert math.isclose(out[0][0], 1.0, rel_tol=1e-5)
    assert math.isclose(out[1][1], 1.0, rel_tol=1e-5)


# ── 2. Interest Corpus, Model Guard & Tier Inference ──────────


def test_load_interest_corpus_filters_origin_quarantine_and_model():
    manual_id = save_item({
        "url": "https://example.com/manual-agent",
        "title_l1": "Manual AI Agent Guide",
        "origin": "manual",
        "analysis_status": "done",
        "category_name": "AI",
    })
    radar_unkept_id = save_item({
        "url": "https://example.com/radar-unkept",
        "title_l1": "Untouched Radar Story",
        "origin": "radar",
        "analysis_status": "done",
        "category_name": "AI",
    })
    radar_kept_id = save_item({
        "url": "https://example.com/radar-kept",
        "title_l1": "Swiped Up Radar Story",
        "origin": "radar",
        "analysis_status": "done",
        "category_name": "AI",
    })
    quarantine_id = save_item({
        "url": "https://example.com/junk",
        "title_l1": "Quarantine Junk",
        "origin": "manual",
        "analysis_status": "done",
        "category_name": "隔離區",
    })
    record_swipe("swipe_up", radar_kept_id)

    store_item_embedding(manual_id, _unit_vec(0), model=LOCAL_EMBEDDING_MODEL)
    store_item_embedding(radar_unkept_id, _unit_vec(1), model=LOCAL_EMBEDDING_MODEL)
    store_item_embedding(radar_kept_id, _unit_vec(2), model=LOCAL_EMBEDDING_MODEL)
    store_item_embedding(quarantine_id, _unit_vec(3), model=LOCAL_EMBEDDING_MODEL)

    corpus = load_interest_corpus(model=LOCAL_EMBEDDING_MODEL)
    assert corpus is not None
    assert set(corpus.item_ids) == {manual_id, radar_kept_id}
    assert radar_unkept_id not in corpus.item_ids
    assert quarantine_id not in corpus.item_ids
    # Another model space returns None rather than mixing vectors
    assert load_interest_corpus(model="qwen3-embedding:8b") is None


@pytest.mark.asyncio
async def test_load_interest_corpus_async_falls_back_to_interest_profile():
    set_interest_profile("專注於 Claude Code、AI Agent 與 SQLite")
    corpus = await load_interest_corpus_async()
    assert corpus is not None
    assert corpus.source == "profile"
    assert corpus.size == 1


@pytest.mark.asyncio
async def test_score_candidates_skips_embedding_on_model_mismatch(monkeypatch):
    import numpy as np

    corpus = InterestCorpus(
        model="qwen3-embedding:8b",
        dim=4,
        vectors=np.asarray([[1.0, 0.0, 0.0, 0.0]], dtype=np.float32),
        weights=np.asarray([1.0], dtype=np.float32),
        item_ids=["m1"],
    )
    monkeypatch.setattr(
        pregate,
        "generate_embeddings_batch",
        AsyncMock(return_value=([[1.0, 0.0, 0.0, 0.0]], LOCAL_EMBEDDING_MODEL)),
    )
    sims = await score_candidates_with_embeddings(["Candidate A"], corpus)
    assert sims == [None]


def test_combine_pregate_score_and_tier_inference():
    assert combine_pregate_score(-999.0, tier=1, embedding_sim=0.95) == -999.0
    assert combine_pregate_score(1.0, tier=2, embedding_sim=None) == 1.0
    assert combine_pregate_score(1.0, tier=1, embedding_sim=0.5) == round((1.0 + 2.0 * 0.5) * 1.25, 3)

    sources = [
        {"url": "https://github.com/anthropics/claude-code/releases.atom", "tier": 1},
        {"url": "https://github.com/fastapi/fastapi", "tier": 2},
        {"url": "https://cursor.com/changelog/rss.xml", "tier": 1},
        {"url": "https://www.youtube.com/feeds/videos.xml?channel_id=UC123", "tier": 1},
    ]
    assert infer_source_tier("https://github.com/anthropics/claude-code/releases/tag/v2.0", sources) == 1
    assert infer_source_tier("https://github.com/fastapi/fastapi/releases/tag/0.165.0", sources) == 2
    assert infer_source_tier("https://github.com/unknown/repo/releases/tag/v1", sources, default=2) == 2
    assert infer_source_tier("https://cursor.com/changelog/2026-12", sources) == 1
    # Generic multi-tenant host must not inherit another channel's tier
    assert infer_source_tier("https://www.youtube.com/watch?v=abc", sources, default=2) == 2


# ── 3. Scheduler Budget Allocation: High-Sim Beats Low-Sim Pending ──


@pytest.mark.asyncio
async def test_high_similarity_fresh_candidate_outranks_low_similarity_pending(monkeypatch):
    # Seed a manual collection item in embedding direction 0
    manual_id = save_item({
        "url": "https://example.com/my-agent-workflow",
        "title_l1": "Claude Code Agent Verification",
        "origin": "manual",
        "analysis_status": "done",
    })
    store_item_embedding(manual_id, _unit_vec(0), model=LOCAL_EMBEDDING_MODEL)

    # Pre-existing low-relevance pending stubs (created earlier)
    for slug, title in [
        ("cancer-1", "Pan-Cancer Biomarker Study"),
        ("cancer-2", "Ocean Salinity Forecasting"),
        ("cancer-3", "Medieval Coin Metallurgy"),
    ]:
        scheduler._save_deferred_stub(
            RawFeedItem(url=f"https://papers.example/{slug}", title=title, content="", source_id="s2", source_type="rss")
        )

    # Fresh high-relevance candidate arriving in this cycle
    fresh_hit = RawFeedItem(
        url="https://github.com/anthropics/claude-code/releases/tag/v9.9.9",
        title="Claude Code v9.9.9 Release",
        content="New agent verification loop",
        source_id="s1",
        source_type="rss",
    )
    fresh_noise = RawFeedItem(
        url="https://misc.example/gardening",
        title="Spring Tulip Gardening Tips",
        content="Soil pH guide",
        source_id="s2",
        source_type="rss",
    )

    async def fake_batch(texts, is_query=False):
        vecs = []
        for t in texts:
            if "Claude Code" in t:
                vecs.append(_unit_vec(0))  # sim = 1.0 with manual corpus
            else:
                vecs.append(_unit_vec(5))  # sim = 0.0 with manual corpus
        return vecs, LOCAL_EMBEDDING_MODEL

    class FakeAdapter:
        async def fetch_latest(self, src):
            return [fresh_hit] if src["id"] == "s1" else [fresh_noise]

    analyzed_urls: list[str] = []

    async def fake_analyze(url: str, tier: int = 2):
        analyzed_urls.append(url)
        iid = save_item({
            "url": url,
            "title_l1": f"Done {url}",
            "summary_l1": "summary",
            "tech_tags": ["AI"],
            "origin": "radar",
            "analysis_status": "done",
        })
        return get_item_by_id(iid)

    update_radar_settings(max_analyze_per_cycle=1, notification_mode="silent")
    monkeypatch.setattr(pregate, "generate_embeddings_batch", fake_batch)
    monkeypatch.setattr(
        scheduler,
        "get_all_radar_sources",
        lambda only_active=True: [
            {"id": "s1", "name": "Claude Code", "source_type": "rss", "url": "https://github.com/anthropics/claude-code/releases.atom", "tier": 1},
            {"id": "s2", "name": "Misc", "source_type": "rss", "url": "https://misc.example/feed", "tier": 2},
        ],
    )
    monkeypatch.setattr(scheduler, "get_adapter", lambda st: FakeAdapter())
    monkeypatch.setattr(scheduler, "is_source_due", lambda src, force=False: True)
    monkeypatch.setattr(scheduler, "_analyze_candidate", fake_analyze)
    monkeypatch.setattr("app.background.follow_up_pool.submit", lambda fn: True)

    res = await scheduler.run_radar_cycle(force=True, auto_digest=False)

    assert analyzed_urls == [fresh_hit.url]
    assert res["embedding_pregate"]["used"] is True
    assert res["embedding_pregate"]["corpus_size"] == 1
    assert res["new_items_count"] == 1


# ── 4. Recommender Integrates Stored Embedding Similarity ─────


def test_recommender_uses_stored_embedding_similarity_and_explains():
    manual_id = save_item({
        "url": "https://example.com/m-vec",
        "title_l1": "Manual Focus",
        "origin": "manual",
        "analysis_status": "done",
    })
    close_id = save_item({
        "url": "https://example.com/r-close",
        "title_l1": "Close Radar Item",
        "origin": "radar",
        "analysis_status": "done",
    })
    far_id = save_item({
        "url": "https://example.com/r-far",
        "title_l1": "Far Radar Item",
        "origin": "radar",
        "analysis_status": "done",
    })

    store_item_embedding(manual_id, _unit_vec(0), model=LOCAL_EMBEDDING_MODEL)
    store_item_embedding(close_id, _unit_vec(0), model=LOCAL_EMBEDDING_MODEL)
    store_item_embedding(far_id, _unit_vec(4), model=LOCAL_EMBEDDING_MODEL)

    # Without embedding_sim, score_item_detailed stays backward-compatible
    plain = score_item_detailed(["UntrainedTag"], tier=2)
    assert plain["score"] == 1.0
    assert plain["embedding_sim"] is None

    ranked = rank_items_with_exploration(
        [
            {"id": far_id, "tech_tags": ["UntrainedTag"], "tier": 2, "title_l1": "Far"},
            {"id": close_id, "tech_tags": ["UntrainedTag"], "tier": 2, "title_l1": "Close"},
        ],
        exploration_ratio=0.0,
    )
    assert [it["id"] for it in ranked] == [close_id, far_id]
    assert ranked[0]["radar_score"] > ranked[1]["radar_score"]
    assert any("語意貼近收藏文庫" in r for r in ranked[0]["reasons"])


# ── 5. Weekly Radar Metrics, API Endpoint & Gold Evaluator ────


@pytest.mark.asyncio
async def test_radar_metrics_excludes_competitors_and_exposes_api():
    from app.main import app

    save_radar_source({
        "name": "Official Blog",
        "source_type": "rss",
        "url": "https://claude.dev/rss.xml",
        "tier": 1,
    })
    # Radar captured the original article earlier
    save_item({
        "url": "https://claude.dev/blog/verification",
        "title_l1": "How Claude Code thinks about verification",
        "origin": "radar",
        "analysis_status": "done",
        "created_at": "2026-12-01T08:00:00+00:00",
    })
    radar_comp_id = save_item({
        "url": "https://aihot.news/items/competitor-story",
        "title_l1": "Unrelated Competitor Workflow",
        "origin": "radar",
        "analysis_status": "done",
        "created_at": "2026-12-01T08:00:00+00:00",
    })
    # Manual secondary #1: links to the exact original article -> valid hit
    m_hit = save_item({
        "url": "https://x.com/user/status/11111",
        "title_l1": "Thread about verification",
        "content_raw": "Great read: https://claude.dev/blog/verification?utm_source=x",
        "origin": "manual",
        "analysis_status": "done",
        "created_at": "2026-12-02T08:00:00+00:00",
    })
    # Manual secondary #2: only has a [庫內競品] citation -> must NOT count as preemption hit
    m_comp = save_item({
        "url": "https://www.youtube.com/watch?v=abc123xyz00",
        "title_l1": "ECC Video",
        "content_raw": "Repo: https://github.com/someone/ecc",
        "origin": "manual",
        "analysis_status": "done",
        "created_at": "2026-12-02T10:00:00+00:00",
    })
    save_citation({
        "source_parent_id": m_comp,
        "target_item_id": radar_comp_id,
        "target_canonical_url": "https://aihot.news/items/competitor-story",
        "target_name": "Competitor",
        "mention_context": "[庫內競品] 不同專案的對照",
    })
    save_radar_digest({
        "title": "Daily Digest",
        "digest_type": "daily",
        "markdown_content": "# Digest",
        "item_ids": [radar_comp_id],
    })

    metrics = compute_radar_metrics(days=30, since_iso="2026-11-29T00:00:00+00:00")
    assert metrics["preemption"]["window_hits"] == 1
    assert metrics["preemption"]["window_total"] == 2
    assert metrics["preemption"]["hits"][0]["manual_item_id"] == m_hit
    assert metrics["digest_precision"]["status"] == "insufficient_swipes"
    assert metrics["digest_precision"]["precision"] is None

    md = format_radar_metrics_markdown(metrics)
    assert "二手搶先率" in md
    assert "待累積滑卡" in md

    transport = ASGITransport(app=app)
    async with AsyncClient(
        transport=transport,
        base_url="http://test",
        headers={"Authorization": f"Bearer {settings.API_KEY}"},
    ) as client:
        # 2026-12-10 退役：/api/radar/metrics 無呼叫者，路由已移除（compute_radar_metrics 仍供 scripts/radar_metrics.py 使用）
        resp = await client.get("/api/radar/metrics?days=7")
        assert resp.status_code == 404


def test_evaluate_gold_dataset_excludes_ambiguous_and_reports_tpr_tnr():
    gold = [
        {"title": "A", "score": 3.2, "label": "push"},
        {"title": "B", "score": 2.5, "label": "push"},
        {"title": "C", "score": 1.2, "label": "push"},
        {"title": "D", "score": 1.1, "label": "skip"},
        {"title": "E", "score": 2.9, "label": "skip"},
        {"title": "F", "score": 2.1, "label": "ambiguous"},
    ]
    res = evaluate_gold_dataset(gold, lambda r: r["score"], threshold=2.0)
    assert res["evaluated_count"] == 5
    assert res["ambiguous_excluded"] == 1
    assert res["tp"] == 2 and res["fn"] == 1
    assert res["tn"] == 1 and res["fp"] == 1
    assert math.isclose(res["tpr"], 2 / 3, abs_tol=1e-4)
    assert math.isclose(res["tnr"], 0.5, abs_tol=1e-4)
    assert math.isclose(res["precision_at_10"], 0.6, abs_tol=1e-4)


# ── 6. Review-Hardened Edge Cases ─────────────────────────────


@pytest.mark.asyncio
async def test_backfill_pending_caps_attempts_at_budget_even_on_errors(monkeypatch):
    for i in range(5):
        scheduler._save_deferred_stub(
            RawFeedItem(
                url=f"https://flaky.example/p{i}",
                title=f"Flaky {i}",
                content="",
                source_id="s1",
                source_type="rss",
            )
        )
    attempts: list[str] = []

    async def always_fail(url: str, tier: int = 2):
        attempts.append(url)
        raise RuntimeError("boom")

    monkeypatch.setattr(scheduler, "_analyze_candidate", always_fail)
    res = await scheduler._backfill_pending(budget=2)
    assert res == []
    assert len(attempts) == 2


@pytest.mark.asyncio
async def test_score_candidates_degrades_on_invalid_url_error(monkeypatch):
    import numpy as np

    corpus = InterestCorpus(
        model="qwen3-embedding:8b",
        dim=4,
        vectors=np.asarray([[1.0, 0.0, 0.0, 0.0]], dtype=np.float32),
        weights=np.asarray([1.0], dtype=np.float32),
        item_ids=["m1"],
    )
    monkeypatch.setattr(
        pregate,
        "generate_embeddings_batch",
        AsyncMock(side_effect=httpx.InvalidURL("bad url")),
    )
    sims = await score_candidates_with_embeddings(["Candidate A"], corpus)
    assert sims == [None]


def test_stored_item_scoring_excludes_self_from_corpus():
    from app.radar.pregate import score_stored_items_with_corpus

    manual_id = save_item({
        "url": "https://example.com/m-ortho",
        "title_l1": "Manual Orthogonal",
        "origin": "manual",
        "analysis_status": "done",
    })
    swiped_radar_id = save_item({
        "url": "https://example.com/r-swiped",
        "title_l1": "Swiped Radar Item",
        "origin": "radar",
        "analysis_status": "done",
    })
    record_swipe("swipe_up", swiped_radar_id)

    # Place manual and swiped radar on orthogonal axes: self-comparison would score 1.0,
    # whereas excluding self yields 0.0 against the orthogonal manual item.
    store_item_embedding(manual_id, _unit_vec(0), model=LOCAL_EMBEDDING_MODEL)
    store_item_embedding(swiped_radar_id, _unit_vec(3), model=LOCAL_EMBEDDING_MODEL)

    corpus = load_interest_corpus(model=LOCAL_EMBEDDING_MODEL)
    assert corpus is not None and swiped_radar_id in corpus.item_ids
    sims = score_stored_items_with_corpus([swiped_radar_id], corpus)
    assert sims[swiped_radar_id] == 0.0
