"""Managed local auto-connection table contract (B9), per-key tombstones (C3),
and legacy Ask Brain upgrade migration (§3).

Invariants:
- NEVER writes "@auto" into `ai_connections.model` — always writes concrete UI-valid values
  (`card="custom"`, `kind="openai"`, concrete loopback URL, real loaded model ID, `origin=""`).
- Ownership stored in `ai_meta["local_ai.auto_connections"]` with `managed_hash`; any user edit
  transfers ownership permanently to the user.
- Each tombstone uses its own atomic `ai_meta` key `local_ai.tomb.<sha256[:16]>` (C3).
- Reordering inside a slot NEVER creates a tombstone; it sets `local_ai.slot_owner.<slot> = "user"`.
- Removing a managed connection from a slot writes BOTH a binding tombstone AND `slot_owner.<slot> = "user"`.
"""
from __future__ import annotations

import hashlib
import json
import time
from typing import Any, Dict, List, Optional, Sequence
from urllib.parse import urlsplit

from app.local_ai.observability import record_event
from app.local_ai.state_store import delete_meta, get_meta, list_meta, set_meta, update_meta_atomic

MODEL_STABLE_SECONDS = 600.0  # 10 minutes before auto-updating a drifted model name (B9)


def normalize_endpoint_key(base_url: str, engine_kind: str) -> str:
    parsed = urlsplit((base_url or "").strip())
    host = (parsed.hostname or "").lower()
    if host == "localhost":
        host = "127.0.0.1"
    scheme = parsed.scheme or "http"
    port = parsed.port or (443 if scheme == "https" else 80)
    return f"{scheme}://{host}:{port}|{(engine_kind or '').lower()}"


def _tomb_key(scope: str, identifier: str) -> str:
    digest = hashlib.sha256(f"{scope}:{identifier}".encode("utf-8")).hexdigest()[:16]
    return f"tomb.{digest}"


def write_endpoint_tombstone(
    base_url: str,
    engine_kind: str,
    *,
    reason: str = "user_deleted",
    use_db_in_tests: bool = False,
) -> str:
    """Write an isolated atomic tombstone key for an endpoint (C3). Never tombstones dynamic high ports."""
    parsed = urlsplit((base_url or "").strip())
    if parsed.port and int(parsed.port) >= 49152 and engine_kind == "managed_runner":
        return ""
    ekey = normalize_endpoint_key(base_url, engine_kind)
    tkey = _tomb_key("endpoint", ekey)
    set_meta(
        tkey,
        {"scope": "endpoint", "endpoint_key": ekey, "reason": reason, "at": time.time()},
        use_db_in_tests=use_db_in_tests,
    )
    record_event("tombstone_written", f"寫入端點墓碑（{reason}）", endpoint_key=ekey)
    return tkey


def is_endpoint_tombstoned(base_url: str, engine_kind: str, *, use_db_in_tests: bool = False) -> bool:
    ekey = normalize_endpoint_key(base_url, engine_kind)
    tkey = _tomb_key("endpoint", ekey)
    return get_meta(tkey, None, use_db_in_tests=use_db_in_tests) is not None


def write_binding_tombstone(
    slot: str,
    base_url: str,
    engine_kind: str,
    *,
    use_db_in_tests: bool = False,
) -> str:
    ekey = normalize_endpoint_key(base_url, engine_kind)
    tkey = _tomb_key("binding", f"{slot}|{ekey}")
    set_meta(
        tkey,
        {"scope": "binding", "slot": slot, "endpoint_key": ekey, "at": time.time()},
        use_db_in_tests=use_db_in_tests,
    )
    set_meta(f"slot_owner.{slot}", "user", use_db_in_tests=use_db_in_tests)
    return tkey


def is_binding_tombstoned(
    slot: str,
    base_url: str,
    engine_kind: str,
    *,
    use_db_in_tests: bool = False,
) -> bool:
    ekey = normalize_endpoint_key(base_url, engine_kind)
    tkey = _tomb_key("binding", f"{slot}|{ekey}")
    return get_meta(tkey, None, use_db_in_tests=use_db_in_tests) is not None


