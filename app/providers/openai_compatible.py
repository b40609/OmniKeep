import asyncio
import json
import logging
import re
from typing import Optional, Dict, Any
from urllib.parse import urlsplit
from openai import APIConnectionError, APIStatusError, AsyncOpenAI, DefaultAsyncHttpxClient, RateLimitError, Timeout
from app import ai_status, ai_usage
from app import outbound
from app.providers.base import BaseLLMProvider, EmptyResponseError, require_text
from app.providers.rate_limiter import limiter
from app.config import settings

logger = logging.getLogger("omnikeep.openai_provider")

# What a keyless connection (a local server, or a public gateway such as Kilo) gets as its key.
PLACEHOLDER_KEY = "dummy-key"


async def _drop_placeholder_auth(request: Any) -> None:
    """Request hook of the SDK's HTTP client (its own httpx build, so the type is not httpx.Request)."""
    if request.headers.get("Authorization") == f"Bearer {PLACEHOLDER_KEY}":
        del request.headers["Authorization"]


def client_auth(api_key: str, **http_kwargs: Any) -> Dict[str, Any]:
    """AsyncOpenAI auth arguments. With the placeholder no Authorization header is sent:
    local servers ignore the header either way, while keyless public gateways (Kilo)
    answer 401 to a bearer token they do not know. The SDK insists on an auth header
    when it builds a request, so the header is dropped just before sending."""
    if not api_key or api_key == PLACEHOLDER_KEY:
        hooks = {"request": [_drop_placeholder_auth]}
        return {"api_key": PLACEHOLDER_KEY, "http_client": DefaultAsyncHttpxClient(event_hooks=hooks, follow_redirects=False, **http_kwargs)}
    return {"api_key": api_key, "http_client": DefaultAsyncHttpxClient(follow_redirects=False, **http_kwargs)}


class ProviderUnavailableError(RuntimeError):
    """The endpoint returned an HTML access/interception page, not model output."""


def extract_completion_content(response: Any) -> str:
    """Read text from SDK completions and OpenAI-compatible raw responses."""
    if isinstance(response, str):
        response = response.lstrip("\ufeff \t\r\n")
        preview = response[:2048].lower()
        if preview.startswith(("<!doctype html", "<html", "<head", "<body")) or "blockpage.cgi" in preview:
            raise ProviderUnavailableError(
                "AI 服務回傳網路封鎖／轉址頁面，無法取得模型結果。"
                "請確認服務端點的網路存取權限，或設定其他可用的 AI 供應商。"
            )
        try:
            decoded = json.loads(response)
        except json.JSONDecodeError:
            return response
        if isinstance(decoded, str):
            return decoded
        if not isinstance(decoded, dict) or "choices" not in decoded:
            return response  # The endpoint returned model text (possibly JSON).
        response = decoded

    choices = response.get("choices") if isinstance(response, dict) else getattr(response, "choices", None)
    if not isinstance(choices, (list, tuple)) or not choices:
        raise ValueError(f"Invalid chat completion response ({type(response).__name__}): missing choices")
    first = choices[0]
    message = first.get("message") if isinstance(first, dict) else getattr(first, "message", None)
    content = message.get("content") if isinstance(message, dict) else getattr(message, "content", None)
    if content is None:
        return ""
    if not isinstance(content, str):
        raise ValueError(f"Invalid chat completion content type: {type(content).__name__}")
    return content


def _finish_reason(response: Any) -> str:
    try:
        return str(response.choices[0].finish_reason)
    except Exception:
        return "?"


