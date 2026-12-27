import contextlib
import json
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

from app import ai_connections as ac
from app import database as db
from app import mcp_server as mcp
from app import network, pipeline, providers, vector
from app import provider_catalog as pc
from app.config import settings
from app.main import app
from app.parsers import cookie_manager, reel
from app.queue.worker import TaskWorker
from app.routers import ingest
from scripts import reanalyze_items as batch


@pytest.fixture
def calls(monkeypatch):
    monkeypatch.setattr(ac, "_ollama_expected", lambda *a: False)
    monkeypatch.setattr(settings, "PROTECT_CLOUD_INPUTS", True)
    providers.reset_providers()
    seen = []

    async def capture(self, request, **kw):
        await request.aread()
        seen.append((request.url.host, request.url.path, request.content.decode()))
        reply = {
            "title_l1": "Demo",
            "summary_l1": "Synthetic evidence",
            "deep_analysis": "Detailed result",
            "category_name": "Inbox",
            "tech_tags": [],
        }
        return (httpx2 if isinstance(self, httpx2.AsyncClient) else httpx).Response(
            200,
            request=request,
            json={
                "data": [],
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": json.dumps(reply)},
                        "finish_reason": "stop",
                    }
                ],
            },
        )

    try:
        import httpx2
    except ImportError:
        httpx2 = httpx
    monkeypatch.setattr(httpx2.AsyncClient, "send", capture)
    monkeypatch.setattr(httpx.AsyncClient, "send", capture)
    return seen


def test_api(calls):
    with TestClient(app, headers={"X-API-Key": settings.API_KEY}) as c:
        assert ac.needs_setup() and not ac.list_connections()
        url = (pc.card("flm") or {})["base_url"]
        for card in [x["id"] for x in pc.CARDS if x.get("no_signup")]:
            assert c.post("/api/ai/test", json={"card": card}).json()["ok"] is False
            assert c.post("/api/ai/connections", json={"card": card}).status_code == 400

        assert not calls
        body = {"card": "custom", "model": "auto", "base_url": url}
        assert not c.post("/api/ai/test", json=body).json()["ok"]
        assert c.post("/api/ai/connections", json={**body, "slot": "analysis"}).status_code == 400
        assert ac.needs_setup() and not calls


def test_flat(calls):
    with TestClient(app, headers={"X-API-Key": settings.API_KEY}) as c:
        vals = {"OPENAI_BASE_URL": (pc.card("kilo") or {})["base_url"], "PRIMARY_MODEL": (pc.card("kilo") or {})["model"]}
        assert ac.needs_setup()

        assert not c.post("/api/settings/check/llm", json={"values": vals}).json()["ok"]
        assert c.put("/api/settings", json={"values": vals}).status_code == 400
        assert ac.needs_setup() and not calls
        for field in ("OPENAI_API_KEY", "GEMINI_API_KEYS"):
            result = c.put("/api/settings", json={"values": {field: "synthetic-credential"}})
            assert result.status_code == 400 and "第三方" in result.text
        assert not calls


@pytest.mark.parametrize("exit_name", ["mcp", "batch", "annotate"])
async def test_mcp_batch(calls, monkeypatch, exit_name):
    monkeypatch.setattr(
        pipeline,
        "parse_web_page",
        AsyncMock(
            return_value={
                "title": "FAKETITLE",
                "content_raw": "FAKERAW " * 18,
                "used_cookies_or_auth": True,
                "http_status": 200,
            }
        ),
    )
    item = await pipeline.run_pipeline("https://example.org/post", page_description="FAKESUMMARY", user_note="FAKENOTE")
    assert item["analysis_status"] == "private"
    row = item["id"]
    assert not calls

    if exit_name == "mcp":
        for name, args in [
            ("list_recent_items", {}),
            ("get_item_detail", {"item_id": row, "include_raw": True}),
            ("read_sql_query", {"query": "select content_raw from items"}),
            ("read_sql_query", {"query": "WITH x AS (select * from main.items) select content_raw from x"}),
            ("hybrid_search_brain", {"query": "unrelated"}),
        ]:
            assert name in mcp.resolve_tool_names("core")
            result = str(await mcp.mcp.call_tool(name, args))
            assert mcp.MCP_DISABLED_MESSAGE in result
            assert not any(x in result for x in ["FAKETITLE", "FAKESUMMARY", "FAKENOTE", "FAKERAW", row])
        return
    conn = ac.create({"card": "flm"}, slot="analysis", cloud_consent=True)
    out = Path(settings.DATABASE_PATH).parent / "backup"
    if exit_name == "batch":
        batch.write_backup(out, batch.candidates())
        await batch.run(conn.id, out, 1, 1, 1)
    else:
        from scripts import annotate_sources as ann

        db.update_item_field(
            row, {"deep_analysis": "- 這個句子包含至少三十個中文字，這樣才可以用來確認引用標記的行為以及附註。"}
        )
        await ann.run(conn.id, out, 1, 1, 1)
    assert not calls


