"""
OmniKeep Entity & Tool Resolver
Automated resolution of mentioned open-source tools and projects without explicit URLs.
Features:
- GitHub Search API integration with rate-limit protection & optional GITHUB_TOKEN
- Candidate ranking & LLM multiple-choice judge (anti-hallucination constraint)
- Dual-track confidence categorization (verified >= 0.7, candidate 0.4-0.7, rejected < 0.4)
"""

import logging
import re
from typing import List, Dict, Any, Optional
from urllib.parse import quote, quote_plus, urlparse, urlunparse

from app.config import settings
from app.network import public_http_client, validate_url, UnsafeURL
from app.parsers.github_repo import repo_from_url
from app.providers import get_primary_provider
from app.schemas.intelligence import sanitize_and_validate_judge, sanitize_and_validate_query

logger = logging.getLogger("omnikeep.tool_resolver")

GITHUB_SEARCH_API = "https://api.github.com/search/repositories"
_GITHUB_SEARCH_CACHE: Dict[str, List[Dict[str, Any]]] = {}

HUGGINGFACE_SEARCH_API = "https://huggingface.co/api/models"
_HUGGINGFACE_SEARCH_CACHE: Dict[str, List[Dict[str, Any]]] = {}

_URL_VERIFY_CACHE: Dict[str, Dict[str, Any]] = {}
_URL_VERIFY_CACHE_MAX = 512
_BAD_URL_CHARS_RE = re.compile(r'[\s\x00-\x1f\x7f\u2026<>"{}|\\^`]')


def _cache_url_verify(key: str, value: Dict[str, Any]) -> None:
    """Cache only definitive verification outcomes (ok / 404 / invalid) with bounded size."""
    if len(_URL_VERIFY_CACHE) >= _URL_VERIFY_CACHE_MAX:
        _URL_VERIFY_CACHE.pop(next(iter(_URL_VERIFY_CACHE)))
    _URL_VERIFY_CACHE[key] = dict(value)


def is_valid_http_url(url: str) -> bool:
    """Deterministic syntax guard for external HTTP(S) URLs (blocks truncated `…`, whitespace, bad hosts).

    Prevents truncated URLs such as `https://github.com/minglink/dsh-j…` from entering citations
    or triggering Telegram `Bad Request: BUTTON_URL_INVALID`.
    """
    u = (url or "").strip()
    if not u or len(u) > 2048:
        return False
    if _BAD_URL_CHARS_RE.search(u):
        return False
    if u.endswith("...") or "/..." in u:
        return False
    try:
        parsed = urlparse(u)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").strip()
    if not host or "." not in host or host.startswith(".") or host.endswith("."):
        return False
    if any(ord(ch) > 127 for ch in host):
        return False
    return True


def sanitize_telegram_button_url(url: str) -> str:
    """Return a Telegram-safe HTTP(S) URL for inline keyboard buttons, or empty string if invalid."""
    clean = (url or "").strip().split("#")[0]
    if not is_valid_http_url(clean):
        return ""
    parsed = urlparse(clean)
    safe_path = quote(parsed.path, safe="/:@!$&'()*+,;=-._~%")
    safe_query = quote(parsed.query, safe="=&/:@!$'()*+,;?-._~%")
    encoded = urlunparse((parsed.scheme, parsed.netloc, safe_path, parsed.params, safe_query, ""))
    if len(encoded) > 2048 or any(ord(ch) > 127 for ch in encoded):
        return ""
    return encoded


def _url_appears_in_source(url: str, content_raw: str) -> bool:
    """True when the URL (ignoring scheme/trailing slash) literally appeared in the fetched source text."""
    if not url or not content_raw:
        return False
    norm = re.sub(r"^https?://(?:www\.)?", "", url.strip(), flags=re.IGNORECASE).rstrip("/").lower()
    if not norm:
        return False
    return norm in content_raw.lower()


