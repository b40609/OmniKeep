"""Regression tests for retiring Inception (Mercury API winds down 2026-12-28)."""
import asyncio
import json
from contextlib import closing
from datetime import datetime, timezone
import time
from unittest.mock import AsyncMock, patch

import httpx2
import pytest
from openai import AsyncOpenAI, DefaultAsyncHttpxClient, Timeout

from app import ai_connections, ai_status, catalog_remote, pipeline, provider_catalog, providers, secret_box
from app.database import get_db_connection
from app.providers.chain import ChainProvider, Member
from app.providers.openai_compatible import (
    DEFAULT_CLOUD_READ_TIMEOUT,
    DEFAULT_CONNECT_TIMEOUT,
    DEFAULT_LOCAL_READ_TIMEOUT,
    DEFAULT_MAX_RETRIES,
    DEFAULT_POOL_TIMEOUT,
    DEFAULT_WRITE_TIMEOUT,
    OpenAICompatibleProvider,
)


def _seed_legacy_inception_row(enabled: int = 1, add_to_analysis: bool = True) -> int:
    now = datetime.now(timezone.utc).isoformat()
    with closing(get_db_connection()) as db, db:
        cur = db.execute(
            "INSERT INTO ai_connections (card, kind, label, base_url, model, key_enc, caps_json, "
            "min_interval, max_concurrency, origin, enabled, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "inception",
                "openai",
                "Inception（Mercury 3）",
                "https://api.inceptionlabs.ai/v1",
                "mercury-3",
                secret_box.encrypt("fake-retired-key-0001"),
                json.dumps({"json_mode": True, "embeddings": False}),
                1.0,
                2,
                "",
                enabled,
                now,
                now,
            ),
        )
        assert cur.lastrowid is not None
        conn_id = int(cur.lastrowid)
        if add_to_analysis:
            pos = db.execute("SELECT COUNT(*) FROM ai_slots WHERE slot = 'analysis'").fetchone()[0]
            db.execute(
                "INSERT INTO ai_slots (slot, position, connection_id, model) VALUES ('analysis', ?, ?, '')",
                (pos, conn_id),
            )
        from app import outbound
        outbound.migrate(db)
        return conn_id


def test_inception_is_removed_from_catalog_and_remote_export():
    listed = provider_catalog.catalog()
    assert "inception" not in {c["id"] for c in listed["cards"]}
    assert "inception" not in provider_catalog.GROUP_BY_CARD
    assert provider_catalog.card("inception") is None
    assert provider_catalog.guess_card("https://api.inceptionlabs.ai/v1") == "custom"

    on_disk = json.loads(catalog_remote.REPO_FILE.read_text(encoding="utf-8"))
    assert "inception" not in on_disk["cards"]
    assert "inception" not in on_disk["group_by_card"]
    assert on_disk == catalog_remote.export()


def test_creating_a_new_inception_connection_is_rejected():
    with pytest.raises(ai_connections.AIConfigError) as exc:
        ai_connections.create({"card": "inception", "key": "fake-new-key-0001"}, cloud_consent=True)
    assert "card" in exc.value.errors


def test_existing_inception_connection_can_still_be_managed_and_removed():
    conn_id = _seed_legacy_inception_row(enabled=1, add_to_analysis=True)
    backup = ai_connections.create({"card": "requesty", "key": "fake-backup-key-0002"}, slot="analysis", cloud_consent=True)

    legacy = ai_connections.get_connection(conn_id)
    assert legacy is not None
    desc = ai_connections.describe_connection(legacy)
    assert desc["card"] == "inception"
    assert desc["used_in"] == ["analysis"]

    ai_connections.set_slots({"analysis": [backup.id]})
    assert [entry["connection_id"] for entry in ai_connections.slots()["analysis"]] == [backup.id]

    disabled = ai_connections.update(conn_id, {"enabled": False})
    assert disabled.enabled is False

    assert ai_connections.delete(conn_id) is True
    assert ai_connections.get_connection(conn_id) is None


