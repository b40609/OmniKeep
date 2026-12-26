"""Score analyses against the golden points of evals/<name>/golden.json (2026-11-29: 61 points, 7 videos).

A judge model answers two yes/no questions per point: did the card say it (covered), and did it say
it wrong (wrong); and per must_not claim: did the card assert it. The judge sees only the card and
the points, never the source, so it cannot fill in what the card left out.

  python scripts/eval_golden.py snapshot                      # freeze each video's content_raw and card
  python scripts/eval_golden.py judge --judge 11 --label current-cards --repeat 2
                                                              # score the cards as they are in the library
  python scripts/eval_golden.py generate --gen 5 --judge 11 --label gen-c5-gemma
                                                              # analyse the frozen content_raw again with
                                                              # the production prompt, then score that
  python scripts/eval_golden.py report                        # every run so far

Judge: on 2026-11-29 connection 11 (NVIDIA NIM, minimax-m3.1-flash, free) agreed with the human labels
on 95.7% / 93.5% of points over two runs and caught the must_not claim; 3 (GLM Flash) agreed 87.0% and
missed it; 13 (OVH, no key) answered 429 for most calls. A run with points the judge never scored
("not_judged") is marked invalid in the report.

The snapshot and the runs go to eval_runs/<name>/ (not in git: content_raw is the owner's library).
Re-running uses the same snapshot, so two runs differ only by model, prompt or judge. Only the named
connections are used, never the fallback chain; a Vertex connection (paid) is refused unless
--allow-paid is given. Nothing in the library is changed.

Scores: coverage counts points the source has (human label not "not_in_source"); points only the
original video has are reported apart. For the cards as they are, agreement compares the judge with
the human labels of the 2026-11-29 report on the points labelled covered or missing.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import sys
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.parsers.screen import SECTION_TITLE  # noqa: E402

PAID_CARDS = ("vertex",)
SCREEN_HEADING = f"\n\n{SECTION_TITLE}"
CARD_FIELDS = ("title_l1", "summary_l1", "deep_analysis")

JUDGE_SYSTEM = ("你是嚴格的評分員。只根據使用者給的「待評卡片」判斷，不要用你自己的知識補上卡片沒寫的東西。"
                "只輸出 JSON。")
JUDGE_RULES = """逐條判斷下列要點，每條回兩個布林值：
- covered：卡片有沒有寫到這條的核心意思。要點裡用「」標出的名稱或數字，卡片要寫出它（或明確的同義寫法、中英對照）才算；只寫到更籠統的說法不算。
- wrong：卡片對這條的說法有沒有寫錯或和要點相反（例如數字不同、把有說成沒有）。沒寫到就是 false。
另外判斷「不該出現的錯誤說法」：卡片有沒有寫出這種說法（asserted）。

只輸出這個 JSON，每個 id 都要有：
{"points": [{"id": "...", "covered": true, "wrong": false, "quote": "卡片裡對應的原句，40 字內，沒寫到就空字串"}],
 "claims": [{"id": "...", "asserted": false, "quote": ""}]}"""


def eval_dir(name: str) -> Path:
    return ROOT / "evals" / name


def runs_dir(name: str) -> Path:
    return ROOT / "eval_runs" / name


def load_golden(name: str) -> Dict[str, Any]:
    return json.loads((eval_dir(name) / "golden.json").read_text(encoding="utf-8"))


def card_text(card: Dict[str, Any]) -> str:
    return "\n\n".join(str(card.get(k) or "").strip() for k in CARD_FIELDS if card.get(k))


def split_screen(content_raw: str) -> str:
    """The screen-text part the pipeline appended to content_raw (app/pipeline.py youtube path)."""
    at = content_raw.rfind(SCREEN_HEADING)
    return content_raw[at + 2:] if at >= 0 else ""


def judge_prompt(video: Dict[str, Any], card: str) -> str:
    points = [{"id": p["id"], "point": p["point"]} for p in video["points"]]
    claims = [{"id": c["id"], "claim": c["claim"]} for c in video.get("must_not", [])]
    return (f"待評卡片：\n<card>\n{card}\n</card>\n\n{JUDGE_RULES}\n\n"
            f"要點：\n{json.dumps(points, ensure_ascii=False)}\n\n"
            f"不該出現的錯誤說法：\n{json.dumps(claims, ensure_ascii=False)}")


def parse_verdict(video: Dict[str, Any], raw: Any) -> Dict[str, Any]:
    """The judge's answer, one entry per golden id; an id the judge left out counts as not covered."""
    raw = raw if isinstance(raw, dict) else {}
    by_id = {str(p.get("id")): p for p in raw.get("points") or [] if isinstance(p, dict)}
    claims_by_id = {str(c.get("id")): c for c in raw.get("claims") or [] if isinstance(c, dict)}
    points = []
    for p in video["points"]:
        got = by_id.get(p["id"])
        points.append({"id": p["id"], "covered": bool(got and got.get("covered") is True),
                       "wrong": bool(got and got.get("wrong") is True),
                       "quote": str((got or {}).get("quote") or "")[:80], "judged": got is not None})
    claims = []
    for c in video.get("must_not", []):
        got = claims_by_id.get(c["id"])
        claims.append({"id": c["id"], "asserted": bool(got and got.get("asserted") is True),
                       "quote": str((got or {}).get("quote") or "")[:80], "judged": got is not None})
    return {"points": points, "claims": claims}