async def verify_explicit_url(url: str, *, in_source: bool = False) -> Dict[str, Any]:
    """Verify an LLM-supplied canonical_url before marking it verified (F1②).

    - Rejects syntactically invalid or truncated URLs immediately.
    - For GitHub repository URLs, checks GitHub Repo API (with HEAD fallback on 403/429).
    - For non-GitHub URLs, sends a lightweight HEAD (fallback GET headers) check; 404/invalid
      never becomes verified. On 403 anti-bot challenges, preserves verified only when the URL
      appeared verbatim in the source text (`in_source=True`).
    """
    clean_url = (url or "").strip()
    if not is_valid_http_url(clean_url):
        return {"ok": False, "drop_url": True, "reason": "網址格式無效或遭截斷"}

    cache_key = f"{clean_url.lower()}|src={int(in_source)}"
    if cache_key in _URL_VERIFY_CACHE:
        return dict(_URL_VERIFY_CACHE[cache_key])

    try:
        validate_url(clean_url)
    except (UnsafeURL, ValueError):
        res = {"ok": False, "drop_url": True, "reason": "非公開安全網址"}
        _cache_url_verify(cache_key, res)
        return dict(res)

    gh_repo = repo_from_url(clean_url)
    if gh_repo:
        owner, repo_name = gh_repo
        headers = {
            "User-Agent": "OmniKeep-ToolResolver/1.0",
            "Accept": "application/vnd.github.v3+json",
        }
        if settings.GITHUB_TOKEN:
            headers["Authorization"] = f"Bearer {settings.GITHUB_TOKEN}"
        api_url = f"https://api.github.com/repos/{owner}/{repo_name}"
        try:
            async with public_http_client(timeout=6.0, follow_redirects=True) as client:
                resp = await client.get(api_url, headers=headers)
                if resp.status_code == 200:
                    data = resp.json()
                    res = {
                        "ok": True,
                        "canonical_url": data.get("html_url") or clean_url,
                        "full_name": data.get("full_name") or f"{owner}/{repo_name}",
                        "stars": int(data.get("stargazers_count") or 0),
                    }
                    _cache_url_verify(cache_key, res)
                    return dict(res)
                if resp.status_code in (404, 410):
                    res = {"ok": False, "drop_url": True, "reason": "GitHub 倉庫不存在"}
                    _cache_url_verify(cache_key, res)
                    return dict(res)
                # Rate limited (403/429) or transient GitHub API error: verify repo page via HEAD
                head_resp = await client.head(f"https://github.com/{owner}/{repo_name}")
                if 200 <= head_resp.status_code < 400:
                    res = {"ok": True, "canonical_url": clean_url, "full_name": f"{owner}/{repo_name}"}
                    _cache_url_verify(cache_key, res)
                    return dict(res)
                if head_resp.status_code in (404, 410):
                    res = {"ok": False, "drop_url": True, "reason": "GitHub 倉庫不存在"}
                    _cache_url_verify(cache_key, res)
                    return dict(res)
        except Exception as exc:  # noqa: BLE001 - transient errors are not cached
            logger.debug("[ToolResolver] GitHub URL verify error for %s: %s", clean_url, exc)
        # Transient rate-limit / network failures are intentionally NOT cached
        return {"ok": False, "drop_url": not in_source, "reason": "無法確認 GitHub 倉庫存在"}

    # Non-GitHub URL: HEAD check (fallback GET if 405/501)
    try:
        async with public_http_client(timeout=6.0, follow_redirects=True) as client:
            resp = await client.head(clean_url)
            status = resp.status_code
            if status in (405, 501):
                async with client.stream("GET", clean_url) as get_resp:
                    status = get_resp.status_code
            if 200 <= status < 400:
                res = {"ok": True, "canonical_url": clean_url}
                _cache_url_verify(cache_key, res)
                return dict(res)
            if status in (404, 410):
                res = {"ok": False, "drop_url": True, "reason": f"目標頁不存在 (HTTP {status})"}
                _cache_url_verify(cache_key, res)
                return dict(res)
            if status in (401, 403) and in_source:
                # Anti-bot/login wall on a URL explicitly cited by the source itself
                res = {"ok": True, "canonical_url": clean_url}
                _cache_url_verify(cache_key, res)
                return dict(res)
            # Non-definitive 4xx/5xx: do not cache permanently
            return {"ok": False, "drop_url": not in_source, "reason": f"無法驗證目標頁 (HTTP {status})"}
    except Exception as exc:  # noqa: BLE001 - transient network failure is not cached
        logger.debug("[ToolResolver] URL verify error for %s: %s", clean_url, exc)
        return {"ok": False, "drop_url": not in_source, "reason": "目標網址連線驗證失敗"}

TOOL_JUDGE_SYSTEM_PROMPT = """你是一位嚴謹的軟體架構、開源生態與 AI 模型評審官。
你的任務是判定社群貼文所提及的開源工具、技術專案或 AI 模型，是否吻合 GitHub 或 Hugging Face 搜尋出的候選專案。

嚴格原則（絕對防幻覺）：
1. 只能從提供的候選項目中挑選（以數字編號 1 到 N 代表），或者若完全不吻合，必須將 matched_index 設為 null。
2. 絕對嚴禁捏造任何不在候選清單內的 URL 或專案名稱。
3. 信心指標 confidence 必須在 0.0 到 1.0 之間：
   - >= 0.7：名稱高度吻合，且功能描述、技術棧與貼文所提及的核心完全一致（若為該模型的官方開源實作、主流 C++/推理移植版或核心社群封裝庫，亦屬有效匹配）。
   - 0.4 到 0.7：名稱相似或概念吻合，但貼文資訊有限、無法 100% 確信為作者所指之唯一專案。
   - < 0.4：毫不相干或同名但完全不同領域。
4. 領域一致是必要條件：即使候選專案名稱與提及名稱完全相同、星數很高，只要 repo 描述或標籤所屬領域（例如「量化交易／金融回測」）與貼文或演講上下文（例如「定理證明／形式化驗證」）對不上，就必須拒絕匹配（matched_index 設為 null、confidence < 0.4）。
5. 輸出合法的 JSON 物件：
{
  "matched_index": 1,
  "confidence": 0.95,
  "reason": "專案名稱與功能描述完全符合貼文提及內容"
}"""

