"""Request negotiator, error normalization, and causal 400 self-healing (B7).

B7 invariants strictly enforced:
1. Classify error BEFORE healing:
   - CONTEXT_OVERFLOW -> shrink prompt / context (0 negative capability facts written)
   - AUTH_REQUIRED (including Gemini 400 INVALID_ARGUMENT / API_KEY_INVALID) -> pause lane (0 negative facts written)
   - CAPABILITY_MISSING (image/audio unsupported) -> record only that modality
2. Heal ONLY when error is PARAM_REJECTED and names an optional parameter actually sent in this request.
3. Causal verification gate: write negative fact or allowed-values fact ONLY when the healed retry SUCCEEDS;
   if the minimal retry also fails, write 0 negative facts.
"""
from __future__ import annotations

import copy
import re
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from app.local_ai.capabilities import (
    NEGATIVE_FACT_TTL_S,
    THINK_SCALE,
    CapabilityLedger,
    map_reasoning_effort,
)
from app.local_ai.observability import record_event

MAX_HEAL = 2
MAX_SHRINK = 2

# Error classification patterns (checked BEFORE status code; B7)
_RE_CONTEXT_OVERFLOW = re.compile(
    r"context[_ ]length|maximum context|exceeds the available context|too many tokens|"
    r"prompt is too long|n_ctx|context size|max_position_embeddings",
    re.IGNORECASE,
)
_RE_CTX_NUMBER = re.compile(r"(?:n_ctx|context(?: length| size)?|maximum context)[^\d]{0,20}(\d{4,7})", re.IGNORECASE)
_RE_AUTH_ERROR = re.compile(
    r"api_key_invalid|api key not valid|invalid api key|incorrect api key|invalid_api_key|"
    r"invalid authentication|unauthorized|permission_denied|unauthenticated|authentication fails",
    re.IGNORECASE,
)
_RE_CAPABILITY_MISSING = re.compile(
    r"does not support (?:image|vision|audio|multimodal)|image input is not supported|"
    r"vision is not supported|mmproj|no multimodal projector",
    re.IGNORECASE,
)
_RE_LOADING = re.compile(r"loading model|model is loading|unavailable_error", re.IGNORECASE)
_RE_OOM = re.compile(r"out of memory|cudaMalloc|failed to allocate|ggml_backend_cuda_buffer", re.IGNORECASE)

_RE_ALLOWED_CLAUSE = re.compile(
    r"(?:must be one of|expected one of|allowed values?|valid values?|supported values?|supported:?|expected)\s*[:=]?\s*"
    r"(\[[^\]]+\]|['\"a-zA-Z0-9_,\s/|]+)",
    re.IGNORECASE,
)
_RE_THINK_BLOCK = re.compile(r"<think>([\s\S]*?)</think>", re.IGNORECASE)

# Optional fields that are candidates for parameter healing (never core fields like model/messages).
HEALABLE_OPTIONAL_FIELDS = frozenset({
    "reasoning_effort",
    "response_format",
    "chat_template_kwargs",
    "enable_thinking",
    "think",
    "seed",
    "temperature",
})


@dataclass(frozen=True)
class NormalizedError:
    kind: str  # CONTEXT_OVERFLOW | AUTH_REQUIRED | CAPABILITY_MISSING | PARAM_REJECTED | LOADING | RATE_LIMIT | MODEL_NOT_FOUND | OOM_UPSTREAM | SERVER_ERROR | UNREACHABLE | OTHER
    status: Optional[int]
    message: str
    counts_as_quality_error: bool
    deducts_attempt: bool
    hint_n_ctx: Optional[int] = None