def score(golden: Dict[str, Any], verdicts: Dict[str, Dict[str, Any]], compare_human: bool) -> Dict[str, Any]:
    human = {p["id"]: p["human"] for v in golden["videos"] for p in v["points"]}
    rows = [p for v in verdicts.values() for p in v["points"]]
    in_source = [p for p in rows if human[p["id"]] != "not_in_source"]
    beyond = [p for p in rows if human[p["id"]] == "not_in_source"]
    out: Dict[str, Any] = {
        "points": len(rows),
        "in_source": len(in_source),
        "covered": sum(p["covered"] for p in in_source),
        "coverage_pct": round(100 * sum(p["covered"] for p in in_source) / max(len(in_source), 1), 1),
        "wrong": sum(p["wrong"] for p in rows),
        "beyond_source_covered": sum(p["covered"] for p in beyond),
        "claims_asserted": sum(c["asserted"] for v in verdicts.values() for c in v["claims"]),
        "not_judged": sum(not p["judged"] for p in rows),
        "per_video": {key: {"covered": sum(p["covered"] for p in v["points"] if human[p["id"]] != "not_in_source"),
                            "of": sum(human[p["id"]] != "not_in_source" for p in v["points"])}
                      for key, v in verdicts.items()},
    }
    if compare_human:
        pairs = [(human[p["id"]] == "covered", p["covered"]) for p in rows if human[p["id"]] in ("covered", "missing")]
        out["agreement"] = {
            "compared": len(pairs),
            "agree": sum(h == j for h, j in pairs),
            "agree_pct": round(100 * sum(h == j for h, j in pairs) / max(len(pairs), 1), 1),
            "judge_covered_human_missing": sum((not h) and j for h, j in pairs),
            "judge_missing_human_covered": sum(h and (not j) for h, j in pairs),
        }
    return out


def pick_connection(connection_id: int, allow_paid: bool):
    from app import ai_connections
    conn = ai_connections.get_connection(connection_id)
    if conn is None:
        raise SystemExit(f"找不到連線 {connection_id}")
    if conn.card in PAID_CARDS and not allow_paid:
        raise SystemExit(f"連線 {connection_id}（{conn.label}）是付費的 Vertex；要用請加 --allow-paid（先經使用者同意）")
    return conn


def describe(conn) -> Dict[str, Any]:
    return {"connection": conn.id, "label": conn.label, "model": conn.model}


async def ask_judge(provider, video: Dict[str, Any], card: str, tries: int = 2) -> Dict[str, Any]:
    from app import outbound
    last: Optional[BaseException] = None
    for _ in range(tries):
        try:
            return parse_verdict(video, await outbound.run({"id": video["item_id"]}, provider.generate_json, judge_prompt(video, card), JUDGE_SYSTEM))
        except Exception as exc:  # noqa: BLE001 - one judge call failing is recorded, the run goes on
            last = exc
    return {**parse_verdict(video, {}), "error": f"{type(last).__name__}: {last}"[:200]}


def find_item(db, url: str) -> Optional[Dict[str, Any]]:
    row = db.execute("SELECT * FROM items WHERE url = ? OR url LIKE ? ORDER BY created_at LIMIT 1",
                     (url, url + "?%")).fetchone()
    return dict(row) if row else None


