"""Fallback chain over a slot's connections (docs/ai_provider_options_2026-11.md §5).

Every call starts again at the primary connection (position 0). Per member:
  429 / 5xx          the member's own backoff runs first (OpenAICompatibleProvider
                     retries 429 twice honouring Retry-After; the SDK retries 5xx);
                     when that is used up the member cools down and the next one is tried
  401 / 403 / 404    move on at once (on 404 / not_found, see retired-model switch below)
  400 / 422          the member asks once more without response_format; if that fails
                     too, move on at once
  empty answer       (EmptyResponseError, or a member returning None) move on at once
  text, not JSON     (json.JSONDecodeError) move on at once
  disabled key       (error_translate: action_required) the member is skipped until
                     the connection is edited or tested again
Every Exception moves on to the next member; only cancellation goes straight up.

The order adjusts itself (2026-11-17: free routes come and go, and the owner should not have to
notice and reorder by hand). The owner's order is the preference; a member that keeps failing is
put behind the others for a while, by what went wrong (COOLDOWNS), and comes back by itself: the
first call after the pause tries it again, and one success clears its record.
  model gone (not_found)    first checks app/ai_connections.replace_retired_model(): if the
                            connection belongs to a catalog card with a fixed models list
                            (not custom/omniroute/ollama), the failing model is no longer in
                            that list, the card's current default differs, and the connection
                            has not auto-switched in the past hour, the connection and matching
                            slot overrides are updated to the card's default (with model_extra_body
                            presets updated unless edited by hand), cooldown is cleared and a
                            notice is recorded; this call still moves on to the next member and
                            the next call uses the new model. Otherwise: 6 hours cooldown
  needs payment (402)       6 hours
  blocked network           30 minutes
  bad answers (not JSON, empty, refused) or refused key (401/403), from the 2nd in a row:
                            10 minutes, doubling, at most 2 hours (a first one may be a fluke)
Members cooling down or waiting for a person are skipped while another member
can still take the call; when none can, every member is tried anyway so the
error reaches the caller. If every member failed and one of them was rate
limited, that rate-limit error is raised, so the queue worker backs off
instead of failing the item.
"""
import asyncio
import logging
import time
from typing import Any, List, Optional, Tuple

from app import ai_status, analysis_trace
from app.error_translate import classify
from app.providers.base import BaseLLMProvider, EmptyResponseError

logger = logging.getLogger("omnikeep.providers.chain")

DEFAULT_COOLDOWN = 60.0
SERVER_COOLDOWN = 30.0
# kind -> (seconds, what the settings page says)
COOLDOWNS = {
    "not_found": (6 * 3600.0, "模型目前下架或改名"),
    "quota": (6 * 3600.0, "要付款或額度用完"),
    "blocked": (1800.0, "網路被攔截"),
}
BAD_ANSWER_KINDS = {"other": "回應格式不對", "empty": "回應是空白", "invalid_output": "回應格式不對",
                    "bad_request": "請求被拒", "auth": "被拒絕（金鑰或權限）"}
BAD_ANSWER_FIRST, BAD_ANSWER_MAX = 600.0, 7200.0


def _pause_for(member: "Member", info: dict) -> None:
    kind = info.get("kind")
    if info.get("action_required"):
        return  # skipped until the owner edits or tests it (ai_status.unusable)
    if kind in COOLDOWNS:
        seconds, reason = COOLDOWNS[kind]
        ai_status.set_cooldown(member.status_key, seconds, reason)
    elif kind in BAD_ANSWER_KINDS:
        streak = ai_status.streak(member.status_key)
        if streak >= 2:
            seconds = min(BAD_ANSWER_MAX, BAD_ANSWER_FIRST * 2 ** (streak - 2))
            ai_status.set_cooldown(member.status_key, seconds, f"連續 {streak} 次{BAD_ANSWER_KINDS[kind]}")