@pytest.mark.parametrize(
    "mode,expected_kind,expected_cd_min,expected_unusable_after_first",
    [
        ("conn_err", "connection", 1, True),
        ("404", "not_found", 20000, True),
        ("401", "auth", 0, False),
    ],
)
def test_chain_falls_back_when_retired_inception_fails(
    monkeypatch, mode, expected_kind, expected_cd_min, expected_unusable_after_first
):
    conn_id = _seed_legacy_inception_row(enabled=1, add_to_analysis=True)
    backup = ai_connections.create({"card": "requesty", "key": "fake-backup-key-0002"}, slot="analysis", cloud_consent=True)
    ai_status.forget()
    providers._limiters.clear()
    providers.reset_providers()

    good_json = json.dumps({"title_l1": "備援成功", "summary_l1": "由 Requesty 完成"}, ensure_ascii=False)
    calls = []

    async def handler(request: httpx2.Request) -> httpx2.Response:
        calls.append(request.url.host)
        if request.url.host == "api.inceptionlabs.ai":
            if mode == "conn_err":
                raise httpx2.ConnectError("connection refused", request=request)
            if mode == "404":
                return httpx2.Response(
                    404,
                    json={"error": {"message": "model not found", "type": "not_found_error"}},
                    request=request,
                )
            return httpx2.Response(
                401,
                json={"error": {"message": "Invalid API key", "type": "authentication_error"}},
                request=request,
            )
        return httpx2.Response(
            200,
            json={
                "id": "ok",
                "object": "chat.completion",
                "model": "google/gemma-4-31b-it",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": good_json}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
            },
            request=request,
        )

    transport = httpx2.MockTransport(handler)
    chain = providers.get_primary_provider()
    assert isinstance(chain, ChainProvider)
    for member in chain.members:
        member.provider.client = AsyncOpenAI(
            base_url=member.provider.base_url,
            api_key=member.provider.api_key,
            max_retries=0,
            http_client=DefaultAsyncHttpxClient(transport=transport),
        )

    from app import outbound
    result = asyncio.run(outbound.run(outbound.Source("測試"), chain.generate_json, "測試"))
    assert result["title_l1"] == "備援成功"
    assert calls == ["api.inceptionlabs.ai", "router.requesty.ai"]
    status = ai_status.get(f"c{conn_id}")
    snap = ai_status.snapshot().get(f"c{conn_id}", {})
    assert status["kind"] == expected_kind
    assert ai_status.unusable(f"c{conn_id}") is expected_unusable_after_first
    assert snap.get("cooldown_seconds", 0) >= expected_cd_min

    # Second consecutive 401 pauses Inception for 10 minutes (600s).
    if mode == "401":
        calls.clear()
        monkeypatch.setattr(chain.members[0].provider.limiter, "_min_interval", 0.01)
        monkeypatch.setattr(chain.members[0].provider.limiter, "_interval", 0.01)
        monkeypatch.setattr(chain.members[1].provider.limiter, "_min_interval", 0.01)
        monkeypatch.setattr(chain.members[1].provider.limiter, "_interval", 0.01)
        result2 = asyncio.run(outbound.run(outbound.Source("測試"), chain.generate_json, "測試二"))
        assert result2["title_l1"] == "備援成功"
        assert calls == ["api.inceptionlabs.ai", "router.requesty.ai"]
        assert ai_status.unusable(f"c{conn_id}") is True
        assert ai_status.snapshot()[f"c{conn_id}"]["cooldown_seconds"] >= 590

    assert ai_connections.get_connection(backup.id) is not None


