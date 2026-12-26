"""按需主題維基編譯（Topic Compile）與確定性矛盾 Lint（零改 Schema、預設零付費 API 成本）。

借鏡 llm-wiki 衍生知識編譯思想，但堅持「原始 SQLite 收藏是唯一事實來源、維基頁純屬按需衍生」：
1. list_compile_topics(min_items=3): 列出收錄數達標（預設 >= 3 筆）的技術標籤與分類主題。
2. lint_topic_items(topic, items): 純規則檢查同一工具／Repo 的正負結論衝突、社群反例、過時條目與缺口。
3. compile_topic_wiki(topic, ...): 產出帶 [item_id] 溯源引用的繁體中文主題維基頁（嚴禁 LaTeX），並選擇性寫入 wiki/<slug>.md。
"""
from __future__ import annotations

import hashlib
import json
import re
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from app.config import settings
from app import outbound
from app.database import get_db_connection

_GH_REPO_RE = re.compile(
    r"(?:https?://)?(?:www\.)?github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)",
    re.IGNORECASE,
)
_GH_RESERVED_OWNERS = frozenset({
    "topics", "explore", "marketplace", "settings", "orgs", "sponsors",
    "features", "pricing", "about", "login", "signup", "blog", "issues",
    "pulls", "notifications", "user-attachments", "apps", "advisories",
})

# 正面詞使用負向回顧排除否定前綴（如「不建議採用」「不推薦」「不穩定」「not recommended」），徹底避免把負面結論誤判為正面
_POSITIVE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("推薦", re.compile(r"(?<![不非未無勿別])推薦")),
    ("建議採用", re.compile(r"(?<![不非未無勿別])建議採用")),
    ("首選", re.compile(r"(?<![不非未無勿別])首選")),
    ("值得導入", re.compile(r"(?<![不非未無勿別])值得導入")),
    ("最佳實踐", re.compile(r"(?<![不非未無勿別])最佳實踐")),
    ("穩定", re.compile(r"(?<![不非未無勿別])穩定")),
    ("高效", re.compile(r"(?<![不非未無勿別])高效")),
    ("adopt", re.compile(r"(?<!\bnot\s)(?<!\bdon't\s)(?<!\bdo\snot\s)\badopt\b")),
    ("recommended", re.compile(r"(?<!\bnot\s)\brecommended\b")),
)
_NEGATIVE_SIGNALS = (
    "不建議", "不推薦", "不值得", "棄用", "停更", "閃退", "踩雷", "風險", "避免", "封號", "淘汰", "不穩定", "高風險",
    "not recommended", "deprecated", "avoid", "broken", "archived", "rejected", "unstable",
)


def _safe_slug(topic: str) -> str:
    raw = str(topic or "").strip().lower()
    cleaned = re.sub(r"[^\w\u4e00-\u9fff-]+", "-", raw).strip("-_")
    cleaned = re.sub(r"-{2,}", "-", cleaned)[:54]
    base = cleaned or "topic"
    # 若原主題含符號（如 C++ vs C#、../../etc/passwd）導致淨化後不等於原文，補 6 碼短雜湊防互相覆寫
    if base != raw:
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:6]
        return f"{base}-{digest}"
    return base


def _parse_json_list(raw: Any) -> List[Any]:
    if isinstance(raw, list):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            val = json.loads(raw)
            return val if isinstance(val, list) else []
        except Exception:
            return []
    return []


def _extract_repos(item: Dict[str, Any]) -> List[str]:
    blob = " ".join([
        str(item.get("url") or ""),
        str(item.get("title_l1") or ""),
        str(item.get("summary_l1") or ""),
        str(item.get("deep_analysis") or "")[:3000],
    ])
    repos: List[str] = []
    seen = set()
    for m in _GH_REPO_RE.finditer(blob):
        owner, name = m.group(1), m.group(2).removesuffix(".git")
        if owner.lower() in _GH_RESERVED_OWNERS or not name:
            continue
        key = f"{owner}/{name}".lower()
        if key not in seen:
            seen.add(key)
            repos.append(f"{owner}/{name}")
    return repos


