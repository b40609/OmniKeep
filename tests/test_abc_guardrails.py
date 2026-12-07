"""Regression tests for A+C guardrails: X Article expansion, URL verification (F1②),
Telegram button/section guards (F7), LaTeX/control-char cleanup (F12), non-GitHub arch drop (F13),
merged-item list ordering, and YouTube original-video follow-up + long-transcript + technical depth (F3/F4/F5)."""
import asyncio
from contextlib import closing
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app import pipeline
from app.bot.telegram_bot import TelegramBot
from app.database import get_db_connection, get_items, save_item, update_item_field
from app.parsers import x_posts
from app.parsers.transcript import Transcript, _truncate_transcript
from app.parsers.youtube import extract_original_video_url
from app.research import tool_resolver
from app.research.tool_resolver import (
    is_valid_http_url,
    resolve_mentioned_tools,
    sanitize_telegram_button_url,
)
from app.zh_text import clean_model_artifacts


# ── A1: X Article expansion (direct & quoted) ──────────────────────────────────

class _FakeResp:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body

    def json(self):
        return self._body


def _fx_routes(routes, asked):
    class Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, url, params=None):
            asked.append(url)
            for key, val in routes.items():
                if key in url:
                    return _FakeResp(*val)
            return _FakeResp(404, {})

    return Client


def test_x_parser_expands_direct_and_quoted_x_articles(monkeypatch):
    asked = []
    thread_payload = {
        "status": {
            "id": "900001",
            "text": "必看深度長文！",
            "created_at": "Sat Dec 05 08:57:00 +0000 2026",
            "author": {"name": "G哥", "screen_name": "goan999999"},
            "media": {},
            "replies": 0,
            "quote": {
                "id": "800001",
                "text": "The full agent stack https://x.com/i/article/2120112797426020352",
                "created_at": "Tue Nov 10 19:00:00 +0000 2026",
                "author": {"name": "seeco", "screen_name": "seeconvm"},
                "media": {},
            },
        },
        "thread": [],
    }
    quoted_v1_payload = {
        "tweet": {
            "id": "800001",
            "text": "The full agent stack https://x.com/i/article/2120112797426020352",
            "author": {"name": "seeco", "screen_name": "seeconvm"},
            "article": {
                "title": "Prompt, Context, Harness, Loop, Graph",
                "content": {
                    "blocks": [
                        {"text": "Real talk: you are its loop."},
                        {"text": "The harness has eight jobs."},
                    ]
                },
            },
        }
    }
    monkeypatch.setattr(
        x_posts,
        "public_http_client",
        _fx_routes({"/2/thread/900001": (200, thread_payload), "/seeconvm/status/800001": (200, quoted_v1_payload)}, asked),
    )

    page = asyncio.run(x_posts.parse_x_post("https://x.com/goan999999/status/900001"))
    assert page is not None
    assert "## 引用 X Article 完整原文" in page["content_raw"]
    assert "# Prompt, Context, Harness, Loop, Graph" in page["content_raw"]
    assert "The harness has eight jobs." in page["content_raw"]
    assert any("/seeconvm/status/800001" in u for u in asked)


def test_x_parser_keeps_direct_article_even_when_tweet_text_is_empty():
    data = {
        "tweet": {
            "id": "777001",
            "text": "",
            "author": {"name": "Addy", "screen_name": "addyosmani"},
            "article": {
                "title": "Your Ambition is your Agent's Bottleneck.",
                "content": {"blocks": [{"text": "Divide your estimate by 30."}]},
            },
        }
    }
    post = x_posts.from_fxtwitter(data)
    assert post is not None
    rendered = x_posts.render(post)
    assert "## X Article 完整原文" in rendered
    assert "Divide your estimate by 30." in rendered


# ── A2 + F1② + F7: URL syntax guard, explicit URL verification, Telegram buttons & grouping ──

@pytest.mark.parametrize("bad_url", [
    "",
    "https://github.com/minglink/dsh-j…",
    "https://github.com/owner/repo...",
    "https://example.com/has space",
    "https://example.com/bad\nline",
    "ftp://example.com/file",
    "https://localhost/internal",
])
def test_invalid_or_truncated_urls_are_rejected(bad_url):
    assert not is_valid_http_url(bad_url)
    assert sanitize_telegram_button_url(bad_url) == ""


