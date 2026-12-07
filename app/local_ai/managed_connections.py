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

import asyncio
import hashlib
import json
import logging
import time
from contextlib import closing
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit

from app.local_ai.observability import record_event, set_role_light
from app.local_ai.state_store import delete_meta, get_meta, list_meta, set_meta, update_meta_atomic

logger = logging.getLogger("omnikeep.local_ai.managed")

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


_ENGINE_DISPLAY_NAMES = {
    "llamacpp": "llama.cpp",
    "lmstudio": "LM Studio",
    "vllm": "vLLM",
    "sglang": "SGLang",
    "ollama": "Ollama",
    "koboldcpp": "KoboldCpp",
}
_ENGINE_PRIORITY = {
    "llamacpp": 0,
    "lmstudio": 1,
    "vllm": 2,
    "sglang": 3,
    "koboldcpp": 4,
    "ollama": 5,
}


def prune_orphan_slots() -> int:
    """Remove `ai_slots` rows pointing to deleted `ai_connections` and renumber positions cleanly."""
    from app import ai_connections
    from app.database import get_db_connection

    removed = 0
    with closing(get_db_connection()) as db, db:
        orphans = db.execute(
            "SELECT slot, connection_id FROM ai_slots "
            "WHERE connection_id NOT IN (SELECT id FROM ai_connections)"
        ).fetchall()
        if not orphans:
            return 0
        removed = db.execute(
            "DELETE FROM ai_slots WHERE connection_id NOT IN (SELECT id FROM ai_connections)"
        ).rowcount
        affected_slots = sorted({str(r["slot"]) for r in orphans})
        for slot in affected_slots:
            rows = db.execute(
                "SELECT connection_id, model FROM ai_slots WHERE slot = ? ORDER BY position",
                (slot,),
            ).fetchall()
            db.execute("DELETE FROM ai_slots WHERE slot = ?", (slot,))
            for pos, row in enumerate(rows):
                db.execute(
                    "INSERT INTO ai_slots (slot, position, connection_id, model) VALUES (?, ?, ?, ?)",
                    (slot, pos, int(row["connection_id"]), str(row["model"] or "")),
                )
    if removed:
        ai_connections._changed()
        record_event("orphan_slots_pruned", f"清理 {removed} 筆已刪除連線的孤兒槽位", removed=removed)
    return int(removed)


def _normalize_api_base_url(raw_base: str, engine_kind: str) -> str:
    """Normalize discovered endpoint URL to canonical API base without duplicate `/v1/v1`."""
    clean = (raw_base or "").strip().rstrip("/")
    while clean.lower().endswith("/v1"):
        clean = clean[:-3].rstrip("/")
    if not clean:
        return ""
    if (engine_kind or "").strip().lower() == "ollama":
        return clean
    return f"{clean}/v1"


def _same_loopback_endpoint(url_a: str, url_b: str) -> bool:
    from app.local_ai.discovery import parse_loopback_base_url

    pa = parse_loopback_base_url(url_a)
    pb = parse_loopback_base_url(url_b)
    return pa is not None and pa == pb


def _pick_best_local_chat_endpoint(
    endpoints: Sequence[Any],
    *,
    use_db_in_tests: bool = False,
) -> Optional[Tuple[Any, Any]]:
    """Select the highest-priority local chat `(endpoint, model)` not blocked by an endpoint tombstone."""
    ranked: List[Tuple[int, Any, Any]] = []
    for ep in endpoints:
        eng = str(getattr(ep, "engine_kind", "") or "").lower()
        if eng not in _ENGINE_PRIORITY:
            continue
        base_url = str(getattr(ep, "base_url", "") or "").rstrip("/")
        if not base_url:
            continue
        if is_endpoint_tombstoned(base_url, eng, use_db_in_tests=use_db_in_tests):
            continue
        api_base = _normalize_api_base_url(base_url, eng)
        if is_endpoint_tombstoned(api_base, eng, use_db_in_tests=use_db_in_tests):
            continue
        chat_models = [
            m for m in (getattr(ep, "models", None) or [])
            if getattr(m, "role", "") == "chat"
            and getattr(m, "locality", "") == "local"
            and str(getattr(m, "model_id", "") or "").strip()
        ]
        if not chat_models:
            continue
        # Prefer currently loaded models over unloaded ones
        chat_models.sort(key=lambda m: (0 if getattr(m, "loaded", False) else 1, str(m.model_id)))
        ranked.append((_ENGINE_PRIORITY[eng], ep, chat_models[0]))
    if not ranked:
        return None
    ranked.sort(key=lambda item: item[0])
    _, best_ep, best_model = ranked[0]
    return best_ep, best_model


