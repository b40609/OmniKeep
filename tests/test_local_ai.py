"""Comprehensive contract tests for OmniKeep Local AI Runtime (LAR) & Hybrid 3D Router.

Covers all Stage 2 review invariants: B1-B11, R1-R4, C1-C4, K1-K8, and AC1-AC4.
Runs 100% deterministically under OMNIKEEP_TESTING=1 with zero real sockets or subprocesses.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Dict, List, Optional

import numpy as np
import pytest
from fastapi.testclient import TestClient

import app.brain as brain
from app import ai_connections, database, vector
from app.config import settings
from app.local_ai.canary import (
    CANARY_SENTENCES,
    is_writes_frozen,
    set_writes_frozen,
    verify_or_bootstrap_canary,
)
from app.local_ai.capabilities import (
    CapabilityLedger,
    compute_model_fp,
    map_reasoning_effort,
)
from app.local_ai.config import (
    INSTANCE_HEADER,
    INSTANCE_NONCE,
    ProbeDisabledInTests,
    RuntimeConfig,
)
from app.local_ai.discovery import (
    ProbeResponse,
    ProcessInfo,
    SafeProbeTransport,
    classify_model_locality,
    collect_candidates,
    is_managed_runner,
    probe_endpoint,
)
from app.local_ai.managed_connections import (
    can_auto_fill_slot,
    is_binding_tombstoned,
    is_endpoint_tombstoned,
    list_tombstones,
    migrate_legacy_brain_if_eligible,
    register_managed_connection,
)
from app.local_ai.negotiator import (
    NegotiatorError,
    SendResult,
    classify_error,
    send_with_self_heal,
)
from app.local_ai.observability import reset_observability
from app.local_ai.privacy import (
    PrivacyDecision,
    build_cloud_safe_fields,
    can_brain_use_cloud,
    classify_privacy,
    classify_url_before_fetch,
    is_session_tainted,
    is_strict_global_ip,
    mark_session_tainted,
    sanitize_cloud_url,
    telegram_session_id,
)
from app.local_ai.quota import QuotaLedger
from app.local_ai.resources import (
    ResourceArbiter,
    can_run_cpu_embed_batch,
    compute_guest_cpu_threads,
    compute_guest_vram_budget,
    fake_hardware_snapshot,
    ollama_embed_options,
)
from app.local_ai.router import (
    CandidateMember,
    effective_cloud_tier,
    evaluate_floor_for_mode,
    meets_frontier_threshold,
    plan_route,
    record_cloud_ttft_sample,
    static_cloud_tier,
)
from app.local_ai.slot_gate import (
    CrossProcessSlotGate,
    LeaseHeartbeater,
    interpret_slots_busy,
)
from app.local_ai.state_store import get_meta, reset_memory_state, set_meta
from app.local_ai.stt_worker import select_cpu_stt_backend
from app.main import app
from app.parsers import screen


@pytest.fixture(autouse=True)
def _clean_local_ai_state():
    reset_memory_state()
    reset_observability()
    yield
    reset_memory_state()
    reset_observability()


# ── 1. Isolation, zero schema change, settings cleanliness & K2 mode matrix ──


@pytest.mark.asyncio
async def test_testing_mode_blocks_real_loopback_probe():
    transport = SafeProbeTransport()
    with pytest.raises(ProbeDisabledInTests):
        await transport.get("127.0.0.1", 8090, "/health")


def test_zero_schema_change_instance_header_and_no_settings_leak():
    database.init_db()
    vector.init_vector_db()
    with closing(database.get_db_connection()) as db:
        tables = {
            row["name"]: row["sql"]
            for row in db.execute(
                "SELECT name, sql FROM sqlite_master WHERE type='table' AND name IN "
                "('items','ai_connections','ai_slots','ai_meta','app_settings','item_embeddings')"
            ).fetchall()
        }
    before_hash = hashlib.sha256(json.dumps(tables, sort_keys=True).encode("utf-8")).hexdigest()

    # Exercise durable local_ai.* meta writes inside existing ai_meta table
    set_meta("discovery_mode", "auto", use_db_in_tests=True)
    set_meta("tomb.deadbeef", {"scope": "endpoint"}, use_db_in_tests=True)

    with closing(database.get_db_connection()) as db:
        tables_after = {
            row["name"]: row["sql"]
            for row in db.execute(
                "SELECT name, sql FROM sqlite_master WHERE type='table' AND name IN "
                "('items','ai_connections','ai_slots','ai_meta','app_settings','item_embeddings')"
            ).fetchall()
        }
    after_hash = hashlib.sha256(json.dumps(tables_after, sort_keys=True).encode("utf-8")).hexdigest()
    assert before_hash == after_hash

    headers = {"Authorization": f"Bearer {settings.API_KEY}"}
    with TestClient(app) as client:
        r_health = client.get("/health")
        assert r_health.headers.get(INSTANCE_HEADER) == INSTANCE_NONCE

        r_settings = client.get("/api/settings", headers=headers)
        assert r_settings.status_code == 200
        all_keys = [
            field["key"]
            for group in r_settings.json().get("groups", [])
            for field in group.get("fields", [])
        ]
        assert not any(k.startswith("local_ai.") for k in all_keys)

        # 2026-12-10 退役：/api/local-ai/* 無呼叫者，路由已移除
        r_status = client.get("/api/local-ai/status", headers=headers)
        assert r_status.status_code == 404


def test_k2_mode_privacy_floor_matrix():
    priv = PrivacyDecision("PRIVATE", "Ask Brain", "floor_brain")
    pub = PrivacyDecision("PUBLIC_ELIGIBLE", "ok", "public_eligible")

    cfg_on = RuntimeConfig.from_env({"OMNIKEEP_LOCAL_AI": "on", "OMNIKEEP_TESTING": "1"})
    cfg_shadow = RuntimeConfig.from_env({"OMNIKEEP_LOCAL_AI": "shadow", "OMNIKEEP_TESTING": "1"})
    cfg_off = RuntimeConfig.from_env({"OMNIKEEP_LOCAL_AI": "off", "OMNIKEEP_TESTING": "1"})

    # on & shadow BOTH enforce privacy floor and refuse silent cloud fallback without local model
    for cfg in (cfg_on, cfg_shadow):
        d_no_local = evaluate_floor_for_mode(cfg, privacy=priv, has_local_model=False)
        assert d_no_local.enforce_floor is True
        assert d_no_local.require_local_error is not None
        assert "需要本機模型" in d_no_local.require_local_error

        d_has_local = evaluate_floor_for_mode(cfg, privacy=priv, has_local_model=True)
        assert d_has_local.enforce_floor is True
        assert d_has_local.require_local_error is None

        d_pub = evaluate_floor_for_mode(cfg, privacy=pub, has_local_model=False)
        assert d_pub.require_local_error is None

    # off is explicitly unprotected legacy fallback
    d_off = evaluate_floor_for_mode(cfg_off, privacy=priv, has_local_model=False)
    assert d_off.enforce_floor is False
    assert d_off.unprotected_legacy is True


# ── 2. AC1-AC4 discovery, B3 managed_runner, B2/K1 model-level locality ──────


class _FakeTransport:
    def __init__(self, routes: Dict[tuple[int, str], ProbeResponse], default_resp: Optional[ProbeResponse] = None):
        self.routes = routes
        self.default_resp = default_resp
        self.calls: List[tuple[str, int, str]] = []

    async def get(self, host: str, port: int, path: str) -> Optional[ProbeResponse]:
        self.calls.append((host, port, path))
        if (port, path) in self.routes:
            return self.routes[(port, path)]
        if path.startswith("/__omnikeep_probe_") and (port, "__decoy__") in self.routes:
            return self.routes[(port, "__decoy__")]
        return self.default_resp


@pytest.mark.asyncio
async def test_discovery_zero_false_positives_and_never_calls_slots():
    routes = {
        # Port 3000: Vite SPA catch-all returning 200 HTML for everything
        (3000, "__decoy__"): ProbeResponse(200, {"content-type": "text/html"}, b"<!doctype html><html></html>"),
        (3000, "/v1/models"): ProbeResponse(200, {"content-type": "text/html"}, b"<!doctype html><html></html>"),
        # Port 5173: Vite dev proxy forwarding OmniKeep's own nonce header
        (5173, "__decoy__"): ProbeResponse(404, {"content-type": "application/json"}, b'{"detail":"Not Found"}'),
        (5173, "/v1/models"): ProbeResponse(404, {INSTANCE_HEADER.lower(): INSTANCE_NONCE}, b'{"detail":"Not Found"}'),
        # Port 7000: Redirecting web app (302)
        (7000, "__decoy__"): ProbeResponse(302, {"location": "/login"}, b""),
        # Port 8088: Random 404 JSON API
        (8088, "__decoy__"): ProbeResponse(404, {"content-type": "application/json"}, b'{"error":"not found"}'),
        (8088, "/v1/models"): ProbeResponse(404, {"content-type": "application/json"}, b'{"error":"not found"}'),
        # Port 8090: Real llama.cpp server
        (8090, "__decoy__"): ProbeResponse(404, {"content-type": "application/json"}, b'{"error":"not found"}'),
        (8090, "/v1/models"): ProbeResponse(
            200,
            {"content-type": "application/json"},
            json.dumps({"object": "list", "data": [{"id": "Qwen4-35B", "object": "model", "owned_by": "llamacpp"}]}).encode(),
        ),
        (8090, "/props"): ProbeResponse(
            200,
            {"content-type": "application/json"},
            json.dumps({
                "total_slots": 1,
                "is_sleeping": False,
                "build_info": "b13007",
                "modalities": {"vision": True},
                "default_generation_settings": {"n_ctx": 32768},
            }).encode(),
        ),
        (8090, "/health"): ProbeResponse(200, {"content-type": "application/json"}, b'{"status":"ok"}'),
    }
    tr = _FakeTransport(routes)

    for distractor in (3000, 5173, 7000, 8088):
        ep = await probe_endpoint("127.0.0.1", distractor, tr)
        assert ep is not None and ep.engine_kind in ("non_llm", "self", "omnikeep_sibling")

    real = await probe_endpoint("127.0.0.1", 8090, tr)
    assert real is not None
    assert real.engine_kind == "llamacpp"
    assert real.confidence == "high"
    assert real.models[0].locality == "local"
    assert real.models[0].vision is True
    assert real.models[0].ctx_tokens == 32768
    # H1 invariant: discovery NEVER calls /slots
    assert all(path != "/slots" for _, _, path in tr.calls)


@pytest.mark.asyncio
async def test_b3_managed_runner_excluded_from_candidates_and_probing():
    procs = [
        ProcessInfo(
            pid=43004,
            name="llama-server.exe",
            exe_path=r"C:\tools\llama.cpp-b13007\llama-server.exe",
            parent_names=("powershell.exe",),
            listen_ports=(8090,),
        ),
        ProcessInfo(
            pid=29568,
            name="llama-server.exe",
            exe_path=r"C:\ProgramData\Ollama\lib\ollama\llama-server.exe",
            parent_names=("ollama.exe",),
            listen_ports=(49545,),
        ),
    ]
    assert is_managed_runner(procs[0].exe_path, procs[0].parent_names) is False
    assert is_managed_runner(procs[1].exe_path, procs[1].parent_names) is True

    cands = collect_candidates(extra_ports=(8090, 49545), processes=procs, env={})
    ports = [p for _, p in cands]
    assert 8090 in ports
    assert 49545 not in ports

    tr = _FakeTransport({})
    assert await probe_endpoint("127.0.0.1", 49545, tr, processes=procs) is None
    assert tr.calls == []


def test_k1_b2_model_level_locality():
    # Ollama local vs Ollama cloud models (K1)
    assert classify_model_locality("http://127.0.0.1:11434", "ollama", "qwen3:8b")[0] == "local"
    assert classify_model_locality("http://127.0.0.1:11434", "ollama", "deepseek-v3:cloud")[0] == "remote"
    assert classify_model_locality("http://127.0.0.1:11434", "ollama", "qwen-cloud-pro")[0] == "remote"
    assert classify_model_locality(
        "http://127.0.0.1:11434", "ollama", "qwen3:8b", model_meta={"remote_host": "https://ollama.com"}
    )[0] == "remote"

    # llama-swap per-model upstream inspection (K1)
    assert classify_model_locality("http://127.0.0.1:8080/v1", "llama-swap", "m1", topology="swap_proxy")[0] == "unknown"
    assert classify_model_locality(
        "http://127.0.0.1:8080/v1", "llama-swap", "m1",
        model_meta={"upstream_url": "https://api.openai.com/v1"}, topology="swap_proxy",
    )[0] == "remote"
    assert classify_model_locality(
        "http://127.0.0.1:8080/v1", "llama-swap", "m1",
        model_meta={"upstream_url": "http://127.0.0.1:8090/v1"}, topology="swap_proxy",
    )[0] == "local"

    # Generic proxy -> unknown (treated as cloud, blocked from private lane)
    assert classify_model_locality("http://127.0.0.1:4000/v1", "generic", "gpt-5")[0] == "unknown"


# ── 3. R1 / K3 / K4 / K5 / K6 Privacy, Frontier Threshold & Multi-turn Taint ─


def test_r1_k4_k5_privacy_suite():
    # IPv4, IPv4-mapped IPv6, NAT64, 6to4 global checks
    assert is_strict_global_ip("93.184.216.34") is True
    assert is_strict_global_ip("100.100.1.1") is False  # Tailscale CGNAT
    assert is_strict_global_ip("::ffff:100.64.0.5") is False
    assert is_strict_global_ip("64:ff9b::100.64.0.1") is False  # NAT64 -> CGNAT
    assert is_strict_global_ip("64:ff9b::192.168.1.1") is False  # NAT64 -> RFC1918
    assert is_strict_global_ip("2002:0a00:0001::1") is False  # 6to4 -> 10.0.0.1
    assert is_strict_global_ip("192.168.1.10") is False
    assert is_strict_global_ip("127.0.0.1") is False

    # Private / mesh hosts & redirects & secret tokens (K4)
    private_cases = [
        dict(url="https://nas.tail1234.ts.net/doc", anonymous_fetch_ok=True),
        dict(url="https://wiki.internal.corp/rfc", anonymous_fetch_ok=True),
        dict(url="https://intranet/page", anonymous_fetch_ok=True),
        dict(url="https://user:pass@example.com/a", anonymous_fetch_ok=True),
        dict(url="https://example.com/p?t=AbCdEfGh1234567890IjKlMn", anonymous_fetch_ok=True),  # K4 query value entropy
        dict(url="https://example.com/p?pwd=123", anonymous_fetch_ok=True),
        dict(url="https://example.com/p?X-Amz-Signature=abc", anonymous_fetch_ok=True),
        dict(url="https://excalidraw.com/#json=12345,AbCdEfGh1234567890IjKlMn", anonymous_fetch_ok=True),
        dict(url="https://gist.github.com/alice/0123456789abcdef0123456789abcdef", anonymous_fetch_ok=True),
        dict(url="https://docs.google.com/document/d/abc", anonymous_fetch_ok=True),
        dict(
            url="https://example.com/short",
            redirect_urls=("https://docs.google.com/document/d/secret",),
            anonymous_fetch_ok=True,
        ),
        dict(url="https://example.com/ok", hop_peer_ips=("93.184.216.34", "100.100.1.1"), anonymous_fetch_ok=True),
        dict(url="https://example.com/ok", user_note="我自己的專案想法", anonymous_fetch_ok=True),
        dict(url="https://example.com/paper.pdf", is_upload=True, anonymous_fetch_ok=True),
        dict(url="https://www.youtube.com/watch?v=dQw4w9WgXcQ", youtube_availability="unlisted", anonymous_fetch_ok=True),
    ]
    for case in private_cases:
        dec = classify_privacy(**case)
        assert dec.is_private is True, f"Expected PRIVATE for {case}"
        assert dec.reason_code != ""

    # K5 pre-fetch local DNS gate for proxy / yt-dlp
    dec_dns_priv = classify_url_before_fetch(
        "https://example.com/video",
        resolve_dns=True,
        resolver=lambda _h: ["10.0.0.5"],
    )
    assert dec_dns_priv.is_private is True
    dec_dns_pub = classify_url_before_fetch(
        "https://example.com/video",
        resolve_dns=True,
        resolver=lambda _h: ["93.184.216.34"],
    )
    assert dec_dns_pub.is_private is False

    # Valid public YouTube & article
    dec_yt = classify_privacy(
        url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        hop_peer_ips=("142.250.190.78",),
        anonymous_fetch_ok=True,
        youtube_availability="public",
    )
    assert dec_yt.is_private is False


def test_k3_frontier_threshold_standard_cloud_exclusion_and_allowlist():
    pub = PrivacyDecision("PUBLIC_ELIGIBLE", "ok", "public_eligible")
    priv = PrivacyDecision("PRIVATE", "priv", "locked_private")

    # K3: uploaded PDF or item with user_note NEVER enters frontier
    assert meets_frontier_threshold(task_kind="pdf", privacy=pub, is_upload=True, pdf_pages=20, pdf_image_pages=8)[0] is False
    assert meets_frontier_threshold(task_kind="pdf", privacy=pub, is_upload=False, pdf_pages=10, pdf_image_pages=3, user_note="筆記")[0] is False
    assert meets_frontier_threshold(task_kind="pdf", privacy=priv, is_upload=False, pdf_pages=10, pdf_image_pages=3)[0] is False
    assert meets_frontier_threshold(task_kind="pdf", privacy=pub, is_upload=False, pdf_pages=10, pdf_image_pages=3)[0] is True

    # Cloud payload allowlist & URL sanitization
    assert sanitize_cloud_url("https://example.com/a?utm_source=x&id=1#frag") == "https://example.com/a?id=1"
    safe = build_cloud_safe_fields(url="https://example.com/a?si=abc#sec", title="T", content="C")
    assert "user_note" not in safe and "#" not in safe["url"] and "si=" not in safe["url"]

    # Tier rules: gemma & unknown default to standard; frontier never falls into standard cloud
    assert static_cloud_tier("gemma-4-31b-it") == "standard"
    assert static_cloud_tier("unknown-model-xyz") == "standard"
    assert static_cloud_tier("gemini-4-hydrogen") == "frontier"

    c_frontier = CandidateMember(1, "c1", "AI Studio", "gemini", "gemini-4-hydrogen", "remote", quota_available=False)
    c_standard = CandidateMember(2, "c2", "Gemma Free", "gemini", "gemma-4-31b-it", "remote", quota_available=True)
    c_local = CandidateMember(3, "c3", "Qwen4 Local", "openai", "Qwen4-35B", "local", vision=True)

    plan = plan_route([c_frontier, c_standard, c_local], privacy=pub, task_kind="youtube", youtube_public=True)
    assert plan.lane == "frontier_multimodal"
    # Quota-exhausted frontier skipped -> falls straight to local, NEVER gemma-4-31b-it!
    assert [m.connection_id for m in plan.ordered] == [3]
    assert len(plan.local_fallback_dag) >= 2

    # 5 consecutive slow samples demote frontier for 1 hour only, then restore
    now = 1_000_000.0
    for i in range(5):
        demoted = record_cloud_ttft_sample(10, cloud_ttft_s=30.0, local_est_s=5.0, now=now + i)
    assert demoted is True
    assert effective_cloud_tier(10, "gemini-4-hydrogen", now=now + 100) == "standard"
    assert effective_cloud_tier(10, "gemini-4-hydrogen", now=now + 3700) == "frontier"


@pytest.mark.asyncio
async def test_k6_k2_brain_persistent_taint_and_no_silent_cloud_fallback(monkeypatch, isolated_runtime):
    cache_db = isolated_runtime / "runtime_cache.sqlite"
    sid = telegram_session_id(12345, now=1000.0, reset_epoch=1)
    assert sid.startswith("tg:12345:ep1:")

    # Turn 1: private item permanently taints session in shared SQLite
    dec1 = can_brain_use_cloud(
        [{"url": "https://example.com/a", "public_verified": True, "user_note": "私人筆記"}],
        brain_cloud_allowed=True,
        session_id=sid,
        db_path=cache_db,
    )
    assert dec1.is_private is True
    assert is_session_tainted(sid, db_path=cache_db) is True

    # Turn 2 (after restart / new process): even pure public items stay locked local
    dec2 = can_brain_use_cloud(
        [{"url": "https://example.com/b", "public_verified": True}],
        brain_cloud_allowed=True,
        session_id=sid,
        db_path=cache_db,
    )
    assert dec2.is_private is True
    assert dec2.reason_code == "session_tainted_db"

    # Ask Brain end-to-end under K2: when local fails and force_cloud=False, cloud is called 0 times!
    cloud_calls: List[str] = []

    class _FailLocalClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, *a, **kw):
            raise ConnectionError("local down")

    class _SpyCloudProvider:
        async def generate_text(self, prompt, system_prompt=None):
            cloud_calls.append(prompt)
            return "LEAKED"

    async def fake_search(query, limit=10, vector_weight=0.5, usable_only=False):
        return [{"id": "p1", "title_l1": "私密筆記", "summary_l1": "機密摘要", "content_raw": "機密內容", "user_note": "個人備註"}]

    monkeypatch.setattr(brain, "search_hybrid", fake_search)
    monkeypatch.setattr(brain.httpx, "AsyncClient", _FailLocalClient)
    monkeypatch.setattr("app.providers.get_provider", lambda *a, **k: _SpyCloudProvider())

    res = await brain.ask_brain("請問機密筆記？", session_id="sess-k2-test", force_cloud=False)
    assert res["provider"] == "local_model_required"
    assert "需要本機模型" in res["answer"]
    assert cloud_calls == []

    # Even if turn 2 passes force_cloud=True on the now-tainted session, cloud is STILL blocked!
    mark_session_tainted("sess-k2-test", "turn1_private")
    res2 = await brain.ask_brain("追問", session_id="sess-k2-test", force_cloud=True)
    assert res2["provider"] == "local_model_required"
    assert cloud_calls == []


# ── 4. B7 Error classification before 400 healing & EWMA zero-output safety ──


@pytest.mark.asyncio
async def test_b7_classify_before_heal_causal_ledger_and_ewma():
    ledger = CapabilityLedger()
    fp = compute_model_fp(engine_kind="llamacpp", engine_build="b13007", model_id="Qwen4-35B")

    # 1. CONTEXT_OVERFLOW & AUTH_REQUIRED write 0 negative capability facts
    assert classify_error(400, "API_KEY_INVALID: API key not valid").kind == "AUTH_REQUIRED"
    assert classify_error(400, "Prompt exceeds maximum context length 32768").kind == "CONTEXT_OVERFLOW"

    async def fail_auth(_payload):
        return SendResult(ok=False, status=400, error_message="API_KEY_INVALID: API key not valid")

    with pytest.raises(NegotiatorError) as exc_info:
        await send_with_self_heal(
            endpoint_id="ep1", model_key="m1", model_fp=fp,
            payload={"model": "m1", "messages": [], "reasoning_effort": "medium"},
            desired_think="medium", priority="P0", ledger=ledger, sender=fail_auth,
        )
    assert exc_info.value.normalized.kind == "AUTH_REQUIRED"
    assert ledger.list_facts("ep1", "m1", fp) == {}

    # 2. Rejected reasoning_effort="medium" heals in <=2 retries, maps P0->high & P2->low, 0 retries thereafter
    sent_efforts: List[Optional[str]] = []

    async def strict_endpoint(payload):
        eff = payload.get("reasoning_effort")
        sent_efforts.append(eff)
        if eff == "medium":
            return SendResult(
                ok=False, status=400,
                error_message="Invalid parameter reasoning_effort: allowed values: [low, high, xhigh]",
            )
        return SendResult(ok=True, payload={"text": "ok"})

    res_fg = await send_with_self_heal(
        endpoint_id="ep1", model_key="m1", model_fp=fp,
        payload={"model": "m1", "messages": [], "reasoning_effort": "medium"},
        desired_think="medium", priority="P0", ledger=ledger, sender=strict_endpoint,
    )
    assert res_fg.ok is True
    assert sent_efforts == ["medium", "high"]

    # Subsequent call uses learned fact with 0 retries (P2 background rounds DOWN -> low)
    sent_efforts.clear()
    res_bg = await send_with_self_heal(
        endpoint_id="ep1", model_key="m1", model_fp=fp,
        payload={"model": "m1", "messages": [], "reasoning_effort": "medium"},
        desired_think="medium", priority="P2", ledger=ledger, sender=strict_endpoint,
    )
    assert res_bg.ok is True
    assert sent_efforts == ["low"]
    assert map_reasoning_effort("medium", ["low", "high", "xhigh"], priority="P0") == "high"
    assert map_reasoning_effort("medium", ["low", "high", "xhigh"], priority="P2") == "low"

    # 3. Aborted stream with 0 output tokens updates prefill_tps only without dividing by zero
    ewma = ledger.record_stream_speed(
        "ep1", "m1", fp, prompt_tokens=1000, completion_tokens=0, ttft_s=2.5, decode_s=0.0
    )
    assert ewma["prefill_tps"] == pytest.approx(400.0)
    assert ewma["decode_tps"] is None


# ── 5. R3 / R4 / K7 / K8 / C4 SlotGate & §2.3 QuotaLedger ───────────────────


def test_r4_k8_c4_cross_process_slot_gate_and_heartbeater(isolated_runtime):
    cache_db = isolated_runtime / "shared_cache.sqlite"
    now = [10_000.0]
    gate_a = CrossProcessSlotGate(db_path=cache_db, clock=lambda: now[0], pid=1001)
    gate_b = CrossProcessSlotGate(db_path=cache_db, clock=lambda: now[0], pid=2002)

    # Verify WAL mode is active on disk SQLite (K8)
    g1 = gate_a.try_acquire("local_chat", priority="P1", total_slots=1)
    assert g1.granted and g1.permit is not None
    with closing(sqlite3.connect(str(cache_db))) as conn:
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert str(mode).lower() == "wal"

    # Sibling process B cannot steal the occupied single slot (R4)
    g2 = gate_b.try_acquire("local_chat", priority="P1", total_slots=1)
    assert g2.granted is False
    assert gate_b.active_inflight_count("local_chat") == 1

    # Sibling lease subtracted before declaring EXTERNAL_BUSY (R4)
    assert interpret_slots_busy([{"is_processing": True}], our_inflight=gate_b.active_inflight_count("local_chat")) is False
    assert interpret_slots_busy([{"is_processing": True}, {"is_processing": True}], our_inflight=1) is True

    # C4: Sleeping /props -> defer with backoff, NEVER wake
    ok_bg, status_bg = gate_a.check_before_bg_send("local_chat", g1.permit, props_is_sleeping=True)
    assert ok_bg is False and status_bg == "SLEEPING_DEFER"

    # K8: Lease expiration invalidates generation and cannot be revived by heartbeat
    now[0] += 30.0
    assert gate_a.verify_permit(g1.permit) is False
    assert gate_a.heartbeat(g1.permit) is False

    # K8: Dedicated background thread LeaseHeartbeater renews live lease
    real_gate = CrossProcessSlotGate(db_path=cache_db, pid=3003)
    real_chk = real_gate.try_acquire("local_chat", priority="P1", total_slots=1, lease_ttl_s=1.0)
    assert real_chk.granted and real_chk.permit is not None
    with LeaseHeartbeater(real_gate, real_chk.permit, interval_s=0.1, ttl_s=1.0) as hb:
        time.sleep(0.25)
        assert hb.is_valid is True
        assert real_gate.verify_permit(real_chk.permit) is True
    real_gate.release(real_chk.permit)


def test_r3_k7_heavy_unit_idle_window_preempt_cap_and_model_fp_reset(isolated_runtime):
    cache_db = isolated_runtime / "heavy_cache.sqlite"
    now = [20_000.0]
    gate = CrossProcessSlotGate(db_path=cache_db, clock=lambda: now[0], pid=1111)

    # Record a P0 request so idle window is NOT yet quiet
    p0 = gate.try_acquire("local_chat", priority="P0", total_slots=1)
    assert p0.granted and p0.permit is not None
    gate.release(p0.permit)

    # Unit overruns twice -> marked heavy bound to fp1/b13007
    assert gate.record_unit_overrun("task1:u1", model_fp="fp1", build_info="b13007") == (1, False)
    assert gate.record_unit_overrun("task1:u1", model_fp="fp1", build_info="b13007") == (2, True)
    assert gate.is_unit_heavy("task1:u1", model_fp="fp1", build_info="b13007") is True

    # Blocked during non-idle window (only 120s since P0 < 600s)
    now[0] += 120.0
    chk_early = gate.try_acquire("local_chat", priority="P1", unit_key="task1:u1", model_fp="fp1", build_info="b13007")
    assert chk_early.granted is False

    # Granted in idle window (>= 600s since P0) with 180s cap
    now[0] += 600.0
    chk_idle = gate.try_acquire("local_chat", priority="P1", unit_key="task1:u1", model_fp="fp1", build_info="b13007")
    assert chk_idle.granted is True and chk_idle.permit is not None
    assert chk_idle.permit.is_heavy is True and chk_idle.permit.budget_s == 180.0
    gate.release(chk_idle.permit)

    # K7: 3 P0 preemptions mark needs_user_action=True and stop infinite idle-window retries
    assert gate.record_heavy_preempt("task1:u1", max_preempts=3, model_fp="fp1", build_info="b13007") == (1, False)
    assert gate.record_heavy_preempt("task1:u1", max_preempts=3, model_fp="fp1", build_info="b13007") == (2, False)
    assert gate.record_heavy_preempt("task1:u1", max_preempts=3, model_fp="fp1", build_info="b13007") == (3, True)
    chk_capped = gate.try_acquire("local_chat", priority="P1", unit_key="task1:u1", model_fp="fp1", build_info="b13007")
    assert chk_capped.granted is False

    # K7: Model or build upgrade automatically clears heavy & needs_user_action
    assert gate.is_unit_heavy("task1:u1", model_fp="fp2_new_model", build_info="b13007") is False
    chk_upgraded = gate.try_acquire("local_chat", priority="P1", unit_key="task1:u1", model_fp="fp2_new_model", build_info="b13007")
    assert chk_upgraded.granted is True and chk_upgraded.permit is not None
    assert chk_upgraded.permit.is_heavy is False
    gate.release(chk_upgraded.permit)


def test_quota_ledger_20pct_headroom_perday_429_and_3strike(isolated_runtime):
    cache_db = isolated_runtime / "quota.sqlite"
    now = [1_765_100_000.0]
    q1 = QuotaLedger(db_path=cache_db, clock=lambda: now[0])
    q2 = QuotaLedger(db_path=cache_db, clock=lambda: now[0])

    # Unknown daily limit blocks P2 background
    assert q1.reserve("gemini", "proj1", "gemini-4-hydrogen", priority="P2", daily_limit=None).allowed is False

    # Daily limit 10 -> reserve floor ceil(10*0.20)=2 -> P2 allowed for first 8, blocked at remaining=2
    for _ in range(8):
        assert q1.reserve("gemini", "proj1", "gemini-4-hydrogen", priority="P2", daily_limit=10).allowed is True
    assert q2.reserve("gemini", "proj1", "gemini-4-hydrogen", priority="P2", daily_limit=10).allowed is False
    # P0 foreground can still consume the reserved 20% headroom
    assert q2.reserve("gemini", "proj1", "gemini-4-hydrogen", priority="P0", daily_limit=10).allowed is True

    # PerDay 429 blocks until Pacific midnight
    assert q1.record_429("gemini", "proj2", "gemini-4-hydrogen", body="quota exceeded GenerateRequestsPerModelPerDay") == "per_day_exhausted"
    assert q2.reserve("gemini", "proj2", "gemini-4-hydrogen", priority="P0", daily_limit=100).allowed is False

    # Unparseable 429: 3 strikes within 10 min -> exhausted
    assert q1.record_429("customcloud", "p3", "m3", body="too many requests").startswith("unparseable_cooldown")
    now[0] += 65.0
    assert q1.record_429("customcloud", "p3", "m3", body="too many requests").startswith("unparseable_cooldown")
    now[0] += 65.0
    assert q1.record_429("customcloud", "p3", "m3", body="too many requests") == "unparseable_3strike_exhausted"
    now[0] += 120.0
    assert q1.reserve("customcloud", "p3", "m3", priority="P0", daily_limit=100).allowed is False


# ── 6. B4/C1 Resources, B10/C2 Canary, B9/C3 Tombstones, STT & Screen ────────


def test_b4_c1_resource_arbiter_hysteresis_and_ram_gate():
    now = [5000.0]
    arb = ResourceArbiter(clock=lambda: now[0])
    # 16 GB workstation GPU with Qwen4 sleeping (14.5 GB reserved) + Ollama size_vram
    hw_tight = fake_hardware_snapshot(total_vram_mb=16384, used_vram_mb=1500, free_vram_mb=14884, free_ram_mb=12000, physical_cores=20)
    budget = compute_guest_vram_budget(
        hw_tight, tenant_footprint_mb=14500, tenant_sleeping=True, ollama_guest_vram_mb=0
    )
    assert budget < 0  # sleeping tenant reservation prevents guest from stealing GPU!

    d1 = arb.decide_placement("stt", need_vram_mb=2000, hw=hw_tight, tenant_footprint_mb=14500, tenant_sleeping=True, tenant_cpu_threads=8)
    assert d1.device == "cpu"
    assert d1.guest_threads == 10  # 20 - 2 - 8

    # Unknown tenant threads -> conservative 1 thread (C1)
    assert compute_guest_cpu_threads(20, tenant_cpu_threads=None) == 1
    assert ollama_embed_options(guest_threads=4, use_gpu=False) == {"num_gpu": 0, "num_thread": 4}

    # Hysteresis: even when GPU becomes spacious, must hold continuously >= 10 min to upgrade back
    hw_free = fake_hardware_snapshot(total_vram_mb=16384, used_vram_mb=1000, free_vram_mb=15384, free_ram_mb=20000, physical_cores=20)
    d2 = arb.decide_placement("stt", need_vram_mb=2000, hw=hw_free, tenant_footprint_mb=0, tenant_sleeping=False)
    assert d2.device == "cpu"  # timer starts
    now[0] += 300.0
    d3 = arb.decide_placement("stt", need_vram_mb=2000, hw=hw_free, tenant_footprint_mb=0, tenant_sleeping=False)
    assert d3.device == "cpu"  # < 600s still sticky on CPU
    now[0] += 301.0
    d4 = arb.decide_placement("stt", need_vram_mb=2000, hw=hw_free, tenant_footprint_mb=0, tenant_sleeping=False)
    assert d4.device == "cuda"

    # RAM gate & FG yield for CPU embedding batch (C1)
    assert can_run_cpu_embed_batch(hw_tight, model_size_mb=5500, fg_active=True)[0] is False
    hw_low_ram = fake_hardware_snapshot(free_ram_mb=4000)
    assert can_run_cpu_embed_batch(hw_low_ram, model_size_mb=5500, fg_active=False)[0] is False
    assert can_run_cpu_embed_batch(hw_tight, model_size_mb=5500, fg_active=False)[0] is True


@pytest.mark.asyncio
async def test_b10_c2_canary_7of8_rank1_and_write_freeze():
    # 8 stored vectors; first 7 exact match, 8th is 0.96 cosine but still Rank-1 in self-retrieval
    basis = [
        [1.0, 0.0, 0.0, 0.0],
        [0.0, 1.0, 0.0, 0.0],
        [0.0, 0.0, 1.0, 0.0],
        [0.0, 0.0, 0.0, 1.0],
        [0.7071, 0.7071, 0.0, 0.0],
        [0.7071, 0.0, 0.7071, 0.0],
        [0.0, 0.7071, 0.7071, 0.0],
        [0.0, 0.0, 0.7071, 0.7071],
    ]
    samples = [(f"item-{i}", f"text-{i}", vec) for i, vec in enumerate(basis)]
    corpus = [(i, v) for i, _, v in samples]

    # Slightly drifted vector for item-7 (cos ~0.961, still clearly Rank-1 against item-7)
    drifted_7 = [0.0, 0.27, 0.68, 0.68]

    async def embed_v1(text: str):
        if text == "text-7":
            return drifted_7
        if text.startswith("text-"):
            return basis[int(text.split("-")[1])]
        if text in CANARY_SENTENCES:
            idx = CANARY_SENTENCES.index(text)
            v = [0.0, 0.0, 0.0, 0.0]
            v[idx] = 1.0
            return v
        return [1.0, 0.0, 0.0, 0.0]

    v1 = await verify_or_bootstrap_canary(
        embed_v1, model="qwen3-embedding:8b", dim=4, stored_samples=samples, all_stored_vectors=corpus
    )
    assert v1.ok is True and v1.frozen is False
    assert v1.passed_samples == 7 and v1.total_samples == 8

    # Model swap returns orthogonal vectors -> immediately freezes writes (0 polluted rows)
    async def embed_swapped(_text: str):
        return [0.0, 0.0, 0.0, 1.0]

    v2 = await verify_or_bootstrap_canary(embed_swapped, model="other-embed", dim=4)
    assert v2.ok is False and v2.frozen is True
    assert is_writes_frozen() is True

    # store_item_embedding refuses writes while frozen; semantic_state degrades to keyword search
    item_id = database.save_item({"url": "https://example.com/c2", "title_l1": "T", "summary_l1": "S"})
    assert vector.store_item_embedding(item_id, [1.0, 0.0, 0.0, 0.0], model="other-embed") is False
    assert vector.get_item_embedding(item_id) is None
    assert vector.semantic_state("other-embed")["reason"] == "canary_frozen"
    set_writes_frozen(False, "reset")


def test_b9_c3_per_key_tombstones_slot_reorder_and_legacy_migration():
    c1 = ai_connections.create({
        "card": "custom", "kind": "openai", "label": "Local 8090",
        "base_url": "http://127.0.0.1:8090/v1", "model": "Qwen4-35B",
    }, slot="analysis", cloud_consent=True)
    c2 = ai_connections.create({
        "card": "custom", "kind": "openai", "label": "Local 8080",
        "base_url": "http://127.0.0.1:8080/v1", "model": "Other-7B",
    }, slot="analysis", cloud_consent=True)
    register_managed_connection(
        c1.id, base_url=c1.base_url, engine_kind="llamacpp", label=c1.label, model=c1.model
    )

    # 1. Reordering inside a slot sets slot_owner=user and writes NO tombstone (B9/C3)
    ai_connections.set_slots({"analysis": [{"connection_id": c2.id}, {"connection_id": c1.id}]})
    assert get_meta("slot_owner.analysis") == "user"
    assert is_binding_tombstoned("analysis", c1.base_url, "llamacpp") is False
    assert is_endpoint_tombstoned(c1.base_url, "llamacpp") is False

    # 2. Removing managed connection from slot writes binding tombstone
    ai_connections.set_slots({"analysis": [{"connection_id": c2.id}]})
    assert is_binding_tombstoned("analysis", c1.base_url, "llamacpp") is True
    assert can_auto_fill_slot("analysis", [], base_url=c1.base_url, engine_kind="llamacpp") is False

    # 3. Deleting managed connection writes isolated per-key endpoint tombstone that persists
    ai_connections.delete(c1.id)
    assert is_endpoint_tombstoned("http://127.0.0.1:8090/v1", "llamacpp") is True
    assert any(k.startswith("local_ai.tomb.") for k in list_tombstones())

    # 4. Legacy brain migration (§3) only mirrors when local Ollama actually has qwen3:8b
    mig = migrate_legacy_brain_if_eligible(
        ollama_base_url="http://127.0.0.1:11434",
        ollama_local_models=["qwen3:8b", "qwen3-embedding:8b"],
    )
    assert mig is not None and mig["kind"] == "ollama" and mig["model"] == "qwen3:8b"
    # Idempotent: second call returns None
    assert migrate_legacy_brain_if_eligible(
        ollama_base_url="http://127.0.0.1:11434",
        ollama_local_models=["qwen3:8b"],
    ) is None


def test_stt_backend_selection_and_screen_resize_helper(isolated_runtime):
    # Without sherpa_onnx model files -> seamlessly falls back to faster_whisper
    assert select_cpu_stt_backend("auto", model_dir=isolated_runtime) == "faster_whisper"
    assert select_cpu_stt_backend("sherpa_qwen3", model_dir=isolated_runtime) == "sherpa_qwen3"

    # Screen long-edge helper preserves small frames without requiring cv2
    small = np.zeros((480, 640, 3), dtype=np.uint8)
    out = screen.resize_frame_long_edge(small, max_side=768)
    assert out.shape == (480, 640, 3)


# ── 7. Review Round-1 Regression Suite (B-1 through B-6 + Minor fixes) ───────


@pytest.mark.asyncio
async def test_b1_b2_pipeline_privacy_floor_and_cloud_allowlist():
    from app import pipeline
    from app.local_ai.router import LocalModelRequiredError
    from app.providers.chain import ChainProvider, Member

    cloud_calls: List[str] = []

    class _CloudStub:
        model = "gemini-4-hydrogen"

        async def generate_json(self, prompt, system_prompt=None):
            cloud_calls.append(prompt)
            return {"title_l1": "T", "summary_l1": "S", "category": "Inbox", "tech_tags": [], "deep_analysis": "D"}

    class _LocalStub:
        model = "Qwen4-35B"

        async def generate_json(self, prompt, system_prompt=None):
            return {"title_l1": "Local", "summary_l1": "S", "category": "Inbox", "tech_tags": [], "deep_analysis": "D"}

    cloud_only_chain = ChainProvider(
        [Member(_CloudStub(), "c-cloud", "Cloud", connection_id=101, model="gemini-4-hydrogen", base_url="https://api.example.com", kind="gemini")],
        slot="analysis",
    )

    # B-1: web article with user_note refuses cloud-only chain (0 cloud calls)
    with pytest.raises(LocalModelRequiredError):
        pipeline._lar_guard_provider_and_prompt(
            cloud_only_chain,
            "prompt with <user_note>secret</user_note>",
            {"url": "https://example.com/a", "source_type": "web", "user_note": "私人想法", "anonymous_fetch_ok": True},
        )
    assert cloud_calls == []

    # B-2: snippet refuses cloud-only chain under LAR (never silently falls back to cloud)
    with pytest.raises(LocalModelRequiredError):
        pipeline._lar_guard_provider_and_prompt(
            cloud_only_chain,
            "snippet prompt",
            {"url": "note://123", "source_type": "snippet", "is_upload": True, "user_note": "隨手筆記"},
        )

    # Verified local member in mixed chain IS selected for private content
    register_managed_connection(
        202, base_url="http://127.0.0.1:8090/v1", engine_kind="llamacpp", label="Local 8090", model="Qwen4-35B"
    )
    mixed_chain = ChainProvider(
        [
            Member(_CloudStub(), "c-cloud", "Cloud", connection_id=101, model="gemini-4-hydrogen", base_url="https://api.example.com", kind="gemini"),
            Member(_LocalStub(), "c-local", "Local", connection_id=202, model="Qwen4-35B", base_url="http://127.0.0.1:8090/v1", kind="openai", card="custom"),
        ],
        slot="analysis",
    )
    eff_prov, _, is_local = pipeline._lar_guard_provider_and_prompt(
        mixed_chain,
        "note prompt",
        {"url": "note://123", "source_type": "snippet", "is_upload": True, "user_note": "隨手筆記"},
    )
    assert is_local is True
    assert len(eff_prov.members) == 1 and eff_prov.members[0].connection_id == 202

    # B-1 / Minor-4: public item going to cloud strips <user_note>, interest_profile, and URL fragment/trackers
    raw_prompt = (
        "網址：https://example.com/post?utm_source=x#secret\n"
        "<user_note>漏網備註</user_note>\n使用者在收錄時附上了上述備註\n\n"
        "使用者興趣設定檔（挑選、分類與取捨請參考）：\n<interest_profile>我的興趣</interest_profile> 說明"
    )
    _, cleaned_prompt, is_local_pub = pipeline._lar_guard_provider_and_prompt(
        cloud_only_chain,
        raw_prompt,
        {"url": "https://example.com/post?utm_source=x#secret", "source_type": "web", "anonymous_fetch_ok": True},
    )
    assert is_local_pub is False
    assert "漏網備註" not in cleaned_prompt
    assert "我的興趣" not in cleaned_prompt
    assert "#secret" not in cleaned_prompt
    assert "utm_source" not in cleaned_prompt


@pytest.mark.asyncio
async def test_b3_b4_brain_ollama_cloud_blocked_and_3_public_citations_required(monkeypatch):
    # B-4: Ollama :cloud model MUST NOT be treated as local even on localhost:11434
    ollama_calls: List[str] = []
    cloud_calls: List[str] = []

    class _SpyOllama:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None):
            ollama_calls.append(url)
            raise AssertionError("Ollama :cloud should never be called on local path!")

    class _SpyCloud:
        async def generate_text(self, prompt, system_prompt=None):
            cloud_calls.append(prompt)
            return "CLOUD_ANSWER"

    three_public = [
        {"id": f"pub{i}", "title_l1": f"公開文{i}", "summary_l1": "S", "content_raw": "C",
         "url": f"https://example.com/doc{i}", "public_verified": True}
        for i in range(3)
    ]

    from app.database import save_item
    for public in three_public:
        save_item(public, capture="public")

    async def fake_search_2(q, limit=10, vector_weight=0.5, usable_only=False):
        return three_public[:2]

    async def fake_search_3(q, limit=10, vector_weight=0.5, usable_only=False):
        return three_public

    monkeypatch.setattr(brain.httpx, "AsyncClient", _SpyOllama)
    monkeypatch.setattr(settings, "BRAIN_PROVIDER", "ollama")
    monkeypatch.setattr(settings, "BRAIN_BASE_URL", "http://127.0.0.1:11434")
    monkeypatch.setattr(settings, "BRAIN_MODEL", "deepseek-v3:cloud")
    monkeypatch.setattr("app.providers.get_provider", lambda *a, **k: _SpyCloud())
    monkeypatch.setattr(brain, "search_hybrid", fake_search_2)

    # Even with force_cloud=True: persisted brain_cloud_allowed is False -> blocked, Ollama :cloud never called
    r1 = await brain.ask_brain("問題", force_cloud=True, session_id="b3-s1")
    assert r1["provider"] == "local_model_required"
    assert ollama_calls == [] and cloud_calls == []

    # Persisted opt-in True, but only 2 citations (< 3 threshold, K3/B-3) -> still stays local
    set_meta("brain_cloud_allowed", True)
    r2 = await brain.ask_brain("問題", force_cloud=True, session_id="b3-s2")
    assert r2["provider"] == "local_model_required"
    assert cloud_calls == []

    # Persisted opt-in True + 3 verified public citations + untainted session -> cloud permitted
    monkeypatch.setattr(brain, "search_hybrid", fake_search_3)
    r3 = await brain.ask_brain("問題", force_cloud=True, session_id="b3-s3")
    assert r3["provider"] == "cloud_fallback"
    assert len(cloud_calls) == 1


@pytest.mark.asyncio
async def test_b5_b6_unverified_custom_loopback_is_unknown_and_chain_prereserves_quota():
    from app.local_ai.negotiator import diagnose_param_error
    from app.providers.chain import ChainProvider, Member

    # B-5: Unverified custom loopback proxy (e.g. LiteLLM / run_gateway.py) MUST be "unknown", NOT "local"
    proxy_member = Member(
        object(), "c-proxy", "Local Proxy", connection_id=501, model="gpt-5",
        base_url="http://127.0.0.1:8787/v1", kind="openai", card="custom",
    )
    assert proxy_member.locality() == "unknown"

    # Verified managed llamacpp connection IS "local"
    register_managed_connection(
        502, base_url="http://127.0.0.1:8090/v1", engine_kind="llamacpp", label="Local 8090", model="Qwen4-35B"
    )
    verified_local = Member(
        object(), "c-8090", "Local 8090", connection_id=502, model="Qwen4-35B",
        base_url="http://127.0.0.1:8090/v1", kind="openai", card="custom",
    )
    assert verified_local.locality() == "local"

    # B-6: ChainProvider pre-reserves quota before calling cloud member; exhausted member gets 0 calls!
    calls: List[str] = []

    class _FakeGen:
        def __init__(self, tag: str, model: str):
            self.tag = tag
            self.model = model

        async def generate_text(self, prompt, system_prompt=None):
            calls.append(self.tag)
            return f"ok:{self.tag}"

    QuotaLedger().record_429("gemini", "conn:701", "gemini-4-hydrogen", body="GenerateRequestsPerModelPerDay")
    chain = ChainProvider(
        [
            Member(_FakeGen("cloud1", "gemini-4-hydrogen"), "c701", "Cloud1", connection_id=701, model="gemini-4-hydrogen", kind="gemini"),
            Member(_FakeGen("local2", "Qwen4-35B"), "c502", "Local", connection_id=502, model="Qwen4-35B", base_url="http://127.0.0.1:8090/v1", kind="openai", card="custom"),
        ],
        slot="analysis",
    )
    out = await chain.generate_text("hello")
    assert out == "ok:local2"
    assert calls == ["local2"]  # exhausted cloud1 skipped BEFORE making any HTTP call!

    # Minor-5: Word-boundary parameter diagnosis does not false-match "seed" inside "seeding"
    assert diagnose_param_error("seeding database failed", {"seed": 42}).param is None
    assert diagnose_param_error("unknown parameter 'seed'", {"seed": 42}).param == "seed"


# ── 8. Review Round-2 End-to-End Regression Suite (N-1 + m-4 + m-5 + m-9) ────


@pytest.mark.asyncio
async def test_n1_reel_vision_end_to_end_pipeline_zero_cloud_calls(monkeypatch, isolated_runtime):
    """N-1: Full `_run_pipeline` on a reel with `user_note` makes ZERO cloud calls in parse OR analysis."""
    from app import pipeline
    from app.local_ai.router import LocalModelRequiredError
    from app.parsers import reel
    from app.providers.chain import ChainProvider, Member

    cloud_vision_calls: List[str] = []
    cloud_audio_calls: List[str] = []
    cloud_analysis_calls: List[str] = []

    class _CloudAudioAPI:
        async def create(self, **kwargs):
            cloud_audio_calls.append("whisper-1")
            return "LEAKED_AUDIO"

    class _CloudClient:
        audio = type("Audio", (), {"transcriptions": _CloudAudioAPI()})()

    class _CloudProvider:
        model = "gemini-4-hydrogen"
        client = _CloudClient()

        async def describe_image(self, img, prompt, mime_type="image/jpeg"):
            cloud_vision_calls.append("describe_image")
            return "LEAKED_VISION"

        async def generate_json(self, prompt, system_prompt=None):
            cloud_analysis_calls.append(prompt)
            return {"title_l1": "LEAKED", "summary_l1": "S", "category": "Inbox", "tech_tags": [], "deep_analysis": "D"}

    class _CloudGemini:
        model = "gemini-4-hydrogen"

        async def describe_image(self, img, prompt, mime_type="image/jpeg"):
            cloud_vision_calls.append("gemini_vision")
            return "LEAKED_GEMINI_VISION"

        def _get_next_key(self):
            cloud_audio_calls.append("gemini_audio")
            return "fake-key"

    cloud_chain = ChainProvider(
        [Member(_CloudProvider(), "c-cloud", "Cloud", connection_id=801, model="gemini-4-hydrogen", kind="gemini")],
        slot="analysis",
    )

    class _FakeYDL:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def extract_info(self, url, download=True):
            # Create a dummy video file where reel.py looks for it
            outtmpl = self.opts["outtmpl"]
            Path_dir = outtmpl.rsplit(".", 1)[0] + ".mp4"
            with open(Path_dir, "wb") as fh:
                fh.write(b"fake-video-bytes")
            return {"title": "私密短片", "uploader": "tester", "description": "desc", "duration": 10.0}

    def fake_scene_tile(_video, tile_path, _dur):
        with open(tile_path, "wb") as fh:
            fh.write(b"J" * 2048)
        return True

    def fake_audio_extract(_video, audio_path):
        with open(audio_path, "wb") as fh:
            fh.write(b"A" * 1024)
        return True

    monkeypatch.setattr(reel, "validate_url", lambda u: None)
    monkeypatch.setattr(pipeline, "get_primary_provider", lambda: cloud_chain)
    monkeypatch.setattr(reel, "get_primary_provider", lambda: cloud_chain)
    monkeypatch.setattr(reel, "has_video_provider", lambda: True)
    monkeypatch.setattr(reel, "get_gemini_provider", lambda: _CloudGemini())
    monkeypatch.setattr(reel, "PublicYoutubeDL", _FakeYDL)
    monkeypatch.setattr(reel, "extract_scene_tile", fake_scene_tile)
    monkeypatch.setattr(reel, "extract_audio_stream", fake_audio_extract)
    # Give the local analysis gate real evidence to process. Empty streams now
    # stop before analysis, which would leave that gate untested.
    monkeypatch.setattr("app.parsers.transcript.transcribe_file",
                        lambda *_a, **_kw: [(0, 5, "這是本機轉錄的私密短片內容")])

    with pytest.raises(LocalModelRequiredError):
        await pipeline._run_pipeline(
            "https://www.instagram.com/reel/abc123/",
            user_note="我的私人心得",
        )
    # Zero cloud leakage in BOTH parse stage AND analysis stage!
    assert cloud_vision_calls == []
    assert cloud_audio_calls == []
    assert cloud_analysis_calls == []


@pytest.mark.asyncio
async def test_m4_m5_youtube_availability_none_blocked_and_quota_prereserved(monkeypatch):
    from app import pipeline
    from app.local_ai.router import LocalModelRequiredError
    from app.providers.chain import ChainProvider, Member

    yt_cloud_calls: List[str] = []

    class _FakeGemini:
        model = "gemini-4-hydrogen"

        async def analyze_youtube(self, url, prompt):
            yt_cloud_calls.append(url)
            return {
                "title_l1": "YT",
                "summary_l1": "S",
                "category": "Inbox",
                "tech_tags": ["AI"],
                "deep_analysis": "D",
            }

    class _CloudOnly:
        model = "gemini-4-hydrogen"

        async def generate_json(self, prompt, system_prompt=None):
            return {"title_l1": "T", "summary_l1": "S", "category": "Inbox", "tech_tags": [], "deep_analysis": "D"}

    cloud_chain = ChainProvider(
        [Member(_CloudOnly(), "c-c", "Cloud", connection_id=810, model="gemini-4-hydrogen", kind="gemini")],
        slot="analysis",
    )

    async def fake_parse_none(url, **_kw):
        return {
            "kind": "youtube", "url": url, "source_type": "youtube",
            "content_raw": "逐字稿內容", "cover_image": "", "author": "ch",
            "title": "YT Title", "original_title": "YT Title", "description": "d",
            "raw_html": "", "fallback_summary": "", "http_status": 200, "fetch_error": "",
            "transcript_status": "ok", "transcript_reason": "", "screen_text": "",
            "availability": None,  # m-4: unknown availability must NOT go to cloud!
        }

    monkeypatch.setattr(pipeline, "parse_url", fake_parse_none)
    monkeypatch.setattr(pipeline, "has_video_provider", lambda: True)
    monkeypatch.setattr(pipeline, "get_gemini_provider", lambda: _FakeGemini())
    monkeypatch.setattr(pipeline, "get_primary_provider", lambda: cloud_chain)

    with pytest.raises(LocalModelRequiredError):
        await pipeline._run_pipeline("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
    assert yt_cloud_calls == []

    # m-5: Even when availability == "public", exhausted QuotaLedger blocks native analyze_youtube
    async def fake_parse_public(url, **_kw):
        res = await fake_parse_none(url)
        res["availability"] = "public"
        return res

    monkeypatch.setattr(pipeline, "parse_url", fake_parse_public)
    QuotaLedger().record_429("gemini", "video_slot", "gemini-4-hydrogen", body="GenerateRequestsPerModelPerDay")
    await pipeline._run_pipeline("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
    assert yt_cloud_calls == []


@pytest.mark.asyncio
async def test_b6_m9_pipeline_local_analysis_acquires_and_releases_slot_gate(monkeypatch):
    from app import pipeline
    from app.providers.chain import ChainProvider, Member

    events: List[str] = []
    orig_acquire = CrossProcessSlotGate.try_acquire
    orig_release = CrossProcessSlotGate.release

    def spy_acquire(self, lane_key, *args, **kwargs):
        events.append(f"acquire:{kwargs.get('priority')}")
        return orig_acquire(self, lane_key, *args, **kwargs)

    def spy_release(self, permit, *args, **kwargs):
        events.append(f"release:{permit.priority}")
        return orig_release(self, permit, *args, **kwargs)

    monkeypatch.setattr(CrossProcessSlotGate, "try_acquire", spy_acquire)
    monkeypatch.setattr(CrossProcessSlotGate, "release", spy_release)

    register_managed_connection(
        820, base_url="http://127.0.0.1:8090/v1", engine_kind="llamacpp", label="Local 8090", model="Qwen4-35B"
    )

    class _LocalGen:
        model = "Qwen4-35B"

        async def generate_json(self, prompt, system_prompt=None):
            return {
                "title_l1": "本地筆記",
                "summary_l1": "本地整理摘要",
                "category": "Inbox",
                "tech_tags": ["LocalAI"],
                "deep_analysis": "完整本地分析內容",
            }

    local_chain = ChainProvider(
        [Member(_LocalGen(), "c820", "Local 8090", connection_id=820, model="Qwen4-35B", base_url="http://127.0.0.1:8090/v1", kind="openai", card="custom")],
        slot="analysis",
    )
    out = await pipeline._analyze_with_guardrails(
        local_chain,
        "test snippet",
        privacy_ctx={"url": "note://slot-test", "source_type": "snippet", "is_upload": True, "user_note": "hi", "origin": "manual"},
    )
    assert out["title_l1"] == "本地筆記"
    assert events == ["acquire:P1", "release:P1"]


@pytest.mark.asyncio
async def test_n1_reel_used_cookies_and_private_url_block_cloud(monkeypatch, isolated_runtime):
    """Review Round 3 minor #3: both used_cookies=True and private URLs must keep reel vision & audio off cloud."""
    from app.parsers import reel as reel_mod

    monkeypatch.setenv("OMNIKEEP_LOCAL_AI", "on")
    monkeypatch.setenv("OMNIKEEP_LOCAL_AI_STATE_STORE", "memory")

    cloud_hits: list[str] = []

    class _CloudAudio:
        async def create(self, **kwargs):
            cloud_hits.append("cloud_whisper")
            return "leaked"

    class _CloudClient:
        audio = type("A", (), {"transcriptions": _CloudAudio()})()

    class _CloudProv:
        status_key = "cloud_p"
        client = _CloudClient()

        async def describe_image(self, *a, **k):
            cloud_hits.append("cloud_vision")
            return "leaked"

    class _GemProv:
        status_key = "gem_p"

        async def describe_image(self, *a, **k):
            cloud_hits.append("gemini_vision")
            return "leaked"

        async def generate_content(self, *a, **k):
            cloud_hits.append("gemini_audio")
            return "leaked"

    monkeypatch.setattr(reel_mod, "get_primary_provider", lambda: _CloudProv())
    monkeypatch.setattr(reel_mod, "get_gemini_provider", lambda: _GemProv())
    monkeypatch.setattr(reel_mod, "has_video_provider", lambda: True)
    monkeypatch.setattr("app.parsers.transcript.transcribe_file", lambda *a, **k: [])
    monkeypatch.setattr(reel_mod, "extract_scene_tile", lambda vp, tp, d=10.0: (Path(tp).write_bytes(b"img") or True))
    monkeypatch.setattr(reel_mod, "extract_audio_stream", lambda vp, ap: (Path(ap).write_bytes(b"a" * 1024) or True))

    from contextlib import contextmanager

    @contextmanager
    def _fake_cookies(_url):
        yield {"cookiefile": "dummy.txt"}

    class _FakeYDL:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def extract_info(self, url, download=True):
            # Create the downloaded mp4 file in outtmpl dir
            out_dir = Path(self.opts["outtmpl"]).parent
            (out_dir / "reel_video.mp4").write_bytes(b"fake-mp4")
            return {"title": "Private Reel", "description": "desc", "uploader": "me", "duration": 10}

    monkeypatch.setattr(reel_mod, "ytdlp_cookie_opts", _fake_cookies)
    monkeypatch.setattr(reel_mod, "PublicYoutubeDL", _FakeYDL)

    # Case A: cloud_ok=None (not explicitly blocked by caller), but yt-dlp used cookies -> must NOT touch cloud
    res_cookie = await reel_mod.parse_video_reel("https://www.instagram.com/reel/ABC123/", cloud_ok=None)
    assert res_cookie["title"] == "Private Reel"
    assert cloud_hits == []

    # Case B: private tokenized URL (passes SSRF validate_url, fails privacy gate -> cloud_ok=False) without cookies
    @contextmanager
    def _no_cookies(_url):
        yield {}

    monkeypatch.setattr(reel_mod, "ytdlp_cookie_opts", _no_cookies)
    priv_url = "https://www.instagram.com/reel/XYZ/?token=secret123"
    priv_dec = classify_url_before_fetch(priv_url)
    assert priv_dec.is_private
    res_priv = await reel_mod.parse_video_reel(priv_url, cloud_ok=not priv_dec.is_private)
    assert res_priv["title"] == "Private Reel"
    assert cloud_hits == []