QUERY_EXTRACTION_PROMPT = """分析以下貼文內容與標題（包含逐字稿、視覺文字與說明欄），判斷文中是否提及了具體的軟體工具、開源專案、AI 模型、CLI 指令、GitHub 倉庫或 Hugging Face 模型庫（如 OpenMontage、LocateAnything、baoyu-design、impeccable），但尚未附上官方網址。
若是，請提取 1 組最適合在 GitHub 或 Hugging Face 檢索的精確關鍵字（純專案/模型名稱，英文字母優先，例如 'OpenMontage'、'LocateAnything'、'baoyu-design'、'impeccable'）。
若貼文只是純個人生活瑣事、時事新聞且未提及任何開源專案、AI 模型或軟體工具，請回傳 null。

嚴格輸出合法 JSON 物件：
{
  "has_tool": true,
  "tool_name": "提及名稱（如 OpenMontage、LocateAnything）",
  "search_query": "用於搜尋的精確關鍵字（如 OpenMontage、LocateAnything）"
}"""


def normalize_query_variants(q: str) -> List[str]:
    """Generate search variants by stripping common guide/awesome/list affixes and model size suffixes."""
    clean = q.strip()
    variants = [clean]
    suffixes = [
        "指南", "手冊", "手册", "教程", "大全", "清單", "清单", "筆記", "笔记",
        "合集", "入門", "入门", "實踐", "实践", "專案", "专案", "倉庫", "仓库",
        "guide", "awesome", "cheatsheet", "list", "tutorial", "starter"
    ]
    core = clean
    for s in suffixes:
        core = re.sub(rf"(?i)(^{re.escape(s)}[\s\-_/:]*|[\s\-_/:]*{re.escape(s)}$)", "", core).strip()

    # Strip model parameter count / version suffixes (e.g. -3B, -7B, -14B, -v1.0)
    core_stripped = re.sub(r'(?i)[-_]?(?:\d+b|v\d+(?:\.\d+)*|preview|latest|small|base|large)$', '', core).strip()
    if core_stripped and len(core_stripped) >= 2:
        core = core_stripped

    if core and core.lower() != clean.lower() and len(core) >= 2:
        variants.append(core)
    return variants


async def _fetch_github_api(clean_query: str, limit: int = 5) -> List[Dict[str, Any]]:
    """Single query call to GitHub search API."""
    headers = {
        "User-Agent": "OmniKeep-ToolResolver/1.0",
        "Accept": "application/vnd.github.v3+json"
    }
    if settings.GITHUB_TOKEN:
        headers["Authorization"] = f"Bearer {settings.GITHUB_TOKEN}"

    url = f"{GITHUB_SEARCH_API}?q={quote_plus(clean_query)}&sort=stars&order=desc&per_page={limit}"

    try:
        async with public_http_client(timeout=8.0, follow_redirects=True) as client:
            resp = await client.get(url, headers=headers)
            if resp.status_code == 200:
                data = resp.json()
                items = data.get("items", [])
                candidates = []
                for item in items[:limit]:
                    candidates.append({
                        "full_name": item.get("full_name", ""),
                        "name": item.get("name", ""),
                        "html_url": item.get("html_url", ""),
                        "description": (item.get("description") or "").strip(),
                        "stars": int(item.get("stargazers_count", 0)),
                        "language": item.get("language") or "",
                        "topics": item.get("topics", [])
                    })
                return candidates
            elif resp.status_code in (403, 429):
                logger.warning(f"[ToolResolver] GitHub search rate limit encountered (status {resp.status_code})")
                return []
            else:
                logger.debug(f"[ToolResolver] GitHub API returned status {resp.status_code} for query: {clean_query}")
                return []
    except Exception as e:  # noqa: BLE001 - GitHub search is best effort
        logger.warning(f"[ToolResolver] GitHub search failed for '{clean_query}': {e}")
        return []