@pytest.mark.parametrize("mode", ["sync", "cookie", "retry", "async", "public"])
@pytest.mark.parametrize("populated", [False, True])
async def test_video(calls, monkeypatch, mode, populated):
    from app import outbound
    if populated:
        db.save_item({"url": "https://example.org/seed"})
        with contextlib.closing(db.get_db_connection()) as sql, sql:
            sql.execute("UPDATE ai_meta SET key='prior' WHERE key='capture_v1'")
        db.init_db()
    ac.create({"card": "jarvisclaw", "min_interval": 0.1}, slot="analysis", cloud_consent=True)

    class Y:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def extract_info(self, *a, **kw):
            if "cookiefile" in self.opts and mode == "retry":
                raise RuntimeError("fake failure")
            return {"title": "Video", "description": "FAKEVIDEO"}

    @contextlib.contextmanager
    def cookies(url):
        if mode in ("cookie", "retry"):
            cookie_manager.mark_authenticated_fetch()
            yield {"cookiefile": "dummy"}
        else:
            yield {}

    def frame(source, target, *a):
        Path(target).write_bytes(b"SYNTHETIC_FRAME" * 100)
        return True

    for name, val in dict(
        PublicYoutubeDL=Y,
        ytdlp_cookie_opts=cookies,
        extract_scene_tile=frame,
        extract_audio_stream=frame,
        transcribe_local_whisper=lambda *a, **kw: "",
    ).items():
        monkeypatch.setattr(reel, name, val)
    monkeypatch.setattr(
        pipeline,
        "_analyze_with_guardrails",
        AsyncMock(return_value={"title_l1": "demo", "summary_l1": "analysis", "deep_analysis": "ok", "tech_tags": []}),
    )
    monkeypatch.setattr(vector, "generate_embedding_with_model", AsyncMock(return_value=([], "")))
    monkeypatch.setattr(TaskWorker, "_trigger_completion_notification", AsyncMock())

    url = "https://www.instagram.com/reel/C99999999" + mode + "/"
    req = ingest.IngestRequest(
        url=url, page_title="PRIVATEHINT" if mode in ("sync", "async") else None, async_mode=mode == "async"
    )
    response = await ingest.ingest_url(req)
    if mode == "async":
        task = db.get_ingest_task(response["task_id"])
        assert task is not None
        await TaskWorker()._process_task(task)
    item = db.find_item_by_canonical_or_url(url) or {}
    audio = any("transcriptions" in p and "SYNTHETIC_FRAME" in body for h, p, body in calls)
    image = any("data:image/jpeg;base64" in body for h, p, body in calls)
    allowed = populated or mode == "public"
    assert (audio, image) == (allowed, allowed)
    assert (item.get("analysis_status") == "private") is not allowed
    assert outbound.access(item["id"]) == ("public" if mode == "public" else "private")