@pytest.mark.asyncio
async def test_queue_worker_fails_fast_on_local_model_required_error(monkeypatch, isolated_runtime):
    """Review Round 3 minor #2: LocalModelRequiredError must fail immediately without wasting retries."""
    from app.local_ai.router import LocalModelRequiredError
    from app.queue import worker as worker_mod

    w = worker_mod.TaskWorker(concurrency=1, poll_interval=0.1)
    failed_calls: list[tuple[int, str]] = []
    requeued_calls: list[tuple[int, str]] = []
    notified: list[str] = []

    async def _fail(tid, msg):
        failed_calls.append((tid, msg))

    async def _requeue(tid, msg):
        requeued_calls.append((tid, msg))
        return True

    async def _boom(*args, **kwargs):
        raise LocalModelRequiredError("隱私安全鎖定：本項目需要本機模型，但目前沒有可用的本機模型。")

    monkeypatch.setattr(w, "_fail_task", _fail)
    monkeypatch.setattr(w, "_requeue_task", _requeue)
    monkeypatch.setattr(worker_mod, "run_pipeline", _boom)
    monkeypatch.setattr(worker_mod, "notify_task_failed", lambda *a, **k: asyncio.sleep(0))
    monkeypatch.setattr(worker_mod, "notify_line_failed", lambda *a, **k: asyncio.sleep(0))
    monkeypatch.setattr(worker_mod, "find_item_by_canonical_or_url", lambda *a, **k: None)

    await w._process_task({
        "id": 999,
        "url": "note://private-1",
        "source": "web",
        "retry_count": 0,
        "chat_id": None,
        "message_id": None,
        "user_note": "my secret",
        "item_id": None,
    })
    assert len(failed_calls) == 1
    assert "本機模型" in failed_calls[0][1]
    assert requeued_calls == []
    assert notified == []