def _try_replace_retired_model(member: "Member") -> Optional[dict]:
    if member.connection_id is None:
        return None
    dead_model = member.model or getattr(member.provider, "model", "")
    if not dead_model:
        return None
    try:
        from app import ai_connections
        return ai_connections.replace_retired_model(member.connection_id, dead_model)
    except Exception as exc:
        logger.warning("Could not switch retired model for %s (%s: %s)",
                       member.label or member.status_key, type(exc).__name__, exc)
        return None


class Member:
    def __init__(self, provider: Any, status_key: str, label: str,
                 connection_id: Optional[int] = None, model: Optional[str] = None,
                 base_url: str = "", kind: str = "", card: str = ""):
        self.provider = provider
        self.status_key = status_key
        self.label = label
        self.connection_id = connection_id
        self.model = model
        self.base_url = base_url or str(getattr(provider, "base_url", "") or "")
        self.kind = kind
        self.card = card

    def locality(self) -> str:
        """Model-level locality (`local` | `remote` | `unknown`, B2 + K1 + B-5).

        Never assumes arbitrary loopback `custom` connections (such as LiteLLM, CLIProxyAPI, or
        OmniKeep's own `run_gateway.py`) are local inference engines. Only connections with an
        explicit local engine kind (`ollama`, or discovery-verified `managed_connections` /
        `conn_meta` engine_kind) may classify as `local`.
        """
        from app.local_ai.discovery import classify_model_locality
        from app.local_ai.managed_connections import get_managed_entry
        from app.local_ai.state_store import get_meta

        mdl = self.model or str(getattr(self.provider, "model", "") or "")
        if self.kind == "gemini":
            return "remote"

        engine_hint = "generic"
        model_meta: dict = {}
        topology = "single"
        if self.kind == "ollama":
            engine_hint = "ollama"
            topology = "router"
        if self.connection_id is not None:
            managed = get_managed_entry(self.connection_id)
            if isinstance(managed, dict) and managed.get("engine_kind"):
                engine_hint = str(managed["engine_kind"])
                if engine_hint == "llama-swap":
                    topology = "swap_proxy"
            cmeta = get_meta(f"conn_meta.{int(self.connection_id)}", {}) or {}
            if isinstance(cmeta, dict):
                if cmeta.get("verified_engine_kind"):
                    engine_hint = str(cmeta["verified_engine_kind"])
                if isinstance(cmeta.get("model_meta"), dict):
                    model_meta = dict(cmeta["model_meta"])
                if cmeta.get("topology"):
                    topology = str(cmeta["topology"])
        loc, _ = classify_model_locality(
            self.base_url, engine_hint, mdl, model_meta=model_meta, topology=topology
        )
        return loc