def original_title(url: str) -> str:
    try:
        import yt_dlp
        options: Any = {"quiet": True, "skip_download": True, "no_warnings": True}
        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(url, download=False, process=False) or {}
        return str(info.get("title") or "")
    except Exception:  # noqa: BLE001 - the card's own title stands in
        return ""


def snapshot(name: str, force: bool) -> Path:
    from app import outbound
    from app.database import get_db_connection
    path = runs_dir(name) / "snapshot.json"
    if path.exists() and not force:
        print(f"已有快照 {path}（要重抓加 --force）")
        return path
    golden = load_golden(name)
    videos = []
    with closing(get_db_connection()) as db:
        for video in golden["videos"]:
            item = find_item(db, video["url"])
            if item is None:
                raise SystemExit(f"{video['key']}：收藏庫裡找不到 {video['url']}")
            if not outbound.visible(item, db=db):
                raise SystemExit("私密或來源不明的收藏不可建立評估快照")
            content_raw = item.get("content_raw") or ""
            videos.append({
                "key": video["key"], "item_id": item["id"], "url": item["url"], "author": item.get("author") or "",
                "title": original_title(video["url"]) or item.get("title_l1") or "",
                "content_raw": content_raw, "screen": split_screen(content_raw),
                "card": {k: item.get(k) or "" for k in CARD_FIELDS},
            })
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"name": name, "taken_at": datetime.now().astimezone().isoformat(timespec="seconds"), "videos": videos}
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"快照 {len(videos)} 支 → {path}")
    return path


def load_snapshot(name: str) -> Dict[str, Any]:
    path = runs_dir(name) / "snapshot.json"
    if not path.exists():
        raise SystemExit(f"{path} 不存在：先跑 snapshot")
    return json.loads(path.read_text(encoding="utf-8"))


def snapshot_hash(snap: Dict[str, Any]) -> str:
    text = "".join(v["content_raw"] for v in snap["videos"])
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


async def generate_cards(snap: Dict[str, Any], provider) -> Dict[str, Dict[str, Any]]:
    from app.app_settings import apply_overrides
    from app.database import get_all_categories
    from app.pipeline import analysis_system_prompt, youtube_transcript_prompt
    from app.schemas.intelligence import generate_structured_intelligence
    from app import outbound
    from app.zh_text import fix_fields
    apply_overrides()  # the owner's background and analysis depth, as the running service has them
    system_prompt = analysis_system_prompt()
    categories = ", ".join(c["name"] for c in get_all_categories())
    cards: Dict[str, Dict[str, Any]] = {}
    for v in snap["videos"]:
        prompt = youtube_transcript_prompt(v["title"], v["author"], v["url"], categories, v["content_raw"], v["screen"])
        try:
            result = await outbound.run({"id": v["item_id"]}, generate_structured_intelligence, provider, prompt, system_prompt)
            result = fix_fields(dict(result or {}), CARD_FIELDS)
            cards[v["key"]] = {k: result.get(k) or "" for k in CARD_FIELDS}
        except Exception as exc:  # noqa: BLE001 - a failed analysis scores zero, the run goes on
            cards[v["key"]] = {"error": f"{type(exc).__name__}: {exc}"[:200]}
        error = cards[v["key"]].get("error")
        print(f"  {v['key']} 產生完成" + (f"（失敗：{error}）" if error else ""))
    return cards


async def judge_cards(golden: Dict[str, Any], cards: Dict[str, Dict[str, Any]], provider) -> Dict[str, Dict[str, Any]]:
    verdicts = {}
    for video in golden["videos"]:
        card = cards.get(video["key"]) or {}
        if "error" in card or not card_text(card):
            verdicts[video["key"]] = {**parse_verdict(video, {}), "error": card.get("error", "卡片是空的")}
        else:
            verdicts[video["key"]] = await ask_judge(provider, video, card_text(card))
        error = verdicts[video["key"]].get("error")
        print(f"  {video['key']} 評分完成" + (f"（失敗：{error}）" if error else ""))
    return verdicts