def test_stt_hotwords_and_silero_vad_helper(isolated_runtime, monkeypatch):
    """L1 verified STT helpers: hotword extraction & Silero VAD path discovery."""
    from app.local_ai.stt_worker import (
        default_silero_vad_path,
        extract_stt_hotwords,
        select_cpu_stt_backend,
    )

    hw = extract_stt_hotwords(
        title="Claude Code：用 CLAUDE.md、Harness 與 Sandbox 取代手動核准",
        tags=["Anthropic", "Claude Code", "Hook", "2026"],
        description="Deep dive on llama.cpp and FastAPI exit code 2",
    )
    assert "Anthropic" in hw
    assert "Claude Code" in hw
    assert "CLAUDE.md" in hw
    assert "Harness" in hw
    assert "Sandbox" in hw

    model_dir = isolated_runtime / "sherpa-onnx-qwen3-asr-0.6B-int8"
    model_dir.mkdir(parents=True)
    vad_file = isolated_runtime / "silero_vad.onnx"
    vad_file.write_bytes(b"vad")
    monkeypatch.delenv("OMNIKEEP_STT_VAD_PATH", raising=False)
    assert default_silero_vad_path(model_dir) == vad_file

    # Without any *.onnx inside model_dir, auto selects faster_whisper
    assert select_cpu_stt_backend("auto", model_dir=model_dir) == "faster_whisper"


