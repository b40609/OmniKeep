"""Regression tests for zero-orphan delete_item() cascade, SET NULL parent citations, and swipe archive + undo."""
from __future__ import annotations

import json
import uuid
from contextlib import closing
from pathlib import Path

from app.database import (
    delete_item,
    get_db_connection,
    get_item_by_id,
    get_items,
    init_db,
    record_swipe,
    save_citation,
    save_item,
    save_radar_event,
    undo_swipe_event,
    update_item_field,
)
from app.deep_diagram import diagram_info, save_diagram
from app.eval.store import create_evaluation
from app.snapshot import has_html_snapshot, save_html_snapshot


def _mk_card(label: str, origin: str = "manual") -> str:
    seed = uuid.uuid4().hex[:8]
    return save_item({
        "url": f"https://cascade.test/{label}-{seed}",
        "source_type": "web",
        "category_name": "AI",
        "title_l1": f"測試卡片 {label}",
        "summary_l1": "測試摘要",
        "tech_tags": ["TestTag"],
        "origin": origin,
    })


def test_delete_item_preserves_parent_citations_as_set_null_and_cleans_outgoing_and_files(monkeypatch):
    init_db()
    parent_id = _mk_card("parent")
    child_id = _mk_card("child", origin="fanout")
    survivor_id = _mk_card("survivor")
    merged_dup_id = _mk_card("merged-dup")

    # Parent and survivor both cite child; parent also cites survivor
    save_citation({
        "source_parent_id": parent_id,
        "target_item_id": child_id,
        "target_canonical_url": "https://github.com/acme/child",
        "target_name": "acme/child",
        "mention_context": "parent -> child context",
    })
    save_citation({
        "source_parent_id": survivor_id,
        "target_item_id": child_id,
        "target_canonical_url": "https://github.com/acme/child",
        "target_name": "acme/child",
        "mention_context": "survivor -> child context",
    })
    save_citation({
        "source_parent_id": parent_id,
        "target_item_id": survivor_id,
        "target_canonical_url": "https://github.com/acme/survivor",
        "target_name": "acme/survivor",
        "mention_context": "parent -> survivor context",
    })

    create_evaluation(item_id=child_id, target_repo="acme/child", target_url="https://github.com/acme/child")
    update_item_field(merged_dup_id, {"merged_into_id": child_id})
    save_html_snapshot(child_id, "<html><body>snapshot</body></html>", "https://github.com/acme/child")
    save_diagram(child_id, "<!doctype html><html><body><svg></svg></body></html>")
    assert has_html_snapshot(child_id) is True
    assert diagram_info(child_id)["has_diagram"] is True

    # 1. Deleting child_id clears target_item_id to NULL (no dangling FK), while keeping surviving
    #    parents' citation context and sub_entities_count intact!
    assert delete_item(child_id) is True
    assert has_html_snapshot(child_id) is False
    assert diagram_info(child_id)["has_diagram"] is False
    assert (get_item_by_id(merged_dup_id) or {})["merged_into_id"] == ""

    parent_after_child_del = get_item_by_id(parent_id)
    assert parent_after_child_del is not None
    assert parent_after_child_del["sub_entities_count"] == 2

    with closing(get_db_connection()) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM item_citations WHERE target_item_id = ?",
            (child_id,),
        ).fetchone()[0] == 0
        preserved = conn.execute(
            "SELECT target_item_id, target_name, mention_context FROM item_citations WHERE source_parent_id = ? AND target_name = 'acme/child'",
            (parent_id,),
        ).fetchone()
        assert preserved is not None
        assert preserved["target_item_id"] is None
        assert preserved["mention_context"] == "parent -> child context"
        assert conn.execute(
            "SELECT COUNT(*) FROM item_evaluations WHERE item_id = ?",
            (child_id,),
        ).fetchone()[0] == 0

    # 2. Deleting parent_id removes all outgoing citations from parent_id, and tolerates OSError on diagram unlink
    save_diagram(parent_id, "<!doctype html><html><body><svg></svg></body></html>")
    orig_unlink = Path.unlink

    def flaky_unlink(self: Path, *args, **kwargs):
        if self.parent.name == "diagrams" and self.stem == parent_id:
            raise PermissionError("Simulated Windows file lock on diagram")
        return orig_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", flaky_unlink)
    assert delete_item(parent_id) is True
    monkeypatch.setattr(Path, "unlink", orig_unlink)

    with closing(get_db_connection()) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM item_citations WHERE source_parent_id = ?",
            (parent_id,),
        ).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM items_fts WHERE id IN (?, ?)", (child_id, parent_id)).fetchone()[0] == 0


