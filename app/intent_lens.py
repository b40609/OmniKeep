"""關注角度鏡頭（intent lens）共用純函式：供 Telegram Bot 與行為 API 共用，零外部相依。"""
from __future__ import annotations

import re
from typing import List

INTENT_LENS_OPTIONS = (
    ("method", "📐看方法", "看方法"),
    ("tool", "🔧評工具", "評工具"),
    ("ui", "🎨借介面", "借介面"),
    ("must", "📌必深挖", "必深挖"),
)
VALID_LENS_KEYS = frozenset(k for k, _, _ in INTENT_LENS_OPTIONS)
LENS_SHORT_LABEL = {k: short for k, _, short in INTENT_LENS_OPTIONS}


def parse_intent_lenses(intent: str) -> List[str]:
    """從 items.intent 抽出已啟用的鏡頭代碼（依 INTENT_LENS_OPTIONS 順序）。"""
    raw = str(intent or "").strip()
    if not raw:
        return []
    tokens = {tok.strip().lower() for tok in re.split(r"[,\s;]+", raw) if tok.strip()}
    return [k for k, _, _ in INTENT_LENS_OPTIONS if f"lens:{k}" in tokens]


def _rebuild_intent(raw_intent: str, active_lenses: List[str]) -> str:
    raw_tokens = [tok.strip() for tok in re.split(r"[,\s;]+", str(raw_intent or "").strip()) if tok.strip()]
    base_tokens = [t for t in raw_tokens if not t.lower().startswith("lens:") and t.lower() != "read"]
    ordered_lenses = [f"lens:{k}" for k, _, _ in INTENT_LENS_OPTIONS if k in active_lenses]
    combined = [*base_tokens, *ordered_lenses]
    return ",".join(combined) if combined else "read"


def toggle_intent_lens(intent: str, lens_key: str) -> tuple[str, bool]:
    """切換指定關注鏡頭並回傳 (新 intent 字串, 是否已啟用)。保留非鏡頭前綴，全取消時回 'read'。"""
    key = str(lens_key or "").strip().lower()
    if key not in VALID_LENS_KEYS:
        raise ValueError(f"Unsupported lens key: {lens_key}")
    active = parse_intent_lenses(intent)
    if key in active:
        active = [k for k in active if k != key]
        enabled = False
    else:
        active.append(key)
        enabled = True
    return _rebuild_intent(intent, active), enabled


def add_intent_lens(intent: str, lens_key: str) -> tuple[str, bool]:
    """冪等啟用指定關注鏡頭（給滑卡分流用，重複點擊不誤取消）；回傳 (新 intent 字串, 是否新加入)。"""
    key = str(lens_key or "").strip().lower()
    if key not in VALID_LENS_KEYS:
        raise ValueError(f"Unsupported lens key: {lens_key}")
    active = parse_intent_lenses(intent)
    if key in active:
        return _rebuild_intent(intent, active), False
    active.append(key)
    return _rebuild_intent(intent, active), True
