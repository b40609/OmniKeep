"""Radar observability metrics, weekly report formatting, and gold-set evaluator.

Implements the two core metrics from the first-party radar design report:
  1. Secondary preemption rate (二手搶先率): share of link-bearing secondary manual
     saves whose original canonical URL was captured earlier by the radar.
  2. Digest precision (推播精準率): share of digested radar items kept/starred by
     the owner (explicitly marked insufficient_swipes when swipe count is zero).

Also provides an offline gold.jsonl evaluator reporting TPR, TNR, and Precision@10
separately (ignoring `ambiguous` rows in denominators).
"""

from __future__ import annotations

import collections
import json
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence
from urllib.parse import urlsplit

from app.database import get_db_connection
from app.radar.pregate import load_interest_corpus
from app.url_canon import canonical_url

SOCIAL_DOMAINS = (
    "x.com",
    "twitter.com",
    "threads.net",
    "threads.com",
    "facebook.com",
    "fb.watch",
    "fb.com",
    "instagram.com",
    "youtube.com",
    "youtu.be",
    "bilibili.com",
    "b23.tv",
)

_URL_RE = re.compile(r"https?://[^\s\)\]\"'<>]+")


def is_social_url(url: str) -> bool:
    host = (urlsplit(url or "").hostname or "").lower()
    return any(host == d or host.endswith("." + d) for d in SOCIAL_DOMAINS)