def json_part(raw: str) -> str:
    """The JSON object in a model's answer. Models often wrap it: a ```json fence, a <think> block,
    or a sentence before or after it.

    A fence counts only when the answer starts with it: an analysis carries ```arch / ```flow blocks
    inside its strings, and taking the first fence anywhere handed back the diagram's source instead
    of the object. Every analysis with a diagram failed that way on Kilo and fell through to a
    slower connection (2026-11-17).

    The same goes for a <think> block: thinking comes before the object. One inside the object's
    strings is text the object quotes. And the object ends where it ends: a sentence after it
    ("Let me know if...") is not part of it.

    An answer that is not one whole object is handed back as it always was, for the caller's
    parser to refuse: an object cut short must not turn into one of the objects inside it, and
    one closed too early (`{"a": 1}, "b": 2}`) must not lose the fields after the stray brace."""
    text = raw.lstrip("\ufeff \t\r\n")
    while (think := text.find("<think>")) != -1 and (text.find("{") == -1 or think < text.find("{")):
        end = text.find("</think>", think)
        if end == -1:
            break
        text = text[:think] + text[end + len("</think>"):]
    text = _unfenced(text)
    if text.startswith("{"):
        try:
            end = _OBJECT.raw_decode(text)[1]
        except ValueError:
            end = 0
        if end and not _MORE_JSON.search(_THINKING.sub("", text[end:])):
            return text[:end]
    else:
        start, end = text.find("{"), text.rfind("}")
        if start != -1 and end > start and _is_one_object(text[start:end + 1]):
            return text[start:end + 1]
    # Not one object any reading finds: every <think> block goes, as before this looked closer.
    text = _unfenced(_THINKING.sub("", raw))
    if not text.startswith("{"):
        start, end = text.find("{"), text.rfind("}")
        if start != -1 and end > start:
            text = text[start:end + 1]
    return text


