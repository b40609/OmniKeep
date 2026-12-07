"""Cross-process SlotGate scheduler, anti-livelock heavy-unit idle window (R3),
multi-process SQLite leases (R4), and H1/C4-safe `/slots` external-busy check.

Key guarantees:
- In-flight requests on any lane across ALL processes <= total_slots (multi-slot reserves 1 for FG).
- Non-P0 units (P1 and P2) share a 15s unit budget; overrun updates EWMA; 2 overruns mark `heavy=1`.
- Heavy units run ONLY in an idle window (>=10 min since last P0 AND no active fg_leases) with a
  180s hard cap (deducts attempts only if it still fails in the idle window), eliminating livelock (R3).
- C4 strict sequence before sending a background unit:
  acquire permit -> claim task -> read cached <=1s /props (must not be sleeping) -> single /slots check -> send.
  NEVER polls /slots on idle/sleeping models (verified H1: /slots resets llama.cpp sleep timer).
"""
from __future__ import annotations

import os
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional, Tuple

from app.local_ai.observability import record_event, set_role_light
from app.local_ai.state_store import run_cache_tx

LEASE_TTL_S = 15.0
HEARTBEAT_INTERVAL_S = 5.0
DEFAULT_GRACE_S = 30.0
DEFAULT_HOLD_TTL_S = 45.0
DEFAULT_UNIT_BUDGET_S = 15.0
HEAVY_UNIT_CAP_S = 180.0
HEAVY_MAX_PREEMPTS = 3  # K7: cap P0 preemptions of a heavy unit before marking needs_user_action
IDLE_WINDOW_QUIET_S = 600.0  # 10 minutes without P0
EXT_BUSY_MIN_BACKOFF_S = 30.0
EXT_BUSY_MAX_BACKOFF_S = 300.0
BATCH_WAKE_DEFER_S = 1800.0  # 30 minutes
BATCH_WAKE_MIN_QUEUE = 20


@dataclass(frozen=True)
class SlotPermit:
    lease_id: str
    lane_key: str
    priority: str
    budget_s: float
    is_heavy: bool
    acquired_at: float
    generation: int = 1


@dataclass(frozen=True)
class GateCheck:
    granted: bool
    permit: Optional[SlotPermit] = None
    reason: str = ""
    wait_hint_s: float = 0.0


