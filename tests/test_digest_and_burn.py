"""End-to-end tests for OmniKeep Digest-and-Burn closed loop (Outbox, bridge schema, concurrency & safety locks)."""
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

from app import deep_diagram as deep_diagram_mod
from app import digest_burn as digest_burn_mod
from app import mcp_server, pipeline, reindex
from app import snapshot as snapshot_mod
from app.config import BASE_DIR, settings
from app.database import (
    get_db_connection,
    get_item_by_id,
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
from app.snapshot import delete_html_snapshot, has_html_snapshot, save_html_snapshot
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


def test_bridge_contract_evaluations_preservation_and_concurrent_idempotency():
    raw_url = "https://github.com/acme/alpha-tool?utm_source=x"
    iid = _create_rich_item("alpha-tool", url=raw_url)
    # Attach mobile sign-off evaluation (approve_l2) -> must survive hard delete inside ledger receipt!
    ev = create_evaluation(item_id=iid, target_repo="acme/alpha-tool", target_url="https://github.com/acme/alpha-tool")
    apply_decision(
        ev["id"],
        decision="approve_l2",
        note="手機核准桌機實測",
        trigger_when="需要多代理編排時",
        l2_request={"bench": "smoke-1"},
    )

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
    # Preserved evaluation sign-off in ledger receipt
    assert len(rec["evaluations"]) == 1
    assert rec["evaluations"][0]["decision"] == "approve_l2"
    assert rec["evaluations"][0]["trigger_when"] == "需要多代理編排時"
    assert rec["evaluations"][0]["l2_request"] == {"bench": "smoke-1"}

    assert len(list_burned_ledger(query="S-01-alpha")) == 1
    assert len(list_burned_ledger(query="alpha-tool OmniKit")) == 1
    assert len(list_burned_ledger(query="nonexistent-xyz")) == 0


def test_transactional_outbox_handles_both_db_failure_and_jsonl_write_failure(monkeypatch):
    # Direction A: DB failure -> zero false receipts in outbox or JSONL
    iid_db_fail = _create_rich_item("busy-db-item", url="https://example.test/busy")

    orig_del = digest_burn_mod._delete_item_rows_in_tx

    def boom_delete(_conn, _item_id: str, _has_vec: bool) -> bool:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(digest_burn_mod, "_delete_item_rows_in_tx", boom_delete)
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        mark_internalized(iid_db_fail, target_project="DemoCore", spec_or_commit_ref="DemoCore/specs/S-9.md", purge=True)
    monkeypatch.setattr(digest_burn_mod, "_delete_item_rows_in_tx", orig_del)

    assert get_item_by_id(iid_db_fail) is not None
    assert list_burned_ledger(limit=10) == []

    # Direction B: DB commit succeeds, then JSONL write/fsync fails -> outbox preserves receipt,
    # anti-zombie lock works immediately, and retry replays cleanly into JSONL without losing receipt!
    iid_fs_fail = _create_rich_item("fs-fail-item", url="https://github.com/acme/fs-fail-repo")
    orig_fsync = digest_burn_mod._fsync_strict

    def boom_fsync(_fd: int) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(digest_burn_mod, "_fsync_strict", boom_fsync)
    # Remove any partial write test file first
    digest_burn_mod.ledger_path().unlink(missing_ok=True)
    orig_append = digest_burn_mod._append_dedup_to_ledger_file

    def fail_open(_entries):
        raise PermissionError("Simulated read-only ledger file")

    monkeypatch.setattr(digest_burn_mod, "_append_dedup_to_ledger_file", fail_open)
    with pytest.raises(PermissionError, match="read-only"):
        mark_internalized(iid_fs_fail, target_project="OmniKit", spec_or_commit_ref="specs/S-outbox.md", purge=True)

    # Even before JSONL exists, outbox guarantees anti-zombie lock!
    assert get_item_by_id(iid_fs_fail) is None
    assert is_url_burned("https://github.com/acme/fs-fail-repo", repo_level=True) is not None

    # Restore disk availability and retry -> replays outbox into JSONL cleanly without error or duplicate!
    monkeypatch.setattr(digest_burn_mod, "_append_dedup_to_ledger_file", orig_append)
    monkeypatch.setattr(digest_burn_mod, "_fsync_strict", orig_fsync)
    recovered = mark_internalized(iid_fs_fail, target_project="OmniKit", spec_or_commit_ref="specs/S-outbox.md", purge=True)
    assert recovered["ok"] is True and recovered["already_burned"] is True
    assert digest_burn_mod.ledger_path().is_file()
    with closing(get_db_connection()) as conn:
        assert conn.execute("SELECT COUNT(*) FROM burn_outbox").fetchone()[0] == 0
    assert len(list_burned_ledger(limit=10)) == 1


def test_transitive_merged_duplicates_and_manifest_explicit_override_protection(tmp_path):
    # Transitive chain C -> B -> A
    primary_a = _create_rich_item("primary-a", url="https://github.com/acme/chain-a")
    dup_b = _create_rich_item("dup-b", url="https://example.test/mirror-b")
    dup_c = _create_rich_item("dup-c", url="https://example.test/mirror-c")
    update_item_field(dup_b, {"merged_into_id": primary_a})
    update_item_field(dup_c, {"merged_into_id": dup_b})

    # Manifest explicitly keeps dup_b as `purge: false` while burning primary_a (`purge: true`).
    # Implicit dup_c is burned with the cascade, whereas explicit dup_b keeps its shell!
    manifest_path = tmp_path / "batch_override.json"
    manifest_path.write_text(
        json.dumps([
            {
                "item_id": primary_a,
                "disposition": "internalized",
                "target_project": "OmniKit",
                "spec_or_commit_ref": "specs/S-a.md",
                "purge": True,
            },
            {
                "item_id": dup_b,
                "disposition": "internalized",
                "target_project": "DemoCore",
                "spec_or_commit_ref": "DemoCore/specs/S-b.md",
                "purge": False,
            },
        ], ensure_ascii=False),
        encoding="utf-8",
    )
    assert digest_cli_main(["batch", "--manifest", str(manifest_path), "--yes"]) == 0
    assert get_item_by_id(primary_a) is None
    assert get_item_by_id(dup_c) is None
    kept_b = get_item_by_id(dup_b)
    assert kept_b is not None and kept_b["content_raw"] == ""
    b_receipt = digest_burn_mod.get_burned_entry_by_item_id(dup_b)
    assert b_receipt is not None and b_receipt["purged"] is False and b_receipt["target_project"] == "DemoCore"

    # String `"purge": "false"` in manifest MUST be rejected rather than silently coerced to True!
    bad_manifest = tmp_path / "bad_bool.json"
    bad_manifest.write_text(
        json.dumps([{
            "item_id": dup_b,
            "disposition": "internalized",
            "target_project": "DemoCore",
            "spec_or_commit_ref": "DemoCore/specs/S-b.md",
            "purge": "false",
        }]),
        encoding="utf-8",
    )
    assert digest_cli_main(["batch", "--manifest", str(bad_manifest)]) == 2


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

    hits = search_on_demand_items(query="100MB JSON")
    assert [h["item_id"] for h in hits] == [iid]

    monkeypatch.setattr(reindex, "target_model", lambda: "cloud-embed-v2")
    monkeypatch.setattr(reindex, "target_is_self_hosted", lambda: False)
    assert iid not in reindex.pending_item_ids(limit=50)


def test_validation_and_junction_refusal_on_per_item_attachment_delete(monkeypatch, tmp_path):
    custom_db = tmp_path / "moved_db_dir" / "custom.db"
    monkeypatch.setattr(settings, "INTERNALIZED_LEDGER_PATH", "")
    orig_db = settings.DATABASE_PATH
    monkeypatch.setattr(settings, "DATABASE_PATH", str(custom_db))
    assert digest_burn_mod.ledger_path() == custom_db.resolve().parent / "internalized_ledger.jsonl"
    monkeypatch.setattr(settings, "DATABASE_PATH", orig_db)

    iid = _create_rich_item("guard-test")
    save_diagram(iid, "<!doctype html><html><body><svg></svg></body></html>")
    with pytest.raises(ValueError, match="target_project"):
        mark_internalized(iid, target_project="  ", spec_or_commit_ref="specs/S-1.md")
    with pytest.raises(ValueError, match="spec_or_commit_ref"):
        mark_internalized(iid, target_project="DemoCore", spec_or_commit_ref="")
    with pytest.raises(ValueError, match="evidence"):
        dismiss_with_evidence(iid, evidence=" ")

    # Simulate SNAPSHOT_DIR or diagrams/ being a Windows junction -> per-item delete MUST refuse to unlink!
    orig_snap_junc = snapshot_mod._is_link_or_junction
    orig_diag_junc = deep_diagram_mod._is_link_or_junction
    monkeypatch.setattr(snapshot_mod, "_is_link_or_junction", lambda _p: True)
    monkeypatch.setattr(deep_diagram_mod, "_is_link_or_junction", lambda _p: True)
    assert delete_html_snapshot(iid) is False
    assert deep_diagram_mod.delete_diagram(iid) is False
    monkeypatch.setattr(snapshot_mod, "_is_link_or_junction", orig_snap_junc)
    monkeypatch.setattr(deep_diagram_mod, "_is_link_or_junction", orig_diag_junc)


@pytest.mark.asyncio
async def test_anti_zombie_blocks_social_post_repo_rewrite_and_preserves_subpage_precision(monkeypatch):
    # 1. Dismissing a single GitHub issue MUST NOT block fanout of the repository root
    iid_issue = _create_rich_item("vscode-issue", url="https://github.com/microsoft/vscode/issues/12345")
    dismiss_with_evidence(iid_issue, evidence="Outdated single issue discussion", purge=True)
    assert is_url_burned("https://github.com/microsoft/vscode", repo_level=True) is None

    # 2. Dismissing a repository root URL blocks fanout AND blocks radar social post URL rewrite!
    iid_repo = _create_rich_item("burned-repo", url="https://github.com/acme/burned-repo")
    dismiss_with_evidence(iid_repo, evidence="AGPL-3.0 license incompatible", target_project="OmniKit", purge=True)

    # Simulate `run_pipeline(origin="radar")` receiving a social post that resolves to the burned repo
    class FakeSocialProvider:
        async def generate_json(self, prompt, system_prompt):
            return {
                "category": "開源專案",
                "title_l1": "burned-repo 介紹",
                "summary_l1": "介紹文",
                "tech_tags": ["AI"],
                "deep_analysis": "## 最重要的 3 件事\n- **重點**：測試",
                "is_composite": False,
                "sub_entities": [{
                    "name": "acme/burned-repo",
                    "canonical_url": "https://github.com/acme/burned-repo",
                    "status": "verified",
                    "reason": "貼文主角",
                }],
            }

    monkeypatch.setattr(
        pipeline,
        "parse_url",
        AsyncMock(return_value={
            "kind": "web",
            "url": "https://x.com/alice/status/999888777",
            "source_type": "social",
            "content_raw": "Great repo https://github.com/acme/burned-repo with plenty of real text body here.",
            "cover_image": "",
            "author": "alice",
            "title": "Check out acme/burned-repo",
            "original_title": "Check out acme/burned-repo",
            "raw_html": "",
            "fallback_summary": "",
            "description": "Great repo",
            "http_status": 200,
        }),
    )
    monkeypatch.setattr(pipeline, "get_primary_provider", lambda: FakeSocialProvider())
    monkeypatch.setattr("app.research.tool_resolver.resolve_mentioned_tools", AsyncMock(return_value=None))
    rewritten_res = await pipeline.run_pipeline("https://x.com/alice/status/999888777", origin="radar")
    assert rewritten_res == {}
    with closing(get_db_connection()) as conn:
        assert conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 0

    # 3. Dismissing https://example.test/post also blocks http://www.example.test/post in radar
    iid_web = _create_rich_item("burned-blog", url="https://example.test/quant-article")
    dismiss_with_evidence(iid_web, evidence="No walk-forward out-of-sample data", target_project="AnalyticsDemo", purge=True)

    class FakeAdapter:
        async def fetch_latest(self, source):
            return [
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


def test_compact_online_skips_snapshots_and_offline_backs_up_diagrams(monkeypatch, tmp_path):
    iid_alive = _create_rich_item("alive-keep", url="https://github.com/acme/alive-keep")
    save_diagram(iid_alive, "<!doctype html><html><body><svg id='alive'></svg></body></html>")
    iid_api = _create_rich_item("api-item", url="https://example.test/api-item")
    iid_mcp = _create_rich_item("mcp-item", url="https://example.test/mcp-item")
    iid_batch = _create_rich_item("batch-item", url="https://youtu.be/alpha_demo_1")
    save_diagram(iid_batch, "<!doctype html><html><body><svg id='batch'></svg></body></html>")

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

    snap_root = Path(settings.SNAPSHOT_DIR)
    orphan_html = snap_root / "deadbeef9999.html"
    orphan_diag = snap_root / "diagrams" / "cafebabe1111.html"
    orphan_html.write_text("<html>orphan</html>", encoding="utf-8")
    orphan_diag.write_text("<!doctype html><html><body>orphan diag</body></html>", encoding="utf-8")
    unmanaged_top = snap_root / "test-uv-cache.html"
    unmanaged_top.write_text("<html>keep me</html>", encoding="utf-8")

    save_radar_digest({
        "title": "舊空殼日報",
        "digest_type": "daily",
        "markdown_content": "# 空殼",
        "item_ids": ["deadbeef9999"],
    })

    # 1. Online compact (`require_offline=False`) cleans empty DB digests WITHOUT touching disk snapshots!
    online_stats = compact_and_prune_storage(require_offline=False)
    assert online_stats["snapshots_skipped_online"] is True
    assert online_stats["empty_digests_removed"] == 1
    assert orphan_html.is_file() is True

    # 2. Offline worker lock guard when server holds .worker.lock
    live_lock = FileLock(f"{settings.DATABASE_PATH}.worker.lock")
    assert live_lock.acquire() is True
    try:
        with pytest.raises(RuntimeError, match="正在運行中"):
            compact_and_prune_storage(require_offline=True)
    finally:
        live_lock.release()

    # 3. Dangerous SNAPSHOT_DIR guard
    orig_snap_dir = settings.SNAPSHOT_DIR
    monkeypatch.setattr(settings, "SNAPSHOT_DIR", str(BASE_DIR))
    with pytest.raises(ValueError, match="受保護程式碼目錄"):
        compact_and_prune_storage(require_offline=False)
    monkeypatch.setattr(settings, "SNAPSHOT_DIR", orig_snap_dir)

    # 4. Offline batch --manifest backs up DB + ledger + snapshots + diagrams and prunes orphans cleanly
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
    assert digest_cli_main(["batch", "--manifest", str(manifest_file), "--yes"]) == 0
    assert get_item_by_id(iid_batch) is None

    backups = list(Path(settings.BACKUP_DIR).glob("pre-batch-burn-*"))
    assert len(backups) == 1
    bdir = backups[0]
    assert (bdir / "test.db").is_file()
    assert (bdir / "snapshots" / f"{iid_batch}.html").is_file()
    assert (bdir / "snapshots" / "diagrams" / f"{iid_batch}.html").is_file()

    assert orphan_html.exists() is False
    assert orphan_diag.exists() is False
    assert has_html_snapshot(iid_alive) is True
    assert diagram_info(iid_alive)["has_diagram"] is True
    assert unmanaged_top.is_file() is True