def test_delete_item_removes_shell_radar_events_and_promotes_surviving_cluster_members():
    init_db()
    solo_id = _mk_card("solo-radar", origin="radar")
    ev_solo = save_radar_event({
        "title": "單一來源事件",
        "summary": "刪除後應消失",
        "primary_item_id": solo_id,
        "related_item_ids": [],
        "unique_source_count": 1,
        "score": 2.0,
    })

    p_id = _mk_card("cluster-primary", origin="radar")
    r1_id = _mk_card("cluster-r1", origin="radar")
    r2_id = _mk_card("cluster-r2", origin="radar")
    ev_cluster = save_radar_event({
        "title": "多來源聚類事件",
        "summary": "主卡刪除應升格 r1",
        "primary_item_id": p_id,
        "related_item_ids": [r1_id, r2_id],
        "unique_source_count": 3,
        "score": 4.0,
    })

    # 1. Deleting solo primary removes the empty shell radar_event
    assert delete_item(solo_id) is True
    with closing(get_db_connection()) as conn:
        assert conn.execute("SELECT 1 FROM radar_events WHERE id = ?", (ev_solo,)).fetchone() is None

    # 2. Deleting cluster primary promotes r1_id and keeps r2_id in related_item_ids
    assert delete_item(p_id) is True
    with closing(get_db_connection()) as conn:
        row = conn.execute("SELECT * FROM radar_events WHERE id = ?", (ev_cluster,)).fetchone()
    assert row is not None
    assert row["primary_item_id"] == r1_id
    assert json.loads(row["related_item_ids"]) == [r2_id]
    assert row["unique_source_count"] == 2

    # 3. Deleting related member r2_id prunes related_item_ids without leaving dangling id
    assert delete_item(r2_id) is True
    with closing(get_db_connection()) as conn:
        row2 = conn.execute("SELECT * FROM radar_events WHERE id = ?", (ev_cluster,)).fetchone()
    assert row2 is not None
    assert row2["primary_item_id"] == r1_id
    assert json.loads(row2["related_item_ids"]) == []
    assert row2["unique_source_count"] == 1

    # 4. Deleting the last survivor removes the cluster event completely
    assert delete_item(r1_id) is True
    with closing(get_db_connection()) as conn:
        assert conn.execute("SELECT 1 FROM radar_events WHERE id = ?", (ev_cluster,)).fetchone() is None


def test_left_swipe_archives_card_and_undo_restores_unarchived_state():
    init_db()
    skipped_id = _mk_card("swipe-down-archive", origin="manual")
    kept_id = _mk_card("swipe-up-keep", origin="manual")

    sw_down = record_swipe("swipe_down", skipped_id, source="pwa")
    sw_up = record_swipe("swipe_up", kept_id, source="pwa")

    skipped_card = get_item_by_id(skipped_id)
    kept_card = get_item_by_id(kept_id)
    assert skipped_card is not None and skipped_card["archived_at"] is not None
    assert kept_card is not None and kept_card["archived_at"] is None

    # Skipped card leaves default list, stays findable with archived="include"
    visible_ids = {x["id"] for x in get_items(limit=200)}
    all_with_archived = {x["id"] for x in get_items(limit=200, archived="include")}
    assert skipped_id not in visible_ids
    assert skipped_id in all_with_archived
    assert kept_id in visible_ids

    # Single-step undo restores unarchived state
    undone = undo_swipe_event(sw_down["id"])
    assert undone is not None and undone["undone"] is True
    restored = get_item_by_id(skipped_id)
    assert restored is not None and restored["archived_at"] is None and restored["is_read"] == 0
    assert skipped_id in {x["id"] for x in get_items(limit=200)}
    assert sw_up["duplicate"] is False
