"""③A：多模式滑卡（radar / daily / inbox / approvals）與單步 Undo 完整整合測試。"""
from __future__ import annotations

import uuid

from fastapi.testclient import TestClient

from app.config import settings
from app.database import get_item_by_id, get_proposal, init_db, save_item, save_proposal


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


def test_approvals_deck_decide_and_undo():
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