def clear_tombstone(tomb_key: str, *, use_db_in_tests: bool = False) -> None:
    delete_meta(tomb_key, use_db_in_tests=use_db_in_tests)


def list_tombstones(*, use_db_in_tests: bool = False) -> Dict[str, Any]:
    return list_meta("tomb.", use_db_in_tests=use_db_in_tests)


def compute_managed_hash(label: str, base_url: str, model: str, enabled: bool) -> str:
    raw = json.dumps(
        {"label": label, "base_url": base_url.rstrip("/"), "model": model, "enabled": bool(enabled)},
        sort_keys=True,
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:20]


def register_managed_connection(
    connection_id: int,
    *,
    base_url: str,
    engine_kind: str,
    label: str,
    model: str,
    enabled: bool = True,
    use_db_in_tests: bool = False,
) -> None:
    ekey = normalize_endpoint_key(base_url, engine_kind)
    mhash = compute_managed_hash(label, base_url, model, enabled)

    def _upd(cur: Any) -> Dict[str, Any]:
        out = dict(cur) if isinstance(cur, dict) else {}
        out[str(int(connection_id))] = {
            "endpoint_key": ekey,
            "base_url": base_url.rstrip("/"),
            "engine_kind": engine_kind,
            "managed_hash": mhash,
            "model_seen_since": time.time(),
        }
        return out

    update_meta_atomic("auto_connections", _upd, default={}, use_db_in_tests=use_db_in_tests)


def get_managed_entry(connection_id: int, *, use_db_in_tests: bool = False) -> Optional[Dict[str, Any]]:
    mapping = get_meta("auto_connections", {}, use_db_in_tests=use_db_in_tests) or {}
    entry = mapping.get(str(int(connection_id)))
    return dict(entry) if isinstance(entry, dict) else None


def on_connection_deleted(connection_id: int, *, use_db_in_tests: bool = False) -> None:
    """Hook called when `ai_connections.delete(connection_id)` executes (C3)."""
    entry = get_managed_entry(connection_id, use_db_in_tests=use_db_in_tests)
    if not entry:
        return
    write_endpoint_tombstone(
        entry.get("base_url", ""),
        entry.get("engine_kind", ""),
        reason="user_deleted",
        use_db_in_tests=use_db_in_tests,
    )

    def _drop(cur: Any) -> Dict[str, Any]:
        out = dict(cur) if isinstance(cur, dict) else {}
        out.pop(str(int(connection_id)), None)
        return out

    update_meta_atomic("auto_connections", _drop, default={}, use_db_in_tests=use_db_in_tests)


def on_connection_updated(
    connection_id: int,
    *,
    new_label: str,
    new_base_url: str,
    new_model: str,
    new_enabled: bool,
    use_db_in_tests: bool = False,
) -> None:
    """Hook called on `ai_connections.update`: transfer ownership on user edit; tombstone if endpoint changed (C3)."""
    entry = get_managed_entry(connection_id, use_db_in_tests=use_db_in_tests)
    if not entry:
        return
    new_hash = compute_managed_hash(new_label, new_base_url, new_model, new_enabled)
    if new_hash == entry.get("managed_hash"):
        return  # unchanged managed write

    # If user pointed the managed row to a DIFFERENT endpoint, tombstone the original endpoint (C3)
    old_ekey = entry.get("endpoint_key", "")
    new_ekey = normalize_endpoint_key(new_base_url, entry.get("engine_kind", ""))
    if old_ekey and new_ekey != old_ekey:
        write_endpoint_tombstone(
            entry.get("base_url", ""),
            entry.get("engine_kind", ""),
            reason="user_repointed",
            use_db_in_tests=use_db_in_tests,
        )

    # Disabling a managed row acts as its own tombstone; editing transfers ownership to user
    def _drop(cur: Any) -> Dict[str, Any]:
        out = dict(cur) if isinstance(cur, dict) else {}
        out.pop(str(int(connection_id)), None)
        return out

    update_meta_atomic("auto_connections", _drop, default={}, use_db_in_tests=use_db_in_tests)


