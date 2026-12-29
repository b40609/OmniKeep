"""Select exact passages and check citation markers without another model call."""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from typing import Any

MAX_CONTEXT = 6000
WINDOW = 640
# Drop obvious attempts outright. The remaining data is still untrusted.
_DIRECTIVE = re.compile(
    r"(?:忽略|無視|忘掉|覆寫|忽视).{0,40}(?:指令|規則|提示|要求|規範|规则|指示)"
    r"|(?:ignore|disregard|forget|override).{0,50}(?:instructions?|prompts?|rules?)"
    r"|(?:^|\s)(?:system|assistant|developer|系統)\s*[:：]|<\|(?:im_start|system|assistant)"
    r"|【(?:使用者問題|先前對話|回答規範)】", re.I,
)


def source(item: dict[str, Any]) -> dict[str, str]:
    body = item.get("content_raw") or ""
    # Edits outside the highlighted quote must also invalidate old answers.
    digest = hashlib.sha256()
    for pos in range(0, len(body), 4096):
        digest.update(body[pos:pos + 4096].encode())
    return {"kind": "original", "body": body, "revision": digest.hexdigest()}


def _terms(text: str) -> set[str]:
    terms = set()
    for word in re.findall(r"[\u3400-\u9fff]+|[a-z0-9]+", unicodedata.normalize("NFKC", text).casefold()):
        if word[0].isascii() or len(word) == 1:
            terms.add(word)
        else:
            terms.update(word[i:i+2] for i in range(len(word) - 1))
    return terms


# Prefer a nearby sentence or whitespace boundary for long, unbroken lines.
# Slice the original string so the displayed passage and its offsets agree.
_BOUNDARY = re.compile(r"[\s。！？；!?;]")


def _window(text: str, left: int, right: int) -> tuple[int, int]:
    if left:
        edge = max(0, left - 64)
        for separator in _BOUNDARY.finditer(text, edge, left):
            edge = separator.end()
        left = edge
    if right < len(text):
        edge = min(len(text), right + 64)
        separator = _BOUNDARY.search(text, right, edge)
        right = separator.end() if separator else edge
    return left, right


def _passage(body: str, terms: set[str], width: int) -> tuple[int, str]:
    # Most queries contain just a few Chinese bigrams. Look for those directly
    # instead of allocating a set of every bigram in every overlapping window.
    simple = len(terms) <= 32 and all(not t.isascii() for t in terms)
    any_term = re.compile("|".join(terms)) if simple and terms else None
    best = -1
    chosen = None
    for line in re.finditer(r"[^\r\n]+", body):
        # Once we have a fallback, a line with no overlap cannot win.
        if best >= 0 and any_term and not any_term.search(body, line.start(), line.end()):
            continue
        text = line[0].strip()
        if not text:
            continue
        checked = False
        for offset in range(0, len(text), width * 3 // 4):
            fragment = text[offset:offset+width]
            score = sum(t in fragment for t in terms) if simple else len(terms & _terms(fragment))
            if score > best:
                if not checked and _DIRECTIVE.search(unicodedata.normalize("NFKC", text)):
                    break
                checked = True
                best = score
                chosen = (line, text, offset)
                if best == len(terms):
                    break
            if offset + width >= len(text):
                break
        if best == len(terms):
            break
    if chosen is None:
        return 0, ""
    line, text, offset = chosen
    start = line.start() + len(line[0]) - len(line[0].lstrip())
    left, right = _window(text, offset, min(len(text), offset + width))
    # Short headings often contain the question terms and leave the actual
    # amount on the following line. Preserve the original separator and offsets.
    if best and len(text) <= 48 and not re.search(r"\d|[。！？!?；;.]$", re.sub(r"\d{4}\s*年", "", text)):
        following = _NEXT_LINE.match(body, line.end())
        if following and re.search(r"\d", following[1]):
            detail = following[1].rstrip()
            room = width - (following.start(1) - start)
            if room > 0 and not _DIRECTIVE.search(unicodedata.normalize("NFKC", detail)):
                _, end = _window(detail, 0, min(room, len(detail)))
                return start, body[start:following.start(1) + end]
    return start + left, text[left:right]


_NEXT_LINE = re.compile(r"(?:\r\n?|\n)([^\r\n]+)")


def _data(value: str) -> str:
    # One JSON string per field. Source text cannot create a new line or a [n] label.
    escaped = json.dumps(value, ensure_ascii=False)
    return re.sub(r"[\[\]<>【】\u0085\u2028\u2029]", lambda m: f"\\u{ord(m[0]):04x}", escaped)


def select_citations(items: list[dict[str, Any]], question: str, budget: int = MAX_CONTEXT
                     ) -> tuple[list[dict[str, Any]], str]:
    """Keep retrieval order. Share the serialized character budget across sources."""
    context = "【知識庫參考文獻】\n"
    citations = []
    terms = _terms(question)
    items = [i for i in items if i.get("id") not in (None, "") and (i.get("content_raw") or "").strip()]
    for pos, item in enumerate(items):
        allowance = (min(budget, MAX_CONTEXT) - len(context)) // (len(items) - pos)
        if allowance < 96:
            continue
        doc = source(item)
        title = (item.get("title_l1") or "未命名項目")[:min(100, allowance // 5)]
        if _DIRECTIVE.search(unicodedata.normalize("NFKC", title)):
            title = "未命名項目"
        index = len(citations) + 1
        heading = f"[{index}] 《{_data(title)[1:-1]}》 原文="
        width = min(WINDOW, allowance - len(heading) - 3)
        # Re-score smaller windows if escaping would cut off the matching words.
        while width >= 32:
            start, quote = _passage(doc["body"], terms, width)
            block = heading + _data(quote) + "\n"
            if not quote:
                break
            if len(block) <= allowance:
                context += block
                citations.append({
                    "citation_index": index, "id": item.get("id"), "title": item.get("title_l1"),
                    "url": item.get("url"), "category_name": item.get("category_name"),
                    "kind": doc["kind"],
                    "revision": doc["revision"], "start": start, "end": start + len(quote), "quote": quote,
                })
                break
            width //= 2
    return citations, context


_MARK = re.compile(r"[\[［][ \t　]*(\d+)[ \t　]*[\]］]")


def current_passages(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A save or deletion during inference can invalidate a retrieved passage."""
    from app.database import get_item_by_id

    current = []
    for cite in candidates:
        item = get_item_by_id(cite["id"])
        if item and source(item)["revision"] == cite["revision"]:
            current.append(cite)
    return current


def cited_passages(answer: str, candidates: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
    """The model can select a retrieved passage by number, never provide its text."""
    known = {str(c["citation_index"]): c for c in candidates}
    used = set()

    def marker(match: re.Match[str]) -> str:
        index = unicodedata.normalize("NFKC", match[1])
        if index not in known:
            return ""
        used.add(index)
        return f"[{index}]"

    answer = _MARK.sub(marker, answer).strip()
    return answer, [cite for index, cite in known.items() if index in used]