def _unfenced(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        # the opening line goes, and the closing fence is the last one (the object may hold fences)
        body = text.split("\n", 1)[1] if "\n" in text else ""
        end = body.rfind("```")
        text = (body[:end] if end != -1 else body).strip()
    return text


def _is_one_object(text: str) -> bool:
    try:
        return _OBJECT.raw_decode(text)[1] == len(text)
    except ValueError:
        return False


_THINKING = re.compile(r"<think>[\s\S]*?</think>")
_OBJECT = json.JSONDecoder(strict=False)
# After the object, what says the text is more of it and not a closing sentence: a brace, a
# bracket or a quote anywhere (every field needs one), or a comma or colon right behind it.
_MORE_JSON = re.compile(r'[{}\[\]"]|^\s*[,:]')


# Longest 429 backoff _chat sits out before asking the same service again.
MAX_INLINE_WAIT = 90.0
# A 429 that says a free allowance for a whole period is used up (Token Harbor 2026-11-22:
# "You've used this period's free allowance. Your next rolling 7-day period starts on ...").
_ALLOWANCE_USED_UP = re.compile(
    r"(used|exhausted|reached|exceeded)[^.]{0,40}(free )?allowance|next (rolling )?[\w-]+ period starts",
    re.IGNORECASE)


def _not_worth_waiting(exc: Exception, retry_after: Optional[float]) -> bool:
    """True when retrying the same service within seconds cannot succeed: it asked for a wait
    longer than _chat sits out, or said its allowance for the period is gone. Both retries
    used to wait 90 s each (three minutes per analysis) before the chain tried the next
    connection; the chain pauses this one for its Retry-After instead."""
    if retry_after is not None and retry_after > MAX_INLINE_WAIT:
        return True
    return bool(_ALLOWANCE_USED_UP.search(str(exc)))


# Derived from 28 days of traces/analysis-*.jsonl (2026-11-29..2026-12-26):
# - Cloud OpenAI-compatible hosts (c1/c5/c6/c10, n=4,727 ok): c1/c6/c10 max <= 216.8s;
#   c5 p99=239.0s, >360s only 2/2,024 (0.10%, both multi-request runs).
# - Local llama.cpp (c18, n=650 ok): p95=400.7s, p99=737.6s, >900s only 1/650 (0.15%, 4 requests);
#   two stalled calls hung 1801.5s/1801.6s under SDK defaults (read=600s * (1 + max_retries=2)).
# max_retries=0 avoids multiplying _chat()'s 429 backoff (3*3=9) and stalled timeouts (3*read).
DEFAULT_CONNECT_TIMEOUT = 10.0
DEFAULT_WRITE_TIMEOUT = 30.0
DEFAULT_POOL_TIMEOUT = 30.0
DEFAULT_CLOUD_READ_TIMEOUT = 360.0
DEFAULT_LOCAL_READ_TIMEOUT = 900.0
DEFAULT_MAX_RETRIES = 0
_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def is_local_endpoint(base_url: str) -> bool:
    host = (urlsplit(base_url or "").hostname or "").lower()
    return host in _LOCAL_HOSTS


def default_timeout(base_url: str, *, is_local: Optional[bool] = None) -> Timeout:
    """Timeout derived from trace latency: 360s read for cloud, 900s for local engines."""
    local = is_local_endpoint(base_url) if is_local is None else is_local
    return Timeout(
        connect=DEFAULT_CONNECT_TIMEOUT,
        read=DEFAULT_LOCAL_READ_TIMEOUT if local else DEFAULT_CLOUD_READ_TIMEOUT,
        write=DEFAULT_WRITE_TIMEOUT,
        pool=DEFAULT_POOL_TIMEOUT,
    )


class OpenAICompatibleProvider(BaseLLMProvider):
    def __init__(self, base_url: Optional[str] = None, api_key: Optional[str] = None, model: Optional[str] = None,
                 rate_limiter=None, status_key: str = "llm", label: str = "", json_mode: bool = True,
                 extra_body: Optional[Dict[str, Any]] = None, vision: bool = True,
                 vision_model: Optional[str] = None, timeout: Optional[Timeout] = None,
                 max_retries: Optional[int] = None, is_local: Optional[bool] = None):
        """With no arguments: the settings that predate connections (OPENAI_*), paced by the
        shared limiter. A connection (app/ai_connections.py) passes its own address, key
        (never empty: a keyless local server gets a placeholder), limiter and status key.
        `extra_body` (a connection's caps["extra_body"]) is merged into every chat request,
        e.g. {"thinking": {"type": "disabled"}} to switch a reasoning model's thinking off."""
        self.base_url = base_url or settings.OPENAI_BASE_URL
        self.api_key = api_key or settings.OPENAI_API_KEY or PLACEHOLDER_KEY
        self.model = model or settings.PRIMARY_MODEL
        self.limiter = rate_limiter or limiter
        self.status_key = status_key
        self.label = label
        self.json_mode = json_mode
        self.extra_body = dict(extra_body) if extra_body else None
        # False: the service takes no images, so the chain never sends it one (a refused image
        # used to count as a bad answer and pause the connection for analysis as well).
        # vision_model: the model on the same service that reads images, when the main one cannot.
        self.vision = vision
        self.vision_model = vision_model
        self.timeout = timeout if timeout is not None else default_timeout(self.base_url, is_local=is_local)
        self.max_retries = DEFAULT_MAX_RETRIES if max_retries is None else max_retries

        self.client = AsyncOpenAI(
            base_url=self.base_url,
            timeout=self.timeout,
            max_retries=self.max_retries,
            **client_auth(self.api_key, timeout=self.timeout),
        )

    async def _chat(self, **kwargs):
        """One paced LLM call. Short 429 blips are absorbed here with up to two
        patient retries (honoring Retry-After); sustained limits re-raise so the
        queue worker's long-cooldown logic takes over. Concurrency slots are
        never held across backoff sleeps."""
        waits = (None, 5.0, 15.0)  # first try, then two backoff presets
        last_exc: Optional[Exception] = None
        if self.extra_body:
            kwargs["extra_body"] = {**self.extra_body, **(kwargs.get("extra_body") or {})}
        from app.local_ai.capabilities import NEGATIVE_FACT_TTL_S, CapabilityLedger, compute_model_fp, map_reasoning_effort
        from app.local_ai.config import runtime_config
        from app.local_ai.negotiator import MAX_HEAL, _set_or_remove_param, classify_error, diagnose_param_error

        cfg = runtime_config()
        lar_active = cfg.enabled and not cfg.shadow_mode
        ledger = CapabilityLedger() if lar_active else None
        model_key = str(kwargs.get("model") or self.model)
        model_fp = compute_model_fp(engine_kind="openai", model_id=model_key)
        if ledger is not None:
            rf_learned = await asyncio.to_thread(ledger.get, self.base_url, model_key, model_fp, "param.response_format")
            if isinstance(rf_learned, dict) and rf_learned.get("supported") is False:
                kwargs = _set_or_remove_param(kwargs, "response_format", None)
            re_learned = await asyncio.to_thread(ledger.get, self.base_url, model_key, model_fp, "param.reasoning_effort")
            if isinstance(re_learned, dict) and "reasoning_effort" in kwargs:
                if re_learned.get("supported") is False:
                    kwargs = _set_or_remove_param(kwargs, "reasoning_effort", None)
                elif isinstance(re_learned.get("allowed"), list) and re_learned["allowed"]:
                    mapped = map_reasoning_effort(str(kwargs["reasoning_effort"]), re_learned["allowed"])
                    if mapped:
                        kwargs = _set_or_remove_param(kwargs, "reasoning_effort", mapped)

        heals = 0
        pending_facts = []
        for attempt, preset_wait in enumerate(waits):
            while True:
                async with self.limiter.slot():
                    await outbound.authorize_chat(self.client, self.status_key, self.base_url)
                    try:
                        response = await self.client.chat.completions.create(**kwargs)
                        self.limiter.on_success()
                        ai_status.record_success(self.status_key, self.label)
                        ai_usage.record_success(self.status_key, response)
                        if ledger is not None and pending_facts:
                            for fname, fval in pending_facts:
                                await asyncio.to_thread(
                                    ledger.record,
                                    self.base_url, model_key, model_fp, fname, fval,
                                    source="runtime_observed", ttl_s=NEGATIVE_FACT_TTL_S,
                                )
                        return response
                    except RateLimitError as e:
                        last_exc = e
                        retry_after = None
                        try:
                            retry_after = float(e.response.headers.get("retry-after"))
                        except Exception:
                            pass
                        self.limiter.on_rate_limited(retry_after)
                        if attempt == len(waits) - 1 or _not_worth_waiting(e, retry_after):
                            ai_status.record_failure(self.status_key, 429, str(e), self.label)
                            ai_usage.record_failure(self.status_key)
                            raise
                        wait = min(max(retry_after or preset_wait or 5.0, 2.0), MAX_INLINE_WAIT)
                        logger.warning(
                            f"[{self.label or 'LLM'}] Rate limited — waiting {wait:.0f}s before retry "
                            f"{attempt + 1}/{len(waits) - 1}"
                        )
                        break
                    except APIStatusError as e:
                        if ledger is not None:
                            norm = classify_error(e.status_code, str(e))
                            # B7: classify BEFORE healing; CONTEXT_OVERFLOW / AUTH_REQUIRED write 0 negative facts
                            if norm.kind == "PARAM_REJECTED" and heals < MAX_HEAL:
                                diag = diagnose_param_error(norm.message, kwargs)
                                if diag.param:
                                    if diag.allowed and diag.param == "reasoning_effort":
                                        desired = str(kwargs.get("reasoning_effort") or "medium")
                                        mapped = map_reasoning_effort(desired, diag.allowed)
                                        if mapped:
                                            kwargs = _set_or_remove_param(kwargs, diag.param, mapped)
                                            pending_facts.append((f"param.{diag.param}", {"supported": True, "allowed": list(diag.allowed)}))
                                        else:
                                            kwargs = _set_or_remove_param(kwargs, diag.param, None)
                                            pending_facts.append((f"param.{diag.param}", {"supported": False}))
                                    else:
                                        kwargs = _set_or_remove_param(kwargs, diag.param, None)
                                        pending_facts.append((f"param.{diag.param}", {"supported": False}))
                                    heals += 1
                                    continue
                        ai_status.record_failure(self.status_key, e.status_code, str(e), self.label)
                        ai_usage.record_failure(self.status_key)
                        raise
                    except APIConnectionError as e:
                        ai_status.record_failure(self.status_key, None, f"連不上 {self.base_url}（{type(e).__name__}）",
                                                 self.label)
                        ai_usage.record_failure(self.status_key)
                        raise
            # Backoff outside the slot so the other lane keeps working
            await asyncio.sleep(wait)
        raise last_exc

    async def describe_image(self, image: bytes, prompt: str, mime_type: str = "image/jpeg") -> str:
        """Read an image; a text-only model answers with an HTTP error and the chain moves on."""
        import base64
        url = f"data:{mime_type};base64,{base64.b64encode(image).decode('ascii')}"
        response = await self._chat(
            model=self.vision_model or self.model,
            messages=[{"role": "user", "content": [{"type": "text", "text": prompt},
                                                   {"type": "image_url", "image_url": {"url": url}}]}],
            temperature=0.1,
        )
        return extract_completion_content(response)

    async def generate_text(self, prompt: str, system_prompt: Optional[str] = None) -> str:
        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})

        response = await self._chat(
            model=self.model,
            messages=messages,
            temperature=0.3,
        )
        return extract_completion_content(response)

    async def generate_json(self, prompt: str, system_prompt: Optional[str] = None) -> Dict[str, Any]:
        sys = system_prompt or "You are an expert technical intelligence analyst. You must output valid JSON only."
        if "JSON" not in sys:
            sys += " Always output strictly valid JSON."

        messages = [
            {"role": "system", "content": sys},
            {"role": "user", "content": prompt}
        ]

        # First attempt: Try response_format json_object. Rate limits must
        # propagate (never burn a second paced request while throttled).
        if self.json_mode:
            try:
                response = await self._chat(
                    model=self.model,
                    messages=messages,
                    temperature=0.2,
                    response_format={"type": "json_object"}
                )
                return json.loads(self._answer_text(response), strict=False)
            except RateLimitError:
                raise
            except ProviderUnavailableError:
                raise  # A block page cannot be fixed by changing response_format.
            except APIConnectionError:
                raise  # a down server: the fallback chain moves on
            except EmptyResponseError:
                raise  # the model had nothing to say; asking again spends quota for the same nothing
            except APIStatusError as e:
                if e.status_code not in (400, 422):
                    raise  # a dead key or a broken server: retrying without response_format cannot help
                # 400 / 422 is what an endpoint that does not know response_format answers.
                # The plain request below settles it: it works, or its own error goes up
                # (too long a prompt answers 400 again) and the fallback chain moves on.
                logger.info("[%s] HTTP %s with response_format; trying once without it",
                            self.label or "LLM", e.status_code)
            except Exception:
                pass  # text that is not plain JSON (fenced, or with a preamble): ask without the flag

        # Fallback attempt without response_format flag (the only attempt when json_object is off)
        response = await self._chat(
            model=self.model,
            messages=messages,
            temperature=0.2,
        )
        raw = self._answer_text(response)
        try:
            return json.loads(json_part(raw), strict=False)
        except json.JSONDecodeError:
            # what came back instead, so a model that answers in the wrong shape can be told apart
            logger.info("[%s] not JSON (%d chars, finish %s): %r … %r", self.label or "LLM", len(raw),
                        _finish_reason(response), raw[:60], raw[-60:])
            raise

    def _answer_text(self, response: Any) -> str:
        """The answer's text for generate_json. An empty answer is a failure: it used to
        become "{}", which the chain took for a result and the pipeline saved as an item."""
        try:
            return require_text(extract_completion_content(response), self.label)
        except EmptyResponseError as e:
            ai_status.record_failure(self.status_key, None, str(e), self.label)
            raise