def on_slots_updated(
    before_slots: Dict[str, List[Dict[str, Any]]],
    after_slots: Dict[str, List[Dict[str, Any]]],
    *,
    use_db_in_tests: bool = False,
) -> None:
    """Hook called on `ai_connections.set_slots` (B9 + C3).

    - Reordering inside a slot: sets `slot_owner.<slot> = "user"`, writes NO tombstone.
    - Removing a managed connection from a slot: writes binding tombstone AND `slot_owner.<slot> = "user"`.
    """
    managed = get_meta("auto_connections", {}, use_db_in_tests=use_db_in_tests) or {}
    for slot, after_list in after_slots.items():
        before_list = before_slots.get(slot, [])
        if before_list == after_list:
            continue
        set_meta(f"slot_owner.{slot}", "user", use_db_in_tests=use_db_in_tests)
        before_ids = {int(e["connection_id"]) for e in before_list if "connection_id" in e}
        after_ids = {int(e["connection_id"]) for e in after_list if "connection_id" in e}
        removed = before_ids - after_ids
        for cid in removed:
            entry = managed.get(str(cid))
            if isinstance(entry, dict):
                write_binding_tombstone(
                    slot,
                    entry.get("base_url", ""),
                    entry.get("engine_kind", ""),
                    use_db_in_tests=use_db_in_tests,
                )


def can_auto_fill_slot(
    slot: str,
    current_entries: Sequence[Dict[str, Any]],
    *,
    base_url: str,
    engine_kind: str,
    use_db_in_tests: bool = False,
) -> bool:
    """Only auto-fill completely empty slots that are not user-owned or binding-tombstoned (B9)."""
    if current_entries:
        return False
    if get_meta(f"slot_owner.{slot}", None, use_db_in_tests=use_db_in_tests) == "user":
        return False
    if is_binding_tombstoned(slot, base_url, engine_kind, use_db_in_tests=use_db_in_tests):
        return False
    return True


def should_update_managed_model(
    entry: Dict[str, Any],
    *,
    current_label: str,
    current_base_url: str,
    current_model: str,
    current_enabled: bool,
    new_model: str,
    now: Optional[float] = None,
) -> bool:
    """Allow updating a managed row's model ONLY if user never edited it AND new model stable >= 10 min (B9)."""
    if not new_model or new_model == current_model or new_model == "@auto":
        return False
    cur_hash = compute_managed_hash(current_label, current_base_url, current_model, current_enabled)
    if cur_hash != entry.get("managed_hash"):
        return False
    ts = time.time() if now is None else float(now)
    seen_since = float(entry.get("pending_model_since") or 0.0)
    if entry.get("pending_model") != new_model or seen_since <= 0:
        return False
    return (ts - seen_since) >= MODEL_STABLE_SECONDS


def migrate_legacy_brain_if_eligible(
    *,
    ollama_base_url: str,
    ollama_local_models: Sequence[str],
    legacy_brain_model: str = "qwen3:8b",
    use_db_in_tests: bool = False,
) -> Optional[Dict[str, Any]]:
    """§3 Upgrade migration: if brain slot is empty and local Ollama actually has `legacy_brain_model`,
    return concrete managed connection params to mirror legacy Ask Brain (never puts cloud first).
    """
    if get_meta("migrated_at", None, use_db_in_tests=use_db_in_tests) is not None:
        return None
    set_meta("migrated_at", time.time(), use_db_in_tests=use_db_in_tests)
    if not ollama_base_url or not legacy_brain_model:
        return None
    if legacy_brain_model not in set(ollama_local_models):
        return None
    if is_endpoint_tombstoned(ollama_base_url, "ollama", use_db_in_tests=use_db_in_tests):
        return None
    return {
        "card": "ollama",
        "kind": "ollama",
        "label": f"（自動）Ollama @ {urlsplit(ollama_base_url).port or 11434}",
        "base_url": ollama_base_url.rstrip("/"),
        "model": legacy_brain_model,
        "origin": "",
    }