def _write_slot_entries_internal(slot: str, entries: Sequence[Tuple[int, str]]) -> None:
    """Write `ai_slots` without marking `slot_owner.<slot> = 'user'` (system auto-binding)."""
    from app import ai_connections
    from app.database import get_db_connection

    with closing(get_db_connection()) as db, db:
        db.execute("DELETE FROM ai_slots WHERE slot = ?", (slot,))
        for pos, (cid, model_override) in enumerate(entries):
            db.execute(
                "INSERT INTO ai_slots (slot, position, connection_id, model) VALUES (?, ?, ?, ?)",
                (slot, pos, int(cid), str(model_override or "")),
            )
    ai_connections._changed()
    if slot == "brain":
        ai_connections.push_brain_settings()


def sync_discovered_endpoints(
    endpoints: Sequence[Any],
    *,
    use_db_in_tests: bool = False,
) -> Dict[str, Any]:
    """Synchronize discovered local engines into `ai_connections`, `ai_slots`, and capability metadata.

    Invariants preserved:
    - Always prunes orphan `ai_slots` rows first.
    - Concrete UI-valid rows only (`card="custom"`, `kind="openai"`, real model ID, never `@auto`).
    - Respects endpoint tombstones, binding tombstones, and `slot_owner.<slot> == "user"`.
    - Repairs stale local Ollama bindings (e.g., `qwen3:8b` removed from Ollama) in `brain`/`analysis`/`radar`
      without touching `embeddings`.
    """
    from app import ai_connections
    from app.local_ai.capabilities import CapabilityLedger, compute_model_fp
    from app.local_ai.discovery import parse_loopback_base_url

    orphans_pruned = prune_orphan_slots()
    ledger = CapabilityLedger()

    # Collect local Ollama inventory & record discovered capability facts
    ollama_local_models: Dict[Tuple[str, int], set[str]] = {}
    for ep in endpoints:
        eng = str(getattr(ep, "engine_kind", "") or "").lower()
        base_url = str(getattr(ep, "base_url", "") or "").rstrip("/")
        parsed_lp = parse_loopback_base_url(base_url)
        t_flag = (getattr(ep, "safe_flags", None) or {}).get("t") or (getattr(ep, "safe_flags", None) or {}).get("threads")
        if eng == "llamacpp" and isinstance(t_flag, int) and t_flag > 0:
            set_meta("primary_tenant_cpu_threads", t_flag, use_db_in_tests=use_db_in_tests)
        if eng == "ollama" and parsed_lp is not None:
            ollama_local_models[parsed_lp] = {
                str(m.model_id)
                for m in (getattr(ep, "models", None) or [])
                if getattr(m, "locality", "") == "local" and str(getattr(m, "model_id", "") or "").strip()
            }
        ekey = normalize_endpoint_key(base_url, eng)
        for m in (getattr(ep, "models", None) or []):
            mid = str(getattr(m, "model_id", "") or "").strip()
            if not mid:
                continue
            fp = compute_model_fp(
                engine_kind=eng,
                engine_build=str(getattr(ep, "build_info", "") or ""),
                model_id=mid,
                digest_or_size=str(getattr(m, "digest", "") or ""),
                has_mmproj=bool(getattr(m, "vision", False)),
                n_ctx_slot=int(getattr(m, "ctx_tokens", 0) or 0),
            )
            if getattr(m, "ctx_tokens", None):
                ledger.record(ekey, mid, fp, "ctx_tokens", int(m.ctx_tokens), source="probe", confidence=0.95)
            if getattr(m, "vision", None) is not None:
                ledger.record(ekey, mid, fp, "vision", bool(m.vision), source="probe", confidence=0.95)

    picked = _pick_best_local_chat_endpoint(endpoints, use_db_in_tests=use_db_in_tests)
    if picked is None:
        return {
            "orphans_pruned": orphans_pruned,
            "connection_id": None,
            "bound_slots": [],
            "created": False,
        }

    best_ep, best_model = picked
    eng = str(best_ep.engine_kind).lower()
    raw_base = str(best_ep.base_url).rstrip("/")
    api_base = _normalize_api_base_url(raw_base, eng)
    model_id = str(best_model.model_id).strip()
    port = int(getattr(best_ep, "port", 0) or urlsplit(raw_base).port or 8090)
    disp = _ENGINE_DISPLAY_NAMES.get(eng, eng)
    label = f"（自動）{disp} @ {port}"

    conns = ai_connections.list_connections()
    existing_conn = next((c for c in conns if _same_loopback_endpoint(c.base_url, api_base)), None)
    created = False

    if existing_conn is None:
        caps: Dict[str, Any] = {"json_mode": True}
        if best_model.vision is not None:
            caps["vision"] = bool(best_model.vision)
        if best_model.ctx_tokens:
            caps["context"] = int(best_model.ctx_tokens)
        payload: Dict[str, Any] = {
            "card": "ollama" if eng == "ollama" else "custom",
            "label": label,
            "base_url": api_base,
            "model": model_id,
            "caps": caps,
            "min_interval": 0.1,
            "max_concurrency": max(1, int(getattr(best_ep, "total_slots", 1) or 1)),
            "enabled": True,
        }
        created_conn = ai_connections.create(payload)
        conn_id = created_conn.id
        register_managed_connection(
            conn_id,
            base_url=api_base,
            engine_kind=eng,
            label=created_conn.label,
            model=created_conn.model,
            enabled=created_conn.enabled,
            use_db_in_tests=use_db_in_tests,
        )
        created = True
        record_event(
            "local_connection_created",
            f"自動註冊本機模型連線：{created_conn.label}（{created_conn.model}）",
            connection_id=conn_id,
            base_url=api_base,
            model=model_id,
        )
    else:
        conn_id = existing_conn.id
        # If this is already a managed connection, self-heal malformed `/v1/v1` base_url or drift without tombstoning
        entry = get_managed_entry(conn_id, use_db_in_tests=use_db_in_tests)
        if entry:
            cur_hash = compute_managed_hash(
                existing_conn.label, existing_conn.base_url, existing_conn.model, existing_conn.enabled
            )
            if cur_hash == entry.get("managed_hash") and existing_conn.base_url.rstrip("/") != api_base:
                from app.database import get_db_connection

                with closing(get_db_connection()) as db, db:
                    db.execute("UPDATE ai_connections SET base_url = ? WHERE id = ?", (api_base, int(conn_id)))
                ai_connections._changed(existing_conn.status_key)
                ai_connections.push_brain_settings()
                register_managed_connection(
                    conn_id,
                    base_url=api_base,
                    engine_kind=eng,
                    label=existing_conn.label,
                    model=existing_conn.model,
                    enabled=existing_conn.enabled,
                    use_db_in_tests=use_db_in_tests,
                )
                record_event(
                    "local_connection_url_repaired",
                    f"自動修復受管本機連線 #{conn_id} 路徑為 {api_base}",
                    connection_id=conn_id,
                    base_url=api_base,
                )
                existing_conn = ai_connections.get_connection(conn_id) or existing_conn
                entry = get_managed_entry(conn_id, use_db_in_tests=use_db_in_tests) or entry
            if should_update_managed_model(
                entry,
                current_label=existing_conn.label,
                current_base_url=existing_conn.base_url,
                current_model=existing_conn.model,
                current_enabled=existing_conn.enabled,
                new_model=model_id,
            ):
                updated = ai_connections.update(conn_id, {"model": model_id})
                register_managed_connection(
                    conn_id,
                    base_url=updated.base_url,
                    engine_kind=eng,
                    label=updated.label,
                    model=updated.model,
                    enabled=updated.enabled,
                    use_db_in_tests=use_db_in_tests,
                )

    # Refresh connections/slots after potential insert
    by_id = {c.id: c for c in ai_connections.list_connections()}
    current_slots = ai_connections.slots()

    def _is_stale_ollama_entry(cid: int, slot_model: str) -> bool:
        c = by_id.get(cid)
        if c is None or c.kind != "ollama":
            return False
        lp = parse_loopback_base_url(c.base_url)
        if lp is None or lp not in ollama_local_models:
            return False
        wanted_model = (slot_model or c.model or "").strip()
        return bool(wanted_model) and wanted_model not in ollama_local_models[lp]

    def _is_healthy_local_chat_entry(cid: int, slot_model: str) -> bool:
        c = by_id.get(cid)
        if c is None or not c.enabled:
            return False
        if parse_loopback_base_url(c.base_url) is None:
            return False
        if _is_stale_ollama_entry(cid, slot_model):
            return False
        return True

    bound_slots: List[str] = []
    for slot in ("analysis", "brain", "radar"):
        if is_binding_tombstoned(slot, api_base, eng, use_db_in_tests=use_db_in_tests):
            continue
        if is_binding_tombstoned(slot, raw_base, eng, use_db_in_tests=use_db_in_tests):
            continue
        entries = current_slots.get(slot, [])
        if any(int(e["connection_id"]) == conn_id for e in entries):
            continue
        if get_meta(f"slot_owner.{slot}", None, use_db_in_tests=use_db_in_tests) == "user":
            continue
        has_healthy_local = any(
            _is_healthy_local_chat_entry(int(e["connection_id"]), str(e.get("model") or ""))
            for e in entries
        )
        if not entries or not has_healthy_local:
            kept: List[Tuple[int, str]] = [(conn_id, "")]
            for e in entries:
                ecid = int(e["connection_id"])
                emod = str(e.get("model") or "")
                # Drop dead Ollama chat bindings (e.g. removed qwen3:8b) in brain slot when replacing
                if slot == "brain" and _is_stale_ollama_entry(ecid, emod):
                    continue
                kept.append((ecid, emod))
            _write_slot_entries_internal(slot, kept)
            bound_slots.append(slot)

    if bound_slots:
        record_event(
            "local_endpoint_bound",
            f"自動將本機連線 #{conn_id}（{model_id}）掛入槽位：{', '.join(bound_slots)}",
            connection_id=conn_id,
            slots=bound_slots,
        )
    set_role_light("local_chat", "green", f"本機主模型就緒：{model_id} @ :{port}")
    return {
        "orphans_pruned": orphans_pruned,
        "connection_id": conn_id,
        "model": model_id,
        "base_url": api_base,
        "bound_slots": bound_slots,
        "created": created,
    }