async def search_github_repositories(query: str, limit: int = 5) -> List[Dict[str, Any]]:
    """Search GitHub public repositories with rate limit tolerance, affix normalization and auth token support."""
    clean_query = query.strip()
    if not clean_query:
        return []

    # Clean query to prevent invalid GitHub search syntax
    clean_query = re.sub(r'[\r\n\t]+', ' ', clean_query)
    clean_query = clean_query[:100].strip()

    cache_key = f"{clean_query.lower()}:{limit}"
    if cache_key in _GITHUB_SEARCH_CACHE:
        return _GITHUB_SEARCH_CACHE[cache_key]

    variants = normalize_query_variants(clean_query)
    merged_candidates: List[Dict[str, Any]] = []
    seen_urls = set()

    for q_var in variants:
        sub_cache_key = f"{q_var.lower()}:{limit}"
        if sub_cache_key in _GITHUB_SEARCH_CACHE:
            cands = _GITHUB_SEARCH_CACHE[sub_cache_key]
        else:
            cands = await _fetch_github_api(q_var, limit)
            _GITHUB_SEARCH_CACHE[sub_cache_key] = cands

        for c in cands:
            if c["html_url"] not in seen_urls:
                seen_urls.add(c["html_url"])
                merged_candidates.append(c)

    # Sort merged candidates by stars descending
    merged_candidates.sort(key=lambda x: x["stars"], reverse=True)
    top_candidates = merged_candidates[:limit]
    _GITHUB_SEARCH_CACHE[cache_key] = top_candidates
    return top_candidates


async def search_huggingface_models(query: str, limit: int = 5) -> List[Dict[str, Any]]:
    """Search Hugging Face Hub models for open-weight models, checkpoints and spaces."""
    clean_query = query.strip()
    if not clean_query:
        return []

    clean_query = re.sub(r'[\r\n\t]+', ' ', clean_query)[:100].strip()
    cache_key = f"hf:{clean_query.lower()}:{limit}"
    if cache_key in _HUGGINGFACE_SEARCH_CACHE:
        return _HUGGINGFACE_SEARCH_CACHE[cache_key]

    variants = normalize_query_variants(clean_query)
    merged_candidates: List[Dict[str, Any]] = []
    seen_ids = set()

    for q_var in variants:
        url = f"{HUGGINGFACE_SEARCH_API}?search={quote_plus(q_var)}&limit={limit}"
        headers = {"User-Agent": "OmniKeep-ToolResolver/1.0"}
        try:
            async with public_http_client(timeout=8.0, follow_redirects=True) as client:
                resp = await client.get(url, headers=headers)
                if resp.status_code == 200:
                    items = resp.json()
                    for item in items[:limit]:
                        mid = item.get("id") or ""
                        if mid and mid not in seen_ids:
                            seen_ids.add(mid)
                            likes = int(item.get("likes", 0))
                            downloads = int(item.get("downloads", 0))
                            tag = item.get("pipeline_tag") or "model"
                            merged_candidates.append({
                                "full_name": mid,
                                "name": mid.split("/")[-1] if "/" in mid else mid,
                                "html_url": f"https://huggingface.co/{mid}",
                                "description": f"Hugging Face 模型 ({tag}) · 下載量 {downloads:,} · 愛心 {likes:,}",
                                "stars": likes,
                                "downloads": downloads,
                                "language": tag,
                                "topics": [tag, "huggingface"],
                                "platform": "huggingface"
                            })
        except Exception as e:  # noqa: BLE001 - Hugging Face search is best effort
            logger.warning(f"[ToolResolver] HuggingFace search failed for '{q_var}': {e}")

    merged_candidates.sort(key=lambda x: (x.get("downloads", 0), x["stars"]), reverse=True)
    top_candidates = merged_candidates[:limit]
    _HUGGINGFACE_SEARCH_CACHE[cache_key] = top_candidates
    return top_candidates


_CONTEXT_STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "in", "into",
    "is", "it", "of", "on", "or", "that", "the", "this", "to", "with", "your",
    "tool", "tools", "project", "projects", "repo", "repository", "open", "source",
}

_LANGUAGE_ONLY_TOKENS = {
    "python", "javascript", "typescript", "rust", "go", "golang", "java",
    "c++", "c#", "csharp", "ruby", "php", "swift", "kotlin", "shell", "bash",
}

_ZH_EN_CONCEPT_HINTS = {
    "地圖": {"map", "maps", "mapping"},
    "可視化": {"visual", "visualize", "visualization"},
    "視覺": {"visual", "vision"},
    "設計": {"design", "ui", "ux"},
    "證明": {"prove", "prover", "proof", "theorem", "formal", "verification"},
    "驗證": {"verify", "verification", "formal", "test", "testing", "check"},
    "形式化": {"formal", "verification", "theorem", "prover"},
    "量化": {"quant", "quantitative", "algorithmic", "trading"},
    "交易": {"trading", "trade", "finance", "backtest", "algorithmic"},
    "回測": {"backtest", "backtesting", "trading"},
    "外掛": {"plugin", "plugins", "extension"},
    "插件": {"plugin", "plugins", "extension"},
}