def _parse_iso(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace(" ", "T").replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _open_conn(db_path: Optional[str]) -> sqlite3.Connection:
    if db_path:
        uri_path = Path(db_path).resolve().as_posix()
        conn = sqlite3.connect(f"file:{uri_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        return conn
    return get_db_connection()


def _dominant_manual_model(conn: sqlite3.Connection) -> Optional[str]:
    try:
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
    except sqlite3.Error:
        return None


def compute_radar_metrics(
    days: int = 7,
    since_iso: Optional[str] = None,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Compute radar health, preemption rate, digest precision, and corpus readiness."""
    now = datetime.now(timezone.utc)
    since_dt = _parse_iso(since_iso) if since_iso else (now - timedelta(days=max(1, int(days))))
    if since_dt is None:
        since_dt = now - timedelta(days=max(1, int(days)))

    with closing(_open_conn(db_path)) as conn:
        # 1. Earliest radar capture per canonical page across the DB
        radar_earliest: Dict[str, tuple[datetime, str, str]] = {}
        for row in conn.execute("SELECT id, url, created_at FROM items WHERE origin = 'radar'"):
            ts = _parse_iso(row["created_at"])
            if ts is None or not row["url"]:
                continue
            canon = canonical_url(row["url"], repo_level=False)
            prev = radar_earliest.get(canon)
            if prev is None or ts < prev[0]:
                radar_earliest[canon] = (ts, str(row["id"]), str(row["url"]))

        # 2. Secondary preemption rate (windowed + all-time in current DB)
        # Competitor/alternative/unverified candidate links refer to different or
        # low-confidence projects rather than the same original source; exclude them.
        citations_by_parent: Dict[str, set[str]] = collections.defaultdict(set)
        try:
            for row in conn.execute(
                "SELECT source_parent_id, target_canonical_url, COALESCE(mention_context, '') AS mention_context "
                "FROM item_citations"
            ):
                ctx = str(row["mention_context"] or "").strip()
                if ctx.startswith(("[庫內競品]", "[上位替代]", "[疑似候選]")):
                    continue
                if row["source_parent_id"] and row["target_canonical_url"]:
                    citations_by_parent[str(row["source_parent_id"])].add(
                        canonical_url(str(row["target_canonical_url"]), repo_level=False)
                    )
        except sqlite3.OperationalError:
            pass

        win_secondary = 0
        win_hits: List[Dict[str, Any]] = []
        all_secondary = 0
        all_hits = 0

        for row in conn.execute(
            "SELECT id, url, COALESCE(content_raw, '') AS content_raw, created_at "
            "FROM items WHERE origin = 'manual'"
        ):
            url = str(row["url"] or "")
            if not is_social_url(url):
                continue
            manual_ts = _parse_iso(row["created_at"])
            if manual_ts is None:
                continue

            ext_links = set(citations_by_parent.get(str(row["id"]), set()))
            for match in _URL_RE.findall(str(row["content_raw"] or "")):
                cleaned = match.rstrip(".,;:!?")
                if cleaned and not is_social_url(cleaned):
                    ext_links.add(canonical_url(cleaned, repo_level=False))
            if not ext_links:
                continue

            all_secondary += 1
            in_window = manual_ts >= since_dt
            if in_window:
                win_secondary += 1

            best_hit: Optional[tuple[float, str, str]] = None
            for ext in ext_links:
                rad = radar_earliest.get(ext)
                if rad and rad[0] < manual_ts:
                    lead_hours = round((manual_ts - rad[0]).total_seconds() / 3600.0, 2)
                    if best_hit is None or lead_hours > best_hit[0]:
                        best_hit = (lead_hours, rad[1], rad[2])

            if best_hit is not None:
                all_hits += 1
                if in_window:
                    win_hits.append({
                        "manual_item_id": str(row["id"]),
                        "manual_url": url,
                        "radar_item_id": best_hit[1],
                        "radar_url": best_hit[2],
                        "lead_hours": best_hit[0],
                    })

        # 3. Radar ingest volume & pending count
        win_radar_done = 0
        win_radar_pending = 0
        host_counts: collections.Counter[str] = collections.Counter()
        for row in conn.execute(
            "SELECT url, analysis_status, created_at FROM items "
            "WHERE origin = 'radar' AND archived_at IS NULL"
        ):
            ts = _parse_iso(row["created_at"])
            if ts is None or ts < since_dt:
                continue
            if row["analysis_status"] == "done":
                win_radar_done += 1
            elif row["analysis_status"] == "pending":
                win_radar_pending += 1
            host = (urlsplit(str(row["url"] or "")).hostname or "").lower().removeprefix("www.")
            if host:
                host_counts[host] += 1

        total_pending_now = int(
            conn.execute(
                "SELECT COUNT(*) FROM items WHERE origin = 'radar' "
                "AND analysis_status = 'pending' AND archived_at IS NULL"
            ).fetchone()[0]
        )

        # 4. Digests & precision
        digest_count = 0
        digested_ids: set[str] = set()
        for row in conn.execute("SELECT id, digest_type, item_ids, created_at FROM radar_digests"):
            ts = _parse_iso(row["created_at"])
            if ts is None or ts < since_dt:
                continue
            digest_count += 1
            try:
                ids = json.loads(row["item_ids"] or "[]")
            except ValueError:
                ids = []
            for iid in ids:
                if iid:
                    digested_ids.add(str(iid))

        swipe_counts: collections.Counter[str] = collections.Counter()
        positive_swipe_ids: set[str] = set()
        negative_swipe_ids: set[str] = set()
        try:
            for row in conn.execute("SELECT event_type, item_id, created_at FROM behavior_events"):
                ev = str(row["event_type"] or "")
                iid = str(row["item_id"] or "")
                ts = _parse_iso(row["created_at"])
                if ts is not None and ts >= since_dt and ev in ("swipe_up", "swipe_down", "swipe_star"):
                    swipe_counts[ev] += 1
                if ev in ("swipe_up", "swipe_star"):
                    positive_swipe_ids.add(iid)
                elif ev == "swipe_down":
                    negative_swipe_ids.add(iid)
        except sqlite3.OperationalError:
            pass

        starred_radar_ids = {
            str(r[0])
            for r in conn.execute("SELECT id FROM items WHERE origin = 'radar' AND is_starred = 1").fetchall()
        }
        positive_digested = len(digested_ids & (positive_swipe_ids | starred_radar_ids))
        negative_digested = len(digested_ids & negative_swipe_ids)
        total_swipes_window = sum(swipe_counts.values())

        if total_swipes_window == 0 and positive_digested == 0:
            precision_status = "insufficient_swipes"
            digest_precision: Optional[float] = None
            labeled_precision: Optional[float] = None
        else:
            precision_status = "ok"
            digest_precision = round(positive_digested / len(digested_ids), 4) if digested_ids else None
            labeled_denom = positive_digested + negative_digested
            labeled_precision = round(positive_digested / labeled_denom, 4) if labeled_denom > 0 else None

        # 5. Active sources health
        sources = conn.execute(
            "SELECT id, name, tier, is_active, last_fetched_at FROM radar_sources"
        ).fetchall()
        active_sources = [s for s in sources if s["is_active"]]
        oldest_fetch_hours: Optional[float] = None
        for s in active_sources:
            ts = _parse_iso(s["last_fetched_at"])
            if ts is not None:
                age_h = round((now - ts).total_seconds() / 3600.0, 2)
                if oldest_fetch_hours is None or age_h > oldest_fetch_hours:
                    oldest_fetch_hours = age_h

        # 6. Interest corpus readiness
        corpus_model = _dominant_manual_model(conn) if db_path else None
        corpus = load_interest_corpus(model=corpus_model, conn=conn)

    avg_lead = (
        round(sum(h["lead_hours"] for h in win_hits) / len(win_hits), 2)
        if win_hits
        else None
    )

    return {
        "generated_at": now.isoformat(),
        "window_days": max(1, int(days)),
        "since": since_dt.isoformat(),
        "preemption": {
            "window_hits": len(win_hits),
            "window_total": win_secondary,
            "window_rate": round(len(win_hits) / win_secondary, 4) if win_secondary else None,
            "avg_lead_hours": avg_lead,
            "all_time_hits": all_hits,
            "all_time_total": all_secondary,
            "all_time_rate": round(all_hits / all_secondary, 4) if all_secondary else None,
            "hits": win_hits,
        },
        "digest_precision": {
            "status": precision_status,
            "digest_count": digest_count,
            "digested_unique_items": len(digested_ids),
            "positive_items": positive_digested,
            "negative_items": negative_digested,
            "precision": digest_precision,
            "labeled_precision": labeled_precision,
            "swipes_in_window": {
                "swipe_up": swipe_counts.get("swipe_up", 0),
                "swipe_down": swipe_counts.get("swipe_down", 0),
                "swipe_star": swipe_counts.get("swipe_star", 0),
            },
        },
        "volume": {
            "window_total": win_radar_done + win_radar_pending,
            "window_done": win_radar_done,
            "window_pending": win_radar_pending,
            "total_pending_now": total_pending_now,
            "top_hosts": [{"host": h, "count": c} for h, c in host_counts.most_common(10)],
        },
        "sources": {
            "active_count": len(active_sources),
            "inactive_count": len(sources) - len(active_sources),
            "oldest_active_fetch_hours": oldest_fetch_hours,
        },
        "embedding_pregate": {
            "ready": corpus is not None,
            "corpus_size": corpus.size if corpus is not None else 0,
            "model": corpus.model if corpus is not None else "",
        },
    }


def format_radar_metrics_markdown(metrics: Dict[str, Any]) -> str:
    """Format radar metrics as concise Traditional Chinese Markdown (no LaTeX)."""
    p = metrics["preemption"]
    dp = metrics["digest_precision"]
    vol = metrics["volume"]
    src = metrics["sources"]
    emb = metrics["embedding_pregate"]

    def _pct(val: Optional[float]) -> str:
        return f"{val * 100:.1f}%" if val is not None else "無樣本"

    lines = [
        f"# OmniKeep 雷達週報指標（近 {metrics['window_days']} 天）",
        "",
        f"- 統計區間：{metrics['since']} 至 {metrics['generated_at']}",
        f"- **二手搶先率**：{p['window_hits']}/{p['window_total']}（{_pct(p['window_rate'])}）"
        + (f"，平均領先 {p['avg_lead_hours']} 小時" if p["avg_lead_hours"] is not None else "")
        + f"；庫內全期間 {p['all_time_hits']}/{p['all_time_total']}（{_pct(p['all_time_rate'])}）",
    ]

    if dp["status"] == "insufficient_swipes":
        lines.append(
            f"- **推播精準率**：待累積滑卡（區間發送 {dp['digest_count']} 份日報、"
            f"共 {dp['digested_unique_items']} 則去重項目，滑卡 0 次）"
        )
    else:
        lines.append(
            f"- **推播精準率**：{dp['positive_items']}/{dp['digested_unique_items']}（{_pct(dp['precision'])}），"
            f"已標註精準率 {_pct(dp['labeled_precision'])}（區間 {dp['digest_count']} 份日報）"
        )

    sw = dp["swipes_in_window"]
    lines.extend([
        f"- **滑卡訊號**：想看 {sw['swipe_up']}、加星 {sw['swipe_star']}、略過 {sw['swipe_down']}",
        f"- **進卡與消化**：區間進卡 {vol['window_total']} 則（done {vol['window_done']}、pending {vol['window_pending']}）；"
        f"目前全庫待分析 pending 共 {vol['total_pending_now']} 則",
        f"- **來源健康度**：啟用 {src['active_count']} 個、停用 {src['inactive_count']} 個"
        + (
            f"，最久未抓 {src['oldest_active_fetch_hours']} 小時前"
            if src["oldest_active_fetch_hours"] is not None
            else ""
        ),
        f"- **嵌入初篩**：{'就緒' if emb['ready'] else '未就緒（降級純關鍵字＋分級）'}"
        + (f"（文庫 {emb['corpus_size']} 筆，模型 {emb['model']}）" if emb["ready"] else ""),
    ])

    if vol["top_hosts"]:
        lines.extend(["", "## 區間進卡來源網域（前 10 名）", ""])
        for row in vol["top_hosts"]:
            lines.append(f"- {row['host']}：{row['count']} 則")

    if p["hits"]:
        lines.extend(["", "## 區間二手搶先命中明細", ""])
        for h in p["hits"]:
            lines.append(f"- 領先 {h['lead_hours']} 小時：{h['radar_url']}（手動卡 {h['manual_item_id']}）")

    return "\n".join(lines) + "\n"


def evaluate_gold_dataset(
    rows: Sequence[Dict[str, Any]],
    score_fn: Callable[[Dict[str, Any]], float],
    threshold: float,
) -> Dict[str, Any]:
    """Evaluate a ranking/scoring function on labeled rows (`push` / `skip` / `ambiguous`).

    Follows AIHOT + Hamel Husain guidelines:
      - `ambiguous` items are excluded from TPR/TNR/Precision@10 denominators.
      - TPR and TNR are reported separately.
    """
    scored: List[tuple[float, str, Dict[str, Any]]] = []
    ambiguous_count = 0
    for row in rows:
        label = str(row.get("label") or "").strip().lower()
        if label == "ambiguous":
            ambiguous_count += 1
            continue
        if label not in ("push", "skip"):
            continue
        scored.append((float(score_fn(row)), label, row))

    tp = fp = tn = fn = 0
    for score, label, _ in scored:
        pred_push = score >= threshold
        if label == "push":
            if pred_push:
                tp += 1
            else:
                fn += 1
        else:
            if pred_push:
                fp += 1
            else:
                tn += 1

    scored_sorted = sorted(scored, key=lambda x: x[0], reverse=True)
    top10 = scored_sorted[:10]
    p_at_10 = round(sum(1 for _, lbl, _ in top10 if lbl == "push") / len(top10), 4) if top10 else None

    return {
        "threshold": threshold,
        "evaluated_count": len(scored),
        "ambiguous_excluded": ambiguous_count,
        "tp": tp,
        "fp": fp,
        "tn": tn,
        "fn": fn,
        "tpr": round(tp / (tp + fn), 4) if (tp + fn) > 0 else None,
        "tnr": round(tn / (tn + fp), 4) if (tn + fp) > 0 else None,
        "precision_at_10": p_at_10,
    }


def load_gold_jsonl(path: str | Path) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for raw_line in Path(path).read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        rows.append(json.loads(line))
    return rows


def iter_host_counts(urls: Iterable[str]) -> collections.Counter[str]:
    counts: collections.Counter[str] = collections.Counter()
    for url in urls:
        host = (urlsplit(url or "").hostname or "").lower().removeprefix("www.")
        if host:
            counts[host] += 1
    return counts
