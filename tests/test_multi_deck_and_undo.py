"""③A：多模式滑卡（radar / daily / inbox / approvals）與單步 Undo 完整整合測試。"""
from __future__ import annotations

import uuid

from fastapi.testclient import TestClient

from app.config import settings
from app.database import (
    get_db_connection,
    get_item_by_id,
    get_proposal,
    init_db,
    save_item,
    save_proposal,
    tune_topic_signal,
    update_item_field,
)


def _mk(origin: str = "manual", *, intent: str = "read", title: str = "") -> str:
    seed = uuid.uuid4().hex[:8]
    return save_item({
        "url": f"https://multi-deck.invalid/{seed}",
        "source_type": "web",
        "category_name": "AI",
        "title_l1": title or f"多模式滑卡 {seed}",
        "summary_l1": "測試用摘要",
        "tech_tags": ["Agent", "UI"],
        "origin": origin,
        "intent": intent,
        "is_read": 0,
    })


def test_inbox_triage_deck_and_single_step_undo():
    init_db()
    unlabeled_id = _mk("manual", intent="read", title="尚未標記角度的手動收藏")
    labeled_id = _mk("manual", intent="lens:method", title="已標記角度的手動收藏")
    radar_id = _mk("radar", intent="read", title="雷達自動抓的")

    from app.main import app

    with TestClient(app, headers={"Authorization": f"Bearer {settings.API_KEY}"}) as client:
        # 1. inbox 模式只含手動收藏，且未標記 lens: 者排前面
        res = client.get("/api/behavior/deck?mode=inbox&limit=50")
        assert res.status_code == 200
        ids = [x["id"] for x in res.json()["items"]]
        assert unlabeled_id in ids and labeled_id in ids and radar_id not in ids
        assert ids.index(unlabeled_id) < ids.index(labeled_id)

        # 2. 1-tap 標記必深挖（同步加星），再單步 Undo 完整還原
        triage = client.post("/api/behavior/inbox-triage", json={
            "item_id": unlabeled_id,
            "action": "lens_must",
        })
        assert triage.status_code == 200
        body = triage.json()
        assert body["success"] is True and body["intent"] == "lens:must"
        mid_item = get_item_by_id(unlabeled_id)
        assert mid_item["intent"] == "lens:must" and mid_item["is_starred"] == 1

        undo = client.post("/api/behavior/undo", json={
            "item_id": unlabeled_id,
            "prev_state": body["prev_state"],
        })
        assert undo.status_code == 200 and undo.json()["undone"] is True
        restored = get_item_by_id(unlabeled_id)
        assert restored["intent"] == "read" and restored["is_starred"] == 0

        # 3. 雷達滑卡（swipe_star）後撤銷 -> 卡片重回 radar 牌組且取消加星
        sw = client.post("/api/behavior/event", json={
            "event_type": "swipe_star",
            "item_id": radar_id,
            "source": "pwa",
        })
        assert sw.status_code == 200
        ev_id = sw.json()["id"]
        assert get_item_by_id(radar_id)["is_starred"] == 1
        assert radar_id not in {x["id"] for x in client.get("/api/behavior/deck?mode=radar&limit=50").json()["items"]}

        undo_sw = client.post("/api/behavior/undo", json={"event_id": ev_id})
        assert undo_sw.status_code == 200 and undo_sw.json()["undone"] is True
        assert get_item_by_id(radar_id)["is_starred"] == 0
        assert get_item_by_id(radar_id)["is_read"] == 0
        assert radar_id in {x["id"] for x in client.get("/api/behavior/deck?mode=radar&limit=50").json()["items"]}


def test_approvals_deck_decide_and_undo(monkeypatch):
    monkeypatch.setattr(settings, "EXPERIMENT_WATCH", True)
    init_db()
    item_id = _mk("manual", title="可借鑑的滑動審批方案")
    prop = save_proposal({
        "item_id": item_id,
        "proposal_type": "opportunity",
        "impact": 8.5,
        "confidence": 8.0,
        "effort": 3.0,
        "dedup_key": f"prop-{uuid.uuid4().hex[:8]}",
    })
    assert prop is not None
    pid = prop["id"]

    from app.main import app

    with TestClient(app, headers={"Authorization": f"Bearer {settings.API_KEY}"}) as client:
        deck1 = client.get("/api/behavior/deck?mode=approvals&limit=20").json()
        assert any(x.get("proposal_id") == pid for x in deck1["items"])

        dec = client.post(f"/api/watch/proposals/{pid}/decide", json={"status": "approved"})
        assert dec.status_code == 200
        assert get_proposal(pid)["status"] == "approved"
        assert all(x.get("proposal_id") != pid for x in client.get("/api/behavior/deck?mode=approvals&limit=20").json()["items"])

        # 單步 Undo 把提案退回 pending
        undo = client.post("/api/behavior/undo", json={"proposal_id": pid})
        assert undo.status_code == 200 and undo.json()["undone"] is True
        assert get_proposal(pid)["status"] == "pending"
        assert any(x.get("proposal_id") == pid for x in client.get("/api/behavior/deck?mode=approvals&limit=20").json()["items"])


