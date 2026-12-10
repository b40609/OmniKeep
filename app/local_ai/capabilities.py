"""Capability Evidence Ledger, model fingerprinting, reasoning-effort mapping, and adaptive timeouts."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app.local_ai.state_store import run_cache_tx

SOURCE_RANK: Dict[str, int] = {
    "user_override": 60,
    "runtime_observed": 50,
    "native_meta": 40,
    "process_args": 30,
    "inferred_name": 20,
    "default": 10,
}

NEGATIVE_FACT_TTL_S = 14 * 86400.0
THINK_SCALE: Tuple[str, ...] = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
THINK_ALIAS: Dict[str, str] = {
    "off": "none",
    "disabled": "none",
    "false": "none",
    "none": "none",
    "minimal": "minimal",
    "low": "low",
    "medium": "medium",
    "mid": "medium",
    "high": "high",
    "xhigh": "xhigh",
    "extra_high": "xhigh",
    "max": "max",
}


def compute_model_fp(
    *,
    engine_kind: str,
    engine_build: str = "",
    model_id: str,
    digest_or_size: str = "",
    has_mmproj: bool = False,
    lora_list: Sequence[str] = (),
    n_ctx_slot: int = 0,
) -> str:
    """Stable identity fingerprint: changing GGUF quant / mmproj / n_ctx invalidates stale facts."""
    payload = {
        "engine_kind": (engine_kind or "").strip().lower(),
        "engine_build": (engine_build or "").strip(),
        "model_id": (model_id or "").strip(),
        "digest_or_size": str(digest_or_size or ""),
        "has_mmproj": bool(has_mmproj),
        "lora_list": sorted(str(x) for x in lora_list),
        "n_ctx_slot": int(n_ctx_slot or 0),
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]


@dataclass(frozen=True)
class CapabilityFact:
    endpoint_id: str
    model_key: str
    model_fp: str
    name: str
    value: Any
    source: str
    confidence: float
    observed_at: float
    expires_at: Optional[float] = None


class CapabilityLedger:
    """Evidence-ranked capability store backed by `runtime_cache.sqlite`."""

    def record(
        self,
        endpoint_id: str,
        model_key: str,
        model_fp: str,
        name: str,
        value: Any,
        *,
        source: str = "runtime_observed",
        confidence: float = 0.9,
        ttl_s: Optional[float] = None,
        now: Optional[float] = None,
    ) -> CapabilityFact:
        ts = time.time() if now is None else float(now)
        expires = (ts + ttl_s) if ttl_s is not None else None
        encoded = json.dumps(value, ensure_ascii=False)

        def _op(conn: sqlite3.Connection) -> None:
            conn.execute(
                "INSERT INTO capability_facts "
                "(endpoint_id, model_key, model_fp, name, value_json, source, confidence, observed_at, expires_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(endpoint_id, model_key, model_fp, name, source) DO UPDATE SET "
                "value_json=excluded.value_json, confidence=excluded.confidence, "
                "observed_at=excluded.observed_at, expires_at=excluded.expires_at",
                (endpoint_id, model_key, model_fp, name, encoded, source, float(confidence), ts, expires),
            )

        run_cache_tx(_op)
        return CapabilityFact(
            endpoint_id=endpoint_id,
            model_key=model_key,
            model_fp=model_fp,
            name=name,
            value=value,
            source=source,
            confidence=float(confidence),
            observed_at=ts,
            expires_at=expires,
        )

    def get(
        self,
        endpoint_id: str,
        model_key: str,
        model_fp: str,
        name: str,
        *,
        default: Any = None,
        now: Optional[float] = None,
    ) -> Any:
        fact = self.get_fact(endpoint_id, model_key, model_fp, name, now=now)
        return default if fact is None else fact.value

    def get_fact(
        self,
        endpoint_id: str,
        model_key: str,
        model_fp: str,
        name: str,
        *,
        now: Optional[float] = None,
    ) -> Optional[CapabilityFact]:
        ts = time.time() if now is None else float(now)

        def _op(conn: sqlite3.Connection) -> List[sqlite3.Row]:
            return conn.execute(
                "SELECT endpoint_id, model_key, model_fp, name, value_json, source, confidence, observed_at, expires_at "
                "FROM capability_facts "
                "WHERE endpoint_id=? AND model_key=? AND model_fp=? AND name=?",
                (endpoint_id, model_key, model_fp, name),
            ).fetchall()

        rows = run_cache_tx(_op)
        best: Optional[CapabilityFact] = None
        best_rank = (-1, -1.0)
        for row in rows:
            exp = row["expires_at"]
            if exp is not None and float(exp) <= ts:
                continue
            rank = (SOURCE_RANK.get(row["source"], 0), float(row["observed_at"]))
            if rank > best_rank:
                try:
                    val = json.loads(row["value_json"])
                except ValueError:
                    continue
                best_rank = rank
                best = CapabilityFact(
                    endpoint_id=row["endpoint_id"],
                    model_key=row["model_key"],
                    model_fp=row["model_fp"],
                    name=row["name"],
                    value=val,
                    source=row["source"],
                    confidence=float(row["confidence"]),
                    observed_at=float(row["observed_at"]),
                    expires_at=float(exp) if exp is not None else None,
                )
        return best

    def list_facts(
        self,
        endpoint_id: str,
        model_key: str,
        model_fp: str,
        *,
        now: Optional[float] = None,
    ) -> Dict[str, CapabilityFact]:
        ts = time.time() if now is None else float(now)

        def _op(conn: sqlite3.Connection) -> List[sqlite3.Row]:
            return conn.execute(
                "SELECT endpoint_id, model_key, model_fp, name, value_json, source, confidence, observed_at, expires_at "
                "FROM capability_facts WHERE endpoint_id=? AND model_key=? AND model_fp=?",
                (endpoint_id, model_key, model_fp),
            ).fetchall()

        rows = run_cache_tx(_op)
        by_name: Dict[str, Tuple[Tuple[int, float], CapabilityFact]] = {}
        for row in rows:
            exp = row["expires_at"]
            if exp is not None and float(exp) <= ts:
                continue
            rank = (SOURCE_RANK.get(row["source"], 0), float(row["observed_at"]))
            name = str(row["name"])
            if name not in by_name or rank > by_name[name][0]:
                try:
                    val = json.loads(row["value_json"])
                except ValueError:
                    continue
                by_name[name] = (
                    rank,
                    CapabilityFact(
                        endpoint_id=row["endpoint_id"],
                        model_key=row["model_key"],
                        model_fp=row["model_fp"],
                        name=name,
                        value=val,
                        source=row["source"],
                        confidence=float(row["confidence"]),
                        observed_at=float(row["observed_at"]),
                        expires_at=float(exp) if exp is not None else None,
                    ),
                )
        return {k: pair[1] for k, pair in by_name.items()}

    def record_ewma(
        self,
        endpoint_id: str,
        model_key: str,
        model_fp: str,
        name: str,
        sample: float,
        *,
        alpha: float = 0.3,
        now: Optional[float] = None,
    ) -> float:
        prev = self.get(endpoint_id, model_key, model_fp, name, default=None, now=now)
        if isinstance(prev, (int, float)) and prev > 0:
            updated = round((1.0 - alpha) * float(prev) + alpha * float(sample), 3)
        else:
            updated = round(float(sample), 3)
        self.record(endpoint_id, model_key, model_fp, name, updated, source="runtime_observed", now=now)
        return updated

    def record_stream_speed(
        self,
        endpoint_id: str,
        model_key: str,
        model_fp: str,
        *,
        prompt_tokens: int,
        completion_tokens: int,
        ttft_s: float,
        decode_s: float,
        now: Optional[float] = None,
    ) -> Dict[str, Optional[float]]:
        """Update prefill_tps and decode_tps EWMA separately; safe when aborted with 0 output tokens."""
        prefill_val: Optional[float] = None
        decode_val: Optional[float] = None
        if prompt_tokens > 0 and ttft_s > 0.01:
            prefill_val = self.record_ewma(
                endpoint_id, model_key, model_fp, "prefill_tps", prompt_tokens / ttft_s, now=now
            )
        if completion_tokens > 0 and decode_s > 0.01:
            decode_val = self.record_ewma(
                endpoint_id, model_key, model_fp, "decode_tps", completion_tokens / decode_s, now=now
            )
        return {"prefill_tps": prefill_val, "decode_tps": decode_val}


def map_reasoning_effort(
    desired: str,
    allowed: Sequence[str],
    *,
    priority: str = "P0",
) -> Optional[str]:
    """Map desired abstract think level onto an endpoint's allowed set.

    On exact ties in distance on THINK_SCALE:
    - Foreground (P0, P1) rounds UP (e.g. medium -> high when allowed=[low, high, xhigh])
    - Background (P2, P3) rounds DOWN (e.g. medium -> low when allowed=[low, high, xhigh])
    """
    norm_allowed: List[Tuple[int, str]] = []
    for raw in allowed:
        key = THINK_ALIAS.get(str(raw).strip().lower())
        if key in THINK_SCALE:
            norm_allowed.append((THINK_SCALE.index(key), str(raw).strip()))
    if not norm_allowed:
        return None
    target_key = THINK_ALIAS.get((desired or "").strip().lower(), "medium")
    target_idx = THINK_SCALE.index(target_key)
    prefer_higher = priority.upper() in ("P0", "P1")

    def sort_key(item: Tuple[int, str]) -> Tuple[int, int]:
        idx, _ = item
        dist = abs(idx - target_idx)
        tie = -idx if prefer_higher else idx
        return (dist, tie)

    norm_allowed.sort(key=sort_key)
    return norm_allowed[0][1]

