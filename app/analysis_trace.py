"""One JSON line per analysed link, in <TRACE_DIR>/analysis-YYYY-MM-DD.jsonl (local date).

Why: from 2026-11-26 the first analysis connection answered 403 and every card was quietly written
by the free fallback model; nothing on a card, and nothing kept afterwards, said which model wrote
it. A line records what each analysis actually went through:

  ts, item_id, url, origin, sub_task   the link and the card it became (item_id is null when the
                                       analysis failed and nothing was saved)
  outcome, error                       "saved" or "error", and the error that ended the run
  prompt_version, analysis_depth       hash of the analysis instructions (app/pipeline.py
                                       prompt_version), so a change of prompt shows in the trace
  answered_by, fallback                connection, label and model of the first call that answered,
                                       and whether that was not the slot's first connection
  attempts                             every connection tried, in order: slot, connection, label,
                                       model, ok, kind, status, ms, error
  http_requests, http_failures,        what the providers recorded (app/ai_usage.py): calls made,
  prompt_tokens, completion_tokens     calls that failed (a provider's own retries included), tokens
  latency_ms                           the whole run, fetch included

Nothing is written for a run that made no AI call (a link already saved, a page that could not be
fetched, no AI connected). Prompts and answers are not stored: content_raw on the card plus the
prompt version rebuild them. Errors are cut to 200 characters with anything that looks like a key
masked. Files older than TRACE_KEEP_DAYS are deleted when a new day's file is started. Writing never
raises: a trace must not break an analysis.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from app.config import settings

logger = logging.getLogger("omnikeep.analysis_trace")

FILE_PREFIX = "analysis-"
ERROR_CHARS = 200
_SECRETS = re.compile(r"(AIza[0-9A-Za-z_\-]{10,}|sk-[0-9A-Za-z_\-]{10,}|(?i:bearer)\s+[0-9A-Za-z._\-]{10,}"
                      r"|(?i:(?:api[_-]?key|key|token|secret)=)[^\s&'\"]+)")
_current: ContextVar[Optional["Trace"]] = ContextVar("omnikeep_analysis_trace", default=None)
_lock = threading.Lock()


def clean_error(exc: BaseException) -> str:
    text = " ".join(f"{type(exc).__name__}: {exc}".split())
    return _SECRETS.sub("***", text)[:ERROR_CHARS]


class Trace:
    def __init__(self, url: str, origin: str, sub_task: bool, prompt_version: str, analysis_depth: str):
        self.url = url
        self.origin = origin
        self.sub_task = sub_task
        self.prompt_version = prompt_version
        self.analysis_depth = analysis_depth
        self.item_id: Optional[str] = None
        self.attempts: List[Dict[str, Any]] = []
        self.preferred: Dict[str, str] = {}
        self.http_requests = 0
        self.http_failures = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.started = time.monotonic()
        self.closed = False

    def line(self, error: Optional[BaseException]) -> Dict[str, Any]:
        answered = next((a for a in self.attempts if a["ok"]), None)
        return {
            "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
            "item_id": self.item_id,
            "url": self.url,
            "origin": self.origin,
            "sub_task": self.sub_task,
            "outcome": "error" if error is not None or not self.item_id else "saved",
            "error": clean_error(error) if error is not None else None,
            "prompt_version": self.prompt_version,
            "analysis_depth": self.analysis_depth,
            "answered_by": ({k: answered[k] for k in ("slot", "connection", "label", "model")}
                            if answered else None),
            "fallback": bool(answered and answered["connection"] != self.preferred.get(answered["slot"])),
            "attempts": self.attempts,
            "http_requests": self.http_requests,
            "http_failures": self.http_failures,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "latency_ms": round((time.monotonic() - self.started) * 1000),
        }


def _active() -> Optional[Trace]:
    current = _current.get()
    return current if current is not None and not current.closed else None


def note_attempt(slot: str, preferred: str, connection: str, label: str, model: str, ms: float,
                 error: Optional[BaseException] = None, kind: Optional[str] = None,
                 status: Optional[int] = None) -> None:
    """One connection tried by a fallback chain (app/providers/chain.py)."""
    current = _active()
    if current is None:
        return
    current.preferred.setdefault(slot, preferred)
    current.attempts.append({
        "slot": slot, "connection": connection, "label": label, "model": model,
        "ok": error is None, "kind": kind, "status": status, "ms": round(ms),
        "error": clean_error(error) if error is not None else None,
    })


def note_http(ok: bool, prompt_tokens: int = 0, completion_tokens: int = 0) -> None:
    """One request a provider made (app/ai_usage.py), its own retries included."""
    current = _active()
    if current is None:
        return
    current.http_requests += 1
    current.http_failures += 0 if ok else 1
    current.prompt_tokens += prompt_tokens
    current.completion_tokens += completion_tokens


def _prune(folder: Path, today: date) -> None:
    oldest = today - timedelta(days=max(int(settings.TRACE_KEEP_DAYS or 0), 1))
    for path in folder.glob(f"{FILE_PREFIX}*.jsonl"):
        try:
            if date.fromisoformat(path.stem[len(FILE_PREFIX):]) < oldest:
                path.unlink()
        except (ValueError, OSError):
            continue


def write_line(record: Dict[str, Any]) -> Optional[Path]:
    try:
        folder = Path(settings.TRACE_DIR)
        today = datetime.now().astimezone().date()
        path = folder / f"{FILE_PREFIX}{today.isoformat()}.jsonl"
        text = json.dumps(record, ensure_ascii=False) + "\n"
        with _lock:
            folder.mkdir(parents=True, exist_ok=True)
            starting = not path.exists()
            with path.open("a", encoding="utf-8") as fh:
                fh.write(text)
            if starting:
                _prune(folder, today)
        return path
    except (OSError, TypeError, ValueError) as exc:  # a record, never a reason for an analysis to fail
        logger.debug("analysis trace not written: %s", exc)
        return None


@contextmanager
def trace(url: str, origin: str, sub_task: bool, prompt_version: str, analysis_depth: str) -> Iterator[Trace]:
    """Collect the AI calls made inside, and write one line when the block ends."""
    current = Trace(url, origin, sub_task, prompt_version, analysis_depth)
    token = _current.set(current)
    error: Optional[BaseException] = None
    try:
        yield current
    except BaseException as exc:
        error = exc
        raise
    finally:
        current.closed = True
        _current.reset(token)
        if current.attempts or current.http_requests:
            write_line(current.line(error))