def classify_error(status: Optional[int], message: str) -> NormalizedError:
    """Normalize provider/engine errors before any retry or self-healing decision (B7)."""
    msg = (message or "").strip()
    if status == 503 and _RE_LOADING.search(msg):
        return NormalizedError("LOADING", status, msg, counts_as_quality_error=False, deducts_attempt=False)
    if _RE_AUTH_ERROR.search(msg) or status in (401, 403):
        return NormalizedError("AUTH_REQUIRED", status, msg, counts_as_quality_error=False, deducts_attempt=False)
    if _RE_CONTEXT_OVERFLOW.search(msg):
        m = _RE_CTX_NUMBER.search(msg)
        hint = int(m.group(1)) if m else None
        return NormalizedError("CONTEXT_OVERFLOW", status, msg, counts_as_quality_error=False, deducts_attempt=False, hint_n_ctx=hint)
    if _RE_CAPABILITY_MISSING.search(msg):
        return NormalizedError("CAPABILITY_MISSING", status, msg, counts_as_quality_error=False, deducts_attempt=False)
    if status == 429 or "resource_exhausted" in msg.lower():
        return NormalizedError("RATE_LIMIT", status or 429, msg, counts_as_quality_error=False, deducts_attempt=False)
    if status == 404 or "model_not_found" in msg.lower() or "model not found" in msg.lower():
        return NormalizedError("MODEL_NOT_FOUND", status or 404, msg, counts_as_quality_error=False, deducts_attempt=False)
    if status in (400, 422):
        return NormalizedError("PARAM_REJECTED", status, msg, counts_as_quality_error=False, deducts_attempt=False)
    if status is not None and status >= 500:
        if _RE_OOM.search(msg):
            return NormalizedError("OOM_UPSTREAM", status, msg, counts_as_quality_error=False, deducts_attempt=False)
        return NormalizedError("SERVER_ERROR", status, msg, counts_as_quality_error=True, deducts_attempt=True)
    if status is None:
        return NormalizedError("UNREACHABLE", None, msg, counts_as_quality_error=False, deducts_attempt=False)
    return NormalizedError("OTHER", status, msg, counts_as_quality_error=True, deducts_attempt=True)


@dataclass(frozen=True)
class HealDiagnosis:
    param: Optional[str]
    allowed: Tuple[str, ...] = ()


def _sent_optional_params(payload: Dict[str, Any]) -> List[str]:
    found: List[str] = []
    for k in payload:
        if k in HEALABLE_OPTIONAL_FIELDS:
            found.append(k)
    ctk = payload.get("chat_template_kwargs")
    if isinstance(ctk, dict):
        for k in ctk:
            if k in HEALABLE_OPTIONAL_FIELDS and k not in found:
                found.append(k)
    extra = payload.get("extra_body")
    if isinstance(extra, dict):
        for k in extra:
            if k in HEALABLE_OPTIONAL_FIELDS and k not in found:
                found.append(k)
        nested = extra.get("chat_template_kwargs")
        if isinstance(nested, dict):
            for k in nested:
                if k in HEALABLE_OPTIONAL_FIELDS and k not in found:
                    found.append(k)
    return found


def diagnose_param_error(message: str, payload: Dict[str, Any]) -> HealDiagnosis:
    """Identify which ACTUALLY SENT optional parameter was rejected and parse allowed values (B7)."""
    sent = _sent_optional_params(payload)
    if not sent:
        return HealDiagnosis(param=None)
    low = (message or "").lower()
    matched_param: Optional[str] = None
    for name in sent:
        if re.search(rf"(?<![a-z0-9_]){re.escape(name.lower())}(?![a-z0-9_])", low):
            matched_param = name
            break
    if matched_param is None:
        return HealDiagnosis(param=None)

    allowed: List[str] = []
    for m in _RE_ALLOWED_CLAUSE.finditer(message or ""):
        chunk = m.group(1)
        tokens = re.findall(r"[a-zA-Z0-9_-]+", chunk)
        for tok in tokens:
            tl = tok.lower()
            if tl in THINK_SCALE and tl not in allowed:
                allowed.append(tl)
        if allowed:
            break
    return HealDiagnosis(param=matched_param, allowed=tuple(allowed))


def _set_or_remove_param(payload: Dict[str, Any], param: str, new_value: Optional[str]) -> Dict[str, Any]:
    out = copy.deepcopy(payload)
    if param in out:
        if new_value is None:
            del out[param]
        else:
            out[param] = new_value
    for container_key in ("chat_template_kwargs", "extra_body"):
        sub = out.get(container_key)
        if isinstance(sub, dict):
            if param in sub:
                if new_value is None:
                    del sub[param]
                else:
                    sub[param] = new_value
            nested = sub.get("chat_template_kwargs")
            if isinstance(nested, dict) and param in nested:
                if new_value is None:
                    del nested[param]
                else:
                    nested[param] = new_value
                if not nested:
                    del sub["chat_template_kwargs"]
            if not sub:
                del out[container_key]
    return out


class NegotiatorError(RuntimeError):
    def __init__(self, normalized: NormalizedError):
        super().__init__(normalized.message or normalized.kind)
        self.normalized = normalized


@dataclass
class SendResult:
    ok: bool
    payload: Any = None
    status: Optional[int] = None
    error_message: str = ""


