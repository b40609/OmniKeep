"""Shared honest video reading status constants and summary/note helpers.

Keeps using the existing `items.analysis_status` column (no schema change):
- `done`: complete (normal articles, or videos with both speech/subtitles and visual read)
- `partial`: only part of the video was read (missing audio or missing visual; states what is missing)
- `failed`: video/page could not be read (states why; retryable)
- `pending`: saved without AI analysis (or radar stub waiting its turn)
- `private`: kept locally without outbound AI analysis
"""
from __future__ import annotations

from typing import Tuple

PARTIAL_TAG_PREFIX = "（只有部分"
ATTACHED_VIDEO_MISSING = "（附帶的影片這次沒有轉出逐字稿"


def video_fields(data: dict) -> dict:
    fields = ("video_status", "video_missing", "video_missing_reason", "transcript_status", "transcript_reason")
    return {key: data[key] for key in fields if key in data}


def partial_tag(missing: str = "") -> str:
    """Short prefix for `summary_l1` showing what part of the video was not read."""
    clean = (missing or "").strip()
    return f"（只有部分：{clean}）" if clean else "（只有部分）"


def apply_partial_markers(
    summary_l1: str,
    deep_analysis: str,
    missing: str,
    reason: str = "",
    *,
    metadata_only_tag: str = "（只看了標題與說明）",
    fetch_failed_tag: str = "（擷取失敗）",
) -> Tuple[str, str]:
    """Ensure partial video analyses explicitly state what is missing in summary and deep analysis."""
    summary = summary_l1 or ""
    deep = deep_analysis or ""
    clean_missing = (missing or "").strip()
    clean_reason = (reason or "").strip()

    if not summary.startswith((PARTIAL_TAG_PREFIX, metadata_only_tag, fetch_failed_tag)):
        summary = f"{partial_tag(clean_missing)}{summary}"

    if clean_missing or clean_reason:
        label = f"（{clean_missing}）" if clean_missing else ""
        detail = clean_reason or f"這支影片目前{clean_missing}，以下分析僅根據已讀到的部分整理。"
        note = f"> ⚠️ 只有部分{label}：{detail}"
        if not deep.startswith("> ⚠️ 只有部分") and not deep.startswith("> ⚠️ 影片沒有字幕"):
            deep = f"{note}\n\n{deep}" if deep else note

    return summary, deep
