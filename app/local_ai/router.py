"""Hybrid 3D Lane Router (Privacy x Complexity/Modality x Quota Headroom) & Local Fallback DAG (§2.1-2.2).

Strict invariants:
- PRIVATE content -> `private_local` lane ONLY (`locality == "local"`).
- Routine work (radar scoring, tagging, general refetch) -> `local_workhorse` lane (local first).
- Deterministic Frontier threshold (public YT / PDF>=5p with >=2 image pages / long public tech doc
  >=8000 chars with >=2 images / opted-in untainted Ask Brain with >=3 public citations) ->
  `frontier_multimodal` lane: `[quota-available frontier cloud] -> [local @auto]`.
- `standard` cloud (e.g. gemma-4-31b-it, or any model unlisted in tier table) NEVER enters the
  frontier lane; it is allowed ONLY when local is UNREACHABLE/BREAKER_OPEN, priority is P0/P1,
  and user allows cloud fallback (with `local_bias = 1.5` latency comparison).
- Runtime latency measurement may ONLY temporarily demote a frontier model to `standard` for 1 hour
  (5 consecutive TTFT EWMA > 2x local estimate), NEVER promote `standard` to `frontier`.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import List, Optional, Sequence

from app.local_ai.config import RuntimeConfig
from app.local_ai.privacy import PrivacyDecision
from app.local_ai.state_store import get_meta, set_meta


class LocalModelRequiredError(RuntimeError):
    """Raised under K2 when a private/Ask Brain request has no local model available (never silently falls back to cloud)."""

TIER_TABLE_VERSION = "2026-12-07"
TEMP_DEMOTE_DURATION_S = 3600.0
LOCAL_PREFERENCE_BIAS = 1.5

# Versioned static tier table (anything unlisted defaults to "standard"; §2.2)
FRONTIER_MODEL_PREFIXES = (
    "gemini-4-hydrogen",
    "gemini-4-carbon",
    "gemini-4-neon",
    "deepseek-v4.1-flash",
    "deepseek/deepseek-v4.1-flash",
    "claude-sonnet-5",
    "claude-opus-5",
)
STANDARD_MODEL_PREFIXES = (
    "gemma-",
    "google/gemma-",
    "gemini-3.1-flash-lite",
    "gemini-3.5-flash-lite",
)


@dataclass(frozen=True)
class CandidateMember:
    connection_id: Optional[int]
    status_key: str
    label: str
    provider_kind: str  # "openai" | "gemini" | "ollama"
    model: str
    locality: str  # "local" | "remote" | "unknown"
    readiness: str = "READY"  # READY | SLEEPING | LOADING | BUSY_EXTERNAL | UNREACHABLE | BREAKER_OPEN | AUTH_REQUIRED
    quota_available: bool = True
    estimated_latency_s: float = 5.0
    user_tier_override: Optional[str] = None
    vision: bool = False
    native_youtube: bool = False


@dataclass(frozen=True)
class RoutePlan:
    lane: str  # "private_local" | "frontier_multimodal" | "local_workhorse"
    ordered: List[CandidateMember]
    desired_think: str
    reason: str
    local_fallback_dag: List[str] = field(default_factory=list)


def static_cloud_tier(model: str) -> str:
    """Return static tier (`frontier` or `standard`). Unlisted models default to `standard` (§2.2)."""
    low = (model or "").strip().lower()
    if any(low.startswith(p) or f"/{p}" in low for p in STANDARD_MODEL_PREFIXES):
        return "standard"
    if any(low.startswith(p) or f"/{p}" in low for p in FRONTIER_MODEL_PREFIXES):
        return "frontier"
    return "standard"


def effective_cloud_tier(
    connection_id: Optional[int],
    model: str,
    *,
    user_override: Optional[str] = None,
    now: Optional[float] = None,
    use_db_in_tests: bool = False,
) -> str:
    """Resolve effective tier: user override > static table, with optional 1-hour runtime demotion (§2.2)."""
    base = (user_override or "").strip().lower()
    if base not in ("frontier", "standard") and connection_id is not None:
        meta = get_meta(f"conn_meta.{int(connection_id)}", {}, use_db_in_tests=use_db_in_tests) or {}
        if isinstance(meta, dict):
            saved_tier = str(meta.get("tier") or "").strip().lower()
            if saved_tier in ("frontier", "standard"):
                base = saved_tier
            ts = time.time() if now is None else float(now)
            demoted_until = float(meta.get("demoted_until") or 0.0)
            if demoted_until > ts:
                return "standard"
    if base not in ("frontier", "standard"):
        base = static_cloud_tier(model)
    return base


def record_cloud_ttft_sample(
    connection_id: int,
    *,
    cloud_ttft_s: float,
    local_est_s: float,
    now: Optional[float] = None,
    use_db_in_tests: bool = False,
) -> bool:
    """Track slow-cloud streak; 5 consecutive samples > 2x local estimate demote to standard for 1 hour (§2.2)."""
    ts = time.time() if now is None else float(now)
    key = f"conn_meta.{int(connection_id)}"
    meta = dict(get_meta(key, {}, use_db_in_tests=use_db_in_tests) or {})
    slow = cloud_ttft_s > max(1.0, local_est_s) * 2.0
    streak = (int(meta.get("slow_streak") or 0) + 1) if slow else 0
    meta["slow_streak"] = streak
    demoted = False
    if streak >= 5:
        meta["demoted_until"] = ts + TEMP_DEMOTE_DURATION_S
        meta["slow_streak"] = 0
        demoted = True
    set_meta(key, meta, use_db_in_tests=use_db_in_tests)
    return demoted


def meets_frontier_threshold(
    *,
    task_kind: str,
    privacy: Optional[PrivacyDecision] = None,
    user_note: str = "",
    is_upload: bool = False,
    youtube_public: bool = False,
    pdf_pages: int = 0,
    pdf_image_pages: int = 0,
    content_chars: int = 0,
    image_count: int = 0,
    brain_citation_count: int = 0,
) -> tuple[bool, str]:
    """Deterministic complexity/modality gate for Frontier Cloud lane (§2.1 + K3).

    Every row strictly requires `R1 = PUBLIC_ELIGIBLE` AND empty `user_note`;
    PDF >= 5 pages applies ONLY to public URL PDFs (`is_upload=False`, K3).
    """
    if privacy is not None and privacy.is_private:
        return False, f"未通過公開證明（{privacy.reason}），禁止進入精銳雲端"
    if (user_note or "").strip():
        return False, "包含使用者個人備註，依 K3 禁止進入精銳雲端"
    tk = (task_kind or "").strip().lower()
    if tk in ("radar", "radar_score", "tag", "classify", "refetch"):
        return False, "日常高頻背景工作固定走本機吞吐車道"
    if tk == "youtube" and youtube_public:
        return True, "公開 YouTube 影片符合精銳跨模態車道門檻"
    if tk == "pdf":
        if is_upload:
            return False, "使用者上傳之 PDF 依 R2/K3 硬鎖本機，不進入精銳雲端"
        if pdf_pages >= 5 and pdf_image_pages >= 2:
            return True, f"公開網址 PDF（{pdf_pages} 頁、含圖 {pdf_image_pages} 頁）符合精銳門檻"
    if tk in ("web", "article", "analysis") and content_chars >= 8000 and image_count >= 2:
        return True, f"公開多圖長技術文（{content_chars} 字、{image_count} 圖）符合精銳門檻"
    if tk == "brain" and brain_citation_count >= 3:
        return True, f"跨 {brain_citation_count} 篇公開文獻之複雜綜合提問符合精銳門檻"
    return False, "一般內容走本機日常車道，節省雲端精銳配額"


@dataclass(frozen=True)
class ModeFloorDecision:
    enforce_floor: bool
    require_local_error: Optional[str] = None
    unprotected_legacy: bool = False


def evaluate_floor_for_mode(
    cfg: RuntimeConfig,
    *,
    privacy: PrivacyDecision,
    has_local_model: bool,
) -> ModeFloorDecision:
    """Enforce the K2 Privacy-Floor x Mode (on / shadow / off) matrix.

    - `on` and `shadow`: privacy floor is ALWAYS enforced; if private and no local model is available,
      returns an explicit error message instead of silently falling back to cloud.
    - `off`: emergency fallback only (unprotected legacy path; never default).
    """
    if not cfg.enabled:
        return ModeFloorDecision(enforce_floor=False, unprotected_legacy=True)
    if privacy.is_private and not has_local_model:
        return ModeFloorDecision(
            enforce_floor=True,
            require_local_error=(
                f"需要本機模型才能處理此私密請求（{privacy.reason}）；"
                "為防止資料外洩，OmniKeep 已中止送往雲端模型。請啟動本機推理服務（如 llama.cpp / Ollama）。"
            ),
        )
    return ModeFloorDecision(enforce_floor=True)


def build_local_fallback_dag(*, task_kind: str, has_subtitles: bool = False, has_vision: bool = False) -> List[str]:
    """Re-plan a frontier-failed heavy task into bounded local units (<=15s each) instead of raw retry (B5)."""
    tk = (task_kind or "").strip().lower()
    if tk == "youtube":
        steps = ["fetch_platform_subtitles" if has_subtitles else "cpu_stt_chunk_30s"]
        if has_vision:
            steps.append("extract_phash_keyframes_768px")
            steps.append("vision_unit_batch_15s")
        steps.append("llm_summary_segmented_15s")
        return steps
    if tk == "pdf":
        steps = ["extract_pdf_text_sections"]
        if has_vision:
            steps.append("render_chart_pages_768px")
            steps.append("vision_unit_batch_15s")
        steps.append("llm_summary_segmented_15s")
        return steps
    return ["llm_summary_segmented_15s"]


def _is_local_available(member: CandidateMember) -> bool:
    """SLEEPING, LOADING, BUSY_EXTERNAL all count as AVAILABLE (wait, don't dump to standard cloud; §2.2)."""
    return member.locality == "local" and member.readiness not in ("UNREACHABLE", "BREAKER_OPEN", "AUTH_REQUIRED")


def plan_route(
    candidates: Sequence[CandidateMember],
    *,
    privacy: PrivacyDecision,
    task_kind: str,
    priority: str = "P1",
    allow_standard_cloud: bool = True,
    user_note: str = "",
    is_upload: bool = False,
    youtube_public: bool = False,
    pdf_pages: int = 0,
    pdf_image_pages: int = 0,
    content_chars: int = 0,
    image_count: int = 0,
    brain_citation_count: int = 0,
    now: Optional[float] = None,
    use_db_in_tests: bool = False,
) -> RoutePlan:
    """Select ordered candidate chain according to 3D routing rules (B1 + B2 + K2 + K3 + §2.1-2.2)."""
    locals_only = [c for c in candidates if c.locality == "local"]
    available_locals = [c for c in locals_only if _is_local_available(c)]
    prio = priority.upper()

    # 1. PRIVATE lane: strictly locality == "local" ONLY (B1 + B2 + K3)
    if privacy.is_private or (user_note or "").strip() or is_upload:
        think = "high" if prio in ("P0", "P1") else "low"
        reason_detail = privacy.reason if privacy.is_private else "包含個人備註或為上傳檔案"
        return RoutePlan(
            lane="private_local",
            ordered=available_locals or locals_only,
            desired_think=think,
            reason=f"私密車道（{reason_detail}）：僅允許模型層級 locality=local 端點",
        )

    # Classify cloud candidates into frontier vs standard
    frontier_cloud: List[CandidateMember] = []
    standard_cloud: List[CandidateMember] = []
    for c in candidates:
        if c.locality == "local":
            continue
        tier = effective_cloud_tier(
            c.connection_id, c.model, user_override=c.user_tier_override, now=now, use_db_in_tests=use_db_in_tests
        )
        if tier == "frontier" and c.quota_available and c.readiness not in ("UNREACHABLE", "BREAKER_OPEN", "AUTH_REQUIRED"):
            frontier_cloud.append(c)
        elif tier == "standard" and c.readiness not in ("UNREACHABLE", "BREAKER_OPEN", "AUTH_REQUIRED"):
            standard_cloud.append(c)

    # 2. Check deterministic frontier threshold (K3: enforces privacy & non-upload & empty user_note)
    is_frontier, thresh_reason = meets_frontier_threshold(
        task_kind=task_kind,
        privacy=privacy,
        user_note=user_note,
        is_upload=is_upload,
        youtube_public=youtube_public,
        pdf_pages=pdf_pages,
        pdf_image_pages=pdf_image_pages,
        content_chars=content_chars,
        image_count=image_count,
        brain_citation_count=brain_citation_count,
    )
    if is_frontier:
        # Frontier lane: [quota-available frontier cloud] -> [local @auto]. NEVER standard cloud! (§2.2)
        ordered = list(frontier_cloud) + list(available_locals or locals_only)
        has_local_vision = any(c.vision for c in (available_locals or locals_only))
        dag = build_local_fallback_dag(task_kind=task_kind, has_vision=has_local_vision)
        return RoutePlan(
            lane="frontier_multimodal",
            ordered=ordered,
            desired_think="high",
            reason=f"精銳跨模態車道（{thresh_reason}）：先精銳雲端、遇限流直退本機，不落入次級免費模型",
            local_fallback_dag=dag,
        )

    # 3. Routine workhorse lane: local first (low/off think)
    think = "off" if (task_kind or "").lower() in ("radar", "radar_score", "tag", "classify") else "low"
    ordered = list(available_locals)
    # Standard cloud allowed ONLY when local is UNREACHABLE/BREAKER_OPEN AND priority is P0/P1 AND user allows (§2.2)
    if not available_locals and prio in ("P0", "P1") and allow_standard_cloud:
        ordered = list(frontier_cloud) + list(standard_cloud)
    return RoutePlan(
        lane="local_workhorse",
        ordered=ordered,
        desired_think=think,
        reason=f"日常吞吐車道（{thresh_reason}）：優先本機消化，保護雲端免費額度",
    )