async def test_radar_private(calls, monkeypatch):
    import uuid

    from app.radar import pregate
    from app.radar import scheduler as sc
    from app.radar.adapters import github

    ac.create({"card": "ovh"}, slot="embeddings", cloud_consent=True)
    mocksrc = {
        "id": "fake",
        "source_type": "github",
        "url": "https://github.com/search?q=demo",
        "name": "Demo",
        "tier": 2,
    }
    monkeypatch.setattr(sc, "get_all_radar_sources", lambda **kw: [mocksrc])
    monkeypatch.setattr(sc, "_analyze_candidate", AsyncMock(return_value=None))
    monkeypatch.setattr(pregate, "get_interest_profile", lambda: "synthetic topic")
    monkeypatch.setattr(settings, "GITHUB_TOKEN", uuid.uuid4().hex)
    outbound = []

    class Fake:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, url, headers):
            assert "Authorization" in headers
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "full_name": "demo/hidden",
                            "html_url": "https://github.com/demo/hidden",
                            "description": "HIDDEN_DESCRIPTION",
                            "private": True,
                            "visibility": "private",
                        }
                    ]
                },
            )

        async def post(self, url, **kwargs):
            payload = kwargs["json"]
            inputs = payload["input"]
            outbound.append((url, "HIDDEN_DESCRIPTION" in str(inputs)))
            return httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.1] * payload["dimensions"]}]})

    monkeypatch.setattr(github, "public_http_client", lambda **kw: Fake())
    monkeypatch.setattr(network, "public_http_client", lambda **kw: Fake())
    await sc.run_radar_cycle(force=True, auto_digest=False)

    assert not any(flag for url, flag in outbound)


def test_saved_override(calls):
    with TestClient(app, headers={"X-API-Key": settings.API_KEY}) as c:
        r = c.post("/api/ai/connections", json={"card": "flm", "slot": "analysis", "cloud_consent": True})
        ident = r.json()["connection"]["id"]
        url = "/api/ai/connections/" + str(ident)
        values = {"base_url": (pc.card("jarvisclaw") or {})["base_url"], "model": "auto/free"}

        assert not c.post(url + "/test", json=values).json()["ok"]
        assert c.patch(url, json=values).status_code == 400
        assert not calls
        assert c.patch(url, json={**values, "cloud_consent": True}).status_code == 200


async def test_digest(calls):
    from app.radar import digest

    ac.create({"card": "flm"}, slot="analysis", cloud_consent=True)
    rows = [
        db.save_item(
            {
                "source_type": "web",
                "url": "https://example.org/" + st,
                "title_l1": "TITLE" + st,
                "summary_l1": "SUMMARY" + st,
                "analysis_status": st,
            }, capture="private" if st == "private" else "public"
        )
        for st in ("private", "done")
    ]
    assert not (await digest.generate_radar_digest(rows[:1]))["success"] and not calls
    result = await digest.generate_radar_digest(rows)
    assert result["item_count"] == 1 and all("SUMMARYprivate" not in x for h, p, x in calls)

def test_library_policy_is_fixed_and_independent_of_import_fields(calls):
    from app import outbound
    import sqlite3

    with contextlib.closing(db.get_db_connection()) as conn, conn:
        conn.execute("UPDATE ai_meta SET key='old-version' WHERE key='capture_v1'")
        conn.execute("INSERT INTO items(id,url,source_type,title_l1,summary_l1,tech_tags) "
                     "VALUES ('before','https://example.org/before','web','old','test','[]')")
    db.init_db()
    assert outbound.existing_library() and outbound.access("before") == "unknown"
    with contextlib.closing(db.get_db_connection()) as conn, contextlib.closing(sqlite3.connect(":memory:")) as archive:
        conn.backup(archive)
        record = dict(conn.execute("SELECT * FROM items WHERE id='before'").fetchone())
        record.update(url="https://example.org/new", id="after", origin="import", capture="legacy")
        db.save_item_if_new(record)
        db.init_db()
        assert outbound.access("after") == "unknown"
        db.save_item({**record, "url": "https://example.org/before"})
        assert outbound.access("before") == "unknown"
        archive.backup(conn)
    db.init_db()
    assert outbound.existing_library() and outbound.access("before") == "unknown"
    assert outbound.access(db.save_item_if_new(record)) == "unknown"