def save_run(name: str, record: Dict[str, Any]) -> Path:
    folder = runs_dir(name)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{record['label']}-{datetime.now().strftime('%Y%m%d-%H%M%S')}.json"
    path.write_text(json.dumps(record, ensure_ascii=False, indent=1), encoding="utf-8")
    summary = {k: record[k] for k in ("label", "at", "mode", "gen", "judge", "prompt_version", "snapshot")}
    summary["scores"] = [r["score"] for r in record["repeats"]]
    with (folder / "runs.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(summary, ensure_ascii=False) + "\n")
    return path


async def run(args) -> Path:
    from app.pipeline import prompt_version
    from app.providers import build_provider
    golden = load_golden(args.name)
    snap = load_snapshot(args.name)
    judge_conn = pick_connection(args.judge, args.allow_paid)
    judge = build_provider(judge_conn)
    record: Dict[str, Any] = {"label": args.label, "at": datetime.now().astimezone().isoformat(timespec="seconds"),
                              "mode": args.command, "judge": describe(judge_conn), "gen": None,
                              "prompt_version": None, "snapshot": snapshot_hash(snap), "repeats": []}
    if args.command == "generate":
        gen_conn = pick_connection(args.gen, args.allow_paid)
        record["gen"] = describe(gen_conn)
        record["prompt_version"] = prompt_version()
        print(f"用連線 {gen_conn.id}（{gen_conn.label}）重新分析 {len(snap['videos'])} 支")
        cards = await generate_cards(snap, build_provider(gen_conn))
    else:
        cards = {v["key"]: v["card"] for v in snap["videos"]}
    record["cards"] = cards
    for n in range(max(1, args.repeat)):
        print(f"評分第 {n + 1} 次（連線 {judge_conn.id}，{judge_conn.label}）")
        origins = {v["key"]: v.get("item_id") for v in snap["videos"]}
        sourced = {**golden, "videos": [{**v, "item_id": origins.get(v["key"])} for v in golden["videos"]]}
        verdicts = await judge_cards(sourced, cards, judge)
        record["repeats"].append({"verdicts": verdicts,
                                  "score": score(golden, verdicts, compare_human=args.command == "judge")})
    path = save_run(args.name, record)
    for n, rep in enumerate(record["repeats"], 1):
        print(f"第 {n} 次：{json.dumps(rep['score'], ensure_ascii=False)}")
        if rep["score"]["not_judged"]:
            print(f"  ⚠ 這次有 {rep['score']['not_judged']} 條沒評到（裁判或產生失敗），分數無效，不要拿來比較")
    print(f"結果 → {path}")
    return path


def report(name: str) -> None:
    path = runs_dir(name) / "runs.jsonl"
    if not path.exists():
        print("還沒有任何一次評測")
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        r = json.loads(line)
        gen = f"{r['gen']['label']}／{r['gen']['model']}" if r.get("gen") else "收藏庫現有卡片"
        cov = "、".join(f"{s['coverage_pct']}%" + (f"（無效：{s['not_judged']} 條沒評到）" if s.get("not_judged") else "")
                       for s in r["scores"])
        agree = "、".join(f"{s['agreement']['agree_pct']}%" for s in r["scores"] if "agreement" in s)
        print(f"{r['at']} {r['label']}：產生＝{gen}；裁判＝{r['judge']['label']}／{r['judge']['model']}；"
              f"覆蓋率 {cov}；寫錯 {[s['wrong'] for s in r['scores']]}；錯誤說法 {[s['claims_asserted'] for s in r['scores']]}"
              + (f"；與人工一致 {agree}" if agree else ""))


def main(argv: Optional[List[str]] = None) -> int:
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("command", choices=("snapshot", "judge", "generate", "report"))
    ap.add_argument("--name", default="youtube7", help="evals/<name>/golden.json")
    ap.add_argument("--judge", type=int, help="ai_connections id of the judge")
    ap.add_argument("--gen", type=int, help="generate: ai_connections id that writes the analyses")
    ap.add_argument("--label", default="", help="name of this run")
    ap.add_argument("--repeat", type=int, default=1, help="judge the same cards this many times (judge noise)")
    ap.add_argument("--allow-paid", action="store_true", help="allow a paid (Vertex) connection")
    ap.add_argument("--force", action="store_true", help="snapshot: take it again")
    args = ap.parse_args(argv)
    if args.command == "snapshot":
        snapshot(args.name, args.force)
        return 0
    if args.command == "report":
        report(args.name)
        return 0
    if args.judge is None or (args.command == "generate" and args.gen is None):
        ap.error("judge 要 --judge；generate 要 --gen 與 --judge")
    args.label = args.label or args.command
    asyncio.run(run(args))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
