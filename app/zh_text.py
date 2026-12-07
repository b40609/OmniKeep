"""Simplified Chinese that slipped into text the AI wrote, turned into Taiwan Traditional.

The analysis prompt asks for Traditional Chinese, but the no-signup services (Qwen and similar
models) still write some Simplified: the 2026-11-18 new-user trial saved titles such as
「从零手寫 GPT」 and 「本地知识库问答」. OpenCC s2twp fixes those, with Taiwan wording.

It is applied only when the text has a character that is Simplified for sure. Run on text that is
already Traditional, s2twp still rewrites words (「台灣」 to 「臺灣」, 「發佈」 to 「釋出」), and the
characters below are written in Traditional text too (游泳, 干擾, 公里, 准許...): in 2,508 saved
analyses they were the only ones OpenCC would change. Without opencc the text stays as it is.
"""
import logging
import re
from typing import Any, Dict, Iterable, List

logger = logging.getLogger("omnikeep.zh")

_CODE_SPAN_RE = re.compile(r"(```[\s\S]*?```|`[^`\n]+`)")
_GROUNDING_SPAN_RE = re.compile(r"\[span_\d+\]\((?:start|end)_span\)")
_BROKEN_CTRL_LATEX: List[tuple[re.Pattern[str], str]] = [
    # JSON parser turns unescaped `\rightarrow`, `\times`, `\to`, `\neq` into control chars \r, \t, \n
    (re.compile(r"\$\r\s*ightarrow\$"), "→"),
    (re.compile(r"\$\t\s*imes\$"), "×"),
    (re.compile(r"\$\t\s*o\$"), "→"),
    (re.compile(r"\$\n\s*eq\$"), "!="),
]
_LATEX_CMD_MAP: List[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\\leftrightarrow\b"), "↔"),
    (re.compile(r"\\Rightarrow\b"), "=>"),
    (re.compile(r"\\Leftarrow\b"), "<="),
    (re.compile(r"\\rightarrow\b"), "→"),
    (re.compile(r"\\leftarrow\b"), "←"),
    (re.compile(r"\\to\b"), "→"),
    (re.compile(r"\\times\b"), "×"),
    (re.compile(r"\\cdot\b"), "·"),
    (re.compile(r"\\div\b"), "÷"),
    (re.compile(r"\\leq\b|\\le\b"), "<="),
    (re.compile(r"\\geq\b|\\ge\b"), ">="),
    (re.compile(r"\\neq\b|\\ne\b"), "!="),
    (re.compile(r"\\approx\b"), "≈"),
    (re.compile(r"\\pm\b"), "±"),
    (re.compile(r"\\infty\b"), "∞"),
    (re.compile(r"\\Delta\b"), "Δ"),
    (re.compile(r"\\delta\b"), "δ"),
    (re.compile(r"\\rho\b"), "ρ"),
    (re.compile(r"\\varepsilon\b|\\epsilon\b"), "ε"),
    (re.compile(r"\\alpha\b"), "α"),
    (re.compile(r"\\beta\b"), "β"),
    (re.compile(r"\\gamma\b"), "γ"),
    (re.compile(r"\\lambda\b"), "λ"),
    (re.compile(r"\\mu\b"), "μ"),
    (re.compile(r"\\sigma\b"), "σ"),
    (re.compile(r"\\pi\b"), "π"),
    (re.compile(r"\\%"), "%"),
]
# Inline `$...$` that genuinely holds a LaTeX command (`\cmd`):
# - Must not start with a currency amount like `$5 ...`
# - Must not span Windows drive paths (`C:\Users\...`)
# - Bounded length (<= 80 chars) and must contain a recognized LaTeX command token (`\rightarrow`, `\rho`, etc.)
_INLINE_LATEX_RE = re.compile(
    r"\$(?![\d.,]+(?:\s|/|，|。|,|$))([^$\n]{0,80}?\\(?:leftrightarrow|Rightarrow|Leftarrow|rightarrow|leftarrow|to|times|cdot|div|leq|le|geq|ge|neq|ne|approx|pm|infty|Delta|delta|rho|varepsilon|epsilon|alpha|beta|gamma|lambda|mu|sigma|pi|%)[^$\n]{0,80}?)\$"
)
_MATH_WRAP_BRACE_RE = re.compile(r"\{([=<>+\-*/0-9A-Za-z._ ]{1,12})\}")