class CrossProcessSlotGate:
    """Atomic BEGIN IMMEDIATE slot gate backed by `runtime_cache.sqlite` (R3 + R4 + C4)."""

    def __init__(
        self,
        *,
        db_path: Optional[Path] = None,
        clock: Callable[[], float] = time.time,
        pid: Optional[int] = None,
    ):
        self._db_path = db_path
        self._clock = clock
        self._pid = os.getpid() if pid is None else int(pid)

    def _now(self) -> float:
        return float(self._clock())

    def _cleanup(self, conn: sqlite3.Connection, now: float) -> None:
        conn.execute("DELETE FROM slot_leases WHERE expires_at <= ?", (now,))
        conn.execute("DELETE FROM fg_leases WHERE expires_at <= ?", (now,))

    def _ensure_lane_clock(self, conn: sqlite3.Connection, lane_key: str) -> sqlite3.Row:
        row = conn.execute(
            "SELECT lane_key, last_p0_at, grace_until, ext_busy_until, ext_busy_backoff_s, lease_seq "
            "FROM lane_clock WHERE lane_key = ?",
            (lane_key,),
        ).fetchone()
        if row is not None:
            return row
        conn.execute(
            "INSERT INTO lane_clock (lane_key, last_p0_at, grace_until, ext_busy_until, ext_busy_backoff_s, lease_seq) "
            "VALUES (?, 0, 0, 0, ?, 0)",
            (lane_key, EXT_BUSY_MIN_BACKOFF_S),
        )
        return conn.execute(
            "SELECT lane_key, last_p0_at, grace_until, ext_busy_until, ext_busy_backoff_s, lease_seq "
            "FROM lane_clock WHERE lane_key = ?",
            (lane_key,),
        ).fetchone()

    def _next_generation(self, conn: sqlite3.Connection, lane_key: str) -> int:
        lc = self._ensure_lane_clock(conn, lane_key)
        nxt = int(lc["lease_seq"] or 0) + 1
        conn.execute("UPDATE lane_clock SET lease_seq = ? WHERE lane_key = ?", (nxt, lane_key))
        return nxt

    # ── Foreground intent & grace signals ────────────────────────────────────

    def signal_fg_intent(
        self,
        lane_key: str,
        *,
        state: str = "HOLD",
        ttl_s: float = DEFAULT_HOLD_TTL_S,
        lease_id: Optional[str] = None,
    ) -> str:
        """Signal foreground intent (e.g. opening Ask Brain -> HOLD) across processes."""
        lid = lease_id or f"fg-{uuid.uuid4().hex[:12]}"
        now = self._now()

        def _op(conn: sqlite3.Connection) -> None:
            self._cleanup(conn, now)
            conn.execute(
                "INSERT INTO fg_leases (lease_id, lane_key, pid, state, updated_at, expires_at) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(lease_id) DO UPDATE SET "
                "state=excluded.state, updated_at=excluded.updated_at, expires_at=excluded.expires_at",
                (lid, lane_key, self._pid, state, now, now + max(1.0, ttl_s)),
            )

        run_cache_tx(_op, path=self._db_path)
        return lid

    def clear_fg_intent(self, lease_id: str) -> None:
        def _op(conn: sqlite3.Connection) -> None:
            conn.execute("DELETE FROM fg_leases WHERE lease_id = ?", (lease_id,))

        run_cache_tx(_op, path=self._db_path)

    def is_fg_active(self, lane_key: str) -> bool:
        """Cross-process check used by Embedding / Whisper workers to yield CPU/RAM bandwidth (B11/R4)."""
        now = self._now()

        def _op(conn: sqlite3.Connection) -> bool:
            self._cleanup(conn, now)
            fg_row = conn.execute(
                "SELECT 1 FROM fg_leases WHERE lane_key = ? AND expires_at > ? LIMIT 1",
                (lane_key, now),
            ).fetchone()
            if fg_row is not None:
                return True
            p0_row = conn.execute(
                "SELECT 1 FROM slot_leases WHERE lane_key = ? AND priority = 'P0' AND expires_at > ? LIMIT 1",
                (lane_key, now),
            ).fetchone()
            return p0_row is not None

        return run_cache_tx(_op, path=self._db_path)

    def active_inflight_count(self, lane_key: str) -> int:
        """Total unexpired sibling + self leases on `lane_key` (subtracted before EXTERNAL_BUSY, R4)."""
        now = self._now()

        def _op(conn: sqlite3.Connection) -> int:
            self._cleanup(conn, now)
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM slot_leases WHERE lane_key = ? AND expires_at > ?",
                (lane_key, now),
            ).fetchone()
            return int(row["cnt"]) if row else 0

        return run_cache_tx(_op, path=self._db_path)

    # ── Heavy-unit anti-livelock tracking (R3 + K7) ──────────────────────────

    @staticmethod
    def _fp_changed(row: sqlite3.Row, model_fp: str, build_info: str) -> bool:
        stored_fp = str(row["model_fp"] or "")
        stored_build = str(row["build_info"] or "")
        if model_fp and stored_fp and stored_fp != model_fp:
            return True
        if build_info and stored_build and stored_build != build_info:
            return True
        return False

    def is_unit_heavy(self, unit_key: str, *, model_fp: str = "", build_info: str = "") -> bool:
        if not unit_key:
            return False

        def _op(conn: sqlite3.Connection) -> bool:
            row = conn.execute(
                "SELECT is_heavy, model_fp, build_info FROM heavy_units WHERE unit_key = ?",
                (unit_key,),
            ).fetchone()
            if row is None:
                return False
            if self._fp_changed(row, model_fp, build_info):
                conn.execute("DELETE FROM heavy_units WHERE unit_key = ?", (unit_key,))
                return False
            return int(row["is_heavy"]) == 1

        return run_cache_tx(_op, path=self._db_path)

    def is_unit_needs_user_action(self, unit_key: str, *, model_fp: str = "", build_info: str = "") -> bool:
        if not unit_key:
            return False

        def _op(conn: sqlite3.Connection) -> bool:
            row = conn.execute(
                "SELECT needs_user_action, model_fp, build_info FROM heavy_units WHERE unit_key = ?",
                (unit_key,),
            ).fetchone()
            if row is None:
                return False
            if self._fp_changed(row, model_fp, build_info):
                conn.execute("DELETE FROM heavy_units WHERE unit_key = ?", (unit_key,))
                return False
            return int(row["needs_user_action"] or 0) == 1

        return run_cache_tx(_op, path=self._db_path)

    def record_unit_overrun(
        self,
        unit_key: str,
        *,
        model_fp: str = "",
        build_info: str = "",
    ) -> Tuple[int, bool]:
        """Record a 15s budget overrun; on 2nd overrun marks unit `heavy=1` bound to model_fp/build_info (R3 + K7)."""
        now = self._now()

        def _op(conn: sqlite3.Connection) -> Tuple[int, bool]:
            row = conn.execute(
                "SELECT overrun_count, is_heavy, preempt_count, needs_user_action, model_fp, build_info "
                "FROM heavy_units WHERE unit_key = ?",
                (unit_key,),
            ).fetchone()
            if row is not None and self._fp_changed(row, model_fp, build_info):
                row = None
            count = (int(row["overrun_count"]) + 1) if row else 1
            heavy = 1 if (count >= 2 or (row and int(row["is_heavy"]) == 1)) else 0
            preempts = int(row["preempt_count"] or 0) if row else 0
            needs_action = int(row["needs_user_action"] or 0) if row else 0
            eff_fp = model_fp or (str(row["model_fp"]) if row else "")
            eff_build = build_info or (str(row["build_info"]) if row else "")
            conn.execute(
                "INSERT INTO heavy_units "
                "(unit_key, overrun_count, is_heavy, preempt_count, needs_user_action, model_fp, build_info, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(unit_key) DO UPDATE SET "
                "overrun_count=excluded.overrun_count, is_heavy=excluded.is_heavy, "
                "preempt_count=excluded.preempt_count, needs_user_action=excluded.needs_user_action, "
                "model_fp=excluded.model_fp, build_info=excluded.build_info, updated_at=excluded.updated_at",
                (unit_key, count, heavy, preempts, needs_action, eff_fp, eff_build, now),
            )
            return count, bool(heavy)

        count, heavy = run_cache_tx(_op, path=self._db_path)
        if heavy:
            record_event("unit_marked_heavy", f"單元超支 {count} 次，升為閒置窗 heavy 單元", unit_key=unit_key)
        return count, heavy

    def record_heavy_preempt(
        self,
        unit_key: str,
        *,
        max_preempts: int = HEAVY_MAX_PREEMPTS,
        model_fp: str = "",
        build_info: str = "",
    ) -> Tuple[int, bool]:
        """Record a P0 preemption of a heavy unit without deducting task attempts (K7).

        Returns `(preempt_count, needs_user_action)`.
        """
        now = self._now()

        def _op(conn: sqlite3.Connection) -> Tuple[int, bool]:
            row = conn.execute(
                "SELECT overrun_count, is_heavy, preempt_count, model_fp, build_info "
                "FROM heavy_units WHERE unit_key = ?",
                (unit_key,),
            ).fetchone()
            if row is not None and self._fp_changed(row, model_fp, build_info):
                conn.execute("DELETE FROM heavy_units WHERE unit_key = ?", (unit_key,))
                row = None
            preempts = (int(row["preempt_count"] or 0) + 1) if row else 1
            needs_action = 1 if preempts >= max(1, int(max_preempts)) else 0
            overruns = int(row["overrun_count"] or 2) if row else 2
            eff_fp = model_fp or (str(row["model_fp"]) if row else "")
            eff_build = build_info or (str(row["build_info"]) if row else "")
            conn.execute(
                "INSERT INTO heavy_units "
                "(unit_key, overrun_count, is_heavy, preempt_count, needs_user_action, model_fp, build_info, updated_at) "
                "VALUES (?, ?, 1, ?, ?, ?, ?, ?) ON CONFLICT(unit_key) DO UPDATE SET "
                "preempt_count=excluded.preempt_count, needs_user_action=excluded.needs_user_action, "
                "model_fp=excluded.model_fp, build_info=excluded.build_info, updated_at=excluded.updated_at",
                (unit_key, overruns, preempts, needs_action, eff_fp, eff_build, now),
            )
            return preempts, bool(needs_action)

        preempts, needs_action = run_cache_tx(_op, path=self._db_path)
        if needs_action:
            record_event(
                "heavy_unit_needs_user_action",
                f"heavy 單元遭前景搶占 {preempts} 次已達上限，轉為需使用者處理",
                unit_key=unit_key,
            )
        return preempts, needs_action

    def clear_heavy_unit(self, unit_key: str) -> None:
        if not unit_key:
            return

        def _op(conn: sqlite3.Connection) -> None:
            conn.execute("DELETE FROM heavy_units WHERE unit_key = ?", (unit_key,))

        run_cache_tx(_op, path=self._db_path)

    # ── External busy backoff (C4: no polling) ───────────────────────────────

    def mark_external_busy(self, lane_key: str) -> float:
        """Record external slot occupation with exponential backoff 30s -> 300s (C4)."""
        now = self._now()

        def _op(conn: sqlite3.Connection) -> float:
            lc = self._ensure_lane_clock(conn, lane_key)
            prev_backoff = float(lc["ext_busy_backoff_s"] or EXT_BUSY_MIN_BACKOFF_S)
            if float(lc["ext_busy_until"] or 0.0) > now - prev_backoff * 2:
                backoff = min(EXT_BUSY_MAX_BACKOFF_S, prev_backoff * 2.0)
            else:
                backoff = EXT_BUSY_MIN_BACKOFF_S
            conn.execute(
                "UPDATE lane_clock SET ext_busy_until = ?, ext_busy_backoff_s = ? WHERE lane_key = ?",
                (now + backoff, backoff, lane_key),
            )
            return backoff

        backoff = run_cache_tx(_op, path=self._db_path)
        set_role_light("chat", "yellow", "外部使用中（背景暫停禮讓）", f"退避 {int(backoff)} 秒")
        return backoff

    def clear_external_busy(self, lane_key: str) -> None:
        def _op(conn: sqlite3.Connection) -> None:
            self._ensure_lane_clock(conn, lane_key)
            conn.execute(
                "UPDATE lane_clock SET ext_busy_until = 0, ext_busy_backoff_s = ? WHERE lane_key = ?",
                (EXT_BUSY_MIN_BACKOFF_S, lane_key),
            )

        run_cache_tx(_op, path=self._db_path)

    # ── Batch wake condition for SLEEPING models ─────────────────────────────

    def batch_wake_due(
        self,
        *,
        oldest_pending_age_s: float,
        pending_count: int,
        user_forced: bool = False,
    ) -> bool:
        if user_forced:
            return True
        return oldest_pending_age_s >= BATCH_WAKE_DEFER_S or pending_count >= BATCH_WAKE_MIN_QUEUE

    # ── Core Permit Acquisition (R3 + R4 + C4) ───────────────────────────────

    def try_acquire(
        self,
        lane_key: str,
        *,
        priority: str = "P2",
        total_slots: int = 1,
        readiness: str = "READY",
        unit_key: str = "",
        model_fp: str = "",
        build_info: str = "",
        unit_budget_s: float = DEFAULT_UNIT_BUDGET_S,
        oldest_pending_age_s: float = 0.0,
        pending_count: int = 0,
        user_forced_wake: bool = False,
        lease_ttl_s: float = LEASE_TTL_S,
    ) -> GateCheck:
        """Attempt to atomically acquire a slot permit across processes."""
        prio = priority.upper()
        cap = max(1, int(total_slots or 1))
        now = self._now()

        if readiness in ("UNREACHABLE", "BREAKER_OPEN", "AUTH_REQUIRED", "MODEL_NOT_FOUND"):
            return GateCheck(False, reason=f"車道不可用（{readiness}），拒發權杖不扣重試")

        def _op(conn: sqlite3.Connection) -> GateCheck:
            self._cleanup(conn, now)
            lc = self._ensure_lane_clock(conn, lane_key)

            rows = conn.execute(
                "SELECT priority FROM slot_leases WHERE lane_key = ? AND expires_at > ?",
                (lane_key, now),
            ).fetchall()
            inflight = len(rows)
            bg_inflight = sum(1 for r in rows if r["priority"] in ("P2", "P3"))
            free = cap - inflight

            fg_intents = conn.execute(
                "SELECT COUNT(*) AS cnt FROM fg_leases WHERE lane_key = ? AND expires_at > ?",
                (lane_key, now),
            ).fetchone()
            has_fg_intent = int(fg_intents["cnt"]) > 0 if fg_intents else False
            grace_until = float(lc["grace_until"] or 0.0)
            last_p0_at = float(lc["last_p0_at"] or 0.0)
            ext_busy_until = float(lc["ext_busy_until"] or 0.0)

            is_heavy = False
            needs_user_action = False
            if unit_key:
                hrow = conn.execute(
                    "SELECT is_heavy, needs_user_action, model_fp, build_info FROM heavy_units WHERE unit_key = ?",
                    (unit_key,),
                ).fetchone()
                if hrow is not None:
                    if self._fp_changed(hrow, model_fp, build_info):
                        conn.execute("DELETE FROM heavy_units WHERE unit_key = ?", (unit_key,))
                    else:
                        is_heavy = int(hrow["is_heavy"]) == 1
                        needs_user_action = int(hrow["needs_user_action"] or 0) == 1

            # P0: Interactive Ask Brain (highest priority, never blocked by grace/batch_wake)
            if prio == "P0":
                if free <= 0:
                    return GateCheck(False, reason="單槽執行中，等待目前單元收尾", wait_hint_s=2.0)
                lid = f"lease-{uuid.uuid4().hex[:12]}"
                gen = self._next_generation(conn, lane_key)
                conn.execute(
                    "INSERT INTO slot_leases (lease_id, lane_key, pid, priority, generation, acquired_at, heartbeat_at, expires_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (lid, lane_key, self._pid, prio, gen, now, now, now + lease_ttl_s),
                )
                conn.execute("UPDATE lane_clock SET last_p0_at = ? WHERE lane_key = ?", (now, lane_key))
                return GateCheck(True, SlotPermit(lid, lane_key, prio, 600.0, False, now, gen), "取得 P0 前景權杖")

            if needs_user_action:
                return GateCheck(False, reason="heavy 單元多次遭前景搶占已轉需使用者處理（K7）", wait_hint_s=0.0)

            # R3: Non-P0 heavy units ONLY run in Phase 1 idle window (>=10 min quiet & no FG intent)
            if is_heavy:
                if has_fg_intent or now < grace_until or (last_p0_at > 0 and (now - last_p0_at) < IDLE_WINDOW_QUIET_S):
                    remain = max(1.0, IDLE_WINDOW_QUIET_S - (now - last_p0_at)) if last_p0_at > 0 else 30.0
                    return GateCheck(False, reason="heavy 單元等待 10 分鐘無前景閒置窗", wait_hint_s=remain)

            # P1: User-triggered async (manual ingest -> CAN immediately wake sleeping model, B8; still bounded by R3!)
            if prio == "P1":
                if has_fg_intent:
                    return GateCheck(False, reason="前景意圖 HOLD 中，P1 暫讓位", wait_hint_s=2.0)
                if free <= 0:
                    return GateCheck(False, reason="槽位滿載，P1 排隊中", wait_hint_s=2.0)
                lid = f"lease-{uuid.uuid4().hex[:12]}"
                gen = self._next_generation(conn, lane_key)
                budget = HEAVY_UNIT_CAP_S if is_heavy else min(DEFAULT_UNIT_BUDGET_S, max(1.0, unit_budget_s))
                conn.execute(
                    "INSERT INTO slot_leases (lease_id, lane_key, pid, priority, generation, acquired_at, heartbeat_at, expires_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (lid, lane_key, self._pid, prio, gen, now, now, now + lease_ttl_s),
                )
                return GateCheck(True, SlotPermit(lid, lane_key, prio, budget, is_heavy, now, gen), "取得 P1 權杖")

            # P2: Background work (radar / refetch / batch)
            if prio == "P2":
                if has_fg_intent:
                    return GateCheck(False, reason="前景意圖 HOLD 中，停發背景權杖", wait_hint_s=2.0)
                if now < grace_until:
                    return GateCheck(False, reason="前景 GRACE 寬限期內，停發背景權杖", wait_hint_s=grace_until - now)
                if now < ext_busy_until:
                    return GateCheck(False, reason="外部程式佔用單槽退避中", wait_hint_s=ext_busy_until - now)
                if readiness in ("SLEEPING", "LOADING", "SWAPPING"):
                    if not self.batch_wake_due(
                        oldest_pending_age_s=oldest_pending_age_s,
                        pending_count=pending_count,
                        user_forced=user_forced_wake,
                    ):
                        return GateCheck(False, reason="主模型休眠中且未達批次喚醒條件（30分/20筆）", wait_hint_s=60.0)
                bg_cap = (cap - 1) if cap >= 2 else 1
                if free <= 0 or bg_inflight >= bg_cap:
                    return GateCheck(False, reason="背景並發已達上限", wait_hint_s=2.0)
                lid = f"lease-{uuid.uuid4().hex[:12]}"
                gen = self._next_generation(conn, lane_key)
                budget = HEAVY_UNIT_CAP_S if is_heavy else min(DEFAULT_UNIT_BUDGET_S, max(1.0, unit_budget_s))
                conn.execute(
                    "INSERT INTO slot_leases (lease_id, lane_key, pid, priority, generation, acquired_at, heartbeat_at, expires_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (lid, lane_key, self._pid, prio, gen, now, now, now + lease_ttl_s),
                )
                return GateCheck(True, SlotPermit(lid, lane_key, prio, budget, is_heavy, now, gen), "取得 P2 背景權杖")

            # P3: Maintenance (strictly READY + IDLE >= 60s, NEVER wakes)
            if readiness != "READY" or inflight > 0 or has_fg_intent or now < grace_until or now < ext_busy_until:
                return GateCheck(False, reason="P3 維護僅在完全閒置且 READY 時執行", wait_hint_s=60.0)
            if last_p0_at > 0 and (now - last_p0_at) < 60.0:
                return GateCheck(False, reason="距離上次 P0 未滿 60 秒", wait_hint_s=60.0 - (now - last_p0_at))
            lid = f"lease-{uuid.uuid4().hex[:12]}"
            gen = self._next_generation(conn, lane_key)
            conn.execute(
                "INSERT INTO slot_leases (lease_id, lane_key, pid, priority, generation, acquired_at, heartbeat_at, expires_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (lid, lane_key, self._pid, "P3", gen, now, now, now + lease_ttl_s),
            )
            return GateCheck(True, SlotPermit(lid, lane_key, "P3", 30.0, False, now, gen), "取得 P3 維護權杖")

        return run_cache_tx(_op, path=self._db_path)

    def verify_permit(self, permit: SlotPermit) -> bool:
        """K8: Verify lease_id + generation is still active and unexpired before sending inference."""
        now = self._now()

        def _op(conn: sqlite3.Connection) -> bool:
            self._cleanup(conn, now)
            row = conn.execute(
                "SELECT 1 FROM slot_leases WHERE lease_id = ? AND generation = ? AND expires_at > ?",
                (permit.lease_id, int(permit.generation), now),
            ).fetchone()
            return row is not None

        return run_cache_tx(_op, path=self._db_path)

    def heartbeat(self, permit: SlotPermit, *, ttl_s: float = LEASE_TTL_S) -> bool:
        """Renew an active lease ONLY if matching lease_id + generation is still unexpired (K8)."""
        now = self._now()

        def _op(conn: sqlite3.Connection) -> bool:
            cur = conn.execute(
                "UPDATE slot_leases SET heartbeat_at = ?, expires_at = ? "
                "WHERE lease_id = ? AND generation = ? AND expires_at > ?",
                (now, now + ttl_s, permit.lease_id, int(permit.generation), now),
            )
            return cur.rowcount > 0

        return run_cache_tx(_op, path=self._db_path)

    def check_before_bg_send(
        self,
        lane_key: str,
        permit: SlotPermit,
        *,
        props_is_sleeping: bool,
        slots_payload: Any = None,
    ) -> Tuple[bool, str]:
        """C4 + K8 pre-send guard for background units.

        Order: verify lease generation -> check <=1s cached /props (if sleeping, defer with backoff & NEVER wake)
        -> single /slots check subtracting our_inflight.
        """
        if not self.verify_permit(permit):
            return False, "LEASE_EXPIRED"
        if props_is_sleeping:
            self.mark_external_busy(lane_key)
            return False, "SLEEPING_DEFER"
        if slots_payload is not None:
            busy = interpret_slots_busy(slots_payload, our_inflight=self.active_inflight_count(lane_key))
            if busy is True:
                self.mark_external_busy(lane_key)
                return False, "EXTERNAL_BUSY"
            if busy is None:
                return True, "SLOTS_UNAVAILABLE_FALLBACK_TTFT"
        return True, "READY"

    def release(
        self,
        permit: SlotPermit,
        *,
        grace_s: float = DEFAULT_GRACE_S,
        outcome: str = "ok",
    ) -> None:
        now = self._now()

        def _op(conn: sqlite3.Connection) -> None:
            conn.execute(
                "DELETE FROM slot_leases WHERE lease_id = ? AND generation = ?",
                (permit.lease_id, int(permit.generation)),
            )
            if permit.priority == "P0":
                self._ensure_lane_clock(conn, permit.lane_key)
                conn.execute(
                    "UPDATE lane_clock SET last_p0_at = ?, grace_until = ? WHERE lane_key = ?",
                    (now, now + max(0.0, grace_s), permit.lane_key),
                )

        run_cache_tx(_op, path=self._db_path)
        if outcome == "ok" and permit.priority in ("P0", "P1"):
            set_role_light("chat", "green", "就緒", f"{permit.priority} 完成")


