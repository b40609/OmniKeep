"""Radar weekly metrics report, pre-gate backtest, and gold-set evaluation CLI.

Always opens an explicit `--db` in read-only mode (`mode=ro`) and never writes to
the database or restarts services.

Examples:
    python scripts/radar_metrics.py --days 7
    python scripts/radar_metrics.py --db C:/Users/user/Desktop/OmniKeep/omnikeep.db --backtest
    python scripts/radar_metrics.py --db C:/Users/user/Desktop/OmniKeep/omnikeep.db --gold gold.jsonl
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.radar.metrics import (  # noqa: E402
    compute_radar_metrics,
    evaluate_gold_dataset,
    format_radar_metrics_markdown,
    load_gold_jsonl,
)
from app.radar.pregate import (  # noqa: E402
    combine_pregate_score,
    infer_source_tier,
    load_interest_corpus,
    score_candidates_with_embeddings,
    score_stored_items_with_corpus,
)
from app.radar.scheduler import _fold, pregate_item  # noqa: E402
from app.vector import _ollama_embeddings_batch, ollama_embedding_enabled  # noqa: E402

FIRST_PARTY_HOSTS = frozenset({
    "github.com",
    "blog.github.com",
    "github.blog",
    "aihot.news",
    "simonwillison.net",
    "cursor.com",
    "latent.space",
    "interconnects.ai",
    "addyo.substack.com",
    "hamel.dev",
    "karpathy.bearblog.dev",
    "youtube.com",
    "youtu.be",
    "anthropic.com",
    "claude.dev",
    "openai.com",
    "blog.google",
})


def _open_ro(db_path: str) -> sqlite3.Connection:
    uri = Path(db_path).resolve().as_posix()
    conn = sqlite3.connect(f"file:{uri}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _load_weight_index_from_conn(conn: sqlite3.Connection) -> List[tuple[str, float, bool]]:
    rows = conn.execute(
        "SELECT topic_tag, weight, is_blocked FROM user_topic_weights"
    ).fetchall()
    return [
        (_fold(r["topic_tag"]), float(r["weight"]), bool(r["is_blocked"]))
        for r in rows
        if bool(r["is_blocked"]) or abs(float(r["weight"]) - 1.0) > 1e-9
    ]


def _dominant_model(conn: sqlite3.Connection) -> Optional[str]:
    row = conn.execute(
        """
        SELECT e.model, COUNT(*) AS n
        FROM items i
        JOIN item_embeddings e ON e.item_id = i.id
        WHERE (i.origin = 'manual' OR i.is_starred = 1)
          AND i.archived_at IS NULL
          AND i.analysis_status = 'done'
        GROUP BY e.model
        ORDER BY n DESC
        LIMIT 1
        """
    ).fetchone()
    return str(row[0]) if row and row[0] else None


def run_backtest(db_path: str, top_n: int = 20, include_pending: bool = False) -> Dict[str, Any]:
    """Compare legacy keyword-only pre-gate against embedding + tier pre-gate on stored radar items."""
    with closing(_open_ro(db_path)) as conn:
        model = _dominant_model(conn)
        corpus = load_interest_corpus(model=model, conn=conn)
        weight_index = _load_weight_index_from_conn(conn)
        sources = [dict(r) for r in conn.execute("SELECT id, name, url, tier, is_active FROM radar_sources").fetchall()]
        active_sources = [s for s in sources if s["is_active"]]

        status_clause = "IN ('done', 'pending')" if include_pending else "= 'done'"
        rows = conn.execute(
            f"""
            SELECT id, url, title_l1, COALESCE(content_raw, '') AS content_raw,
                   analysis_status, created_at
            FROM items
            WHERE origin = 'radar' AND archived_at IS NULL AND analysis_status {status_clause}
            ORDER BY created_at ASC
            """
        ).fetchall()

        done_ids = [str(r["id"]) for r in rows if r["analysis_status"] == "done"]
        stored_sims = score_stored_items_with_corpus(done_ids, corpus, conn=conn)

    pending_sims: Dict[str, Optional[float]] = {}
    if include_pending and corpus is not None:
        pending_rows = [r for r in rows if r["analysis_status"] == "pending"]
        if pending_rows:
            texts = [f"{r['title_l1'] or ''} {(r['content_raw'] or '')[:500]}".strip() for r in pending_rows]
            sims: List[Optional[float]]
            if ollama_embedding_enabled():
                vecs = asyncio.run(_ollama_embeddings_batch(texts, corpus.dim, False, model=corpus.model))
                sims = list(corpus.batch_similarities(vecs)) if vecs is not None else [None] * len(texts)
            else:
                sims = asyncio.run(score_candidates_with_embeddings(texts, corpus))
            pending_sims = {str(r["id"]): s for r, s in zip(pending_rows, sims, strict=True)}

    records: List[Dict[str, Any]] = []
    for idx, r in enumerate(rows):
        iid = str(r["id"])
        url = str(r["url"] or "")
        title = str(r["title_l1"] or "")
        content = str(r["content_raw"] or "")
        kw_score, blocked = pregate_item(title, url, content, weight_index)
        if blocked:
            continue
        tier = infer_source_tier(url, active_sources or sources, default=2)
        emb_sim = stored_sims.get(iid) if r["analysis_status"] == "done" else pending_sims.get(iid)
        new_score = combine_pregate_score(kw_score, tier=tier, embedding_sim=emb_sim)
        host = (urlsplit(url).hostname or "").lower().removeprefix("www.")
        is_noise = host == "tldr.takara.ai" or host not in FIRST_PARTY_HOSTS
        records.append({
            "id": iid,
            "url": url,
            "host": host,
            "title": title,
            "status": r["analysis_status"],
            "tier": tier,
            "kw_score": kw_score,
            "embedding_sim": emb_sim,
            "new_score": new_score,
            "is_noise": is_noise,
            "order_idx": idx,
        })

    legacy_ranked = sorted(records, key=lambda x: (-x["kw_score"], x["order_idx"]))
    new_ranked = sorted(records, key=lambda x: (-x["new_score"], x["order_idx"]))

    def _summarize(ranked: List[Dict[str, Any]], score_key: str) -> Dict[str, Any]:
        top = ranked[:top_n]
        n_top = len(top)
        noise_cnt = sum(1 for r in top if r["is_noise"])
        hf_cnt = sum(1 for r in top if r["host"] == "tldr.takara.ai")
        fp_cnt = n_top - noise_cnt
        tied_at_default = sum(1 for r in ranked if abs(r[score_key] - 1.0) < 1e-9)
        return {
            "top_n": n_top,
            "first_party_in_top": fp_cnt,
            "noise_in_top": noise_cnt,
            "hf_papers_in_top": hf_cnt,
            "first_party_ratio": round(fp_cnt / n_top, 4) if n_top else 0.0,
            "tied_at_default_count": tied_at_default,
            "tied_at_default_ratio": round(tied_at_default / len(ranked), 4) if ranked else 0.0,
            "top_preview": [
                {"score": r[score_key], "sim": r["embedding_sim"], "tier": r["tier"], "host": r["host"], "title": r["title"][:60]}
                for r in top[:10]
            ],
        }

    return {
        "db_path": db_path,
        "corpus_size": corpus.size if corpus else 0,
        "corpus_model": corpus.model if corpus else "",
        "evaluated_items": len(records),
        "legacy_keyword_only": _summarize(legacy_ranked, "kw_score"),
        "new_embedding_plus_tier": _summarize(new_ranked, "new_score"),
    }


def run_gold_eval(db_path: str, gold_path: str, threshold: float) -> Dict[str, Any]:
    rows = load_gold_jsonl(gold_path)
    with closing(_open_ro(db_path)) as conn:
        model = _dominant_model(conn)
        corpus = load_interest_corpus(model=model, conn=conn)
        weight_index = _load_weight_index_from_conn(conn)

    texts = [f"{r.get('title') or ''} {(r.get('content') or '')[:500]}".strip() for r in rows]
    sims = asyncio.run(score_candidates_with_embeddings(texts, corpus))
    sim_by_idx = dict(enumerate(sims))
    idx_lookup = {id(r): i for i, r in enumerate(rows)}

    def _score(row: Dict[str, Any]) -> float:
        kw_score, blocked = pregate_item(
            str(row.get("title") or ""),
            str(row.get("url") or ""),
            str(row.get("content") or ""),
            weight_index,
        )
        if blocked:
            return -999.0
        emb_sim = sim_by_idx.get(idx_lookup[id(row)])
        return combine_pregate_score(kw_score, tier=int(row.get("tier") or 2), embedding_sim=emb_sim)

    return evaluate_gold_dataset(rows, _score, threshold=threshold)


def main() -> int:
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if callable(reconfigure):
        reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="OmniKeep radar metrics & pre-gate backtest")
    parser.add_argument("--days", type=int, default=7, help="Lookback window in days (default: 7)")
    parser.add_argument("--since", type=str, default=None, help="Explicit ISO start timestamp (UTC)")
    parser.add_argument("--db", type=str, default=None, help="Path to SQLite DB (opened read-only)")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Print JSON output")
    parser.add_argument("--backtest", action="store_true", help="Run legacy vs embedding+tier pre-gate backtest")
    parser.add_argument("--top-n", type=int, default=20, help="Top-N cutoff for backtest comparison")
    parser.add_argument("--include-pending", action="store_true", help="Include pending stubs in backtest (embeds via local runner)")
    parser.add_argument("--gold", type=str, default=None, help="Evaluate pre-gate against a gold.jsonl file")
    parser.add_argument("--threshold", type=float, default=2.0, help="Score threshold for gold.jsonl evaluation")
    args = parser.parse_args()

    if args.gold:
        db = args.db or str(REPO_ROOT / "omnikeep.db")
        out = run_gold_eval(db, args.gold, args.threshold)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    if args.backtest:
        db = args.db or str(REPO_ROOT / "omnikeep.db")
        out = run_backtest(db, top_n=args.top_n, include_pending=args.include_pending)
        if args.as_json:
            print(json.dumps(out, ensure_ascii=False, indent=2))
        else:
            leg = out["legacy_keyword_only"]
            new = out["new_embedding_plus_tier"]
            print(f"# 嵌入初篩離線對照（文庫 {out['corpus_size']} 筆 {out['corpus_model']}，候選 {out['evaluated_items']} 則）")
            print(f"- 舊版純關鍵字：Top-{leg['top_n']} 一手占比 {leg['first_party_in_top']}/{leg['top_n']} ({leg['first_party_ratio']*100:.1f}%)、HF 論文 {leg['hf_papers_in_top']} 則、同分卡在基準分 {leg['tied_at_default_count']} 則 ({leg['tied_at_default_ratio']*100:.1f}%)")
            print(f"- 新版嵌入＋分級：Top-{new['top_n']} 一手占比 {new['first_party_in_top']}/{new['top_n']} ({new['first_party_ratio']*100:.1f}%)、HF 論文 {new['hf_papers_in_top']} 則、同分卡在基準分 {new['tied_at_default_count']} 則 ({new['tied_at_default_ratio']*100:.1f}%)")
            print("\n## 新版 Top 10")
            for i, row in enumerate(new["top_preview"], 1):
                print(f"  {i:2d}. score={row['score']:.3f} sim={row['sim']} T{row['tier']} [{row['host']}] {row['title']}")
        return 0

    metrics = compute_radar_metrics(days=args.days, since_iso=args.since, db_path=args.db)
    if args.as_json:
        print(json.dumps(metrics, ensure_ascii=False, indent=2))
    else:
        print(format_radar_metrics_markdown(metrics))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