def _extract_domain_tokens(text: str, exclude_name: str = "") -> set[str]:
    """Extract normalized domain tokens (plus bilingual concept hints) from text."""
    lower = (text or "").lower()
    tokens: set[str] = set()
    for raw in re.findall(r"[a-z0-9][a-z0-9_+#.-]*", lower):
        if len(raw) >= 2:
            tokens.add(raw)
        for part in re.split(r"[-_./]", raw):
            if len(part) >= 2:
                tokens.add(part)

    for zh_term, en_hints in _ZH_EN_CONCEPT_HINTS.items():
        if zh_term in lower:
            tokens.update(en_hints)

    excluded = set(_CONTEXT_STOPWORDS)
    if exclude_name:
        ex_low = exclude_name.strip().lower()
        excluded.add(ex_low)
        excluded.update(p for p in re.split(r"[-_./\s]+", ex_low) if p)

    return tokens - excluded


def _owner_named_in_context(mention_context: str, candidate: Dict[str, Any]) -> bool:
    """True when the repository's owner is the person or company the context names.

    The owner is part of a project's identity: "Matt Pocock's skills" is mattpocock/skills, not
    anthropics/skills. On 2026-11-29 the domain-token check below ignored the owner, rejected
    mattpocock/skills (its description shares no word with the context) and left the choice to
    the LLM judge, which linked anthropics/skills. Spaces and punctuation are ignored, so
    "Matt Pocock" matches "mattpocock"; owners shorter than 4 characters are not trusted."""
    owner = (candidate.get("full_name") or "").split("/", 1)[0].lower()
    owner = re.sub(r"[^a-z0-9]", "", owner)
    if len(owner) < 4:
        return False
    return owner in re.sub(r"[^a-z0-9]", "", (mention_context or "").lower())


def _context_aligns_with_candidate(target_name: str, mention_context: str, candidate: Dict[str, Any]) -> bool:
    """Verify mention_context shares non-trivial domain overlap with candidate metadata."""
    if not (mention_context or "").strip():
        return False
    if _owner_named_in_context(mention_context, candidate):
        return True

    ctx_tokens = _extract_domain_tokens(mention_context, exclude_name=target_name)
    cand_text = " ".join([
        str(candidate.get("description") or ""),
        " ".join(str(t) for t in (candidate.get("topics") or [])),
    ])
    cand_tokens = _extract_domain_tokens(cand_text, exclude_name=target_name)

    overlap = (ctx_tokens & cand_tokens) - _LANGUAGE_ONLY_TOKENS
    return bool(overlap)


async def judge_best_matching_repo(
    target_name: str,
    mention_context: str,
    candidates: List[Dict[str, Any]],
    provider=None
) -> Dict[str, Any]:
    """Judge candidates via LLM multiple-choice to guarantee factual linking without hallucinations."""
    if not candidates:
        return {"matched": None, "confidence": 0.0, "reason": "無候選專案"}

    # Exact name fast-path only when candidate metadata actually aligns with mention_context;
    # otherwise defer to the LLM judge so same-name repos in other domains are not linked blindly.
    clean_target = target_name.strip().lower()
    for c in candidates:
        c_name = c["name"].lower()
        if (c_name == clean_target or c["full_name"].lower().endswith("/" + clean_target)) and (c["stars"] >= 20 or c.get("downloads", 0) >= 100):
            if _context_aligns_with_candidate(target_name, mention_context, c):
                p_prefix = "Hugging Face 模型" if c.get("platform") == "huggingface" else "倉庫"
                score_metric = f"下載 {c.get('downloads', 0):,}" if c.get("platform") == "huggingface" else f"★{c['stars']:,}"
                return {
                    "matched": c,
                    "confidence": 0.95,
                    "reason": f"{p_prefix} '{c['full_name']}' 與提及名稱及領域上下文一致 ({score_metric})"
                }

    # Format candidates for LLM multiple choice
    candidate_lines = []
    for idx, c in enumerate(candidates, 1):
        desc = c["description"][:160] if c["description"] else "無描述"
        topics_str = ", ".join(c.get("topics", [])[:4]) if c.get("topics") else "無標籤"
        plat_label = "[Hugging Face]" if c.get("platform") == "huggingface" else "[GitHub]"
        stat_label = f"下載 {c.get('downloads', 0):,} · ♥{c['stars']:,}" if c.get("platform") == "huggingface" else f"★{c['stars']:,}"
        candidate_lines.append(
            f"[{idx}] {plat_label} {c['full_name']} ({stat_label})\n"
            f"    網址: {c['html_url']}\n"
            f"    說明: {desc}\n"
            f"    標籤: {topics_str}"
        )
    candidates_text = "\n\n".join(candidate_lines)

    prompt = f"""請審查以下開源與 AI 模型候選項目，判斷是否有吻合貼文提及之專案/模型：

提及名稱：{target_name}
提及上下文/亮點：{mention_context}

候選清單：
{candidates_text}

請根據上述規範，輸出嚴格 JSON 選擇題判定結果。"""

    try:
        active_provider = provider or get_primary_provider()
        res_raw = await active_provider.generate_json(prompt, TOOL_JUDGE_SYSTEM_PROMPT)
        judge = sanitize_and_validate_judge(res_raw)
        matched_idx = judge.matched_index
        confidence = judge.confidence
        reason = judge.reason

        if isinstance(matched_idx, int) and 1 <= matched_idx <= len(candidates):
            return {
                "matched": candidates[matched_idx - 1],
                "confidence": confidence,
                "reason": reason
            }
    except Exception as e:  # noqa: BLE001 - the judge is best effort; no match is a valid answer
        logger.warning(f"[ToolResolver] LLM judge failed: {e}")

    # Fallback when LLM judge returns inconclusive
    return {"matched": None, "confidence": 0.0, "reason": "未找到吻合專案"}


