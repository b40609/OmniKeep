"""Cross-process cloud quota ledger with Pacific-midnight day boundary and 20% headroom guard (§2.3).

Invariants:
- Group key: `(provider, project_tag, model)` — swapping keys inside the same project keeps the count.
- Gemini day boundary: `America/Los_Angeles` midnight; others default to UTC.
- Reserve BEFORE sending (atomic `BEGIN IMMEDIATE` in `runtime_cache.sqlite`); no refund except on
  explicit pre-byte connection refusal.
- Background (P2) requires known daily limit AND `remaining > ceil(limit * 0.20)`; once blocked for a day,
  stays blocked for the rest of that day.
- 429 handling:
  - PerDay -> exhausted until next midnight (0 cloud attempts until then).
  - PerMinute -> cooldown `retry_after_s` (default 60s).
  - Unparseable -> cooldown 60s; 3 strikes within 10 min without a success -> exhausted until midnight.
"""
from __future__ import annotations

import math
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.local_ai.observability import record_event
from app.local_ai.state_store import run_cache_tx

BG_RESERVE_FRACTION = 0.20
UNPARSEABLE_STRIKE_WINDOW_S = 600.0
UNPARSEABLE_STRIKE_LIMIT = 3
DEFAULT_RPM_COOLDOWN_S = 60.0

_RE_PER_DAY = re.compile(
    r"perday|per_day|requests_per_day|daily[ _]limit|generate_requests_per_model_per_day|rpd",
    re.IGNORECASE,
)
_RE_PER_MIN = re.compile(
    r"perminute|per_minute|requests_per_minute|rpm|retryDelay",
    re.IGNORECASE,
)
_RE_RETRY_DELAY = re.compile(r'retryDelay["\']?\s*[:=]\s*["\']?(\d+(?:\.\d+)?)s?', re.IGNORECASE)


_KNOWN_UTC_PROVIDERS = frozenset({"openai", "anthropic", "openrouter", "deepseek", "groq", "mistral", "xai"})


def _tz_for_provider(provider: str):
    low = (provider or "").strip().lower()
    if low in ("gemini", "aistudio", "google", "vertex"):
        try:
            return ZoneInfo("America/Los_Angeles")
        except ZoneInfoNotFoundError:
            # Fallback to fixed PST UTC-8 when Windows tzdata package is unavailable
            return timezone(timedelta(hours=-8))
    if low in _KNOWN_UTC_PROVIDERS:
        return timezone.utc
    return None  # unknown reset timezone -> rolling 24h


def day_key_and_next_midnight(provider: str, now_ts: float) -> tuple[str, float]:
    """Return `(YYYY-MM-DD, next_reset_unix_ts)` using provider reset timezone (or rolling 24h when unknown)."""
    tz = _tz_for_provider(provider)
    if tz is None:
        dt = datetime.fromtimestamp(now_ts, tz=timezone.utc)
        return dt.date().isoformat(), now_ts + 86400.0
    dt = datetime.fromtimestamp(now_ts, tz=tz)
    day_key = dt.date().isoformat()
    next_day = datetime(dt.year, dt.month, dt.day, tzinfo=tz) + timedelta(days=1)
    return day_key, next_day.timestamp()


@dataclass(frozen=True)
class QuotaReservation:
    allowed: bool
    provider: str
    project_tag: str
    model: str
    day_key: str
    used: int
    daily_limit: Optional[int]
    reason: str