async def test_empty_library_cannot_relax_policy_by_disabling_profile_protection(monkeypatch, calls):
    from app import outbound

    monkeypatch.setattr(settings, "PROTECT_CLOUD_INPUTS", False)
    ac.create({"card": "flm"}, slot="analysis", cloud_consent=True)
    for auth, status, label in [(True, 200, "private"), (False, 403, "unknown")]:
        page = dict(title="synthetic", content_raw="example " * 70, http_status=status, used_cookies_or_auth=auth)
        monkeypatch.setattr(pipeline, "parse_web_page", AsyncMock(return_value=page))
        result = await pipeline.run_pipeline("https://example.org/" + label)
        assert outbound.access(result["id"]) == label
        assert not calls


async def test_direct_provider_call_has_no_authority(calls):
    from app import outbound

    conn = ac.create({"card": "flm"}, cloud_consent=True)
    provider = providers.build_provider(conn)
    with pytest.raises(outbound.Blocked):
        await provider.generate_text("unclassified")
    assert not calls
    await outbound.run(outbound.Source("受控測試"), provider.generate_text, "sample")
    assert len(calls) == 1
    from app.providers.openai_compatible import OpenAICompatibleProvider
    assert isinstance(provider, OpenAICompatibleProvider)
    provider.client.base_url = "https://example.org/v1"
    with pytest.raises(outbound.Blocked):
        await outbound.run(outbound.Source("受控測試"), provider.generate_text, "sample")
    assert len(calls) == 1


async def test_upgrade_old_ai_mcp_search_and_restore(calls, monkeypatch):
    """Restore both the existing-library policy and its approved service destinations."""
    from app import backup, outbound

    monkeypatch.setattr(settings, "BACKUP_SINK", "local")
    conn = ac.create({"card": "flm"}, slot="analysis", cloud_consent=True)
    with contextlib.closing(db.get_db_connection()) as sql, sql:
        sql.execute("UPDATE ai_meta SET key='before-'||key WHERE key IN ('capture_v1','outbound_v1','mcp_access_v1',?)",
                    ("outbound:" + conn.status_key,))
        for ident, status in (("old", "done"), ("secret", "private")):
            sql.execute("INSERT INTO items(id,url,source_type,title_l1,summary_l1,tech_tags,analysis_status) "
                        "VALUES (?,?,?,?,?,?,?)", (ident, "https://example.org/" + ident, "web",
                                                   "SYNTHETIC" + ident, "demo", "[]", status))
    for _ in range(2):
        db.init_db()
        ac.migrate_legacy()
    old = db.get_item_by_id("old")
    assert old and outbound.existing_library() and outbound.access("old") == "unknown"
    assert outbound.access("secret") == "private"
    assert [i["id"] for i in db.get_items(query="SYNTHETICold")] == ["old"]
    assert "SYNTHETICold" in await mcp.get_item_detail("old")
    provider = providers.build_provider(conn)
    await outbound.run(old, provider.generate_text, old["title_l1"])
    assert len(calls) == 1 and "SYNTHETICold" in calls[0][2]
    new_id = db.save_item({"url": "https://example.org/unknown", "title_l1": "SYNTHETICunknown"})
    public_id = db.save_item({"url": "https://example.org/public", "title_l1": "SYNTHETICpublic"}, capture="public")
    archive = backup.run_backup()["file_path"]
    db.save_item({**old, "title_l1": "changed"})
    assert outbound.access("old") == "unknown"
    backup.restore_backup(archive)
    db.init_db()
    ac.migrate_legacy()
    assert [outbound.access(i) for i in ("old", "secret", new_id, public_id)] == [
        "unknown", "private", "unknown", "public"]
    imported = db.save_item_if_new({**old, "id": "copy", "url": "https://example.org/copy", "capture": "legacy"})
    assert imported and outbound.access(imported) == "unknown"
    assert db.save_item_if_new(old) is None and outbound.existing_library() and outbound.access("old") == "unknown"
    for sql in ("SELECT title_l1 FROM main.items", "SELECT title_l1 FROM items_fts"):
        text = await mcp.read_sql_query(sql)
        assert "SYNTHETICold" in text and "SYNTHETICpublic" in text
        assert "SYNTHETICsecret" in text and "SYNTHETICunknown" in text
    await outbound.run(db.get_item_by_id("secret"), provider.generate_text, "approved library")
    assert len(calls) == 2


