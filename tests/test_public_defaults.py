"""First-run defaults should not apply one developer's preferences to others."""

from contextlib import closing

from pathlib import Path

from fastapi.testclient import TestClient

from app import llm_gateway, security
from app.config import Settings, settings
from app.main import app
from app.database import (
    add_category,
    get_all_categories,
    get_all_radar_sources,
    get_db_connection,
    get_radar_settings,
    init_db,
)


def test_new_install_starts_local_with_radar_opt_in():
    assert Settings.model_fields["HOST"].default == "127.0.0.1"
    # The browser on the same machine goes straight in; other devices still need the key.
    assert Settings.model_fields["LOCAL_AUTO_LOGIN"].default is True
    assert Settings.model_fields["RADAR_ENABLED"].default is False


def test_new_install_offers_neutral_categories_and_disabled_sources(isolated_runtime):
    assert [cat["name"] for cat in get_all_categories()] == ["文章", "影片", "工具", "筆記"]
    sources = get_all_radar_sources()
    assert len(sources) == 4
    assert all(not src["is_active"] for src in sources)
    assert get_radar_settings()["enabled"] is False  # background scans are opt-in


def test_restart_preserves_user_deleted_defaults(isolated_runtime):
    with closing(get_db_connection()) as conn, conn:
        conn.execute("DELETE FROM categories")
        conn.execute("DELETE FROM radar_sources")
    init_db()
    assert get_all_categories() == []
    assert get_all_radar_sources() == []

    add_category("我的分類")
    init_db()
    assert [cat["name"] for cat in get_all_categories()] == ["我的分類"]


def test_failure_windows(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(security, "monotonic", lambda: now[0])
    client = TestClient(app)
    for n in range(10):
        assert client.get("/api/items", headers={"X-Forwarded-For": str(n)}).status_code == 401
    assert client.get("/api/items").status_code == 429
    for _ in range(5):
        assert client.post("/api/session/pair", json={"code": "bad"}).status_code == 400
    assert client.post("/api/session/pair", json={"code": "bad"}).status_code == 429
    other = TestClient(app, client=("192.0.2.1", 1234))
    assert other.get("/api/items").status_code == 401
    now[0] += 61
    assert client.get("/api/items").status_code == 401
    assert client.post("/api/session/pair", json={"code": "bad"}).status_code == 400


def test_experimental_routes_closed_but_backup_independent(tmp_path):
    client = TestClient(app, headers={"X-API-Key": settings.API_KEY})
    for path in ("/api/watch/targets", "/api/watch/proposals", "/api/evaluations"):
        assert client.get(path).status_code == 404
    assert client.post("/api/items/example/evaluate").status_code == 404
    assert client.post("/api/ingest", json={"text": "demo", "intent": "agent_eval"}).status_code == 404
    assert client.get("/api/watch/backup/status").status_code == 200
    config = tmp_path / "gateway.json"
    gateway = TestClient(llm_gateway.create_app(config))
    assert not llm_gateway.load_config(config)["connections"]
    assert gateway.get("/v1/models").status_code == 404
    config.write_text('{"connections":[1]}', encoding="utf-8")
    assert gateway.get("/v1/models").status_code == 401
    assert gateway.post("/v1/chat/completions").status_code == 401


def test_watchdog_default_matches_service():
    script = (Path(__file__).parents[1] / "scripts/watchdog.ps1").read_text(encoding="utf-8")
    host = script.split("function Get-ServiceHost")[1].split("function Get-Conflicting")[0]
    assert "return '127.0.0.1'" in host and "0.0.0.0" not in host