def test_review_p1_undo_exact_weights_mute_snooze_idempotent_lens_and_validation():
    """回應跨家審查 P1-1 / P1-2 / P1-3 與 P2 型別安全回歸測試。"""
    init_db()
    tag_new = f"NewTag_{uuid.uuid4().hex[:6]}"
    tag_muted = f"MutedTag_{uuid.uuid4().hex[:6]}"
    tune_topic_signal(tag_muted, "mute")

    item_w = save_item({
        "url": f"https://undo-weight.invalid/{uuid.uuid4().hex[:8]}",
        "source_type": "web",
        "category_name": "AI",
        "title_l1": "權重還原與封鎖保護測試",
        "summary_l1": "摘要",
        "tech_tags": [tag_new, tag_muted],
        "origin": "radar",
        "is_read": 0,
    })

    from app.main import app

    with TestClient(app, headers={"Authorization": f"Bearer {settings.API_KEY}"}) as client:
        # P1-1: swipe_down 後撤銷，原本未建立的 tag 回到無列、已封鎖的 tag 仍維持 is_blocked=1 且 weight=-10.0
        sw = client.post("/api/behavior/event", json={"event_type": "swipe_down", "item_id": item_w, "source": "pwa"})
        assert sw.status_code == 200
        ev_id = sw.json()["id"]

        u = client.post("/api/behavior/undo", json={"event_id": ev_id})
        assert u.status_code == 200 and u.json()["undone"] is True

        conn = get_db_connection()
        row_new = conn.execute("SELECT * FROM user_topic_weights WHERE topic_tag = ?", (tag_new,)).fetchone()
        row_muted = conn.execute("SELECT * FROM user_topic_weights WHERE topic_tag = ?", (tag_muted,)).fetchone()
        conn.close()
        assert row_new is None, "原本不存在的標籤撤銷後應移除，不可殘留 0.5 權重列"
        assert row_muted is not None and row_muted["is_blocked"] == 1 and row_muted["weight"] == -10.0

        # P1-2: 先滑訓練標籤，再移回待讀按手動分流「稍後」，撤銷「稍後」絕不可刪掉舊訓練標籤
        labeled_id = _mk("manual", intent="lens:must", title="已滑過訓練標籤的收藏")
        label_res = client.post("/api/behavior/event", json={"event_type": "swipe_up", "item_id": labeled_id, "source": "pwa"}).json()
        label_ev_id = label_res["id"]
        update_item_field(labeled_id, {"is_read": 0})

        snooze_res = client.post("/api/behavior/inbox-triage", json={"item_id": labeled_id, "action": "snooze"}).json()
        assert snooze_res["event_id"] is not None and snooze_res["event_id"] != label_ev_id

        undo_snooze = client.post("/api/behavior/undo", json={"event_id": snooze_res["event_id"]})
        assert undo_snooze.status_code == 200
        conn = get_db_connection()
        still_there = conn.execute("SELECT id FROM behavior_events WHERE id = ?", (label_ev_id,)).fetchone()
        conn.close()
        assert still_there is not None, "撤銷稍後絕不可刪掉既有的訓練標籤事件"

        # P1-3: 已有 lens:must 的收藏在手動分流再按「必深挖」必為冪等，不可反相取消
        idem = client.post("/api/behavior/inbox-triage", json={"item_id": labeled_id, "action": "lens_must"}).json()
        assert idem["enabled"] is True and "lens:must" in idem["intent"]
        assert get_item_by_id(labeled_id)["is_starred"] == 1

        # P2 型別安全：非法 is_read 或超長 intent 必回 422
        bad1 = client.post("/api/behavior/undo", json={"item_id": labeled_id, "prev_state": {"is_read": "abc"}})
        bad2 = client.post("/api/behavior/undo", json={"item_id": labeled_id, "prev_state": {"intent": "x" * 500}})
        assert bad1.status_code == 422 and bad2.status_code == 422