def _replace_latex_expr(match: re.Match[str]) -> str:
    expr = match.group(1)
    if ":\\" in expr:
        return match.group(0)
    for pat, repl in _LATEX_CMD_MAP:
        expr = pat.sub(repl, expr)
    expr = _MATH_WRAP_BRACE_RE.sub(r"\1", expr)
    expr = expr.replace("\\", "").strip()
    return expr


def clean_model_artifacts(text: str) -> str:
    """Clean stray LaTeX math, JSON-mangled control chars (`$\r` from `\\rightarrow`), and grounding tags (F12).

    Leaves fenced code blocks, inline code, and currency amounts (`$20 / month`) untouched.
    """
    if not isinstance(text, str) or not text:
        return text
    out = text.replace("\r\n", "\n")

    # Preserve non-diagram code fences / inline code spans verbatim, while still cleaning `flow`/`arch` blocks
    placeholders: List[str] = []

    def _stash(m: re.Match[str]) -> str:
        token = m.group(0)
        if token.startswith(("```flow", "```arch")):
            return token
        idx = len(placeholders)
        placeholders.append(token)
        return f"\x00CODE{idx}\x00"

    out = _CODE_SPAN_RE.sub(_stash, out)
    out = _GROUNDING_SPAN_RE.sub("", out)
    for pat, repl in _BROKEN_CTRL_LATEX:
        out = pat.sub(repl, out)
    out = out.replace("\r", "")
    out = _INLINE_LATEX_RE.sub(_replace_latex_expr, out)

    for idx, original in enumerate(placeholders):
        out = out.replace(f"\x00CODE{idx}\x00", original)
    return out


def clean_fields(record: Dict[str, Any], keys: Iterable[str]) -> Dict[str, Any]:
    """Run clean_model_artifacts in place on named text fields."""
    for key in keys:
        value = record.get(key)
        if isinstance(value, str):
            record[key] = clean_model_artifacts(value)
    return record

# Characters OpenCC maps to another form that Traditional text still uses as they are.
AMBIGUOUS = frozenset("台准游干里污占划斗朴佣夸雇丰烟余")

_converters: Any = None


def _load():
    global _converters
    if _converters is None:
        try:
            import opencc
            _converters = (opencc.OpenCC("s2tw"), opencc.OpenCC("s2twp"))
        except Exception as exc:  # an install without opencc keeps working
            logger.warning("[zh] opencc is not available (%s: %s); Simplified Chinese the AI writes stays "
                           "Simplified (pip install -r requirements.txt)", type(exc).__name__, exc)
            _converters = False
    return _converters


def has_simplified(text: str) -> bool:
    """A character in the text is Simplified for sure (not one Traditional text also uses)."""
    conv = _load()
    if not conv or not text:
        return False
    chars = {c for c in text if "一" <= c <= "鿿" and c not in AMBIGUOUS}
    return any(conv[0].convert(c) != c for c in chars)


def fix_simplified(text: str) -> str:
    """Taiwan Traditional when the text has Simplified in it; otherwise exactly as it was."""
    if not isinstance(text, str) or not has_simplified(text):
        return text
    out = _converters[1].convert(text)
    # 「台」 is how Taiwan writes it; s2twp turns it into 「臺」.
    if "臺" not in text:
        out = out.replace("臺", "台")
    return out


def fix_fields(record: Dict[str, Any], keys: Iterable[str]) -> Dict[str, Any]:
    """The same record with the named text fields (or lists of text) fixed in place."""
    for key in keys:
        value = record.get(key)
        if isinstance(value, str):
            record[key] = fix_simplified(value)
        elif isinstance(value, list):
            record[key] = [fix_simplified(v) if isinstance(v, str) else v for v in value]
    return record