def test_sanitize_telegram_button_url_encodes_unicode_path_and_strips_fragment():
    encoded = sanitize_telegram_button_url("https://zh.wikipedia.org/wiki/台灣#歷史")
    assert encoded.startswith("https://zh.wikipedia.org/wiki/%")
    assert "#" not in encoded
    assert all(ord(c) <= 127 for c in encoded)


@pytest.mark.asyncio
async def test_f1_explicit_urls_are_verified_before_marking_verified():
    tool_resolver._URL_VERIFY_CACHE.clear()

    async def fake_get(url, **kwargs):
        resp = MagicMock()
        if "repos/trycua/cua" in url:
            resp.status_code = 200
            resp.json.return_value = {
                "html_url": "https://github.com/trycua/cua",
                "full_name": "trycua/cua",
                "stargazers_count": 4200,
            }
            return resp
        if "repos/fake/missing" in url:
            resp.status_code = 404
            return resp
        resp.status_code = 404
        return resp

    async def fake_head(url, **kwargs):
        resp = MagicMock()
        resp.status_code = 404 if "hallucinated.example" in url else 200
        return resp

    mock_client = AsyncMock()
    mock_client.get.side_effect = fake_get
    mock_client.head.side_effect = fake_head
    mock_client.__aenter__.return_value = mock_client
    mock_client.__aexit__.return_value = None

    ai_result = {
        "sub_entities": [
            {"name": "dsh", "canonical_url": "https://github.com/minglink/dsh-j…", "reason": "截斷網址"},
            {"name": "cua", "canonical_url": "https://github.com/trycua/cua", "reason": "桌面操控"},
            {"name": "ghost", "canonical_url": "https://github.com/fake/missing", "reason": "不存在倉庫"},
            {"name": "hallu", "canonical_url": "https://hallucinated.example/tool", "reason": "模型自填"},
        ]
    }

    with patch("app.research.tool_resolver.public_http_client", return_value=mock_client):
        resolved = await resolve_mentioned_tools(
            "原文提到 https://github.com/trycua/cua", "工具整理", ai_result
        )

    by_name = {r["name"].lstrip("📦🤗 "): r for r in resolved}
    assert by_name["dsh"]["status"] == "unverified"
    assert by_name["dsh"]["canonical_url"] == ""
    assert "[待確認]" in by_name["dsh"]["reason"]

    assert by_name["cua"]["status"] == "verified"
    assert by_name["cua"]["stars"] == 4200
    assert by_name["cua"]["canonical_url"] == "https://github.com/trycua/cua"

    assert by_name["ghost"]["status"] == "unverified"
    assert by_name["ghost"]["canonical_url"] == ""

    assert by_name["hallu"]["status"] == "unverified"
    assert by_name["hallu"]["canonical_url"] == ""


def test_telegram_groups_oss_vs_services_and_skips_truncated_button_urls():
    bot = TelegramBot(token="123456:dummy")
    item = {
        "id": "it_f7",
        "title_l1": "測試卡片",
        "category_name": "AI",
        "source_type": "YOUTUBE",
        "author": "Tester",
        "summary_l1": "測試摘要",
        "tech_tags": ["AI"],
        "url": "https://youtu.be/abc12345678",
    }
    subs = [
        {"target_canonical_url": "https://github.com/trycua/cua", "target_name": "📦 trycua/cua", "mention_context": "開源驅動"},
        {"target_canonical_url": "https://vercel.com", "target_name": "Vercel", "mention_context": "託管服務"},
        {"target_canonical_url": "https://github.com/minglink/dsh-j…", "target_name": "dsh-j", "mention_context": "截斷殘留"},
        {"target_canonical_url": "https://www.youtube.com/watch?v=ORIG1234567", "target_name": "原片標題", "mention_context": "[原片來源] OriginalChannel"},
    ]

    with patch("app.bot.telegram_bot.get_sub_entities_for_parent", return_value=subs):
        card = bot.build_item_card_html(item)
        assert "📦 <b>提及開源專案</b>" in card
        assert "🔧 <b>提及工具與服務</b>" in card
        assert "🎬 <b>原片來源</b>" in card
        assert "dsh-j…" not in card  # broken URL is not rendered as <a href>

        kb = bot.build_item_keyboard(item)
        urls = [btn["url"] for row in kb["inline_keyboard"] for btn in row if "url" in btn]
        labels = [btn["text"] for row in kb["inline_keyboard"] for btn in row]
        assert not any("…" in u for u in urls)
        assert "https://www.youtube.com/watch?v=ORIG1234567" in urls
        assert any("🎬 原片 ↗" == t for t in labels)
        assert any(t.startswith("📦") for t in labels)
        assert any(t.startswith("🔗") for t in labels)