async def bootstrap_local_runtime(*, trigger: str = "startup") -> Dict[str, Any]:
    """Run zero-side-effect loopback discovery and synchronize managed local connections/slots."""
    from app.config import settings
    from app.local_ai.config import runtime_config
    from app.local_ai.discovery import SafeProbeTransport, collect_candidates, inspect_local_processes, probe_endpoint

    cfg = runtime_config()
    if not cfg.enabled or cfg.testing or not cfg.discovery_enabled:
        return {"ok": True, "skipped": True, "discovered": [], "sync": None}

    procs = await asyncio.to_thread(inspect_local_processes)
    candidates = collect_candidates(self_ports=(settings.PORT,), processes=procs)
    transport = SafeProbeTransport()
    discovered_objs: List[Any] = []
    discovered_summary: List[Dict[str, Any]] = []
    for host, port in candidates:
        ep = await probe_endpoint(host, port, transport, processes=procs)
        if ep is None or ep.engine_kind in ("non_llm", "self", "omnikeep_sibling"):
            continue
        discovered_objs.append(ep)
        discovered_summary.append({
            "base_url": ep.base_url,
            "engine_kind": ep.engine_kind,
            "confidence": ep.confidence,
            "topology": ep.topology,
            "is_sleeping": ep.is_sleeping,
            "total_slots": ep.total_slots,
            "models": [
                {
                    "id": m.model_id,
                    "role": m.role,
                    "locality": m.locality,
                    "loaded": m.loaded,
                    "vision": m.vision,
                    "ctx_tokens": m.ctx_tokens,
                }
                for m in ep.models
            ],
        })

    sync_res = await asyncio.to_thread(sync_discovered_endpoints, discovered_objs)
    logger.info(
        "[Local AI] Bootstrap (%s): discovered=%d, connection_id=%s, bound_slots=%s, orphans_pruned=%d",
        trigger,
        len(discovered_objs),
        sync_res.get("connection_id"),
        sync_res.get("bound_slots"),
        sync_res.get("orphans_pruned", 0),
    )
    return {"ok": True, "discovered": discovered_summary, "sync": sync_res}