def test_openai_provider_defaults_use_trace_calibrated_timeouts_and_no_sdk_retries():
    cloud = ai_connections.create({"card": "requesty", "key": "fake-cloud-key-0001"}, cloud_consent=True)
    cloud_provider = providers.build_provider(cloud)
    assert isinstance(cloud_provider, OpenAICompatibleProvider)
    assert cloud_provider.max_retries == DEFAULT_MAX_RETRIES == 0
    assert cloud_provider.client.max_retries == 0
    assert cloud_provider.client.timeout == Timeout(
        connect=DEFAULT_CONNECT_TIMEOUT,
        read=DEFAULT_CLOUD_READ_TIMEOUT,
        write=DEFAULT_WRITE_TIMEOUT,
        pool=DEFAULT_POOL_TIMEOUT,
    )
    assert cloud_provider.timeout.read == 360.0

    keyless = ai_connections.create({"card": "kilo"}, cloud_consent=True)
    keyless_provider = providers.build_provider(keyless)
    assert isinstance(keyless_provider, OpenAICompatibleProvider)
    assert isinstance(keyless_provider.client.timeout, Timeout)
    assert keyless_provider.client.timeout.read == 360.0
    assert keyless_provider.client.max_retries == 0
    assert keyless_provider.client._client.timeout.read == 360.0

    local = ai_connections.create({"card": "custom", "base_url": "http://127.0.0.1:8090/v1", "model": "local-model"}, cloud_consent=True)
    local_provider = providers.build_provider(local)
    assert isinstance(local_provider, OpenAICompatibleProvider)
    assert local_provider.timeout.read == DEFAULT_LOCAL_READ_TIMEOUT == 900.0
    assert local_provider.client.max_retries == 0

    proxy = ai_connections.create({"card": "freellmapi", "key": "fake-proxy-key-0001"}, cloud_consent=True)
    proxy_provider = providers.build_provider(proxy)
    assert isinstance(proxy_provider, OpenAICompatibleProvider)
    assert proxy_provider.timeout.read == DEFAULT_CLOUD_READ_TIMEOUT == 360.0


def _timeout_aware_transport(delays_by_host: dict[str, float], body_json: str, hits: list[str]) -> httpx2.MockTransport:
    """MockTransport that enforces request.extensions['timeout']['read'] like a real socket."""

    async def handler(request: httpx2.Request) -> httpx2.Response:
        host = request.url.host
        hits.append(host)
        read_timeout = (request.extensions.get("timeout") or {}).get("read")
        delay = delays_by_host.get(host, 0.0)
        if delay > 0:
            if isinstance(read_timeout, (int, float)) and read_timeout > 0:
                try:
                    await asyncio.wait_for(asyncio.sleep(delay), timeout=read_timeout)
                except asyncio.TimeoutError as exc:
                    raise httpx2.ReadTimeout(f"simulated read timeout after {read_timeout}s", request=request) from exc
            else:
                await asyncio.sleep(delay)
        return httpx2.Response(
            200,
            json=json.loads(body_json),
            request=request,
        )

    return httpx2.MockTransport(handler)