class LeaseHeartbeater:
    """Dedicated background thread renewing a SlotPermit independent of event loop / sync inference (K8)."""

    def __init__(
        self,
        gate: CrossProcessSlotGate,
        permit: SlotPermit,
        *,
        interval_s: float = HEARTBEAT_INTERVAL_S,
        ttl_s: float = LEASE_TTL_S,
    ):
        self._gate = gate
        self._permit = permit
        self._interval_s = max(0.05, float(interval_s))
        self._ttl_s = max(0.2, float(ttl_s))
        self._stop = threading.Event()
        self._expired = threading.Event()
        self._thread: Optional[threading.Thread] = None

    @property
    def is_valid(self) -> bool:
        return not self._expired.is_set()

    def start(self) -> "LeaseHeartbeater":
        if self._thread is not None:
            return self
        self._thread = threading.Thread(target=self._run, name=f"lar-hb-{self._permit.lease_id}", daemon=True)
        self._thread.start()
        return self

    def _run(self) -> None:
        while not self._stop.wait(self._interval_s):
            try:
                ok = self._gate.heartbeat(self._permit, ttl_s=self._ttl_s)
                if not ok:
                    self._expired.set()
                    return
            except Exception:  # noqa: BLE001
                self._expired.set()
                return

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def __enter__(self) -> "LeaseHeartbeater":
        return self.start()

    def __exit__(self, *_exc: object) -> None:
        self.stop()


def interpret_slots_busy(slots_payload: object, *, our_inflight: int) -> Optional[bool]:
    """Determine if an EXTERNAL process occupies the engine, subtracting sibling+self leases (R4/C4).

    Returns:
      True  -> external process is busy on a slot
      False -> no external process is busy
      None  -> payload unreadable (caller should fall back to TTFT anomaly heuristic)
    """
    if not isinstance(slots_payload, list):
        return None
    processing = sum(1 for item in slots_payload if isinstance(item, dict) and item.get("is_processing"))
    return processing > max(0, int(our_inflight))