def _parse_iso_dt(raw: Any) -> Optional[datetime]:
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def list_compile_topics(min_items: int = 3, limit: int = 30, *, mcp: bool = False) -> List[Dict[str, Any]]:
    """統計資料庫中收錄數 >= min_items 的可編譯主題（聚合 tech_tags 與 category_name）。"""
    threshold = max(1, int(min_items))
    max_rows = max(1, min(int(limit), 100))
    buckets: Dict[str, Dict[str, Any]] = {}

    with closing(get_db_connection()) as conn:
        rows = conn.execute(
            """
            SELECT id, category_name, tech_tags, created_at, updated_at
            FROM items
            WHERE archived_at IS NULL
              AND (source_type IS NULL OR source_type != 'insight')
            ORDER BY COALESCE(updated_at, created_at) DESC
            """
        ).fetchall()

    for r in rows:
        if mcp and not outbound.visible(dict(r), mcp=True):
            continue
        item_id = str(r["id"])
        ts = str(r["updated_at"] or r["created_at"] or "")
        labels: List[str] = []
        cat = str(r["category_name"] or "").strip()
        if cat and cat.upper() not in ("INBOX", "GENERAL", "OTHER"):
            labels.append(cat)
        for tag in _parse_json_list(r["tech_tags"]):
            t = str(tag or "").strip()
            if t:
                labels.append(t)

        seen_in_item = set()
        for lbl in labels:
            key = lbl.lower()
            if key in seen_in_item:
                continue
            seen_in_item.add(key)
            entry = buckets.get(key)
            if entry is None:
                buckets[key] = {
                    "topic": lbl,
                    "slug": _safe_slug(lbl),
                    "count": 1,
                    "latest_at": ts[:19],
                    "sample_ids": [item_id],
                }
            else:
                entry["count"] += 1
                if ts[:19] > entry["latest_at"]:
                    entry["latest_at"] = ts[:19]
                if len(entry["sample_ids"]) < 5:
                    entry["sample_ids"].append(item_id)

    qualified = [b for b in buckets.values() if b["count"] >= threshold]
    qualified.sort(key=lambda b: (b["count"], b["latest_at"], b["topic"].lower()), reverse=True)
    return qualified[:max_rows]