def test_hung_host_times_out_once_and_pipeline_saves_via_backup():
    hung_id = _seed_legacy_inception_row(enabled=1, add_to_analysis=True)
    ai_connections.create({"card": "requesty", "key": "fake-backup-key-0002"}, slot="analysis", cloud_consent=True)
    ai_status.forget()
    providers._limiters.clear()
    providers.reset_providers()

    good_json = json.dumps(
        {
            "title_l1": "逾時切換成功",
            "summary_l1": "主機掛住不回應後，由 Requesty 接手並成功寫入資料庫。",
            "category": "Tech",
            "tech_tags": ["timeout"],
            "deep_analysis": "主機逾時 1 次即切換。",
            "priority": 3,
            "key_takeaways": ["不放大重試"],
            "action_items": [],
            "source_credibility": "medium",
        },
        ensure_ascii=False,
    )
    completion = json.dumps(
        {
            "id": "ok-after-timeout",
            "object": "chat.completion",
            "model": "google/gemma-4-31b-it",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": good_json}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 30, "completion_tokens": 20, "total_tokens": 50},
        },
        ensure_ascii=False,
    )
    hits: list[str] = []
    transport = _timeout_aware_transport({"api.inceptionlabs.ai": 2.5, "router.requesty.ai": 0.0}, completion, hits)

    chain = providers.get_primary_provider()
    assert isinstance(chain, ChainProvider)
    short_timeout = Timeout(connect=0.25, read=0.25, write=0.25, pool=0.25)
    for member in chain.members:
        member.provider.client = AsyncOpenAI(
            base_url=member.provider.base_url,
            api_key=member.provider.api_key,
            timeout=short_timeout,
            max_retries=DEFAULT_MAX_RETRIES,
            http_client=DefaultAsyncHttpxClient(transport=transport, timeout=short_timeout),
        )

    fake_parsed = {
        "kind": "web",
        "url": "https://example.com/hung-host-test",
        "source_type": "web",
        "content_raw": "測試主機掛住不回應時的逾時與自動切換存檔流程。",
        "cover_image": "",
        "author": "Tester",
        "title": "Hung Host Test",
        "original_title": "Hung Host Test",
        "raw_html": "",
        "fallback_summary": "fallback",
        "description": "desc",
        "fetch_failed": False,
        "blocked": False,
        "reason_line": "",
        "truncation_note": "",
        "http_status": 200,
        "redirect_urls": [],
    }
    t0 = time.monotonic()
    with patch("app.pipeline.parse_url", new=AsyncMock(return_value=fake_parsed)), \
         patch("app.vector.generate_embedding_with_model", new=AsyncMock(return_value=([0.0] * 8, "mock-embed"))):
        item = asyncio.run(pipeline.run_pipeline(fake_parsed["url"]))
    elapsed = time.monotonic() - t0

    from app.database import get_item_by_id
    stored = get_item_by_id(item["id"])
    assert stored is not None and stored["title_l1"] == "逾時切換成功"
    assert hits == ["api.inceptionlabs.ai", "router.requesty.ai"]  # max_retries=0: only 1 hung attempt before failover
    assert elapsed < 1.5
    status = ai_status.get(f"c{hung_id}")
    assert status["kind"] == "connection"
    assert ai_status.unusable(f"c{hung_id}") is True
    assert ai_status.snapshot()[f"c{hung_id}"]["cooldown_seconds"] >= 1


def test_slow_but_healthy_response_within_timeout_is_not_cut_off():
    conn = ai_connections.create({"card": "requesty", "key": "fake-slow-key-0003"}, slot="analysis", cloud_consent=True)
    ai_status.forget()
    providers._limiters.clear()
    providers.reset_providers()

    good_json = json.dumps({"title_l1": "慢回應完整通過", "summary_l1": "在逾時內成功完成"}, ensure_ascii=False)
    completion = json.dumps(
        {
            "id": "slow-ok",
            "object": "chat.completion",
            "model": "google/gemma-4-31b-it",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": good_json}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 25, "completion_tokens": 15, "total_tokens": 40},
        },
        ensure_ascii=False,
    )
    hits: list[str] = []
    transport = _timeout_aware_transport({"router.requesty.ai": 0.25}, completion, hits)
    provider = providers.build_provider(conn)
    assert isinstance(provider, OpenAICompatibleProvider)
    short_timeout = Timeout(connect=0.8, read=0.8, write=0.8, pool=0.8)
    provider.client = AsyncOpenAI(
        base_url=provider.base_url,
        api_key=provider.api_key,
        timeout=short_timeout,
        max_retries=DEFAULT_MAX_RETRIES,
        http_client=DefaultAsyncHttpxClient(transport=transport, timeout=short_timeout),
    )

    t0 = time.monotonic()
    from app import outbound
    result = asyncio.run(outbound.run(outbound.Source("測試"), provider.generate_json, "慢一點但正常"))
    elapsed = time.monotonic() - t0

    assert result["title_l1"] == "慢回應完整通過"
    assert hits == ["router.requesty.ai"]
    assert elapsed >= 0.22
    assert ai_status.get(conn.status_key)["ok"] is True