# ── A3: F12 LaTeX/control-char cleanup & F13 non-GitHub arch drop ──────────────

def test_f12_clean_model_artifacts_fixes_latex_and_keeps_prices_and_code():
    raw = (
        "先看價格 $20 / month 到 $100，還有 price $5 and C:\\Users\\me path $10。\n"
        "但流程是 A $\\rightarrow$ B 與 $\\rho{=}0.81$、$\\epsilon$。\n"
        "殘留標記[span_0](start_span)文字[span_0](end_span)。\n"
        "```flow\n"
        "B｜執行｜新增個人資料｜點擊頭像 $\rightarrow$ 新增｜｜｜\n"
        "```\n"
        "```bash\n"
        "echo $HOME && printf '$\\rightarrow$'\n"
        "```"
    )
    cleaned = clean_model_artifacts(raw)
    assert "$20 / month" in cleaned and "$100" in cleaned
    assert "price $5 and C:\\Users\\me path $10" in cleaned
    assert "A → B" in cleaned
    assert "ρ=0.81" in cleaned
    assert "ε" in cleaned
    assert "[span_0]" not in cleaned
    assert "\r" not in cleaned
    assert "點擊頭像 → 新增" in cleaned
    assert "echo $HOME && printf '$\\rightarrow$'" in cleaned


