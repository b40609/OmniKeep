"""Requests and tokens per AI connection per day, shown in 設定 › AI 服務商.

Free tiers come with allowances that run out silently (Inception's one-time 100M tokens,
Itera's 30M a month, Requesty's 200 requests a day): counting what OmniKeep itself sent
lets the settings page show how much is left. Counts are local estimates, not the
provider's bill: requests made elsewhere with the same key are not seen, and a provider
that reports no usage adds requests without tokens. Recording never raises.
"""
import logging
import re
from contextlib import closing
from datetime import date, datetime
from typing import Any, Dict, Optional

from app import analysis_trace
from app.database import get_db_connection

logger = logging.getLogger("omnikeep.ai_usage")

_CONNECTION_KEY = re.compile(r"^c(\d+)$")
PERIODS = ("day", "month", "once")


def _today() -> str:
    return datetime.now().astimezone().date().isoformat()


SOURCES_TABLE_SQL = """
    CREATE TABLE IF NOT EXISTS ai_usage_sources (
        connection_id INTEGER NOT NULL REFERENCES ai_connections(id) ON DELETE CASCADE,
        day TEXT NOT NULL,
        source TEXT NOT NULL,
        model TEXT NOT NULL DEFAULT '',
        requests INTEGER NOT NULL DEFAULT 0,
        failures INTEGER NOT NULL DEFAULT 0,
        prompt_tokens INTEGER NOT NULL DEFAULT 0,
        completion_tokens INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (connection_id, day, source, model)
    )
"""


def ensure_sources_table(db) -> None:
    """Additive: run by app.database.init_db and by the gateway, which may start first."""
    db.execute(SOURCES_TABLE_SQL)


def _connection_id(status_key: str) -> Optional[int]:
    m = _CONNECTION_KEY.match(status_key or "")
    return int(m.group(1)) if m else None


def _tokens(usage: Any, name: str) -> int:
    value = usage.get(name) if isinstance(usage, dict) else getattr(usage, name, None)
    try:
        return max(int(value or 0), 0)
    except (TypeError, ValueError):
        return 0


def _add(status_key: str, ok: bool, prompt: int = 0, completion: int = 0) -> None:
    analysis_trace.note_http(ok, prompt, completion)
    connection_id = _connection_id(status_key)
    if connection_id is None:
        return  # the settings that predate connections have no row to show it on
    try:
        with closing(get_db_connection()) as db, db:
            db.execute(
                "INSERT INTO ai_usage (connection_id, day, requests, failures, prompt_tokens, completion_tokens) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(connection_id, day) DO UPDATE SET "
                "requests = requests + excluded.requests, failures = failures + excluded.failures, "
                "prompt_tokens = prompt_tokens + excluded.prompt_tokens, "
                "completion_tokens = completion_tokens + excluded.completion_tokens",
                (connection_id, _today(), 1 if ok else 0, 0 if ok else 1, prompt, completion))
    except Exception as exc:  # usage is a convenience; it must never break an analysis
        logger.debug("ai_usage record failed: %s", exc)


def _field(obj: Any, name: str) -> Any:
    return obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)


def token_counts(response: Any) -> tuple:
    """(prompt, completion) tokens from an OpenAI-style `usage` or Gemini's `usage_metadata`.

    Gemini bills thinking tokens as output but leaves them out of candidates_token_count,
    and counts tool-use input (e.g. search grounding) apart from the prompt.
    """
    usage = _field(response, "usage")
    if usage is not None:
        return _tokens(usage, "prompt_tokens"), _tokens(usage, "completion_tokens")
    meta = _field(response, "usage_metadata")
    if meta is not None:
        return (_tokens(meta, "prompt_token_count") + _tokens(meta, "tool_use_prompt_token_count"),
                _tokens(meta, "candidates_token_count") + _tokens(meta, "thoughts_token_count"))
    return 0, 0


def record_success(status_key: str, response: Any) -> None:
    prompt, completion = token_counts(response)
    _add(status_key, True, prompt, completion)


def record_failure(status_key: str) -> None:
    _add(status_key, False)


def record_source(status_key: str, source: str, model: str, ok: bool, response: Any = None) -> None:
    """Count one call made for `source` (in addition to ai_usage, which _add already counted)."""
    connection_id = _connection_id(status_key)
    if connection_id is None or not source:
        return
    prompt, completion = token_counts(response) if ok and response is not None else (0, 0)
    try:
        with closing(get_db_connection()) as db, db:
            ensure_sources_table(db)
            db.execute(
                "INSERT INTO ai_usage_sources (connection_id, day, source, model, requests, failures, "
                "prompt_tokens, completion_tokens) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(connection_id, day, source, model) DO UPDATE SET "
                "requests = requests + excluded.requests, failures = failures + excluded.failures, "
                "prompt_tokens = prompt_tokens + excluded.prompt_tokens, "
                "completion_tokens = completion_tokens + excluded.completion_tokens",
                (connection_id, _today(), source, model or "", 1 if ok else 0, 0 if ok else 1, prompt, completion))
    except Exception as exc:
        logger.debug("ai_usage_sources record failed: %s", exc)


def source_rows(source: Optional[str] = None, since: Optional[str] = None) -> list:
    """Per connection, day, source and model, newest day first."""
    sql = ("SELECT connection_id, day, source, model, requests, failures, prompt_tokens, completion_tokens "
           "FROM ai_usage_sources WHERE 1 = 1")
    params: list = []
    if source:
        sql += " AND source = ?"
        params.append(source)
    if since:
        sql += " AND day >= ?"
        params.append(since)
    sql += " ORDER BY day DESC, connection_id, model"
    try:
        with closing(get_db_connection()) as db:
            ensure_sources_table(db)
            return [dict(row) for row in db.execute(sql, params).fetchall()]
    except Exception as exc:
        logger.debug("ai_usage_sources read failed: %s", exc)
        return []


def _totals(db, connection_id: int, since: Optional[str]) -> Dict[str, int]:
    sql = ("SELECT COALESCE(SUM(requests), 0), COALESCE(SUM(failures), 0), COALESCE(SUM(prompt_tokens), 0), "
           "COALESCE(SUM(completion_tokens), 0) FROM ai_usage WHERE connection_id = ?")
    params: list = [connection_id]
    if since:
        sql += " AND day >= ?"
        params.append(since)
    requests, failures, prompt, completion = db.execute(sql, params).fetchone()
    return {"requests": requests, "failures": failures, "tokens": prompt + completion,
            "prompt_tokens": prompt, "completion_tokens": completion}


def summary(connection_id: int, quota: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Today, this month and all time, plus how much of the card's allowance is used."""
    today = _today()
    month_start = date.fromisoformat(today).replace(day=1).isoformat()
    try:
        with closing(get_db_connection()) as db:
            out = {"today": _totals(db, connection_id, today), "month": _totals(db, connection_id, month_start),
                   "total": _totals(db, connection_id, None)}
    except Exception as exc:
        logger.debug("ai_usage summary failed: %s", exc)
        return {}
    if quota and quota.get("period") in PERIODS:
        window = {"day": "today", "month": "month", "once": "total"}[quota["period"]]
        unit = "tokens" if quota.get("tokens") else "requests"
        limit = int(quota.get(unit) or 0)
        if limit > 0:
            used = out[window][unit]
            out["quota"] = {"unit": unit, "period": quota["period"], "limit": limit, "used": used,
                            "percent": round(min(used / limit, 1.0) * 100, 1)}
    return out
