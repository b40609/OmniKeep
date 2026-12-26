"""Regression tests for retiring Inception (Mercury API winds down 2026-12-28)."""
import asyncio
import json
from contextlib import closing
from datetime import datetime, timezone

import httpx2
import pytest
from openai import AsyncOpenAI, DefaultAsyncHttpxClient

from app import ai_connections, ai_status, catalog_remote, provider_catalog, providers, secret_box
from app.database import get_db_connection
from app.providers.chain import ChainProvider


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
        ai_connections.create({"card": "inception", "key": "fake-new-key-0001"})
    assert "card" in exc.value.errors


def test_existing_inception_connection_can_still_be_managed_and_removed():
    conn_id = _seed_legacy_inception_row(enabled=1, add_to_analysis=True)
    backup = ai_connections.create({"card": "requesty", "key": "fake-backup-key-0002"}, slot="analysis")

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
    backup = ai_connections.create({"card": "requesty", "key": "fake-backup-key-0002"}, slot="analysis")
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

    result = asyncio.run(chain.generate_json("測試"))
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
        result2 = asyncio.run(chain.generate_json("測試二"))
        assert result2["title_l1"] == "備援成功"
        assert calls == ["api.inceptionlabs.ai", "router.requesty.ai"]
        assert ai_status.unusable(f"c{conn_id}") is True
        assert ai_status.snapshot()[f"c{conn_id}"]["cooldown_seconds"] >= 590

    assert ai_connections.get_connection(backup.id) is not None
