"""End-to-end tests for OmniKeep Digest-and-Burn closed loop (API, MCP, CLI, bridge schema, concurrency & locks)."""
from __future__ import annotations

import asyncio
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from app import digest_burn as digest_burn_mod
from app import mcp_server, pipeline, reindex
from app.config import BASE_DIR, settings
from app.database import (
    get_db_connection,
    get_item_by_id,
    get_items,
    init_db,
    save_item,
    save_radar_digest,
    update_item_field,
)
from app.deep_diagram import diagram_info, save_diagram
from app.digest_burn import (
    compact_and_prune_storage,
    dismiss_with_evidence,
    is_url_burned,
    list_burned_ledger,
    mark_internalized,
)
from app.eval.store import apply_decision, create_evaluation, search_on_demand_items
from app.file_lock import FileLock
from app.radar import scheduler
from app.radar.adapters.base import RawFeedItem
from app.snapshot import has_html_snapshot, save_html_snapshot
from app.vector import init_vector_db, store_item_embedding
from scripts.digest_burn import main as digest_cli_main

VEC256 = [1.0] + [0.0] * 255


def _create_rich_item(slug: str, url: str = "") -> str:
    init_db()
    init_vector_db()
    target_url = url or f"https://github.com/acme/{slug}"
    iid = save_item({
        "url": target_url,
        "source_type": "web",
        "category_name": "工具",
        "title_l1": f"專案 {slug}",
        "summary_l1": f"{slug} 的核心摘要",
        "tech_tags": ["Agent", "Test"],
        "deep_analysis": "## 架構\n" + ("深入解析內容" * 200),
        "content_raw": "R" * 12000,
        "origin": "manual",
    })
    store_item_embedding(iid, VEC256, model="cloud-embed-v1")
    save_html_snapshot(iid, "<html><body>heavy snapshot</body></html>", target_url)
    return iid