class ChainProvider(BaseLLMProvider):
    def __init__(self, members: List[Member], slot: str = "analysis"):
        if not members:
            raise ValueError("A chain needs at least one connection")
        self.members = members
        self.slot = slot

    def __getattr__(self, name: str):
        # Callers that reach into the primary provider (app/parsers/reel.py uses .client,
        # .model and the Gemini key rotation) keep working.
        if name.startswith("__") or name in ("members", "slot"):
            raise AttributeError(name)
        return getattr(self.members[0].provider, name)

    def _order(self, method: str, *, local_only: bool = False, loc_map: Optional[dict] = None) -> List[Member]:
        able = [m for m in self.members if callable(getattr(m.provider, method, None))]
        if method == "describe_image":
            able = [m for m in able if getattr(m.provider, "vision", True) is not False]
        if local_only:
            if loc_map is not None:
                able = [m for m in able if loc_map.get(id(m)) == "local"]
            else:
                able = [m for m in able if m.locality() == "local"]
        ready = [m for m in able if not ai_status.unusable(m.status_key)]
        return ready or able

    def local_members(self, method: str = "generate_text") -> List[Member]:
        return self._order(method, local_only=True)

    async def _run(self, method: str, *args, local_only: bool = False, priority: str = "P1", **kwargs):
        # m-1: Compute member localities off the event loop in one thread hop
        loc_map = await asyncio.to_thread(lambda: {id(m): m.locality() for m in self.members})
        order = self._order(method, local_only=local_only, loc_map=loc_map)
        if not order:
            if local_only:
                from app.local_ai.router import LocalModelRequiredError
                raise LocalModelRequiredError(
                    f"需要本機模型：槽位 {self.slot} 沒有可用的本機模型（locality=local），已依隱私地板中止送往雲端。"
                )
            raise AttributeError(f"No connection in the {self.slot} slot supports {method}")
        last: Optional[BaseException] = None
        rate_limited: Optional[BaseException] = None
        preferred = self.members[0].status_key
        from app.local_ai.config import runtime_config as _lar_cfg
        from app.local_ai.negotiator import classify_error
        from app.local_ai.quota import QuotaLedger
        lar_cfg = _lar_cfg()
        lar_on = lar_cfg.enabled
        quota = QuotaLedger() if lar_on else None
        # For cloud members with known static card daily quotas, enforce pre-send reservation (B-6)
        from app import provider_catalog
        for index, member in enumerate(order):
            started = time.monotonic()
            model = member.model or str(getattr(member.provider, "model", "") or "")
            is_cloud_member = loc_map.get(id(member), "unknown") != "local"
            prov_key = member.kind or member.card or "cloud"
            proj_tag = f"conn:{member.connection_id or 0}"
            reservation = None
            if quota is not None and is_cloud_member and not lar_cfg.shadow_mode:
                card_info = provider_catalog.card(member.card) if member.card else None
                card_quota = (card_info or {}).get("quota") or {}
                daily_limit = card_quota.get("rpd") if isinstance(card_quota, dict) else None
                reservation = await asyncio.to_thread(
                    quota.reserve, prov_key, proj_tag, model,
                    priority=priority, daily_limit=daily_limit,
                )
                if not reservation.allowed:
                    # Hard-block PerDay exhaustion & P2 20% headroom always; allow single-member
                    # short PerMinute retry when no other member exists so caller gets real state.
                    is_short_rpm_only = "每分鐘限流冷卻中" in reservation.reason and len(order) == 1
                    if not is_short_rpm_only:
                        logger.info(
                            "[%s] Skipping cloud member %s due to quota ledger (%s)",
                            self.slot, member.label or member.status_key, reservation.reason,
                        )
                        last = last or RuntimeError(reservation.reason)
                        continue
            try:
                result = await getattr(member.provider, method)(*args, **kwargs)
                if result is None:
                    # No method has None as an answer; taken for one, the chain stopped here.
                    raise EmptyResponseError(member.label)
                ai_status.clear_streak(member.status_key)
                if quota is not None and is_cloud_member:
                    await asyncio.to_thread(quota.record_success, prov_key, proj_tag, model)
                analysis_trace.note_attempt(self.slot, preferred, member.status_key, member.label, model,
                                            (time.monotonic() - started) * 1000)
                return result
            except Exception as exc:
                info = classify(exc)
                norm = classify_error(info.get("status"), str(exc)) if lar_on else None
                # m-2: Refund ONLY on pre-byte connection errors (including openai.APIConnectionError),
                # NEVER on timeouts where request bytes may already have reached the server.
                exc_text = str(exc).lower()
                is_timeout = isinstance(exc, TimeoutError) or "timeout" in type(exc).__name__.lower() or any(
                    w in exc_text for w in ("timed out", "timeout", "逾時")
                )
                if (
                    quota is not None
                    and reservation is not None
                    and reservation.allowed
                    and info.get("kind") == "connection"
                    and info.get("status") is None
                    and not is_timeout
                ):
                    await asyncio.to_thread(quota.refund_before_send, reservation)
                analysis_trace.note_attempt(self.slot, preferred, member.status_key, member.label, model,
                                            (time.monotonic() - started) * 1000, exc, info.get("kind"),
                                            info.get("status"))
                last = exc
                if norm is not None and norm.kind == "LOADING":
                    # 503 Loading model is NOT a quality error (B7/§4); do not bump failure streak
                    ai_status.set_cooldown(member.status_key, 10.0, "模型載入中")
                    continue
                if method == "describe_image" and info["kind"] not in ("rate_limit", "server", "connection", "blocked"):
                    # a model that cannot read this image may still analyse text well: no pause
                    if index + 1 < len(order):
                        logger.warning("[%s] %s could not read the image (%s: %s), trying %s", self.slot,
                                       member.label or "connection", info["kind"], info["status"],
                                       order[index + 1].label or "the next connection")
                    continue
                if info["kind"] == "not_found":
                    switched = _try_replace_retired_model(member)
                    if switched:
                        if index + 1 < len(order):
                            logger.warning("[%s] %s retired model %s -> %s; trying %s for this call", self.slot,
                                           member.label or "connection", switched["from"], switched["to"],
                                           order[index + 1].label or "the next connection")
                        else:
                            logger.warning("[%s] %s retired model %s -> %s; next call will use the new model",
                                           self.slot, member.label or "connection", switched["from"], switched["to"])
                        continue
                ai_status.bump_streak(member.status_key)
                if info["kind"] == "rate_limit":
                    rate_limited = rate_limited or exc
                    retry_s = _retry_after(exc)
                    if quota is not None and is_cloud_member:
                        await asyncio.to_thread(
                            quota.record_429,
                            prov_key,
                            proj_tag,
                            model,
                            body=str(exc),
                            retry_after_s=retry_s,
                        )
                    ai_status.set_cooldown(member.status_key, retry_s or DEFAULT_COOLDOWN, "限流")
                elif info["kind"] in ("server", "connection"):
                    ai_status.set_cooldown(member.status_key, SERVER_COOLDOWN, "暫時連不上")
                else:
                    _pause_for(member, info)
                if info["status"] is not None or info["kind"] in ("connection", "blocked"):
                    # The provider recorded HTTP failures itself; make sure the hint is current.
                    current = ai_status.get(member.status_key)
                    if current.get("ok", True):
                        ai_status.record_failure(member.status_key, info["status"], f"{type(exc).__name__}: {exc}",
                                                 member.label)
                if index + 1 < len(order):
                    logger.warning("[%s] %s failed (%s: %s; %s: %.160s), trying %s", self.slot, member.label or "connection",
                                   info["kind"], info["status"], type(exc).__name__, " ".join(str(exc).split()),
                                   order[index + 1].label or "the next connection")
        raise rate_limited or last

    async def generate_text(self, prompt: str, system_prompt: Optional[str] = None,
                            *, local_only: bool = False, priority: str = "P1") -> str:
        return await self._run("generate_text", prompt, system_prompt, local_only=local_only, priority=priority)

    async def generate_json(self, prompt: str, system_prompt: Optional[str] = None,
                            *, local_only: bool = False, priority: str = "P1"):
        return await self._run("generate_json", prompt, system_prompt, local_only=local_only, priority=priority)

    async def analyze_youtube(self, youtube_url: str, prompt: str):
        return await self._run("analyze_youtube", youtube_url, prompt)

    async def describe_image(self, image: bytes, prompt: str, mime_type: str = "image/jpeg") -> str:
        return await self._run("describe_image", image, prompt, mime_type)


def _retry_after(exc: BaseException) -> Optional[float]:
    try:
        value = float(exc.response.headers.get("retry-after"))  # type: ignore[attr-defined]
    except Exception:
        return None
    return value if value > 0 else None


def describe(chain: ChainProvider) -> List[Tuple[str, str]]:
    return [(m.status_key, m.label) for m in chain.members]