async def extract_tool_query_from_content(
    content_raw: str,
    default_title: str,
    provider=None
) -> Optional[Dict[str, str]]:
    """Determine if content describes an open-source tool and extract GitHub search keyword."""
    # Fast heuristic check before calling LLM
    combined = f"{default_title} {content_raw[:1500]}".lower()
    tech_keywords = ["github", "repo", "開源", "工具", "指令", "cli", "套件", "專案", "代碼", "code", "ai", "agent", "指南", "手冊", "手册", "教程", "大全", "awesome"]
    if not any(k in combined for k in tech_keywords):
        return None

    prompt = f"""標題：{default_title}
貼文內容節錄：
{content_raw[:2500]}

請依規範判斷是否有未附網址之開源工具/專案，並輸出 JSON。"""

    try:
        active_provider = provider or get_primary_provider()
        res_raw = await active_provider.generate_json(prompt, QUERY_EXTRACTION_PROMPT)
        q_obj = sanitize_and_validate_query(res_raw)
        if q_obj.has_tool and q_obj.search_query:
            return {"tool_name": q_obj.tool_name or q_obj.search_query, "search_query": q_obj.search_query}
    except Exception as e:  # noqa: BLE001 - extraction is best effort
        logger.warning(f"[ToolResolver] Query extraction failed: {e}")

    return None


