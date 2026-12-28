"""Select exact passages and check citation markers without another model call."""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from decimal import Decimal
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
    raw = item.get("content_raw") or ""
    kind, body = ("original", raw) if raw.strip() else ("summary", item.get("summary_l1") or "")
    return {"kind": kind, "body": body, "revision": hashlib.sha256(body.encode()).hexdigest()}


def _terms(text: str) -> set[str]:
    terms = set()
    for word in re.findall(r"[\u3400-\u9fff]+|[a-z0-9]+", text.casefold()):
        if word[0].isascii() or len(word) == 1:
            terms.add(word)
        else:
            terms.update(word[i:i+2] for i in range(len(word) - 1))
    return terms


def _passage(body: str, terms: set[str], width: int) -> tuple[int, str]:
    best = (-1, 0, "")
    for line in re.finditer(r"[^\r\n]+", body):
        text = line[0].strip()
        if not text or _DIRECTIVE.search(unicodedata.normalize("NFKC", text)):
            continue
        start = line.start() + len(line[0]) - len(line[0].lstrip())
        for offset in range(0, len(text), width * 3 // 4):
            fragment = text[offset:offset+width]
            score = len(terms & _terms(fragment))
            if score > best[0]:
                best = score, start + offset, fragment
            if offset + width >= len(text):
                break
    return best[1], best[2]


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
    for pos, item in enumerate(items):
        allowance = (min(budget, MAX_CONTEXT) - len(context)) // (len(items) - pos)
        if allowance < 96:
            continue
        doc = source(item)
        title = (item.get("title_l1") or "未命名項目")[:min(100, allowance // 5)]
        if _DIRECTIVE.search(unicodedata.normalize("NFKC", title)):
            title = "未命名項目"
        index = len(citations) + 1
        label = "原文" if doc["kind"] == "original" else "僅有摘要"
        heading = f"[{index}] 《{_data(title)[1:-1]}》 {label}="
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
                    "summary": item.get("summary_l1"), "rrf_score": item.get("rrf_score", 0.0),
                    "similarity": item.get("similarity", 0.0), "kind": doc["kind"],
                    "revision": doc["revision"], "start": start, "end": start + len(quote), "quote": quote,
                })
                break
            width //= 2
    return citations, context


_MARK = re.compile(r"[\[［][ \t　]*(\d+)[ \t　]*[\]］]")
# Accept markers on either side of sentence punctuation, including adjacent [1][2].
_BREAK = re.compile(r"(?:[。！？!?；;]|\.(?!\d))(?P<refs>(?:[ \t]*\[\d+\])*)|\n")
_CODES = r"USD|EUR|TWD|JPY|GBP|CNY|HKD"
_VALUE = re.compile(
    r"(?P<year>\d{4})\s*[-/.年]\s*(?P<month>\d{1,2})\s*[-/.月]\s*(?P<day>\d{1,2})\s*日?"
    rf"|(?:(?P<currency>NT\$|US\$|新台幣|新臺幣|美元|\$|¥|(?<![a-z])(?:{_CODES}))[ \t]*)?"
    r"(?P<number>[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)[ \t]*"
    r"(?P<unit>萬美元|億美元|萬元|億元|美元|元|%|年|月|日|天|萬|億|小時|分鐘|毫秒|秒|人|件|"
    rf"(?:{_CODES}|°[CF]|[KMGT]?i?B|kg|mg|g|km|cm|mm|m|ms|s|Hz|kHz|MHz|GHz)(?![a-z]))?", re.I,
)


def _values(text: str):
    text = unicodedata.normalize("NFKC", text.replace("**", "")).replace("−", "-")
    for match in _VALUE.finditer(text):
        if match["year"]:
            key = "-".join(part.lstrip("0") or "0" for part in match.groups()[:3])
        else:
            currency = (match["currency"] or "").upper()
            unit = match["unit"] or ""
            number = match["number"].replace(",", "")
            if unit.startswith(("萬", "億")) and len(number) < 20:
                number = format(Decimal(number) * (10000 if unit[0] == "萬" else 100000000), "f")
                unit = unit[1:]
            # Keep unit case (Mb and MB differ). Only currency codes are case insensitive.
            if re.fullmatch(_CODES, unit, re.I):
                currency, unit = unit.upper(), ""
            if currency in ("NT$", "新台幣", "新臺幣", "TWD"):
                unit = unit or "元"
                currency = ""
            if currency in ("US$", "美元") or unit == "美元":
                currency, unit = "USD", ""
            if "." in number:
                number = number.rstrip("0").rstrip(".")
            key = currency + number + unit
        yield key, match[0].strip()


def check_answer(answer: str, citations: list[dict[str, Any]]) -> tuple[str, list[dict[str, str]]]:
    """Check values only against the passages cited by this sentence."""
    known = {str(c["citation_index"]): c for c in citations}
    evidence = {n: {key for key, _ in _values(c["quote"])} if c["kind"] == "original" else set()
                for n, c in known.items()}

    def marker(match: re.Match[str]) -> str:
        index = unicodedata.normalize("NFKC", match[1])
        return f"[{index}]" if index in known else "（引用不存在）"

    answer = _MARK.sub(marker, answer)
    warnings = []
    start = 0
    # Keep offsets for warning excerpts, but skip list ordinals as claims.
    scan = re.sub(r"(?m)^[ \t]*\d+[.、](?=\s)", lambda m: " " * len(m[0]), answer)
    for boundary in _BREAK.finditer(scan + "\n"):
        sentence = answer[start:boundary.end()].strip()
        start = boundary.end()
        claim = re.sub(r"^\s*(?:[-*#]+|\d+[.、])\s+", "", _MARK.sub("", sentence))
        if not re.search(r"\w", claim):
            continue
        refs = _MARK.findall(sentence)
        supported = set().union(*(evidence[n] for n in refs))
        missing = dict.fromkeys(value for key, value in _values(claim) if key not in supported)
        if missing:
            warnings.append({"claim": sentence, "message": "原文沒有找到「" + "、".join(missing) + "」"})
        elif not refs:
            warnings.append({"claim": sentence, "message": "這句沒有附上有效引用"})
    return answer, warnings