def test_bridge_contract_fields_query_search_and_concurrent_idempotency():
    raw_url = "https://github.com/acme/alpha-tool?utm_source=x"
    iid = _create_rich_item("alpha-tool", url=raw_url)
    assert has_html_snapshot(iid) is True

    # Concurrent calls from two threads on the same item must write exactly ONE ledger line
    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(
            mark_internalized,
            iid,
            "OmniKit",
            "specs/S-01-alpha.md",
            True,
            "已吸收進核心規格",
        )
        f2 = pool.submit(
            mark_internalized,
            iid,
            "OmniKit",
            "specs/S-01-alpha.md",
            True,
            "已吸收進核心規格",
        )
        r1, r2 = f1.result(), f2.result()

    assert {r1["already_burned"], r2["already_burned"]} == {False, True}
    assert get_item_by_id(iid) is None
    assert has_html_snapshot(iid) is False

    rows = list_burned_ledger(limit=10, target_project="OmniKit")
    assert len(rows) == 1
    rec = rows[0]
    # Verify exact cross-project bridge contract fields (both canonical & prep.py consumer aliases)
    assert rec["target_project"] == "OmniKit"
    assert rec["title"] == "專案 alpha-tool"
    assert rec["title_l1"] == "專案 alpha-tool"
    assert rec["source_url"] == raw_url
    assert rec["url"] == raw_url
    assert rec["spec_or_commit_ref"] == "specs/S-01-alpha.md"
    assert rec["ref"] == "specs/S-01-alpha.md"
    assert rec["summary"] == "alpha-tool 的核心摘要"
    assert rec["summary_l1"] == "alpha-tool 的核心摘要"
    assert rec["disposition"] == "internalized"
    assert rec["purged"] is True

    # Bidirectional query filter matches title, source_url, and spec_or_commit_ref
    assert len(list_burned_ledger(query="S-01-alpha")) == 1
    assert len(list_burned_ledger(query="alpha-tool OmniKit")) == 1
    assert len(list_burned_ledger(query="nonexistent-xyz")) == 0

    with closing(get_db_connection()) as conn:
        assert conn.execute("SELECT COUNT(*) FROM item_embeddings WHERE item_id = ?", (iid,)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM items_fts WHERE id = ?", (iid,)).fetchone()[0] == 0


def test_db_failure_leaves_zero_false_receipts_in_ledger(monkeypatch):
    iid = _create_rich_item("busy-db-item", url="https://example.test/busy")

    def boom_delete(_item_id: str) -> bool:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(digest_burn_mod, "delete_item", boom_delete)
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        mark_internalized(iid, target_project="DemoCore", spec_or_commit_ref="DemoCore/specs/S-9.md", purge=True)

    # Item is still in DB and ledger has ZERO false receipts
    assert get_item_by_id(iid) is not None
    assert list_burned_ledger(limit=10) == []


def test_burning_primary_card_burns_merged_duplicates_instead_of_resurrecting_zombies():
    primary_id = _create_rich_item("primary-card", url="https://github.com/acme/main-repo")
    dup_id = _create_rich_item("dup-card", url="https://example.test/blog-mirror-of-main-repo")
    update_item_field(dup_id, {"merged_into_id": primary_id})

    res = mark_internalized(
        primary_id,
        target_project="OmniKit",
        spec_or_commit_ref="specs/S-merged.md",
        purge=True,
    )
    assert res["merged_burned_count"] == 1
    assert get_item_by_id(primary_id) is None
    assert get_item_by_id(dup_id) is None
    assert get_items(limit=50) == []
    # Both primary and duplicate URLs are now protected against zombie re-ingestion
    assert is_url_burned("https://github.com/acme/main-repo", repo_level=True) is not None
    assert is_url_burned("https://example.test/blog-mirror-of-main-repo", repo_level=False) is not None


def test_purge_false_clears_deep_analysis_preserves_on_demand_and_skips_paid_reindex(monkeypatch):
    iid = _create_rich_item("ondemand-tool")
    save_diagram(iid, "<!doctype html><html><body><svg></svg></body></html>")
    ev = create_evaluation(item_id=iid, target_repo="acme/ondemand-tool", target_url="https://github.com/acme/ondemand-tool")
    apply_decision(ev["id"], decision="on_demand", note="大檔案備案", trigger_when="解析超過 100MB JSON 時")

    res = mark_internalized(
        item_id=iid,
        target_project="OmniKit",
        spec_or_commit_ref="OmniKit/evals/ondemand.md",
        purge=False,
    )
    assert res["purged"] is False
    kept = get_item_by_id(iid)
    assert kept is not None
    assert kept["content_raw"] == ""
    assert kept["deep_analysis"] == ""
    assert kept["archived_at"] is not None
    assert kept["agent_status"] == "on_demand"
    assert has_html_snapshot(iid) is False
    assert diagram_info(iid)["has_diagram"] is False

    # Still discoverable via Progressive Disclosure search_on_demand_items!
    hits = search_on_demand_items(query="100MB JSON")
    assert [h["item_id"] for h in hits] == [iid]

    # Reindex backfill must NOT pick up slimmed shell rows for paid cloud re-embedding
    monkeypatch.setattr(reindex, "target_model", lambda: "cloud-embed-v2")
    monkeypatch.setattr(reindex, "target_is_self_hosted", lambda: False)
    assert iid not in reindex.pending_item_ids(limit=50)

    # Repeat purge=False call is idempotent (no duplicate ledger line)
    again = mark_internalized(iid, target_project="OmniKit", spec_or_commit_ref="OmniKit/evals/ondemand.md", purge=False)
    assert again["already_burned"] is True
    assert len(list_burned_ledger(limit=10)) == 1


def test_validation_rejects_empty_project_or_evidence(monkeypatch, tmp_path):
    # Verify P2-C: when INTERNALIZED_LEDGER_PATH is unset/empty, ledger_path() follows DATABASE_PATH parent
    custom_db = tmp_path / "moved_db_dir" / "custom.db"
    monkeypatch.setattr(settings, "INTERNALIZED_LEDGER_PATH", "")
    orig_db = settings.DATABASE_PATH
    monkeypatch.setattr(settings, "DATABASE_PATH", str(custom_db))
    assert digest_burn_mod.ledger_path() == custom_db.resolve().parent / "internalized_ledger.jsonl"
    monkeypatch.setattr(settings, "DATABASE_PATH", orig_db)

    iid = _create_rich_item("guard-test")
    with pytest.raises(ValueError, match="target_project"):
        mark_internalized(iid, target_project="  ", spec_or_commit_ref="specs/S-1.md")
    with pytest.raises(ValueError, match="spec_or_commit_ref"):
        mark_internalized(iid, target_project="DemoCore", spec_or_commit_ref="")
    with pytest.raises(ValueError, match="evidence"):
        dismiss_with_evidence(iid, evidence=" ")


@pytest.mark.asyncio
async def test_anti_zombie_lock_precision_no_subpage_repo_overblock_and_catches_http_www(monkeypatch):
    # 1. Dismissing a specific GitHub issue MUST NOT block fanout of the repository root!
    iid_issue = _create_rich_item("vscode-issue", url="https://github.com/microsoft/vscode/issues/12345")
    dismiss_with_evidence(iid_issue, evidence="Outdated single issue discussion", purge=True)
    assert is_url_burned("https://github.com/microsoft/vscode/issues/12345", repo_level=False) is not None
    assert is_url_burned("https://github.com/microsoft/vscode", repo_level=True) is None

    # 2. Dismissing a repository root URL DOES block fanout of that repository
    iid_repo = _create_rich_item("burned-repo", url="https://github.com/acme/burned-repo")
    dismiss_with_evidence(iid_repo, evidence="AGPL-3.0 license incompatible", target_project="OmniKit", purge=True)

    # 3. Dismissing https://example.test/post also blocks http://www.example.test/post in radar
    iid_web = _create_rich_item("burned-blog", url="https://example.test/quant-article")
    dismiss_with_evidence(iid_web, evidence="No walk-forward out-of-sample data", target_project="AnalyticsDemo", purge=True)

    run_mock = AsyncMock()
    monkeypatch.setattr(pipeline, "run_pipeline", run_mock)
    await pipeline._spawn_child_entity_background(
        "parent_x", "cit_1", "burned-repo", "https://github.com/acme/burned-repo", "mentioned"
    )
    run_mock.assert_not_awaited()

    await pipeline._spawn_child_entity_background(
        "parent_x", "cit_2", "vscode", "https://github.com/microsoft/vscode", "mentioned"
    )
    run_mock.assert_awaited_once()

    class FakeAdapter:
        async def fetch_latest(self, source):
            return [
                RawFeedItem(
                    title="Old burned repo link",
                    url="https://github.com/acme/burned-repo?utm_source=hn",
                    source_id="s1",
                    source_type="rss",
                    content="text",
                ),
                RawFeedItem(
                    title="HTTP www variant of burned blog",
                    url="http://www.example.test/quant-article?utm_medium=rss",
                    source_id="s1",
                    source_type="rss",
                    content="mirror",
                ),
                RawFeedItem(
                    title="Brand new release",
                    url="https://github.com/acme/burned-repo/releases/tag/v9.0",
                    source_id="s1",
                    source_type="rss",
                    content="release notes",
                ),
            ]

    analyzed_urls: list[str] = []

    async def fake_analyze(url: str, tier: int = 2):
        analyzed_urls.append(url)
        nid = save_item({
            "url": url,
            "source_type": "web",
            "title_l1": "Release v9",
            "summary_l1": "ok",
            "tech_tags": [],
            "origin": "radar",
        })
        return get_item_by_id(nid)

    monkeypatch.setattr(scheduler, "get_all_radar_sources", lambda only_active=True: [{"id": "s1", "name": "HN", "source_type": "rss", "tier": 1}])
    monkeypatch.setattr(scheduler, "get_adapter", lambda st: FakeAdapter())
    monkeypatch.setattr(scheduler, "is_source_due", lambda src, force=False: True)
    monkeypatch.setattr(scheduler, "_analyze_candidate", fake_analyze)

    await scheduler.run_radar_cycle(force=True, auto_digest=False)
    assert analyzed_urls == ["https://github.com/acme/burned-repo/releases/tag/v9.0"]


def test_compact_safety_guards_diagrams_backup_and_manifest_batch_cli(monkeypatch, tmp_path):
    iid_alive = _create_rich_item("alive-keep", url="https://github.com/acme/alive-keep")
    save_diagram(iid_alive, "<!doctype html><html><body><svg id='alive'></svg></body></html>")

    iid_api = _create_rich_item("api-item", url="https://example.test/api-item")
    iid_mcp = _create_rich_item("mcp-item", url="https://example.test/mcp-item")
    iid_batch = _create_rich_item("batch-item", url="https://youtu.be/alpha_demo_1")
    save_diagram(iid_batch, "<!doctype html><html><body><svg id='batch'></svg></body></html>")

    snap_root = Path(settings.SNAPSHOT_DIR)
    # Orphan 12-hex snapshot and diagram -> should be pruned
    orphan_html = snap_root / "deadbeef9999.html"
    orphan_diag = snap_root / "diagrams" / "cafebabe1111.html"
    orphan_html.write_text("<html>orphan</html>", encoding="utf-8")
    orphan_diag.write_text("<!doctype html><html><body>orphan diag</body></html>", encoding="utf-8")
    # Unmanaged static HTML files -> MUST NOT be deleted by compact!
    unmanaged_top = snap_root / "test-uv-cache.html"
    unmanaged_nested = snap_root / "nested" / "index.html"
    unmanaged_nested.parent.mkdir(parents=True, exist_ok=True)
    unmanaged_top.write_text("<html>keep me</html>", encoding="utf-8")
    unmanaged_nested.write_text("<html>keep nested</html>", encoding="utf-8")

    save_radar_digest({
        "title": "舊空殼日報",
        "digest_type": "daily",
        "markdown_content": "# 空殼",
        "item_ids": ["deadbeef9999"],
    })

    # 1. HTTP endpoint & MCP tool
    from app.main import app

    with TestClient(app, headers={"Authorization": f"Bearer {settings.API_KEY}"}) as client:
        r1 = client.post(f"/api/items/{iid_api}/internalize", json={
            "target_project": "AnalyticsDemo",
            "spec_or_commit_ref": "AnalyticsDemo/reports/canary.md",
            "purge": True,
        })
        assert r1.status_code == 200 and r1.json()["purged"] is True
        assert get_item_by_id(iid_api) is None

    mcp_out = asyncio.run(mcp_server.dismiss_with_evidence(
        item_id=iid_mcp,
        evidence="Out-of-sample win rate 48% failed baseline",
        target_project="AnalyticsDemo",
        purge=True,
    ))
    assert "已記錄反證淘汰" in mcp_out
    assert get_item_by_id(iid_mcp) is None

    # 2. Offline worker lock guard: when server holds .worker.lock, compact refuses to race
    live_lock = FileLock(f"{settings.DATABASE_PATH}.worker.lock")
    assert live_lock.acquire() is True
    try:
        with pytest.raises(RuntimeError, match="正在運行中"):
            compact_and_prune_storage(require_offline=True)
    finally:
        live_lock.release()

    # 3. Dangerous SNAPSHOT_DIR guard: refuses repo root
    orig_snap_dir = settings.SNAPSHOT_DIR
    monkeypatch.setattr(settings, "SNAPSHOT_DIR", str(BASE_DIR))
    with pytest.raises(ValueError, match="受保護程式碼目錄"):
        compact_and_prune_storage(require_offline=False)
    monkeypatch.setattr(settings, "SNAPSHOT_DIR", orig_snap_dir)

    # 4. Deterministic manifest batch CLI (dry-run then --yes) backs up DB + ledger + snapshots + diagrams!
    manifest_file = tmp_path / "verified_manifest.jsonl"
    manifest_file.write_text(
        json.dumps({
            "item_id": iid_batch,
            "disposition": "internalized",
            "target_project": "DemoCore",
            "spec_or_commit_ref": "DemoCore/reports/strategy.md",
            "purge": True,
        }, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    assert digest_cli_main(["batch", "--manifest", str(manifest_file)]) == 0
    assert get_item_by_id(iid_batch) is not None  # dry-run touched nothing

    assert digest_cli_main(["batch", "--manifest", str(manifest_file), "--yes"]) == 0
    assert get_item_by_id(iid_batch) is None

    # Pre-write backup contains DB, ledger, snapshots AND diagrams of iid_batch & iid_alive!
    backups = list(Path(settings.BACKUP_DIR).glob("pre-batch-burn-*"))
    assert len(backups) == 1
    bdir = backups[0]
    assert (bdir / "test.db").is_file()
    assert (bdir / "internalized_ledger.jsonl").is_file()
    assert (bdir / "snapshots" / f"{iid_batch}.html").is_file()
    assert (bdir / "snapshots" / "diagrams" / f"{iid_batch}.html").is_file()

    # Orphan 12-hex files and empty digest were cleaned; alive item's diagram & unmanaged HTMLs remain untouched!
    assert orphan_html.exists() is False
    assert orphan_diag.exists() is False
    assert has_html_snapshot(iid_alive) is True
    assert diagram_info(iid_alive)["has_diagram"] is True
    assert unmanaged_top.is_file() is True
    assert unmanaged_nested.is_file() is True
    with closing(get_db_connection()) as conn:
        assert conn.execute("SELECT COUNT(*) FROM radar_digests").fetchone()[0] == 0
