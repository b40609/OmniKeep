"""Every analysis leaves one JSON line saying which model wrote the card (app/analysis_trace.py).

From 2026-11-26 the first analysis connection answered 403 and the free fallback model quietly wrote
every card; nothing on the card or in the database said so."""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app import ai_usage, analysis_trace, pipeline
from app.config import settings
from app.providers.chain import ChainProvider, Member

PAGE = {
    "url": "https://blog.example.com/agent-notes",
    "title": "Agent 筆記",
    "author": "someone",
    "content_raw": "作者分享他怎麼用評測集挑模型，並把失敗案例轉成回歸測試。",
    "cover_image": "",
    "raw_html": "",
    "http_status": 200,
}
ANSWER = {
    "category": "AI 工具",
    "title_l1": "用評測集挑模型：失敗案例轉成回歸測試",
    "summary_l1": "作者用固定評測集比較模型，並把線上失敗轉成測試。",
    "tech_tags": ["Eval"],
    "deep_analysis": "## 最重要的 3 件事\n- **評測集**：固定題目\n- **回歸**：失敗轉測試\n- **挑模型**：看分數",
    "is_composite": False,
    "sub_entities": [],
}


class SpendCapped(Exception):
    status_code = 403


class CappedVertex:
    model = "gemini-4-hydrogen"

    async def generate_json(self, prompt, system_prompt=None):
        ai_usage.record_failure("c15")
        raise SpendCapped("403 PERMISSION_DENIED Spend cap breached; key=AIzaSyThisIsNotARealKey123")


class FreeGemma:
    model = "google/gemma-4-31b-it"

    async def generate_json(self, prompt, system_prompt=None):
        ai_usage.record_failure("c5")  # its own 429 retry, then the answer
        ai_usage.record_success("c5", {"usage": {"prompt_tokens": 1200, "completion_tokens": 300}})
        return dict(ANSWER)


def _lines() -> list:
    folder = Path(settings.TRACE_DIR)
    return [json.loads(line) for path in sorted(folder.glob("analysis-*.jsonl"))
            for line in path.read_text(encoding="utf-8").splitlines()]


def _wire(monkeypatch, *members):
    monkeypatch.setattr(pipeline, "parse_web_page", AsyncMock(return_value=dict(PAGE)))
    monkeypatch.setattr(pipeline, "get_primary_provider", lambda: ChainProvider(list(members), "analysis"))
    monkeypatch.setattr("app.research.competitor_detector.detect_competitors_and_alternatives", AsyncMock())
    monkeypatch.setattr("app.background.follow_up_pool.submit", lambda fn: True)


@pytest.mark.asyncio
async def test_a_quiet_fallback_is_written_down_with_the_card_it_wrote(monkeypatch):
    _wire(monkeypatch, Member(CappedVertex(), "c15", "Google Vertex AI（帳號 2）", 15),
          Member(FreeGemma(), "c5", "Requesty（免費）", 5))

    saved = await pipeline.run_pipeline(PAGE["url"])

    [line] = _lines()
    assert line["item_id"] == saved["id"]
    assert line["outcome"] == "saved" and line["error"] is None
    assert line["url"] == PAGE["url"] and line["origin"] == "manual"
    assert line["prompt_version"] == pipeline.prompt_version()
    assert line["answered_by"] == {"slot": "analysis", "connection": "c5", "label": "Requesty（免費）",
                                   "model": "google/gemma-4-31b-it"}
    assert line["fallback"] is True
    first, second = line["attempts"]
    assert (first["connection"], first["ok"], first["status"], first["model"]) == ("c15", False, 403,
                                                                                     "gemini-4-hydrogen")
    assert "Spend cap breached" in first["error"] and "AIzaSy" not in first["error"]
    assert (second["connection"], second["ok"]) == ("c5", True)
    assert (line["http_requests"], line["http_failures"]) == (3, 2)
    assert (line["prompt_tokens"], line["completion_tokens"]) == (1200, 300)
    assert line["latency_ms"] >= 0


@pytest.mark.asyncio
async def test_a_failed_analysis_is_written_down_too(monkeypatch):
    _wire(monkeypatch, Member(CappedVertex(), "c15", "Google Vertex AI（帳號 2）", 15))

    with pytest.raises(SpendCapped):
        await pipeline.run_pipeline(PAGE["url"])

    [line] = _lines()
    assert line["item_id"] is None and line["outcome"] == "error"
    assert line["answered_by"] is None and line["fallback"] is False
    assert line["error"].startswith("SpendCapped:") and "AIzaSy" not in line["error"]


def test_a_run_without_any_ai_call_writes_nothing():
    with analysis_trace.trace("https://example.com", "manual", False, "v", "standard"):
        pass
    assert _lines() == []


def test_calls_after_the_run_ended_are_not_added_to_it():
    with analysis_trace.trace("https://example.com", "manual", False, "v", "standard") as current:
        analysis_trace.note_http(True, 10, 5)
    analysis_trace.note_http(True, 99, 99)
    assert (current.prompt_tokens, current.completion_tokens) == (10, 5)
    assert len(_lines()) == 1


def test_files_older_than_the_keep_window_go_when_a_new_day_starts(monkeypatch):
    monkeypatch.setattr(settings, "TRACE_KEEP_DAYS", 90)
    folder = Path(settings.TRACE_DIR)
    folder.mkdir(parents=True)
    today = datetime.now().astimezone().date()
    old = folder / f"analysis-{(today - timedelta(days=91)).isoformat()}.jsonl"
    recent = folder / f"analysis-{(today - timedelta(days=89)).isoformat()}.jsonl"
    unrelated = folder / "notes.txt"
    for path in (old, recent, unrelated):
        path.write_text("{}\n", encoding="utf-8")

    written = analysis_trace.write_line({"ok": True})

    assert written is not None and written == folder / f"analysis-{today.isoformat()}.jsonl"
    assert not old.exists() and recent.exists() and unrelated.exists()
    assert date.fromisoformat(written.stem[len("analysis-"):]) == today


def test_writing_never_raises(monkeypatch):
    monkeypatch.setattr(settings, "TRACE_DIR", str(Path(settings.DATABASE_PATH)))  # a file, not a folder
    assert analysis_trace.write_line({"ok": True}) is None