async def test_missing_fetch_evidence_is_never_public(calls, monkeypatch):
    from app import outbound

    ac.create({"card": "flm"}, slot="analysis", cloud_consent=True)
    monkeypatch.setattr(pipeline, "parse_web_page", AsyncMock(return_value={
        "title": "Unknown", "content_raw": "Synthetic " * 40, "http_status": None}))
    item = await pipeline.run_pipeline("https://example.org/uncertain")
    assert outbound.access(item["id"]) == "unknown" and not calls


async def test_gemini_sdk_is_checked_before_first_call_and_retry(calls):
    from app import outbound
    from app.providers.gemini import genai_client, vertex_generate

    client = genai_client("synthetic", vertexai=True)
    assert client._api_client._http_options.base_url == outbound.VERTEX
    with pytest.raises(outbound.Blocked):
        await vertex_generate(client, model="test", contents=["never"])
    assert not calls


@pytest.mark.parametrize("populated", [True, False])
async def test_library_policy_is_decided_before_new_login_capture_and_survives_restore(
        calls, monkeypatch, populated):
    from app import backup, outbound
    from app.radar import digest
    from scripts import annotate_sources

    monkeypatch.setattr(settings, "BACKUP_SINK", "local")
    monkeypatch.setattr(settings, "PROTECT_CLOUD_INPUTS", False)
    if populated:
        db.save_item({"url": "https://example.org/first", "title_l1": "Earlier"})
    with contextlib.closing(db.get_db_connection()) as sql, sql:
        sql.execute("UPDATE ai_meta SET key='pre-'||key WHERE key IN ('capture_v1','mcp_access_v1')")
    db.init_db()
    conn = ac.create({"card": "flm", "min_interval": 0.1}, slot="analysis", cloud_consent=True)
    url = "https://example.org/members"
    page = {"title": "MemberArticle", "content_raw": "MemberArticle " * 35,
            "http_status": 200, "used_cookies_or_auth": True}
    monkeypatch.setattr(pipeline, "parse_web_page", AsyncMock(return_value=page))
    monkeypatch.setattr(vector, "generate_embedding_with_model", AsyncMock(return_value=([], "")))
    result = await pipeline.run_pipeline(url, is_sub_task=True)
    ident = result["id"]
    assert bool(calls) is populated
    assert outbound.access(ident) == "private"
    assert (result["analysis_status"] == "private") is not populated
    assert any(i["id"] == ident for i in db.get_items(query="MemberArticle"))
    db.update_item_field(ident, {"deep_analysis": "- 一篇至少三十個中文字的虛構說明，足夠用來驗證引用標記的批次分析是否會讀取這筆收藏。"})
    copy = db.save_item_if_new({"url": url + "-import", "title_l1": "Unverified"})
    assert copy
    assert outbound.access(copy) == "unknown"
    archive = backup.run_backup()["file_path"]
    for restore in (False, True):
        if restore:
            with contextlib.closing(db.get_db_connection()) as sql, sql:
                sql.execute("UPDATE ai_meta SET value=? WHERE key='capture_v1'",
                            ("strict" if populated else "existing",))
            backup.restore_backup(archive)
        for _ in range(2):
            db.init_db()
            ac.migrate_legacy()
        assert outbound.access(ident) == "private"
        assert outbound.visible(db.get_item_by_id(copy)) is populated
        assert (ident in str(await mcp.mcp.call_tool("get_item_detail", {"item_id": ident, "include_raw": True}))) is populated
        assert (ident in str(await mcp.mcp.call_tool("hybrid_search_brain", {"query": "MemberArticle"}))) is populated
        assert ("MemberArticle" in str(await mcp.mcp.call_tool("read_sql_query", {"query": "SELECT content_raw FROM main.items"}))) is populated
        assert any(i["id"] == ident for i in batch.candidates()) is populated
        assert any(i["id"] == ident for i in annotate_sources.candidates()) is populated
        calls.clear()
        outcome = await digest.generate_radar_digest([ident])
        assert outcome["success"] is populated and bool(calls) is populated
        calls.clear()
        if populated:
            await outbound.run(db.get_item_by_id(ident), providers.build_provider(conn).generate_text, "sample")
            assert len(calls) == 1
        else:
            with pytest.raises(outbound.Blocked):
                await outbound.run(db.get_item_by_id(ident), providers.build_provider(conn).generate_text, "sample")
            assert not calls


    out = Path(settings.DATABASE_PATH).parent
    calls.clear()
    await annotate_sources.run(conn.id, out / "annotations", 1, 1, 1)
    assert any("MemberArticle" in body for _, _, body in calls) is populated
    calls.clear()
    batch.write_backup(out / "batch", batch.candidates())
    await batch.run(conn.id, out / "batch", 1, 1, 1, only={ident})
    assert any("MemberArticle" in body for _, _, body in calls) is populated