def test_sync_discovered_endpoints_prunes_orphans_binds_8090_and_respects_tombstones(isolated_runtime, monkeypatch):
    """Startup auto-sync: prune orphan ai_slots, create concrete :8090 connection, replace stale Ollama brain,
    preserve embeddings slot, and respect endpoint tombstones on re-sync."""
    from app.local_ai.discovery import DiscoveredEndpoint, DiscoveredModel
    from app.local_ai.managed_connections import sync_discovered_endpoints

    monkeypatch.setenv("OMNIKEEP_LOCAL_AI", "on")
    monkeypatch.setenv("OMNIKEEP_LOCAL_AI_STATE_STORE", "memory")

    # Seed realistic DB state: cloud connection, Ollama connection with dead qwen3:8b in brain + live embed in embeddings,
    # plus orphan slot rows pointing to deleted connection IDs 14 & 16
    c_cloud = ai_connections.create({
        "card": "custom", "label": "Cloud Free", "base_url": "https://api.example.com/v1",
        "model": "gemma-4-31b-it", "enabled": True,
    }, cloud_consent=True)
    c_ollama = ai_connections.create({
        "card": "ollama", "label": "本機 Ollama", "base_url": "http://127.0.0.1:11434",
        "model": "qwen3:8b", "enabled": True,
    }, cloud_consent=True)
    with closing(database.get_db_connection()) as db:
        db.execute("PRAGMA foreign_keys = OFF")
        with db:
            db.execute("DELETE FROM ai_slots")
            db.execute("INSERT INTO ai_slots (slot, position, connection_id, model) VALUES ('analysis', 0, 16, '')")
            db.execute("INSERT INTO ai_slots (slot, position, connection_id, model) VALUES ('analysis', 1, ?, '')", (c_cloud.id,))
            db.execute("INSERT INTO ai_slots (slot, position, connection_id, model) VALUES ('brain', 0, 14, '')")
            db.execute("INSERT INTO ai_slots (slot, position, connection_id, model) VALUES ('brain', 1, ?, 'qwen3:8b')", (c_ollama.id,))
            db.execute("INSERT INTO ai_slots (slot, position, connection_id, model) VALUES ('embeddings', 0, ?, 'qwen3-embedding:8b')", (c_ollama.id,))
            db.execute("INSERT INTO ai_slots (slot, position, connection_id, model) VALUES ('radar', 0, ?, '')", (c_cloud.id,))

    ep_8090 = DiscoveredEndpoint(
        host="127.0.0.1", port=8090, base_url="http://127.0.0.1:8090", engine_kind="llamacpp",
        confidence="high", score=100, total_slots=1, build_info="b13007", safe_flags={"t": 8},
        models=[DiscoveredModel("qwen4-heretic", "chat", "local", "ok", loaded=True, vision=True, ctx_tokens=65536)],
    )
    ep_ollama = DiscoveredEndpoint(
        host="127.0.0.1", port=11434, base_url="http://127.0.0.1:11434", engine_kind="ollama",
        confidence="high", score=95, total_slots=1,
        models=[DiscoveredModel("qwen3-embedding:8b", "embedding", "local", "ok", loaded=True)],
    )

    res = sync_discovered_endpoints([ep_8090, ep_ollama])
    assert res["orphans_pruned"] == 2
    assert res["created"] is True
    assert res["model"] == "qwen4-heretic"
    assert res["base_url"] == "http://127.0.0.1:8090/v1"
    assert set(res["bound_slots"]) == {"analysis", "brain", "radar"}

    cid_8090 = res["connection_id"]
    assert cid_8090 is not None
    conn_8090 = ai_connections.get_connection(cid_8090)
    assert conn_8090 is not None
    assert conn_8090.card == "custom" and conn_8090.kind == "openai" and conn_8090.origin == ""
    assert conn_8090.model == "qwen4-heretic" and conn_8090.caps.get("vision") is True

    slots_after = ai_connections.slots()
    # Orphan IDs 14 & 16 gone, :8090 at position 0 in analysis/brain/radar
    assert [e["connection_id"] for e in slots_after["analysis"]] == [cid_8090, c_cloud.id]
    assert [e["connection_id"] for e in slots_after["brain"]] == [cid_8090]  # stale qwen3:8b replaced!
    assert [e["connection_id"] for e in slots_after["radar"]] == [cid_8090, c_cloud.id]
    # embeddings slot completely untouched!
    assert slots_after["embeddings"] == [{"connection_id": c_ollama.id, "model": "qwen3-embedding:8b"}]

    # Re-running sync is idempotent (no duplicate connection, no re-bind)
    res2 = sync_discovered_endpoints([ep_8090, ep_ollama])
    assert res2["created"] is False and res2["bound_slots"] == [] and res2["connection_id"] == cid_8090

    # Deleting the managed connection writes endpoint tombstone; subsequent sync MUST NOT recreate it (C3)
    assert ai_connections.delete(cid_8090) is True
    res3 = sync_discovered_endpoints([ep_8090, ep_ollama])
    assert res3["connection_id"] is None and res3["created"] is False


