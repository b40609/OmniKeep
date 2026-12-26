"""The golden-point evaluation (scripts/eval_golden.py, evals/youtube7/golden.json): the data set stays
what the 2026-11-29 report counted, scoring leaves out what only the original video has, and a paid
connection is refused unless asked for."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from app.parsers.screen import SECTION_TITLE

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("eval_golden", ROOT / "scripts" / "eval_golden.py")
assert spec is not None and spec.loader is not None
tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)


def test_the_data_set_is_the_61_points_the_report_counted():
    golden = tool.load_golden("youtube7")
    points = [p for v in golden["videos"] for p in v["points"]]
    labels = [p["human"] for p in points]
    assert len(points) == 61
    assert len({p["id"] for p in points}) == 61
    assert {k: labels.count(k) for k in set(labels)} == {"covered": 34, "partial": 8, "missing": 12,
                                                          "not_in_source": 7}
    assert [len(v["points"]) for v in golden["videos"]] == [14, 10, 6, 5, 11, 8, 7]
    assert [c["id"] for v in golden["videos"] for c in v["must_not"]] == ["v7-x01"]


def test_the_judge_never_sees_the_source_only_the_card_and_the_points():
    video = tool.load_golden("youtube7")["videos"][6]
    prompt = tool.judge_prompt(video, "卡片內容")
    assert "<card>\n卡片內容\n</card>" in prompt
    assert all(p["id"] in prompt for p in video["points"]) and "v7-x01" in prompt
    assert "human" not in prompt and "missing" not in prompt  # the human labels are not handed over


def test_an_id_the_judge_left_out_counts_as_not_covered():
    video = {"points": [{"id": "a", "point": "x"}, {"id": "b", "point": "y"}], "must_not": [{"id": "c", "claim": "z"}]}
    verdict = tool.parse_verdict(video, {"points": [{"id": "a", "covered": True, "wrong": "yes"}],
                                         "claims": [{"id": "c", "asserted": True, "quote": "z"}]})
    assert verdict["points"] == [
        {"id": "a", "covered": True, "wrong": False, "quote": "", "judged": True},
        {"id": "b", "covered": False, "wrong": False, "quote": "", "judged": False},
    ]
    assert verdict["claims"] == [{"id": "c", "asserted": True, "quote": "z", "judged": True}]
    assert tool.parse_verdict(video, "not json")["points"][0]["judged"] is False


def test_scores_leave_out_points_only_the_original_has_and_compare_with_the_human_labels():
    golden = {"videos": [{"key": "v", "points": [
        {"id": "p1", "human": "covered"}, {"id": "p2", "human": "missing"},
        {"id": "p3", "human": "partial"}, {"id": "p4", "human": "not_in_source"}]}]}
    verdicts = {"v": {"points": [
        {"id": "p1", "covered": True, "wrong": False, "judged": True},
        {"id": "p2", "covered": True, "wrong": True, "judged": True},
        {"id": "p3", "covered": False, "wrong": False, "judged": True},
        {"id": "p4", "covered": True, "wrong": False, "judged": True}],
        "claims": [{"id": "x", "asserted": True}]}}
    s = tool.score(golden, verdicts, compare_human=True)
    assert (s["in_source"], s["covered"], s["coverage_pct"]) == (3, 2, 66.7)
    assert (s["wrong"], s["beyond_source_covered"], s["claims_asserted"]) == (1, 1, 1)
    assert s["agreement"] == {"compared": 2, "agree": 1, "agree_pct": 50.0,
                              "judge_covered_human_missing": 1, "judge_missing_human_covered": 0}
    assert "agreement" not in tool.score(golden, verdicts, compare_human=False)


def test_the_screen_text_is_split_off_the_way_the_pipeline_appended_it():
    raw = f"說明欄\n\n逐字稿（本機語音轉錄）\n[00:01] 你好\n\n{SECTION_TITLE}\n[00:05] Slide"
    assert SECTION_TITLE == "## 畫面重點（OCR，可能有錯字）"
    assert tool.split_screen(raw) == f"{SECTION_TITLE}\n[00:05] Slide"
    assert tool.split_screen("只有逐字稿") == ""


def test_a_paid_vertex_connection_is_refused_unless_asked_for(monkeypatch):
    class Conn:
        id, card, label, model = 15, "vertex", "Google Vertex AI（帳號 2）", "gemini-4-hydrogen"

    monkeypatch.setattr("app.ai_connections.get_connection", lambda cid: Conn())
    with pytest.raises(SystemExit, match="付費"):
        tool.pick_connection(15, allow_paid=False)
    assert tool.pick_connection(15, allow_paid=True).card == "vertex"


@pytest.mark.asyncio
async def test_a_judge_run_scores_every_video_and_records_the_run(monkeypatch, tmp_path):
    golden = tool.load_golden("youtube7")
    monkeypatch.setattr(tool, "runs_dir", lambda name: tmp_path / name)
    from app.database import save_item
    snap = {"name": "youtube7", "videos": [
        {"key": v["key"], "item_id": save_item({"url": v["url"]}, capture="public"), "content_raw": "x", "card": {"title_l1": "標題", "summary_l1": "摘要", "deep_analysis": "內文"}}
        for v in golden["videos"]]}
    (tmp_path / "youtube7").mkdir()
    (tmp_path / "youtube7" / "snapshot.json").write_text(json.dumps(snap, ensure_ascii=False), encoding="utf-8")

    class Judge:
        async def generate_json(self, prompt, system_prompt=None):
            ids = [p["id"] for v in golden["videos"] for p in v["points"] if p["id"] in prompt]
            return {"points": [{"id": i, "covered": True, "wrong": False} for i in ids], "claims": []}

    class Conn:
        id, card, label, model = 13, "ovh", "OVH", "gpt-oss-120b"

    monkeypatch.setattr("app.ai_connections.get_connection", lambda cid: Conn())
    monkeypatch.setattr("app.providers.build_provider", lambda conn: Judge())
    args = type("Args", (), {"name": "youtube7", "judge": 13, "gen": None, "allow_paid": False, "command": "judge",
                             "label": "t", "repeat": 2})()
    path = await tool.run(args)

    record = json.loads(path.read_text(encoding="utf-8"))
    assert [r["score"]["coverage_pct"] for r in record["repeats"]] == [100.0, 100.0]
    assert record["repeats"][0]["score"]["agreement"]["judge_covered_human_missing"] == 12
    assert len((tmp_path / "youtube7" / "runs.jsonl").read_text(encoding="utf-8").splitlines()) == 1


def test_the_report_marks_a_run_whose_judge_failed_as_invalid(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(tool, "runs_dir", lambda name: tmp_path / name)
    (tmp_path / "youtube7").mkdir()
    base = {"label": "x", "at": "t", "mode": "judge", "gen": None, "prompt_version": None, "snapshot": "s",
            "judge": {"connection": 13, "label": "OVH", "model": "m"}}
    ok = {"coverage_pct": 61.1, "wrong": 0, "claims_asserted": 1, "not_judged": 0}
    failed = {"coverage_pct": 0.0, "wrong": 0, "claims_asserted": 0, "not_judged": 61}
    (tmp_path / "youtube7" / "runs.jsonl").write_text(
        json.dumps({**base, "scores": [ok, failed]}, ensure_ascii=False) + "\n", encoding="utf-8")
    tool.report("youtube7")
    line = capsys.readouterr().out
    assert "61.1%、0.0%（無效：61 條沒評到）" in line
    assert "61.1%（無效" not in line