async def send_with_self_heal(
    *,
    endpoint_id: str,
    model_key: str,
    model_fp: str,
    payload: Dict[str, Any],
    desired_think: Optional[str],
    priority: str,
    ledger: CapabilityLedger,
    sender: Callable[[Dict[str, Any]], Awaitable[SendResult]],
    shrinker: Optional[Callable[[Dict[str, Any], Optional[int]], Dict[str, Any]]] = None,
) -> SendResult:
    """Send a request with B7-compliant error classification and causally verified 400 self-healing."""
    plan = copy.deepcopy(payload)

    # Apply previously learned capability facts BEFORE first attempt
    if desired_think and "reasoning_effort" in _sent_optional_params(plan):
        learned = ledger.get(endpoint_id, model_key, model_fp, "param.reasoning_effort")
        if isinstance(learned, dict):
            if learned.get("supported") is False:
                plan = _set_or_remove_param(plan, "reasoning_effort", None)
            elif isinstance(learned.get("allowed"), list) and learned["allowed"]:
                mapped = map_reasoning_effort(desired_think, learned["allowed"], priority=priority)
                if mapped:
                    plan = _set_or_remove_param(plan, "reasoning_effort", mapped)

    rf_learned = ledger.get(endpoint_id, model_key, model_fp, "param.response_format")
    if isinstance(rf_learned, dict) and rf_learned.get("supported") is False:
        plan = _set_or_remove_param(plan, "response_format", None)

    heals = 0
    shrinks = 0
    pending_facts: List[Tuple[str, Any]] = []

    while True:
        res = await sender(plan)
        if res.ok:
            # Causal verification gate (B7): ONLY commit learned negative/allowed facts AFTER a retry succeeds!
            for fact_name, fact_val in pending_facts:
                ledger.record(
                    endpoint_id, model_key, model_fp, fact_name, fact_val,
                    source="runtime_observed",
                    ttl_s=NEGATIVE_FACT_TTL_S,
                )
                record_event(
                    "param_healed",
                    f"參數自癒成功並寫入帳本：{fact_name}",
                    endpoint_id=endpoint_id, model=model_key, fact=fact_name,
                )
            return res

        norm = classify_error(res.status, res.error_message)

        # B7 Rule 1: CONTEXT_OVERFLOW -> shrink context, write 0 negative param facts
        if norm.kind == "CONTEXT_OVERFLOW":
            if norm.hint_n_ctx:
                ledger.record(endpoint_id, model_key, model_fp, "ctx_tokens", norm.hint_n_ctx, source="runtime_observed")
            if shrinker is not None and shrinks < MAX_SHRINK:
                plan = shrinker(plan, norm.hint_n_ctx)
                shrinks += 1
                continue
            raise NegotiatorError(norm)

        # B7 Rule 1: AUTH_REQUIRED -> pause lane, write 0 negative facts
        if norm.kind == "AUTH_REQUIRED":
            raise NegotiatorError(norm)

        # B7 Rule 1: CAPABILITY_MISSING -> record modality only
        if norm.kind == "CAPABILITY_MISSING":
            if "audio" in norm.message.lower():
                ledger.record(endpoint_id, model_key, model_fp, "audio", False, source="runtime_observed", ttl_s=NEGATIVE_FACT_TTL_S)
            else:
                ledger.record(endpoint_id, model_key, model_fp, "vision", False, source="runtime_observed", ttl_s=NEGATIVE_FACT_TTL_S)
            raise NegotiatorError(norm)

        # B7 Rule 2: Only heal PARAM_REJECTED naming an actually sent optional parameter
        if norm.kind != "PARAM_REJECTED" or heals >= MAX_HEAL:
            raise NegotiatorError(norm)

        diag = diagnose_param_error(norm.message, plan)
        if not diag.param:
            # Error did not name any sent optional param -> do NOT guess or pollute ledger (B7)
            raise NegotiatorError(norm)

        if diag.allowed and desired_think:
            mapped = map_reasoning_effort(desired_think, diag.allowed, priority=priority)
            if mapped:
                plan = _set_or_remove_param(plan, diag.param, mapped)
                pending_facts.append((f"param.{diag.param}", {"supported": True, "allowed": list(diag.allowed)}))
            else:
                plan = _set_or_remove_param(plan, diag.param, None)
                pending_facts.append((f"param.{diag.param}", {"supported": False}))
        else:
            plan = _set_or_remove_param(plan, diag.param, None)
            pending_facts.append((f"param.{diag.param}", {"supported": False}))
        heals += 1


def split_reasoning_output(content: str, reasoning_field: str = "") -> Tuple[str, str]:
    """Separate reasoning text (`reasoning_content` or `<think>...</think>`) from final answer."""
    extra_thoughts: List[str] = []
    if reasoning_field:
        extra_thoughts.append(reasoning_field.strip())

    def _collect(match: re.Match[str]) -> str:
        inner = match.group(1).strip()
        if inner:
            extra_thoughts.append(inner)
        return ""

    clean = _RE_THINK_BLOCK.sub(_collect, content or "").strip()
    return clean, "\n\n".join(extra_thoughts).strip()