@pytest.mark.asyncio
async def test_f1_transient_network_errors_are_not_cached():
    tool_resolver._URL_VERIFY_CACHE.clear()
    calls = 0

    async def flaky_get(url, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise TimeoutError("transient timeout")
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {
            "html_url": "https://github.com/acme/flaky-repo",
            "full_name": "acme/flaky-repo",
            "stargazers_count": 100,
        }
        return resp

    mock_client = AsyncMock()
    mock_client.get.side_effect = flaky_get
    mock_client.__aenter__.return_value = mock_client
    mock_client.__aexit__.return_value = None

    with patch("app.research.tool_resolver.public_http_client", return_value=mock_client):
        first = await tool_resolver.verify_explicit_url("https://github.com/acme/flaky-repo", in_source=True)
        second = await tool_resolver.verify_explicit_url("https://github.com/acme/flaky-repo", in_source=True)
    assert first["ok"] is False
    assert second["ok"] is True
    assert calls == 2


def test_f13_settle_arch_drops_diagram_on_non_github_url(monkeypatch):
    called = []

    class BoomProvider:
        async def generate_text(self, *args, **kwargs):
            called.append(True)
            return ""

    monkeypatch.setattr(pipeline, "get_primary_provider", lambda: BoomProvider())
    md = "> 引言\n\n<details open>\n<summary>系統架構：示意</summary>\n\n```arch\n總結：x\n```\n\n</details>\n\n## 最重要的 3 件事\n- 重點"
    out = asyncio.run(pipeline.settle_arch(md, "https://youtu.be/abc12345678", ""))
    assert "```arch" not in out
    assert "系統架構" not in out
    assert "最重要的 3 件事" in out
    assert called == []


# ── C2: Merged/updated old item rises to top of newest listing ─────────────────

def test_merged_old_item_sorts_to_top_while_star_and_status_keep_order():
    old_id = save_item({"url": "https://github.com/acme/old", "title_l1": "舊專案", "summary_l1": "舊摘要"})
    mid_id = save_item({"url": "https://github.com/acme/mid", "title_l1": "中專案", "summary_l1": "中摘要"})
    empty_upd_id = save_item({"url": "https://github.com/acme/legacy", "title_l1": "空更新欄", "summary_l1": "舊格式"})
    with closing(get_db_connection()) as conn, conn:
        conn.execute("UPDATE items SET created_at = ?, updated_at = ? WHERE id = ?",
                     ("2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00", old_id))
        conn.execute("UPDATE items SET created_at = ?, updated_at = ? WHERE id = ?",
                     ("2026-01-05T00:00:00+00:00", "2026-01-05T00:00:00+00:00", mid_id))
        conn.execute("UPDATE items SET created_at = ?, updated_at = '' WHERE id = ?",
                     ("2026-01-03T00:00:00+00:00", empty_upd_id))

    assert [r["id"] for r in get_items(limit=10)] == [mid_id, empty_upd_id, old_id]

    # Metadata updates (starring, agent_status, category) must NOT jump the item to the top
    update_item_field(old_id, {"is_starred": 1})
    update_item_field(old_id, {"agent_status": "queued"})
    assert [r["id"] for r in get_items(limit=10)] == [mid_id, empty_upd_id, old_id]

    # Re-saving old_id (e.g. social post merged into existing repo) bumps updated_at and floats it to top
    save_item({"url": "https://github.com/acme/old", "title_l1": "舊專案", "summary_l1": "合併後摘要"})
    assert [r["id"] for r in get_items(limit=10)][0] == old_id


# ── F3 / F4 / F5: YouTube original-video detection, long transcript chunking & technical depth ──

@pytest.mark.parametrize("desc, cur_id, expected", [
    ("本期重點整理\n原视频：https://www.youtube.com/watch?v=mU8WKII1gpk", "YgGqTKjtds0",
     ("https://www.youtube.com/watch?v=mU8WKII1gpk", True)),
    ("原片链接：\nhttps://youtu.be/ys6YQ2yfBpM?si=xyz", "abc12345678",
     ("https://www.youtube.com/watch?v=ys6YQ2yfBpM", True)),
    ("Original video: https://www.youtube.com/watch?v=CN8c1edTCew", "abc12345678",
     ("https://www.youtube.com/watch?v=CN8c1edTCew", True)),
    # Generic English Source:/Original: must NOT bypass duration check (is_explicit=False)
    ("Source: https://www.youtube.com/watch?v=AAAAAAAAAAA", "abc12345678",
     ("https://www.youtube.com/watch?v=AAAAAAAAAAA", False)),
    ("Original: https://www.youtube.com/watch?v=BBBBBBBBBBB", "abc12345678",
     ("https://www.youtube.com/watch?v=BBBBBBBBBBB", False)),
    # BGM / music credits must be ignored completely
    ("Music source: https://www.youtube.com/watch?v=CCCCCCCCCCC", "abc12345678", None),
    ("配樂：https://youtu.be/DDDDDDDDDDD", "abc12345678", None),
    ("精彩分享 https://youtu.be/IPh9YsWvDQk", "abc12345678",
     ("https://www.youtube.com/watch?v=IPh9YsWvDQk", False)),
    ("下一集：https://youtu.be/IPh9YsWvDQk", "abc12345678", None),
    ("本片連結 https://youtu.be/abc12345678", "abc12345678", None),
])
def test_f4_extract_original_video_url(desc, cur_id, expected):
    assert extract_original_video_url(desc, cur_id) == expected


def test_f3_transcript_truncation_marks_total_and_last_timestamp():
    full = "[00:00] intro\n" + ("a" * 500 + "\n") + "[42:15] late chapter\n" + ("b" * 1000)
    cut, is_cut, total, last_ts = _truncate_transcript(full, max_chars=700)
    assert is_cut is True
    assert total == len(full)
    assert last_ts == "[42:15]"
    tr = Transcript("ok", cut, "subtitles", "en", char_truncated=is_cut, total_chars=total, last_timestamp=last_ts)
    sec = tr.section()
    assert "至 [42:15]" in sec and f"{total:,}" in sec


@pytest.mark.asyncio
async def test_f3_condense_long_transcript_chunks_preserves_description_and_guards_privacy(monkeypatch):
    preamble = "# 長影片標題\n\n## 影片說明欄\n這是不可丟失的說明欄連結與背景\n\n## 影片逐字稿（上傳者字幕，en）\n"
    long_text = preamble + "\n".join(f"### [{i:02d}:00] Chapter {i}\n" + ("重點內容 " * 3000) for i in range(1, 4))
    assert len(long_text) > pipeline.LONG_TRANSCRIPT_PROMPT_LIMIT

    class GoodProvider:
        def __init__(self):
            self.calls = 0

        async def generate_text(self, prompt, system_prompt=None):
            self.calls += 1
            return f"- 第 {self.calls} 段要點"

    gp = GoodProvider()
    condensed, note = await pipeline._condense_long_transcript(gp, "長片", "Ch", long_text)
    assert gp.calls >= 2
    assert "### 分段重點 1/" in condensed
    assert "這是不可丟失的說明欄連結與背景" in condensed
    assert note == ""

    # Private video with no local model must propagate LocalModelRequiredError marked as AI failure
    from app.error_translate import is_ai_failure
    from app.local_ai.router import LocalModelRequiredError

    def _raise_local_req(*args, **kwargs):
        raise LocalModelRequiredError("private video needs local model")

    monkeypatch.setattr(pipeline, "_lar_guard_provider_and_prompt", _raise_local_req)
    with pytest.raises(LocalModelRequiredError) as exc_info:
        await pipeline._condense_long_transcript(
            gp, "私密影片", "Ch", long_text, privacy_ctx={"url": "https://youtu.be/priv", "youtube_availability": "unlisted"}
        )
    assert is_ai_failure(exc_info.value)

    monkeypatch.undo()

    class FailingProvider:
        async def generate_text(self, prompt, system_prompt=None):
            raise RuntimeError("timeout")

    fallback_text, warn_note = await pipeline._condense_long_transcript(FailingProvider(), "長片", "Ch", long_text)
    assert len(fallback_text) == pipeline.LONG_TRANSCRIPT_PROMPT_LIMIT
    assert "僅讀取前" in warn_note


def test_f5_video_system_prompt_uses_technical_by_default(monkeypatch):
    monkeypatch.setattr(pipeline.settings, "ANALYSIS_DEPTH", "standard")
    p_std = pipeline._video_analysis_system_prompt()
    assert "不設條數上限" in p_std

    monkeypatch.setattr(pipeline.settings, "ANALYSIS_DEPTH", "concise")
    p_concise = pipeline._video_analysis_system_prompt()
    assert "不加任何收合區" in p_concise


@pytest.mark.asyncio
async def test_f4_parse_url_follows_original_video_transcript(monkeypatch):
    repost_meta = {
        "title": "中文濃縮版",
        "author": "轉載頻道",
        "description": "原视频：https://youtu.be/ORIG1234567",
        "duration": 600,
        "video_id": "REPOST12345",
        "cover_image": "https://img/repost.jpg",
    }
    orig_meta = {
        "title": "Original Full Talk",
        "author": "Original Author",
        "description": "full talk",
        "duration": 3600,
        "video_id": "ORIG1234567",
        "cover_image": "https://img/orig.jpg",
    }

    async def fake_meta(u):
        return orig_meta if "ORIG1234567" in u else repost_meta

    async def fake_tr(u, m):
        if "ORIG1234567" in u:
            return Transcript("ok", "[00:00] Original English full talk details", "subtitles", "en")
        return Transcript("ok", "[00:00] Short Chinese dub", "stt", "zh")

    monkeypatch.setattr(pipeline, "fetch_youtube_metadata", fake_meta)
    monkeypatch.setattr(pipeline, "get_transcript", fake_tr)
    monkeypatch.setattr(pipeline, "screen_notes", AsyncMock(return_value=""))

    parsed = await pipeline.parse_url("https://youtu.be/REPOST12345")
    assert parsed["original_video"]["url"] == "https://www.youtube.com/watch?v=ORIG1234567"
    assert "Original English full talk details" in parsed["content_raw"]
    assert "## 原片資訊（自動追蹤）" in parsed["content_raw"]
