"""Slice 2：Telegram 回覆情報卡追加 user_note 與 1-tap 關注角度鏡頭按鈕整合測試。"""
from __future__ import annotations

import uuid
from unittest.mock import AsyncMock

import pytest

from app.bot.telegram_bot import (
    TelegramBot,
    parse_intent_lenses,
    toggle_intent_lens,
)
from app.config import settings
from app.database import (
    create_ingest_task,
    find_item_id_by_telegram_message,
    get_item_by_id,
    init_db,
    save_item,
    set_ingest_task_message_id,
    update_task_status,
)


def _mk_item(title: str = "分類與工作流接續實戰") -> str:
    seed = uuid.uuid4().hex[:8]
    return save_item({
        "url": f"https://threads.net/p/slice2-{seed}",
        "source_type": "web",
        "category_name": "AI",
        "title_l1": title,
        "summary_l1": "用結構化標籤與狀態機做長流程接續",
        "tech_tags": ["Agent", "Workflow"],
        "origin": "manual",
        "is_read": 0,
        "content_raw": "這篇原文說明如何做好多步驟分類與任務接續。",
    })


def test_intent_lens_parse_and_toggle_roundtrip():
    assert parse_intent_lenses("read") == []
    nxt, on = toggle_intent_lens("read", "method")
    assert on is True and nxt == "lens:method"

    nxt2, on2 = toggle_intent_lens(nxt, "must")
    assert on2 is True and nxt2 == "lens:method,lens:must"
    assert parse_intent_lenses(nxt2) == ["method", "must"]

    nxt3, on3 = toggle_intent_lens(nxt2, "method")
    assert on3 is False and nxt3 == "lens:must"

    nxt4, on4 = toggle_intent_lens(nxt3, "must")
    assert on4 is False and nxt4 == "read"

    # 保留非鏡頭既有 intent
    preserved, on5 = toggle_intent_lens("agent_eval", "ui")
    assert on5 is True and preserved == "agent_eval,lens:ui"
    back, on6 = toggle_intent_lens(preserved, "ui")
    assert on6 is False and back == "agent_eval"