@pytest.mark.asyncio
async def test_probe_endpoint_to_sync_no_duplicate_v1_and_self_heals_v1_v1(isolated_runtime, monkeypatch):
    """Regression: real probe_endpoint() returns `http://127.0.0.1:8090/v1` for llama.cpp;
    sync_discovered_endpoints must NOT produce `/v1/v1` and must self-heal legacy `/v1/v1` without tombstoning."""
    from app.local_ai.managed_connections import sync_discovered_endpoints

    monkeypatch.setenv("OMNIKEEP_LOCAL_AI", "on")
    monkeypatch.setenv("OMNIKEEP_LOCAL_AI_STATE_STORE", "memory")

    tr = _FakeTransport({
        (8090, "__decoy__"): ProbeResponse(404, {"content-type": "application/json"}, b'{"error":"not found"}'),
        (8090, "/health"): ProbeResponse(200, {"content-type": "application/json"}, b'{"status":"ok"}'),
        (8090, "/props"): ProbeResponse(
            200,
            {"content-type": "application/json"},
            json.dumps({
                "build_info": "b13007",
                "total_slots": 1,
                "is_sleeping": False,
                "default_generation_settings": {"n_ctx": 65536},
                "modalities": {"vision": True},
            }).encode("utf-8"),
        ),
        (8090, "/v1/models"): ProbeResponse(
            200,
            {"content-type": "application/json"},
            json.dumps({"object": "list", "data": [{"id": "qwen4-heretic", "object": "model", "owned_by": "llamacpp"}]}).encode("utf-8"),
        ),
    })

    ep = await probe_endpoint("127.0.0.1", 8090, tr)
    assert ep is not None
    assert ep.base_url == "http://127.0.0.1:8090/v1"

    res = sync_discovered_endpoints([ep])
    assert res["base_url"] == "http://127.0.0.1:8090/v1"
    cid = res["connection_id"]
    assert cid is not None
    conn = ai_connections.get_connection(cid)
    assert conn is not None and conn.base_url == "http://127.0.0.1:8090/v1"

    # Simulate a previously affected managed row with duplicate `/v1/v1` -> must self-heal with zero tombstones
    with closing(database.get_db_connection()) as db, db:
        db.execute("UPDATE ai_connections SET base_url = ? WHERE id = ?", ("http://127.0.0.1:8090/v1/v1", cid))
    register_managed_connection(
        cid,
        base_url="http://127.0.0.1:8090/v1/v1",
        engine_kind="llamacpp",
        label=conn.label,
        model=conn.model,
        enabled=conn.enabled,
    )
    res_heal = sync_discovered_endpoints([ep])
    assert res_heal["connection_id"] == cid
    healed = ai_connections.get_connection(cid)
    assert healed is not None and healed.base_url == "http://127.0.0.1:8090/v1"
    assert list_tombstones() == {}