def test_unreadable_or_invalid_policy_is_strict():
    import sqlite3
    from app import outbound

    with contextlib.closing(sqlite3.connect(":memory:")) as conn:
        assert not outbound.permits("private", conn)
        conn.execute("CREATE TABLE ai_meta(key TEXT, value TEXT)")
        assert not outbound.permits("unknown", conn)
        conn.execute("INSERT INTO ai_meta VALUES ('capture_v1','invalid')")
        assert not outbound.permits("private", conn)


def _old_cloud_connections(urls):
    for _ in urls:
        ac.create({"card": "flm"}, cloud_consent=True)
    with contextlib.closing(db.get_db_connection()) as sql, sql:
        sql.execute("DELETE FROM ai_meta WHERE key='outbound_v1' OR key LIKE 'outbound:c%'")
        for conn, url in zip(ac.list_connections(), urls, strict=True):
            sql.execute("UPDATE ai_connections SET base_url=? WHERE id=?", (url, conn.id))
    return ac.list_connections()


@pytest.mark.parametrize("first", ["https://AI.Example.org/v1", "https://ai.example.org:443/v1"])
async def test_upgrade_keeps_equivalent_chat_destination(calls, first):
    from app import outbound
    from app.providers.chain import ChainProvider, Member

    conns = _old_cloud_connections([first, "https://Second.example.org/v1", "https://third.example.org/v1"])
    ac.migrate_legacy()
    members = [Member(providers.build_provider(c), c.status_key, c.label) for c in conns]
    await outbound.run(outbound.Source("測試"), ChainProvider(members).generate_text, "sample")
    assert [call[0] for call in calls] == ["ai.example.org"]
    for other in ("https://other.example.org/v1", "https://ai.example.org:444/v1",
                  "http://ai.example.org/v1", "https://ai.example.org/V1"):
        async with httpx.AsyncClient(base_url=other) as client:
            with pytest.raises(outbound.Blocked):
                await outbound.run(outbound.Source("測試"), outbound.authorize_chat,
                                   client, conns[0].status_key, first)


def test_upgrade_health_recovers_after_failed_grant_write(calls, monkeypatch):
    import sqlite3
    from app import outbound

    conns = _old_cloud_connections([f"https://ai{i}.example.org/v1" for i in range(4)])
    pin = outbound.pin

    def fail_second(sql, key, url):
        if key == conns[1].status_key:
            raise sqlite3.OperationalError("database or disk is full")
        pin(sql, key, url)

    with monkeypatch.context() as patch:
        patch.setattr(outbound, "pin", fail_second)
        with TestClient(app) as client:
            response = client.get("/health")
            assert not any(outbound.is_pinned(c.status_key, c.base_url) for c in conns)
            assert response.status_code == 503
            assert response.json()["status"] == "degraded" and response.json()["ai_migration"] == "failed"
    with TestClient(app) as client:
        assert client.get("/health").json()["status"] == "healthy"
        assert all(outbound.is_pinned(c.status_key, c.base_url) for c in conns)