class QuotaLedger:
    def __init__(
        self,
        *,
        db_path: Optional[Path] = None,
        clock: Callable[[], float] = time.time,
    ):
        self._db_path = db_path
        self._clock = clock

    def _now(self) -> float:
        return float(self._clock())

    def reserve(
        self,
        provider: str,
        project_tag: str,
        model: str,
        *,
        priority: str = "P1",
        daily_limit: Optional[int] = None,
    ) -> QuotaReservation:
        """Atomically check and pre-deduct 1 request BEFORE calling the cloud API (§2.3)."""
        now = self._now()
        prov = (provider or "cloud").strip().lower()
        proj = (project_tag or "default").strip()
        mdl = (model or "").strip()
        prio = priority.upper()
        day_key, _ = day_key_and_next_midnight(prov, now)

        def _op(conn: sqlite3.Connection) -> QuotaReservation:
            row = conn.execute(
                "SELECT used, daily_limit, exhausted_until, cooldown_until, bg_blocked_day "
                "FROM quota_ledger WHERE provider=? AND project_tag=? AND model=? AND day_key=?",
                (prov, proj, mdl, day_key),
            ).fetchone()
            used = int(row["used"]) if row else 0
            eff_limit = daily_limit if daily_limit is not None else (
                int(row["daily_limit"]) if (row and row["daily_limit"] is not None) else None
            )
            exhausted_until = float(row["exhausted_until"]) if row else 0.0
            cooldown_until = float(row["cooldown_until"]) if row else 0.0
            bg_blocked_day = str(row["bg_blocked_day"]) if row else ""

            if exhausted_until > now:
                return QuotaReservation(False, prov, proj, mdl, day_key, used, eff_limit, "今日配額已用盡，等待午夜重置")
            if cooldown_until > now:
                wait = int(cooldown_until - now) + 1
                return QuotaReservation(False, prov, proj, mdl, day_key, used, eff_limit, f"每分鐘限流冷卻中（剩餘 {wait} 秒）")

            if prio in ("P2", "P3"):
                if eff_limit is None or eff_limit <= 0:
                    return QuotaReservation(False, prov, proj, mdl, day_key, used, eff_limit, "每日配額上限未知，禁止背景任務上雲")
                if bg_blocked_day == day_key:
                    return QuotaReservation(False, prov, proj, mdl, day_key, used, eff_limit, "今日已觸發 20% 尾段保護水位，背景停用至午夜")
                reserve_floor = math.ceil(eff_limit * BG_RESERVE_FRACTION)
                remaining = eff_limit - used
                if remaining <= reserve_floor:
                    conn.execute(
                        "INSERT INTO quota_ledger (provider, project_tag, model, day_key, used, daily_limit, bg_blocked_day, updated_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                        "ON CONFLICT(provider, project_tag, model, day_key) DO UPDATE SET "
                        "daily_limit=COALESCE(excluded.daily_limit, quota_ledger.daily_limit), "
                        "bg_blocked_day=excluded.bg_blocked_day, updated_at=excluded.updated_at",
                        (prov, proj, mdl, day_key, used, eff_limit, day_key, now),
                    )
                    return QuotaReservation(
                        False, prov, proj, mdl, day_key, used, eff_limit,
                        f"剩餘配額 {remaining}/{eff_limit} 已觸及 20% 前景保留水位（{reserve_floor}）",
                    )
            else:
                if eff_limit is not None and eff_limit > 0 and used >= eff_limit:
                    return QuotaReservation(False, prov, proj, mdl, day_key, used, eff_limit, "已達設定之每日上限")

            new_used = used + 1
            conn.execute(
                "INSERT INTO quota_ledger (provider, project_tag, model, day_key, used, daily_limit, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(provider, project_tag, model, day_key) DO UPDATE SET "
                "used=excluded.used, daily_limit=COALESCE(excluded.daily_limit, quota_ledger.daily_limit), "
                "updated_at=excluded.updated_at",
                (prov, proj, mdl, day_key, new_used, eff_limit, now),
            )
            return QuotaReservation(True, prov, proj, mdl, day_key, new_used, eff_limit, "配額預扣成功")

        return run_cache_tx(_op, path=self._db_path)

    def refund_before_send(self, reservation: QuotaReservation) -> None:
        """Refund 1 unit ONLY when connection failed before any request bytes were sent (§2.3)."""
        if not reservation.allowed:
            return
        now = self._now()

        def _op(conn: sqlite3.Connection) -> None:
            conn.execute(
                "UPDATE quota_ledger SET used = MAX(0, used - 1), updated_at = ? "
                "WHERE provider=? AND project_tag=? AND model=? AND day_key=?",
                (now, reservation.provider, reservation.project_tag, reservation.model, reservation.day_key),
            )

        run_cache_tx(_op, path=self._db_path)

    def record_success(self, provider: str, project_tag: str, model: str) -> None:
        """Reset consecutive unparseable-429 strike counter on a successful call."""
        now = self._now()
        prov, proj, mdl = (provider or "cloud").strip().lower(), (project_tag or "default").strip(), (model or "").strip()
        day_key, _ = day_key_and_next_midnight(prov, now)

        def _op(conn: sqlite3.Connection) -> None:
            conn.execute(
                "UPDATE quota_ledger SET strike_count = 0, last_strike_at = 0, updated_at = ? "
                "WHERE provider=? AND project_tag=? AND model=? AND day_key=?",
                (now, prov, proj, mdl, day_key),
            )

        run_cache_tx(_op, path=self._db_path)

    def record_429(
        self,
        provider: str,
        project_tag: str,
        model: str,
        *,
        body: str = "",
        retry_after_s: Optional[float] = None,
    ) -> str:
        """Classify 429 response into PerDay exhaustion, PerMinute cooldown, or 3-strike unparseable exhaustion."""
        now = self._now()
        prov, proj, mdl = (provider or "cloud").strip().lower(), (project_tag or "default").strip(), (model or "").strip()
        day_key, next_midnight = day_key_and_next_midnight(prov, now)
        text = body or ""

        parsed_delay = retry_after_s
        if parsed_delay is None:
            m = _RE_RETRY_DELAY.search(text)
            if m:
                try:
                    parsed_delay = float(m.group(1))
                except ValueError:
                    parsed_delay = None

        is_per_day = bool(_RE_PER_DAY.search(text))
        is_per_min = (not is_per_day) and (bool(_RE_PER_MIN.search(text)) or parsed_delay is not None)

        def _op(conn: sqlite3.Connection) -> str:
            row = conn.execute(
                "SELECT used, strike_count, last_strike_at FROM quota_ledger "
                "WHERE provider=? AND project_tag=? AND model=? AND day_key=?",
                (prov, proj, mdl, day_key),
            ).fetchone()
            used = int(row["used"]) if row else 0
            strikes = int(row["strike_count"]) if row else 0
            last_strike = float(row["last_strike_at"]) if row else 0.0

            if is_per_day:
                conn.execute(
                    "INSERT INTO quota_ledger (provider, project_tag, model, day_key, used, daily_limit, exhausted_until, bg_blocked_day, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(provider, project_tag, model, day_key) DO UPDATE SET "
                    "daily_limit=COALESCE(quota_ledger.daily_limit, excluded.daily_limit), "
                    "exhausted_until=MAX(quota_ledger.exhausted_until, excluded.exhausted_until), "
                    "bg_blocked_day=excluded.bg_blocked_day, updated_at=excluded.updated_at",
                    (prov, proj, mdl, day_key, used, max(used, 1), next_midnight, day_key, now),
                )
                return "per_day_exhausted"

            if is_per_min:
                cd = max(5.0, float(parsed_delay or DEFAULT_RPM_COOLDOWN_S))
                conn.execute(
                    "INSERT INTO quota_ledger (provider, project_tag, model, day_key, used, cooldown_until, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(provider, project_tag, model, day_key) DO UPDATE SET "
                    "cooldown_until=MAX(quota_ledger.cooldown_until, excluded.cooldown_until), updated_at=excluded.updated_at",
                    (prov, proj, mdl, day_key, used, now + cd, now),
                )
                return f"per_minute_cooldown:{int(cd)}s"

            # Unparseable 429: cooldown 60s; 3 strikes within 10 min without success -> exhausted until midnight (§2.3)
            if (now - last_strike) > UNPARSEABLE_STRIKE_WINDOW_S:
                strikes = 0
            strikes += 1
            exhaust = next_midnight if strikes >= UNPARSEABLE_STRIKE_LIMIT else 0.0
            bg_block = day_key if exhaust > 0 else ""
            conn.execute(
                "INSERT INTO quota_ledger "
                "(provider, project_tag, model, day_key, used, exhausted_until, cooldown_until, strike_count, last_strike_at, bg_blocked_day, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(provider, project_tag, model, day_key) DO UPDATE SET "
                "exhausted_until=MAX(quota_ledger.exhausted_until, excluded.exhausted_until), "
                "cooldown_until=MAX(quota_ledger.cooldown_until, excluded.cooldown_until), "
                "strike_count=excluded.strike_count, last_strike_at=excluded.last_strike_at, "
                "bg_blocked_day=CASE WHEN excluded.bg_blocked_day != '' THEN excluded.bg_blocked_day ELSE quota_ledger.bg_blocked_day END, "
                "updated_at=excluded.updated_at",
                (prov, proj, mdl, day_key, used, exhaust, now + DEFAULT_RPM_COOLDOWN_S, strikes, now, bg_block, now),
            )
            return "unparseable_3strike_exhausted" if exhaust > 0 else f"unparseable_cooldown:strike_{strikes}"

        outcome = run_cache_tx(_op, path=self._db_path)
        record_event("quota_429", f"記錄 429 限流（{outcome}）", provider=prov, model=mdl, outcome=outcome)
        return outcome

    def status_snapshot(self) -> list[dict]:
        now = self._now()

        def _op(conn: sqlite3.Connection) -> list[dict]:
            rows = conn.execute(
                "SELECT provider, project_tag, model, day_key, used, daily_limit, exhausted_until, cooldown_until, bg_blocked_day "
                "FROM quota_ledger ORDER BY updated_at DESC LIMIT 30"
            ).fetchall()
            out = []
            for r in rows:
                out.append({
                    "provider": r["provider"],
                    "project_tag": r["project_tag"],
                    "model": r["model"],
                    "day_key": r["day_key"],
                    "used": int(r["used"]),
                    "daily_limit": r["daily_limit"],
                    "exhausted": float(r["exhausted_until"] or 0.0) > now,
                    "cooldown_remaining_s": max(0, int(float(r["cooldown_until"] or 0.0) - now)),
                    "bg_blocked": r["bg_blocked_day"] == r["day_key"],
                })
            return out

        return run_cache_tx(_op, path=self._db_path)