def fetch_topic_items(topic: str, max_items: int = 25, include_archived: bool = False) -> List[Dict[str, Any]]:
    """依主題精準匹配 tech_tags / category_name，若不足再補標題與摘要子字串匹配。"""
    needle = str(topic or "").strip()
    if not needle:
        return []
    low = needle.lower()
    cap = max(1, min(int(max_items), 60))

    where_arch = "" if include_archived else "AND archived_at IS NULL"
    like_pat = f"%{low}%"
    with closing(get_db_connection()) as conn:
        rows = conn.execute(
            f"""
            SELECT * FROM items
            WHERE (source_type IS NULL OR source_type != 'insight')
              {where_arch}
              AND (
                  LOWER(COALESCE(category_name, '')) = ?
                  OR LOWER(COALESCE(tech_tags, '')) LIKE ?
                  OR LOWER(COALESCE(title_l1, '')) LIKE ?
                  OR LOWER(COALESCE(summary_l1, '')) LIKE ?
                  OR LOWER(COALESCE(user_note, '')) LIKE ?
              )
            ORDER BY COALESCE(updated_at, created_at) DESC
            """,
            (low, like_pat, like_pat, like_pat, like_pat),
        ).fetchall()

    exact_matches: List[Dict[str, Any]] = []
    fuzzy_matches: List[Dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        tags = [str(t).strip() for t in _parse_json_list(d.get("tech_tags")) if str(t).strip()]
        d["tech_tags"] = tags
        d["community_counterpoints"] = _parse_json_list(d.get("community_counterpoints"))
        cat_low = str(d.get("category_name") or "").strip().lower()
        tag_lows = {t.lower() for t in tags}
        if low == cat_low or low in tag_lows:
            exact_matches.append(d)
        else:
            hay = " ".join([
                str(d.get("title_l1") or ""),
                str(d.get("summary_l1") or ""),
                str(d.get("user_note") or ""),
            ]).lower()
            if low in hay:
                fuzzy_matches.append(d)

    combined = exact_matches + fuzzy_matches
    return combined[:cap]


def lint_topic_items(topic: str, items: List[Dict[str, Any]], *, now: Optional[datetime] = None) -> Dict[str, Any]:
    """確定性主題健康與矛盾檢查（0 token 成本）：偵測同工具正負結論衝突、社群反例、過時條目與證據缺口。"""
    ref_now = now or datetime.now(timezone.utc)
    contradictions: List[Dict[str, Any]] = []
    counterpoints_all: List[Dict[str, Any]] = []
    stale_items: List[Dict[str, Any]] = []
    missing_deep: List[str] = []
    missing_source_url: List[str] = []

    # 追蹤每個實體（GitHub repo 或主題本身）的正／負訊號條目
    entity_pos: Dict[str, List[Dict[str, Any]]] = {}
    entity_neg: Dict[str, List[Dict[str, Any]]] = {}

    dates: List[tuple[Dict[str, Any], Optional[datetime]]] = []
    for it in items:
        item_id = str(it.get("id") or "")
        title = str(it.get("title_l1") or "(無標題)")
        summary = str(it.get("summary_l1") or "")
        deep = str(it.get("deep_analysis") or "")
        note = str(it.get("user_note") or "")
        cps = it.get("community_counterpoints") or []

        if not deep.strip():
            missing_deep.append(item_id)
        if not str(it.get("url") or "").startswith("http"):
            missing_source_url.append(item_id)

        for cp in cps:
            if isinstance(cp, dict) and cp.get("point"):
                counterpoints_all.append({
                    "item_id": item_id,
                    "title": title,
                    "category": str(cp.get("category") or "limitation"),
                    "point": str(cp.get("point")),
                })

        text_blob = f"{title} {summary} {note} {deep[:2000]}".lower()
        pos_hits = [label for label, pat in _POSITIVE_PATTERNS if pat.search(text_blob)]
        neg_hits = [kw for kw in _NEGATIVE_SIGNALS if kw in text_blob]
        if cps:
            neg_hits.append("community_counterpoints")

        # 若該條目明顯以負面警示為主（負面訊號數 >= 正面訊號數且帶反例或明確勸退詞），不同時列為正面立場
        repos = _extract_repos(it)
        entities = [r.lower() for r in repos] if repos else [f"topic:{topic.lower()}"]
        for ent in entities:
            if neg_hits:
                entity_neg.setdefault(ent, []).append({"id": item_id, "title": title, "signals": neg_hits[:3]})
            if pos_hits and not neg_hits:
                entity_pos.setdefault(ent, []).append({"id": item_id, "title": title, "signals": pos_hits[:3]})

        dt = _parse_iso_dt(it.get("updated_at") or it.get("created_at"))
        dates.append((it, dt))

    # 同一實體在不同條目間同時有正面推薦與負面警示 -> 標出矛盾待釐清（雙向去重且全域嚴格上限 12 組）
    seen_pairs: set[tuple[str, str, str]] = set()
    for ent in sorted(set(entity_pos) & set(entity_neg)):
        if len(contradictions) >= 12:
            break
        for p_rec in entity_pos[ent]:
            if len(contradictions) >= 12:
                break
            for n_rec in entity_neg[ent]:
                if p_rec["id"] == n_rec["id"]:
                    continue
                pair_key = (ent, min(p_rec["id"], n_rec["id"]), max(p_rec["id"], n_rec["id"]))
                if pair_key in seen_pairs:
                    continue
                seen_pairs.add(pair_key)
                contradictions.append({
                    "entity": ent.removeprefix("topic:"),
                    "positive_item_id": p_rec["id"],
                    "positive_title": p_rec["title"],
                    "positive_signals": p_rec["signals"],
                    "negative_item_id": n_rec["id"],
                    "negative_title": n_rec["title"],
                    "negative_signals": n_rec["signals"],
                    "detail": (
                        f"實體「{ent.removeprefix('topic:')}」在 [{p_rec['id']}] 偏向正面（{', '.join(p_rec['signals'])}），"
                        f"但在 [{n_rec['id']}] 出現警示／反例（{', '.join(n_rec['signals'])}），建議核對適用前提與版本。"
                    ),
                })
                break

    # 時效檢查：若同主題有 30 天內新收錄，則超過 90 天的舊收錄標為潛在過時
    has_recent = any(dt is not None and (ref_now - dt).days <= 30 for _, dt in dates)
    if has_recent:
        for it, dt in dates:
            if dt is not None and (ref_now - dt).days >= 90:
                stale_items.append({
                    "item_id": str(it.get("id") or ""),
                    "title": str(it.get("title_l1") or ""),
                    "age_days": (ref_now - dt).days,
                })

    return {
        "topic": topic,
        "item_count": len(items),
        "contradictions": contradictions,
        "counterpoints": counterpoints_all[:20],
        "stale_items": stale_items[:15],
        "coverage_gaps": {
            "missing_deep_analysis_ids": missing_deep[:15],
            "missing_source_url_ids": missing_source_url[:15],
        },
        "healthy": len(contradictions) == 0 and len(stale_items) == 0,
    }


def _render_topic_markdown(topic: str, items: List[Dict[str, Any]], lint: Dict[str, Any], compiled_at: str) -> str:
    lines: List[str] = [
        f"# 主題維基：{topic}",
        "",
        f"- 編譯時間：{compiled_at}",
        f"- 彙整收錄數：{len(items)} 篇（原始事實來源：OmniKeep SQLite，本檔為按需衍生頁）",
        f"- 矛盾與時效 Lint：衝突 {len(lint['contradictions'])} 組、社群反例 {len(lint['counterpoints'])} 條、過時提醒 {len(lint['stale_items'])} 篇",
        "",
        "## 核心條目與溯源索引",
    ]
    if not items:
        lines.append("- 目前資料庫中找不到符合此主題的收錄。")
    for idx, it in enumerate(items, 1):
        star = " [★]" if it.get("is_starred") else ""
        intent = str(it.get("intent") or "")
        lens_tag = f"（意圖：{intent}）" if "lens:" in intent else ""
        created = str(it.get("created_at") or "")[:10]
        lines.append(f"### {idx}. [{it['id']}] {it.get('title_l1') or '(無標題)'}{star}{lens_tag}")
        lines.append(f"- 日期 / 分類：{created} | {it.get('category_name') or 'INBOX'}")
        if it.get("url"):
            lines.append(f"- 來源連結：{it['url']}")
        if it.get("user_note"):
            lines.append(f"- 個人備忘：{it['user_note']}")
        summary = str(it.get("summary_l1") or "（無摘要）").strip()
        lines.append(f"- 重點摘要：{summary[:280]}")
        lines.append("")

    # 涉入 GitHub Repo 彙總
    repo_map: Dict[str, List[str]] = {}
    for it in items:
        for r in _extract_repos(it):
            repo_map.setdefault(r, []).append(str(it["id"]))
    if repo_map:
        lines.append("## 涉及開源專案（GitHub Repo）")
        for repo, ref_ids in sorted(repo_map.items(), key=lambda kv: (-len(kv[1]), kv[0].lower())):
            id_str = "、".join(f"`{i}`" for i in ref_ids[:6])
            lines.append(f"- `https://github.com/{repo}`（引用條目：{id_str}）")
        lines.append("")

    lines.append("## 矛盾與反例檢查（Topic Lint）")
    if lint["contradictions"]:
        lines.append("### 潛在結論衝突（建議核對前提與版本）")
        for c in lint["contradictions"]:
            lines.append(f"- **{c['entity']}**：{c['detail']}")
    else:
        lines.append("- 未偵測到跨條目正負結論衝突。")

    if lint["counterpoints"]:
        lines.append("")
        lines.append("### 已記錄之社群反例與限制")
        for cp in lint["counterpoints"][:10]:
            lines.append(f"- [{cp['item_id']}]（{cp['category']}）{cp['point']}")

    if lint["stale_items"]:
        lines.append("")
        lines.append("### 時效漂移提醒（>= 90 天且同主題有近期新收錄）")
        for st in lint["stale_items"]:
            lines.append(f"- [{st['item_id']}] {st['title']}（已 {st['age_days']} 天未更新）")

    gaps = lint["coverage_gaps"]
    if gaps["missing_deep_analysis_ids"]:
        lines.append("")
        lines.append(f"- 缺少深度剖析之條目：{', '.join(gaps['missing_deep_analysis_ids'][:8])}")

    return "\n".join(lines).strip() + "\n"


def compile_topic_wiki(
    topic: str,
    *,
    min_items: int = 1,
    max_items: int = 25,
    include_archived: bool = False,
    write_file: bool = True,
    output_dir: Optional[Path] = None,
    mcp: bool = False,
) -> Dict[str, Any]:
    """按需編譯指定主題維基 Markdown 並跑矛盾 Lint。預設 0 付費 token 成本。"""
    clean_topic = str(topic or "").strip()
    if not clean_topic:
        raise ValueError("主題名稱不能為空")

    items = fetch_topic_items(clean_topic, max_items=max_items, include_archived=include_archived)
    if mcp:
        items = [item for item in items if outbound.visible(item, mcp=True)]
    if len(items) < max(1, int(min_items)):
        return {
            "success": False,
            "topic": clean_topic,
            "item_count": len(items),
            "min_items": max(1, int(min_items)),
            "error": f"主題「{clean_topic}」僅找到 {len(items)} 筆收錄，低於編譯門檻 {max(1, int(min_items))} 筆。",
            "lint": lint_topic_items(clean_topic, items),
            "markdown": "",
            "output_path": None,
        }

    compiled_at = datetime.now().astimezone().isoformat(timespec="seconds")
    lint = lint_topic_items(clean_topic, items)
    markdown = _render_topic_markdown(clean_topic, items, lint, compiled_at)

    out_path_str: Optional[str] = None
    if write_file:
        base_dir = Path(output_dir) if output_dir is not None else (Path(settings.DATABASE_PATH).resolve().parent / "wiki")
        base_dir.mkdir(parents=True, exist_ok=True)
        slug = _safe_slug(clean_topic)
        target = (base_dir / f"{slug}.md").resolve()
        if not target.is_relative_to(base_dir.resolve()):
            raise ValueError("不合法的輸出路徑")
        target.write_text(markdown, encoding="utf-8")
        out_path_str = str(target)

    return {
        "success": True,
        "topic": clean_topic,
        "slug": _safe_slug(clean_topic),
        "compiled_at": compiled_at,
        "item_count": len(items),
        "item_ids": [str(i["id"]) for i in items],
        "lint": lint,
        "markdown": markdown,
        "output_path": out_path_str,
    }