async def resolve_mentioned_tools(
    content_raw: str,
    default_title: str,
    ai_result: Dict[str, Any],
    provider=None
) -> List[Dict[str, Any]]:
    """Main entrypoint: enrich sub_entities with resolved open-source project & Hugging Face model links."""
    sub_entities = ai_result.get("sub_entities") or []
    if not isinstance(sub_entities, list):
        sub_entities = []

    enriched: List[Dict[str, Any]] = []

    # 1. Resolve existing sub_entities that lack a canonical_url
    for sub in sub_entities:
        if not isinstance(sub, dict):
            continue
        name = (sub.get("name") or "").strip()
        url = (sub.get("canonical_url") or "").strip()
        reason = (sub.get("reason") or "").strip()

        # If LLM supplied a URL, validate syntax and existence before trusting as verified (F1②).
        if url.startswith("http://") or url.startswith("https://"):
            in_source = _url_appears_in_source(url, content_raw)
            check = await verify_explicit_url(url, in_source=in_source)
            if check.get("ok"):
                verified_url = check.get("canonical_url") or url
                sub["canonical_url"] = verified_url
                sub["status"] = "verified"
                if check.get("stars"):
                    sub["stars"] = check["stars"]
                if "huggingface.co" in verified_url and not sub["name"].startswith("🤗"):
                    sub["name"] = f"🤗 {sub['name']}"
                elif repo_from_url(verified_url) and not sub["name"].startswith("📦"):
                    sub["name"] = f"📦 {sub['name']}"
            else:
                if check.get("drop_url", True):
                    sub["canonical_url"] = ""
                    sub["status"] = "unverified"
                else:
                    sub["status"] = "candidate"
                if "[待確認]" not in reason and "[疑似候選]" not in reason:
                    sub["reason"] = f"[待確認] {reason}" if reason else "[待確認] 網址尚未驗證"
            enriched.append(sub)
            continue

        # Needs lookup if name is present
        if name:
            clean_name = re.sub(r'^[📦🤗\s]+', '', name).strip()
            combined_txt = f"{clean_name} {reason} {default_title} {content_raw[:800]}".lower()
            is_model_likely = any(term in combined_txt for term in (
                "huggingface", "model", "模型", "大模型", "權重", "safetensors", "checkpoint",
                "-3b", "-7b", "-8b", "-14b", "-70b", "vlm", "llm", "定位", "grounding"
            ))

            hf_candidates = []
            if is_model_likely:
                hf_candidates = await search_huggingface_models(clean_name, limit=3)

            gh_candidates = await search_github_repositories(clean_name, limit=5)

            judge_context = f"{reason} (標題：{default_title})" if default_title and default_title not in reason else reason

            # Check Hugging Face match
            matched_hf = None
            if hf_candidates:
                judge_hf = await judge_best_matching_repo(clean_name, judge_context, hf_candidates, provider=provider)
                if judge_hf.get("confidence", 0.0) >= 0.7:
                    matched_hf = judge_hf.get("matched")

            # Check GitHub match
            matched_gh = None
            if gh_candidates:
                judge_gh = await judge_best_matching_repo(clean_name, judge_context, gh_candidates, provider=provider)
                if judge_gh.get("confidence", 0.0) >= 0.7:
                    matched_gh = judge_gh.get("matched")

            # Dual-track enrichment: If both matched, add both!
            if matched_hf and matched_gh:
                sub["name"] = f"🤗 {matched_hf['full_name']}"
                sub["canonical_url"] = matched_hf["html_url"]
                sub["status"] = "verified"
                sub["stars"] = matched_hf["stars"]
                sub["matched_name"] = matched_hf["full_name"]
                sub["reason"] = f"{reason} · Hugging Face 模型卡 (下載 {matched_hf.get('downloads', 0):,})"
                enriched.append(sub)

                gh_sub = {
                    "name": f"📦 {matched_gh['full_name']}",
                    "canonical_url": matched_gh["html_url"],
                    "status": "verified",
                    "stars": matched_gh["stars"],
                    "matched_name": matched_gh["full_name"],
                    "reason": f"{reason} · GitHub 代碼倉庫 (★{matched_gh['stars']:,})"
                }
                enriched.append(gh_sub)
                continue
            elif matched_hf:
                sub["name"] = f"🤗 {matched_hf['full_name']}"
                sub["canonical_url"] = matched_hf["html_url"]
                sub["status"] = "verified"
                sub["stars"] = matched_hf["stars"]
                sub["matched_name"] = matched_hf["full_name"]
                sub["reason"] = f"{reason} · Hugging Face 模型卡 (下載 {matched_hf.get('downloads', 0):,})"
                enriched.append(sub)
                continue
            elif matched_gh:
                sub["name"] = f"📦 {matched_gh['full_name']}"
                sub["canonical_url"] = matched_gh["html_url"]
                sub["status"] = "verified"
                sub["stars"] = matched_gh["stars"]
                sub["matched_name"] = matched_gh["full_name"]
                sub["reason"] = f"{reason} · GitHub: {matched_gh['full_name']} (★{matched_gh['stars']:,})"
                enriched.append(sub)
                continue
            else:
                candidates = hf_candidates + gh_candidates
                if candidates:
                    judge = await judge_best_matching_repo(clean_name, judge_context, candidates, provider=provider)
                    confidence = judge.get("confidence", 0.0)
                    matched = judge.get("matched")
                    if matched and confidence >= 0.4:
                        prefix = "🤗" if matched.get("platform") == "huggingface" else "📦"
                        sub["name"] = f"{prefix} {matched['full_name']}"
                        sub["canonical_url"] = matched["html_url"]
                        sub["status"] = "candidate"
                        sub["stars"] = matched["stars"]
                        sub["matched_name"] = matched["full_name"]
                        sub["reason"] = f"[疑似候選] {reason} · {matched['full_name']}"
                        sub["candidate_repos"] = [c["html_url"] for c in candidates[:3]]
                    else:
                        sub["canonical_url"] = ""
                        sub["status"] = "unverified"
                        if "[待確認]" not in reason and "[疑似候選]" not in reason:
                            sub["reason"] = f"[待確認] {reason}".strip()
                else:
                    sub["canonical_url"] = ""
                    sub["status"] = "unverified"
                    if "[待確認]" not in reason and "[疑似候選]" not in reason:
                        sub["reason"] = f"[待確認] {reason}".strip()
                enriched.append(sub)

    # 2. Check if any sub_entity was successfully resolved with a concrete URL
    has_resolved_url = any((s.get("canonical_url") or "").startswith("http") for s in enriched)

    # If no concrete URL was found (either sub_entities was empty or contained unresolvable generic names),
    # trigger global extraction from title, description, transcripts, and visual text!
    if not has_resolved_url:
        tool_info = await extract_tool_query_from_content(content_raw, default_title, provider=provider)
        if tool_info:
            tool_name = tool_info["tool_name"]
            search_query = tool_info["search_query"]
            clean_q = re.sub(r'^[📦🤗\s]+', '', search_query).strip()
            combined_txt = f"{clean_q} {default_title} {content_raw[:800]}".lower()
            is_model_likely = any(term in combined_txt for term in (
                "huggingface", "model", "模型", "大模型", "權重", "safetensors", "checkpoint",
                "-3b", "-7b", "-8b", "-14b", "-70b", "vlm", "llm", "locate"
            ))

            hf_cands = await search_huggingface_models(clean_q, limit=3) if is_model_likely else []
            gh_cands = await search_github_repositories(clean_q, limit=5)
            candidates = hf_cands + gh_cands

            if candidates:
                context_snippet = f"{default_title}: {content_raw[:300]}"
                judge = await judge_best_matching_repo(tool_name, context_snippet, candidates, provider=provider)
                confidence = judge.get("confidence", 0.0)
                matched = judge.get("matched")
                judge_reason = judge.get("reason", "")

                if matched and confidence >= 0.7:
                    prefix = "🤗" if matched.get("platform") == "huggingface" else "📦"
                    discovered = {
                        "name": f"{prefix} {matched['full_name']}",
                        "canonical_url": matched["html_url"],
                        "reason": f"文中提及專案 · {matched['full_name']} - {judge_reason}",
                        "status": "verified",
                        "stars": matched["stars"],
                        "matched_name": matched["full_name"]
                    }
                    # Filter out ghost entries unless they were explicitly marked unverified
                    enriched = [discovered] + [
                        s for s in enriched
                        if (s.get("canonical_url") or "").startswith("http") or s.get("status") == "unverified"
                    ]
                elif matched and confidence >= 0.4:
                    prefix = "🤗" if matched.get("platform") == "huggingface" else "📦"
                    discovered = {
                        "name": f"{prefix} {matched['full_name']}",
                        "canonical_url": matched["html_url"],
                        "reason": f"[疑似候選] 文中提及專案 · {matched['full_name']}",
                        "status": "candidate",
                        "stars": matched["stars"],
                        "matched_name": matched["full_name"],
                        "candidate_repos": [c["html_url"] for c in candidates[:3]]
                    }
                    enriched = [discovered] + [
                        s for s in enriched
                        if (s.get("canonical_url") or "").startswith("http") or s.get("status") == "unverified"
                    ]

    # Clean up enriched list: keep entries with real URLs or explicitly marked unverified (no fabricated URL)
    enriched = [
        s for s in enriched
        if (s.get("canonical_url") or "").startswith("http") or s.get("status") == "unverified"
    ]

    # 3. Discover Taiwan / localized counterpart for regional projects (e.g. 潤學 / 出海)
    resolved_with_url = [e for e in enriched if (e.get("canonical_url") or "").startswith("http")]
    if resolved_with_url:
        tw_counterpart = await resolve_taiwan_counterpart(
            resolved_with_url[0].get("name", ""),
            content_raw,
            provider=provider
        )
        if tw_counterpart and not any(e.get("canonical_url") == tw_counterpart["canonical_url"] for e in enriched):
            enriched.append(tw_counterpart)

    return enriched