@pytest.mark.asyncio
async def test_telegram_lens_callback_and_reply_note_in_place(monkeypatch):
    init_db()
    owner_id = 99001122
    monkeypatch.setattr(settings, "TELEGRAM_ALLOWED_USER_IDS_RAW", str(owner_id))

    item_id = _mk_item()
    chat_id = owner_id
    card_msg_id = 778899

    # 模擬 worker 完成任務並綁定 message_id -> item_id
    task = create_ingest_task(
        url=f"https://threads.net/p/task-{item_id}",
        source="telegram",
        chat_id=chat_id,
        dedupe_key=f"dedupe-{item_id}",
    )
    set_ingest_task_message_id(task["id"], card_msg_id)
    update_task_status(task["id"], status="completed", item_id=item_id)
    assert find_item_id_by_telegram_message(chat_id, card_msg_id) == item_id

    bot = TelegramBot(token="test-bot-token")
    bot.send_api = AsyncMock(return_value={"ok": True, "result": {"message_id": 999}})
    bot.edit_message_text = AsyncMock(return_value={"ok": True})
    bot.send_message = AsyncMock(return_value={"ok": True, "result": {"message_id": 1001}})
    bot.set_message_reaction = AsyncMock(return_value={"ok": True})
    bot.answer_callback_query = AsyncMock(return_value={"ok": True})

    # 1. 檢查預設卡片鍵盤含 4 顆關注角度按鈕
    kb0 = bot.build_item_keyboard(get_item_by_id(item_id))
    lens_row = [b["callback_data"] for row in kb0["inline_keyboard"] for b in row if str(b.get("callback_data", "")).startswith("lens:")]
    assert lens_row == [
        f"lens:method:{item_id}",
        f"lens:tool:{item_id}",
        f"lens:ui:{item_id}",
        f"lens:must:{item_id}",
    ]

    # 2. 點擊 1-tap「看方法」與「必深挖」
    await bot.handle_callback({
        "id": "cb-1",
        "from": {"id": owner_id},
        "data": f"lens:method:{item_id}",
        "message": {"chat": {"id": chat_id}, "message_id": card_msg_id, "text": "摘要卡"},
    })
    assert get_item_by_id(item_id)["intent"] == "lens:method"
    bot.answer_callback_query.assert_awaited_with("cb-1", "已標記：看方法")

    await bot.handle_callback({
        "id": "cb-2",
        "from": {"id": owner_id},
        "data": f"lens:must:{item_id}",
        "message": {"chat": {"id": chat_id}, "message_id": card_msg_id, "text": "摘要卡"},
    })
    assert get_item_by_id(item_id)["intent"] == "lens:method,lens:must"

    # 檢查高亮與卡片 HTML 顯示
    updated_after_lens = get_item_by_id(item_id)
    kb1 = bot.build_item_keyboard(updated_after_lens)
    lens_texts = [b["text"] for row in kb1["inline_keyboard"] for b in row if str(b.get("callback_data", "")).startswith("lens:")]
    assert "✓看方法" in lens_texts and "✓必深挖" in lens_texts
    assert "看方法 · 必深挖" in bot.build_item_card_html(updated_after_lens)

    # 3. 回覆該張情報卡純文字 -> 直接追加 user_note 並原地刷新卡片（不新建第二筆收錄）
    await bot.handle_update({
        "update_id": 5001,
        "message": {
            "message_id": 880001,
            "chat": {"id": chat_id},
            "from": {"id": owner_id},
            "text": "重點看他的分類與接續方法",
            "reply_to_message": {"message_id": card_msg_id, "text": "舊卡片"},
        },
    })
    after_note1 = get_item_by_id(item_id)
    assert after_note1["user_note"] == "重點看他的分類與接續方法"
    assert "## 使用者隨手筆記" in after_note1["content_raw"]
    assert "重點看他的分類與接續方法" in bot.build_item_card_html(after_note1)

    # 4. 再透過 reply_markup 備援定位（模擬舊訊息不在 ingest_tasks）二次追加備註
    await bot.handle_update({
        "update_id": 5002,
        "message": {
            "message_id": 880002,
            "chat": {"id": chat_id},
            "from": {"id": owner_id},
            "text": "第二句補充：對照 OmniKit",
            "reply_to_message": {
                "message_id": 111222,  # 不在 ingest_tasks
                "reply_markup": {"inline_keyboard": [[{"text": "☆ 加星", "callback_data": f"star:{item_id}"}]]},
            },
        },
    })
    after_note2 = get_item_by_id(item_id)
    assert "重點看他的分類與接續方法" in after_note2["user_note"]
    assert "第二句補充：對照 OmniKit" in after_note2["user_note"]

    # 4b. 若回覆卡片時內含新 URL，應正常建立新收錄任務而不汙染原卡片備註
    await bot.handle_update({
        "update_id": 5003,
        "message": {
            "message_id": 880003,
            "chat": {"id": chat_id},
            "from": {"id": owner_id},
            "text": "順便收這篇 https://example.com/follow-up-article",
            "reply_to_message": {"message_id": card_msg_id, "text": "舊卡片"},
        },
    })
    assert "example.com" not in (get_item_by_id(item_id)["user_note"] or "")

    # 5. 契約驗證：items.intent 與 items.user_note 維持 /omnikit-watch 約定格式（不依賴外部目錄路徑）
    final_item = get_item_by_id(item_id)
    assert final_item["intent"] == "lens:method,lens:must"
    assert "重點看他的分類與接續方法" in final_item["user_note"]

    # 6. P1-4 重送冪等與多段回覆防重複：同一 message_id 即使 send_message 失敗後被輪詢重送，user_note 只追加一次
    bot.send_message = AsyncMock(side_effect=RuntimeError("simulated transient network error"))
    dup_update = {
        "update_id": 5010,
        "message": {
            "message_id": 880010,
            "chat": {"id": chat_id},
            "from": {"id": owner_id},
            "text": "第一段重點\n\n第二段細節",
            "reply_to_message": {
                "message_id": card_msg_id,
                "reply_markup": {"inline_keyboard": [[{"text": "☆ 加星", "callback_data": f"star:{item_id}"}]]},
            },
        },
    }
    await bot.handle_update(dup_update)
    await bot.handle_update(dup_update)  # 模擬輪詢重送
    after_dup = get_item_by_id(item_id)
    assert after_dup["user_note"].count("第一段重點") == 1
    assert after_dup["content_raw"].count("第二段細節") == 1

    # 7. P2 批次收據防錯指：就算同 message_id 在 ingest_tasks 指向 item_b，reply_markup 內的 item_a 優先精準命中
    item_b = _mk_item("同批次第二篇")
    task_b = create_ingest_task(
        url=f"https://threads.net/p/task-{item_b}",
        source="telegram",
        chat_id=chat_id,
        dedupe_key=f"dedupe-{item_b}",
    )
    set_ingest_task_message_id(task_b["id"], card_msg_id)
    update_task_status(task_b["id"], status="completed", item_id=item_b)
    bot.send_message = AsyncMock(return_value={"ok": True, "result": {"message_id": 1002}})
    await bot.handle_update({
        "update_id": 5011,
        "message": {
            "message_id": 880011,
            "chat": {"id": chat_id},
            "from": {"id": owner_id},
            "text": "只給第一篇的備註",
            "reply_to_message": {
                "message_id": card_msg_id,
                "reply_markup": {"inline_keyboard": [[{"text": "☆ 加星", "callback_data": f"star:{item_id}"}]]},
            },
        },
    })
    assert "只給第一篇的備註" in get_item_by_id(item_id)["user_note"]
    assert "只給第一篇的備註" not in (get_item_by_id(item_b)["user_note"] or "")

    # 8. 超 2000 字上限明確告知而不靜默吞字
    await bot.handle_update({
        "update_id": 5012,
        "message": {
            "message_id": 880012,
            "chat": {"id": chat_id},
            "from": {"id": owner_id},
            "text": "超長補充" * 600,
            "reply_to_message": {
                "message_id": card_msg_id,
                "reply_markup": {"inline_keyboard": [[{"text": "☆ 加星", "callback_data": f"star:{item_id}"}]]},
            },
        },
    })
    assert "上限" in str(bot.send_message.await_args_list[-1])
    assert len(get_item_by_id(item_id)["user_note"]) <= 2000

