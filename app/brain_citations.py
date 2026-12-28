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
    # Edits outside the highlighted quote must also invalidate old answers.
    digest = hashlib.sha256()
    for pos in range(0, len(body), 4096):
        digest.update(body[pos:pos + 4096].encode())
    return {"kind": kind, "body": body, "revision": digest.hexdigest()}


def _terms(text: str) -> set[str]:
    terms = set()
    for word in re.findall(r"[\u3400-\u9fff]+|[a-z0-9]+", unicodedata.normalize("NFKC", text).casefold()):
        if word[0].isascii() or len(word) == 1:
            terms.add(word)
        else:
            terms.update(word[i:i+2] for i in range(len(word) - 1))
    return terms


# One code point in, one out. NFKC can change length and invalidate quote offsets.
_WIDTH = {i: i - 0xFEE0 for i in range(0xFF01, 0xFF5F)}
_WIDTH.update({ord("−"): ord("-"), ord("　"): ord(" ")})


def _whole_values(text: str, left: int, right: int) -> tuple[int, int]:
    if (left or right < len(text)) and re.search(r"\d", text):
        for value in _VALUE.finditer(text.translate(_WIDTH)):
            if value.start() >= right:
                break
            if value.start() < left < value.end():
                left = value.start()
            if value.end() > right:
                right = value.end()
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
    left, right = _whole_values(text, offset, min(len(text), offset + width))
    # Short headings often contain the question terms and leave the actual
    # amount on the following line. Preserve the original separator and offsets.
    if best and len(text) <= 48 and not re.search(r"\d|[。！？!?；;.]$", re.sub(r"\d{4}\s*年", "", text)):
        following = _NEXT_LINE.match(body, line.end())
        if following and re.search(r"\d", following[1]):
            detail = following[1].rstrip()
            room = width - (following.start(1) - start)
            if room > 0 and not _DIRECTIVE.search(unicodedata.normalize("NFKC", detail)):
                _, end = _whole_values(detail, 0, min(room, len(detail)))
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
_BREAK = re.compile(r"(?:[。！？!?；;]|\.(?!\d))(?:[ \t　]*\[\d+\])*|\n")
_GROUP = re.compile(r"\[\d+\](?:[ \t　]*\[\d+\])*")
_CODES = r"USD|EUR|TWD|JPY|GBP|CNY|HKD"
_CURRENCIES = {"NT$": "TWD", "新台幣": "TWD", "新臺幣": "TWD", "元": "TWD",
               "US$": "USD", "美元": "USD", "歐元": "EUR", "日圓": "JPY", "日元": "JPY"}
_SCALE = {"億": 100000000, "萬": 10000, "千": 1000, "百": 100, "": 1}
_NUMBER = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
_PART = re.compile(rf"({_NUMBER})[ \t]*([億萬千百]?)")
_VALUE = re.compile(
    r"(?P<year>\d{4})\s*[-/.年]\s*(?P<month>\d{1,2})\s*[-/.月]\s*(?P<day>\d{1,2})\s*日?"
    r"|(?:(?P<sign>[+-])[ \t]*)?"
    rf"(?:(?P<currency>NT\$|US\$|新台幣|新臺幣|美元|歐元|日圓|日元|\$|¥|(?<![a-z])(?:{_CODES}))[ \t]*"
    r"(?:(?P<inner_sign>[+-])[ \t]*)?)?"
    rf"(?P<number>{_NUMBER}(?:[ \t]*[億萬千百](?:[ \t]*{_NUMBER})?){{0,4}})[ \t]*"
    r"(?P<unit>美元|歐元|日圓|日元|元|%|年|月|日|天|小時|分鐘|毫秒|秒|人|件|公斤|公克|公里|公尺|"
    rf"(?:{_CODES}|°[CF]|℃|℉|[KMGT]?i?B(?:ps|/s)?|m?L|kg|mg|g|km|cm|mm|m|ms|s|Hz|kHz|MHz|GHz)(?![a-z]))?", re.I,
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
            if re.search(r"[億萬千百]", number) and len(number) <= 20:
                amount = sum(Decimal(n) * _SCALE[scale] for n, scale in _PART.findall(number))
                number = format(amount, "f")
            if "-" in (match["sign"], match["inner_sign"]):
                number = "-" + number
            # Keep unit case (Mb and MB differ). Only currency codes are case insensitive.
            currency = _CURRENCIES.get(currency, currency)
            if unit in _CURRENCIES or re.fullmatch(_CODES, unit, re.I):
                suffix = _CURRENCIES.get(unit, unit.upper())
                if not currency or currency == suffix:
                    currency, unit = suffix, ""
            if "." in number:
                number = number.rstrip("0").rstrip(".")
            key = currency + number + unit
        yield key, match[0].strip()


def _claims(answer: str):
    # Keep offsets for warning excerpts, but skip list ordinals as claims.
    scan = re.sub(r"(?m)^[ \t]*\d+[.、](?=\s)", lambda m: " " * len(m[0]), answer)
    start = 0
    for boundary in _BREAK.finditer(scan + "\n"):
        sentence = answer[start:boundary.end()].strip()
        start = boundary.end()
        # Separate independently cited clauses, preserving joint references
        # like [1][2]. Accept either leading or trailing citation groups.
        groups = list(_GROUP.finditer(sentence))
        cuts = ([g.start() for g in groups[1:]] if sentence.startswith("[")
                else [g.end() for g in groups[:-1]])
        left = 0
        for right in [*cuts, len(sentence)]:
            yield sentence[left:right].strip(" \t　,，、")
            left = right


def check_answer(answer: str, citations: list[dict[str, Any]]) -> tuple[str, list[dict[str, str]]]:
    """Check values only against the passages cited by this claim."""
    known = {str(c["citation_index"]): c for c in citations}
    evidence = {n: {key for key, _ in _values(c["quote"])} if c["kind"] == "original" else set()
                for n, c in known.items()}

    def marker(match: re.Match[str]) -> str:
        index = unicodedata.normalize("NFKC", match[1])
        return f"[{index}]" if index in known else "（引用不存在）"

    answer = _MARK.sub(marker, answer)
    warnings = []
    for sentence in _claims(answer):
        claim = re.sub(r"^\s*(?:[*#]+|\d+[.、])\s+", "", _MARK.sub("", sentence))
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