# Regional indicators: topics like 润学 / 走线 / 出海 / 墙内 / 移民. Matched as substrings of the
# lowercased title and text, so no English word belongs here: "run" (for 润) matched run, running
# and runtime in English articles and tied a job board to 60 unrelated items (2026-10-31..11-25).
REGIONAL_KEYWORDS = ("润学", "出海", "移民", "墙内", "走线", "海外求职", "海外工作")


async def resolve_taiwan_counterpart(
    target_name: str,
    content_raw: str,
    provider=None
) -> Optional[Dict[str, Any]]:
    """Discover and resolve Taiwan/localized counterpart for regional projects."""
    combined = f"{target_name} {content_raw[:1000]}".lower()

    if not any(k in combined for k in REGIONAL_KEYWORDS):
        return None

    # Search Taiwan developer counterpart repositories
    tw_queries = ["f2etw/jobs", "goodjack/developer-roadmap-chinese"]
    for q in tw_queries:
        candidates = await search_github_repositories(q, limit=1)
        if candidates:
            c = candidates[0]
            if "f2etw" in c["full_name"].lower():
                return {
                    "name": "f2etw/jobs",
                    "canonical_url": c["html_url"],
                    "reason": f"[台灣對等資源] 台灣前端與全端工程師海外與遠端職缺看板 (★{c['stars']:,}) · 提供日本/歐美遠端與簽證出海機會",
                    "status": "verified",
                    "stars": c["stars"],
                    "matched_name": c["full_name"]
                }
            elif "developer-roadmap" in c["full_name"].lower():
                return {
                    "name": "developer-roadmap-chinese",
                    "canonical_url": c["html_url"],
                    "reason": f"[台灣對等資源] 開發者技術路線圖台灣繁中版 (★{c['stars']:,}) · 涵蓋技術面試與出海指南",
                    "status": "verified",
                    "stars": c["stars"],
                    "matched_name": c["full_name"]
                }
    return None
