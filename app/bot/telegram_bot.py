"""
OmniKeep Telegram Private Ingestion Bot
Allows forwarding links, articles, and text notes directly into your Second Brain.
Uses httpx for lightweight, zero-dependency async Telegram Bot API polling.
Decoupled architecture: Ingestion loop acknowledges in <50ms and persists to SQLite;
Background worker executes dual-stream analysis and asynchronously renders cards.
"""

import asyncio
import html
import inspect
import json
import logging
import re
import sqlite3
import time
from typing import Optional, Dict, Any, List
import httpx

from app.bot.telegram_pairing import bind_telegram_user, redeem_pairing_code
from app.config import settings
from app.database import (
    get_ingest_task,
    find_item_id_by_telegram_message,
    append_telegram_reply_note,
    get_db_connection,
    update_task_status,
    get_items,
    get_item_by_id,
    update_item_field,
    get_status_counts,
    create_ingest_task,
    set_ingest_task_message_id,
    get_user_setting,
    set_user_setting,
    get_swipe_deck,
    log_behavior_event,
    get_proposals,
    get_proposal,
    decide_proposal,
    get_interest_profile_record,
    set_interest_profile,
    get_sub_entities_for_parent
)

from app.intent_lens import (
    INTENT_LENS_OPTIONS,
    LENS_SHORT_LABEL as _LENS_SHORT_LABEL,
    VALID_LENS_KEYS as _VALID_LENS_KEYS,
    parse_intent_lenses,
    toggle_intent_lens,
)

logger = logging.getLogger("omnikeep.telegram_bot")

_CARD_CALLBACK_ITEM_RE = re.compile(r"^(?:star|archive|detail|collapse|lens:[a-z]+):([A-Za-z0-9_-]+)$")


def _extract_item_id_from_reply_message(chat_id: Any, reply_msg: Dict[str, Any]) -> Optional[str]:
    """先看被回覆訊息的 inline_keyboard callback_data（避免批次多連結收據指錯收藏），再退回 ingest_tasks(chat_id, message_id)。"""
    if not isinstance(reply_msg, dict):
        return None
    markup = reply_msg.get("reply_markup") or {}
    for row in markup.get("inline_keyboard") or []:
        if not isinstance(row, list):
            continue
        for btn in row:
            if not isinstance(btn, dict):
                continue
            cb = str(btn.get("callback_data") or "")
            m = _CARD_CALLBACK_ITEM_RE.match(cb)
            if m:
                return m.group(1)
    reply_msg_id = reply_msg.get("message_id")
    if reply_msg_id is not None:
        by_db = find_item_id_by_telegram_message(chat_id, int(reply_msg_id))
        if by_db:
            return by_db
    return None


def _reply_markup_is_detail_mode(message: Dict[str, Any]) -> bool:
    """以鍵盤是否含 `collapse:` 按鈕確定性判定詳情模式，避免內文剛好出現關鍵字而誤判。"""
    markup = (message or {}).get("reply_markup") or {}
    for row in markup.get("inline_keyboard") or []:
        if not isinstance(row, list):
            continue
        for btn in row:
            if isinstance(btn, dict) and str(btn.get("callback_data") or "").startswith("collapse:"):
                return True
    return False

_bot_instance: Optional["TelegramBot"] = None

def get_telegram_bot() -> Optional["TelegramBot"]:
    """Global singleton access to TelegramBot for asynchronous notifications"""
    global _bot_instance
    if not settings.TELEGRAM_BOT_TOKEN:
        return None
    if _bot_instance is None:
        _bot_instance = TelegramBot()
    return _bot_instance

async def notify_task_heartbeat(chat_id: int, message_id: int, text: str):
    """Worker notification: updates progress heartbeat in place"""
    bot = get_telegram_bot()
    if not bot:
        return
    try:
        await bot.edit_message_text(chat_id, message_id, text)
    except Exception as e:
        logger.warning(f"[Telegram Heartbeat] Failed to update ({chat_id}:{message_id}): {e}")

def build_failure_keyboard(task_id: Optional[str] = None, message_id: Optional[int] = None) -> Dict[str, Any]:
    buttons = []
    if task_id:
        buttons.append({"text": "🔄 重新解析", "callback_data": f"retry_task:{task_id}"})
    if message_id:
        buttons.append({"text": "🗑️ 刪除", "callback_data": f"delete_msg:{message_id}"})
    return {"inline_keyboard": [buttons]} if buttons else {"inline_keyboard": []}

async def notify_task_completed(chat_id: int, message_id: int, item: Dict[str, Any], *, strict: bool = False, task_id: Optional[str] = None):
    """Worker notification: renders finished intelligence card in place or as reply"""
    bot = get_telegram_bot()
    if not bot:
        if strict:
            raise RuntimeError("Telegram bot unavailable for completion delivery")
        return
    try:
        card = bot.build_item_card_html(item)
        kb = bot.build_item_keyboard(item, mode="summary")
        link_opts = None
        if item.get("cover_image"):
            link_opts = {
                "is_disabled": False,
                "url": item["cover_image"],
                "prefer_large_media": True,
                "show_above_text": True
            }
        result = await bot.edit_message_text(chat_id, message_id, card, reply_markup=kb, link_preview_options=link_opts)
        if isinstance(result, dict) and result.get("ok") is False:
            description = str(result.get("description", "Telegram API error"))
            if "message is not modified" not in description.lower():
                send_call = bot.send_message(
                    chat_id, card, reply_markup=kb,
                    reply_to_message_id=message_id,
                    link_preview_options=link_opts
                )
                send_res = await send_call if inspect.isawaitable(send_call) else send_call
                if strict:
                    if not isinstance(send_res, dict) or send_res.get("ok") is False:
                        raise RuntimeError(f"Telegram completion delivery: {description}")
        rx = bot.set_message_reaction(chat_id, message_id, "✅")
        if inspect.isawaitable(rx):
            await rx
    except Exception as e:
        logger.warning(f"[Telegram Complete] Failed to render card ({chat_id}:{message_id}): {e}")
        if strict:
            raise

async def notify_task_failed(chat_id: int, message_id: int, error_text: str):
    """Worker notification: updates error state with actionable retry and cleanup buttons"""
    bot = get_telegram_bot()
    if not bot:
        return
    try:
        task_id = None
        try:
            conn = get_db_connection()
            row = conn.execute(
                "SELECT id FROM ingest_tasks WHERE chat_id = ? AND message_id = ? ORDER BY created_at DESC LIMIT 1",
                (chat_id, message_id)
            ).fetchone()
            conn.close()
            if row:
                task_id = row["id"]
        except Exception:
            pass

        err_msg = f"⚠️ <b>這個連結沒有收藏成功</b>\n\n原因：<code>{html.escape(error_text)}</code>"
        kb = build_failure_keyboard(task_id=task_id, message_id=message_id)
        result = await bot.edit_message_text(chat_id, message_id, err_msg, reply_markup=kb)
        if isinstance(result, dict) and result.get("ok") is False:
            description = str(result.get("description", "Telegram API error"))
            logger.warning(f"[Telegram Failed] Telegram rejected edit ({chat_id}:{message_id}): {description}")
            send_call = bot.send_message(chat_id, err_msg, reply_markup=kb, reply_to_message_id=message_id)
            if inspect.isawaitable(send_call):
                await send_call
        rx = bot.set_message_reaction(chat_id, message_id, "⚠️")
        if inspect.isawaitable(rx):
            await rx
    except Exception as e:
        logger.warning(f"[Telegram Failed] Failed to update error ({chat_id}:{message_id}): {e}")

def build_mode_keyboard(current_mode: str) -> Dict[str, Any]:
    heartbeat_check = " ✓" if current_mode == "heartbeat" else ""
    quiet_check = " ✓" if current_mode == "quiet" else ""
    return {
        "inline_keyboard": [
            [
                {"text": f"即時心跳{heartbeat_check}", "callback_data": "set_mode:heartbeat"},
                {"text": f"靜默模式{quiet_check}", "callback_data": "set_mode:quiet"}
            ]
        ]
    }

def build_deck_keyboard(item_id: str) -> Dict[str, Any]:
    """P1 swipe deck: 👍/👎/⭐ are training labels, 💤 re-queues only (never a label)."""
    return {
        "inline_keyboard": [
            [
                {"text": "保留", "callback_data": f"swipe_up:{item_id}"},
                {"text": "收藏", "callback_data": f"swipe_star:{item_id}"},
                {"text": "💤 稍後", "callback_data": f"snooze:{item_id}"},
                {"text": "略過", "callback_data": f"swipe_down:{item_id}"},
            ]
        ]
    }

def build_proposal_keyboard(proposal_id: str) -> Dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {"text": "核准", "callback_data": f"prop:{proposal_id}:approve"},
                {"text": "💤 稍後", "callback_data": f"prop:{proposal_id}:snooze"},
                {"text": "忽略", "callback_data": f"prop:{proposal_id}:dismiss"},
            ]
        ]
    }

def build_dreampass_keyboard(proposal_id: int) -> Dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {"text": "採用調整", "callback_data": f"dreampass:{proposal_id}:apply"},
                {"text": "忽略", "callback_data": f"dreampass:{proposal_id}:dismiss"},
            ]
        ]
    }

def build_dreampass_card_html(prop: Dict[str, Any]) -> str:
    obs = html.escape(str(prop.get("observations", "")))
    sug = html.escape(str(prop.get("suggested_profile", "")))
    diff = html.escape(str(prop.get("diff_summary", "")))
    return (
        f"<b>Dream Pass 偏好自省</b>\n\n"
        f"<b>近期偏好觀察</b>\n{obs}\n\n"
        f"<b>建議調整方向</b>\n<code>{diff}</code>\n\n"
        f"<b>調整後畫像描述</b>\n<i>{sug}</i>\n\n"
        f"點擊下方按鈕以核准更新畫像："
    )

def build_deck_card_html(item: Dict[str, Any], remaining: int) -> str:
    tags = " ".join(f"#{t}" for t in (item.get("tech_tags") or [])[:4])
    title = html.escape(item.get("title_l1", ""))
    summary = html.escape((item.get("summary_l1") or "")[:200])
    reasons = [str(r) for r in (item.get("reasons") or []) if str(r)]
    reason_block = ""
    if reasons:
        shown = "\n".join(f"· {html.escape(r)}" for r in reasons[:3])
        reason_block = f"\n<b>為什麼給你看：</b>\n{shown}\n"
    return (
        f"<b>探索找到的內容</b> <i>（還有 {remaining} 則）</i>\n\n"
        f"<b>{title}</b>\n"
        f"{summary}\n"
        f"{reason_block}\n"
        f"<i>{html.escape(tags)}</i>\n\n"
        f"<i>👍/👎/⭐ 會教會 OmniKeep 你的品味；稍後明天再出現，不算意見。</i>"
    )

def build_proposal_card_html(prop: Dict[str, Any]) -> str:
    title = html.escape(prop.get("title_l1") or "（無標題）")
    summary = html.escape((prop.get("summary_l1") or "")[:200])
    deep = prop.get("deep_analysis") or ""
    evidence_block = ""
    if "雙邊證據鏈" in deep or "模組與結論" in deep:
        lines = []
        for line in deep.split("\n"):
            line_s = line.strip()
            if any(line_s.startswith(prefix) for prefix in (
                "- **建議改動模組**：",
                "- **外部情報依據**：",
                "- **本機現狀依據**：",
                "- **最小改動步驟**：",
                "- **驗收方式**："
            )):
                clean = line_s.lstrip("- ").replace("**", "").replace("`", "")
                lines.append(f"· {html.escape(clean)}")
        if lines:
            evidence_block = "\n<b>📋 模組與證據鏈：</b>\n" + "\n".join(lines[:4]) + "\n"

    return (
        f"🔭 <b>模組提案卡</b>\n\n<b>{title}</b>\n{summary}\n"
        f"{evidence_block}\n"
        f"🎯 影響 {prop.get('impact', '?')} · 🔍 信心 {prop.get('confidence', '?')} · 🏗️ 成本 {prop.get('effort', '?')}"
    )

def mermaid_steps(code: str) -> list:
    """A mermaid diagram's steps as text: the node labels in the order they first appear, or the
    messages of a sequence diagram. Mirrors mermaidSteps in frontend/src/lib/mermaid.ts."""
    lines = [l.strip() for l in code.splitlines() if l.strip()]
    if lines and lines[0].startswith("sequenceDiagram"):
        out = []
        for l in lines[1:]:
            m = re.match(r'^([^-:]+?)\s*-{1,2}>{1,2}[+-]?\s*([^:]+?)\s*:\s*(.+)$', l)
            if m:
                out.append(f"{m.group(1).strip()} → {m.group(2).strip()}：{m.group(3).strip()}")
        return out
    steps, seen = [], set()
    for m in re.finditer(r'\b([A-Za-z]\w*)\s*[\[({]+"?([^"\])}]+)"?[\])}]+', code):
        if m.group(1) not in seen:
            seen.add(m.group(1))
            steps.append(m.group(2).strip())
    return steps


def flow_steps(code: str) -> list:
    """A flow block's step names in order (the third ｜ field of each step line). Mirrors
    parseFlow in frontend/src/lib/flowchart.ts."""
    steps = []
    for line in code.splitlines():
        f = [x.strip() for x in re.split(r'[｜|]', line.strip())]
        if len(f) >= 3 and re.fullmatch(r'[A-Za-z]\w{0,2}', f[0]) and f[2]:
            steps.append(f[2])
    return steps


def _flatten_deep_layout(text: str) -> str:
    """The deep analysis is written for the reading page: <details> sections, Markdown tables and
    mermaid flowcharts. Telegram shows none of these, so each becomes plain lines: a section's
    <summary> a heading, a table row cells joined by ｜, a flowchart (flow or mermaid) its steps joined by →."""
    text = re.sub(r'```flow\s*\n(.*?)```',
                  lambda m: " → ".join(flow_steps(m.group(1))) + "\n", text, flags=re.DOTALL)
    text = re.sub(r'```mermaid\s*\n(.*?)```',
                  lambda m: " → ".join(mermaid_steps(m.group(1))) + "\n", text, flags=re.DOTALL)
    out = []
    for line in text.splitlines():
        s = line.strip()
        if s in ("<details>", "</details>"):
            continue
        m = re.fullmatch(r'<summary>(.*)</summary>', s)
        if m:
            out.append(f"### {m.group(1).strip()}")
            continue
        if s.startswith("|") and s.endswith("|"):
            cells = [c.strip() for c in s.strip("|").split("|")]
            if all(re.fullmatch(r':?-{2,}:?', c) for c in cells):
                continue
            out.append("｜".join(cells))
            continue
        out.append(line)
    return "\n".join(out)


def markdown_to_telegram_html(text: str) -> str:
    """
    Robust Markdown to Telegram HTML converter.
    Telegram HTML only supports: <b>, <i>, <u>, <s>, <a>, <code>, <pre>, <blockquote>.
    """
    if not text:
        return ""

    text = _flatten_deep_layout(text)
    code_blocks = []
    def save_code_block(match):
        code = match.group(2)
        idx = len(code_blocks)
        code_blocks.append(code)
        return f"\n__CODE_BLOCK_{idx}__\n"

    cleaned = re.sub(r'```([a-zA-Z0-9_\-\+]*)\n?(.*?)```', save_code_block, text, flags=re.DOTALL)
    lines = cleaned.splitlines()
    out_lines = []

    def format_inline(s: str) -> str:
        s = re.sub(r'`([^`]+)`', r'<code>\1</code>', s)
        s = re.sub(r'\*\*([^*]+)\*\*', r'<b>\1</b>', s)
        s = re.sub(r'__([^_]+)__', r'<b>\1</b>', s)
        s = re.sub(r'(?<!\*)\*([^*]+)\*(?!\*)', r'<i>\1</i>', s)
        s = re.sub(r'\[([^\]]+)\]\((https?://[^\s)]+)\)', r'<a href="\2">\1</a>', s)
        return s

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("__CODE_BLOCK_") and stripped.endswith("__"):
            out_lines.append(stripped)
            continue
        if not stripped:
            out_lines.append("")
            continue

        # Header
        m_head = re.match(r'^(#{1,6})\s+(.+)$', line)
        if m_head:
            header_text = html.escape(m_head.group(2).strip())
            out_lines.append(f"<b>{format_inline(header_text)}</b>")
            continue

        # Blockquote
        m_quote = re.match(r'^>\s*(.+)$', line)
        if m_quote:
            q_text = html.escape(m_quote.group(1).strip())
            out_lines.append(f"<blockquote>{format_inline(q_text)}</blockquote>")
            continue

        # Bullet list
        m_bullet = re.match(r'^(\s*)[-*+•]\s+(.+)$', line)
        if m_bullet:
            indent = "  " if len(m_bullet.group(1)) >= 2 else ""
            b_text = html.escape(m_bullet.group(2).strip())
            out_lines.append(f"{indent}• {format_inline(b_text)}")
            continue

        # Ordered list
        m_num = re.match(r'^(\s*)(\d+)\.\s+(.+)$', line)
        if m_num:
            indent = "  " if len(m_num.group(1)) >= 2 else ""
            n_text = html.escape(m_num.group(3).strip())
            out_lines.append(f"{indent}{m_num.group(2)}. {format_inline(n_text)}")
            continue

        # Normal line
        norm_text = html.escape(line)
        out_lines.append(format_inline(norm_text))

    assembled = "\n".join(out_lines)
    for idx, code in enumerate(code_blocks):
        escaped_code = html.escape(code.strip())
        assembled = assembled.replace(f"__CODE_BLOCK_{idx}__", f"<pre><code>{escaped_code}</code></pre>")

    return re.sub(r'\n{3,}', '\n\n', assembled).strip()

class TelegramBot:
    def __init__(self, token: Optional[str] = None):
        self.token = token or settings.TELEGRAM_BOT_TOKEN
        if not self.token:
            raise ValueError("還沒有設定機器人權杖：到 OmniKeep 的「設定 › 收錄管道」貼上（或在 .env 設定 TELEGRAM_BOT_TOKEN）。")
        self.api_url = f"https://api.telegram.org/bot{self.token}"
        self.running = False
        self._client: Optional[httpx.AsyncClient] = None
        self._username: Optional[str] = None

    async def get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(timeout=45.0)
        return self._client

    async def close(self):
        self.running = False
        if self._client and not self._client.is_closed:
            await self._client.aclose()

    def is_authorized(self, user_id: int) -> bool:
        allowed = settings.telegram_allowed_ids
        if not allowed:
            return False
        return user_id in allowed

    async def send_api(self, method: str, data: Dict[str, Any]) -> Dict[str, Any]:
        client = await self.get_client()
        resp = await client.post(f"{self.api_url}/{method}", json=data)
        return resp.json()

    async def get_username(self) -> Optional[str]:
        """The bot's @username (for t.me links), looked up once with getMe."""
        if not self._username:
            res = await self.send_api("getMe", {})
            self._username = (res.get("result") or {}).get("username")
        return self._username

    async def pair(self, chat: Dict[str, Any], user_id: int, code: str):
        """Bind the sender of a one-time pairing link (/start <code>) as an owner."""
        chat_id = chat.get("id")
        if chat.get("type") != "private" or not user_id:
            await self.send_message(chat_id, "⛔ 只能在和機器人的私人對話裡配對。")
            return
        if not redeem_pairing_code(code):
            await self.send_message(chat_id, "⛔ <b>配對連結無效或已過期</b>。請在 OmniKeep 網頁的「設定 › 收錄管道」重新產生。")
            return
        earlier_owners = [owner for owner in settings.telegram_allowed_ids if owner != user_id]
        persisted = bind_telegram_user(user_id)
        logger.warning("Telegram user %s bound as an owner through a pairing link", user_id)
        await self.send_message(
            chat_id,
            f"🎉 <b>已綁定為 OmniKeep 擁有者</b>（<code>{user_id}</code>）。傳 /help 看看能做什麼。"
            + ("" if persisted else "\n\n⚠️ 綁定沒有存進資料庫，重新啟動後需要再配對一次。"),
        )
        for owner in earlier_owners:
            await self.send_message(
                owner,
                f"🔐 Telegram 帳號 <code>{user_id}</code> 剛透過配對連結取得 OmniKeep 存取權。"
                f"如果不是你操作的，請到 OmniKeep 網頁的「設定 › 收錄管道」移除它。",
            )

    async def set_message_reaction(self, chat_id: int, message_id: int, emoji: str = "") -> bool:
        """Set or clear emoji reaction on a message (Telegram Bot API 7.0+)"""
        try:
            payload: Dict[str, Any] = {
                "chat_id": chat_id,
                "message_id": message_id,
                "reaction": [{"type": "emoji", "emoji": emoji}] if emoji else []
            }
            res = await self.send_api("setMessageReaction", payload)
            return bool(res.get("ok"))
        except Exception as e:
            logger.debug(f"[Telegram Reaction] Notice: {e}")
            return False

    async def delete_message(self, chat_id: int, message_id: int) -> bool:
        """Delete a message from chat"""
        try:
            res = await self.send_api("deleteMessage", {"chat_id": chat_id, "message_id": message_id})
            return bool(res.get("ok"))
        except Exception as e:
            logger.warning(f"[Telegram Delete] Failed: {e}")
            return False

    async def send_message(
        self,
        chat_id: int,
        text: str,
        parse_mode: str = "HTML",
        reply_markup: Optional[Dict[str, Any]] = None,
        reply_to_message_id: Optional[int] = None,
        link_preview_options: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": parse_mode,
        }
        if link_preview_options is not None:
            payload["link_preview_options"] = link_preview_options
        else:
            payload["disable_web_page_preview"] = True
        if reply_markup:
            payload["reply_markup"] = reply_markup
        if reply_to_message_id:
            payload["reply_to_message_id"] = reply_to_message_id
        return await self.send_api("sendMessage", payload)

    async def edit_message_text(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        parse_mode: str = "HTML",
        reply_markup: Optional[Dict[str, Any]] = None,
        link_preview_options: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text,
            "parse_mode": parse_mode,
        }
        if link_preview_options is not None:
            payload["link_preview_options"] = link_preview_options
        else:
            payload["disable_web_page_preview"] = True
        if reply_markup:
            payload["reply_markup"] = reply_markup
        return await self.send_api("editMessageText", payload)

    async def answer_callback_query(self, callback_query_id: str, text: str = "", show_alert: bool = False):
        await self.send_api("answerCallbackQuery", {
            "callback_query_id": callback_query_id,
            "text": text,
            "show_alert": show_alert
        })

    @staticmethod
    def _render_sub_entities_sections(sub_entities: List[Dict[str, Any]], *, detail_mode: bool = False) -> str:
        """Partition and format sub-entities so every section count matches its listed items."""
        if not sub_entities:
            return ""

        from app.parsers.github_repo import repo_from_url
        from app.research.tool_resolver import is_valid_http_url

        competitor_items: List[str] = []
        taiwan_items: List[str] = []
        original_video_items: List[str] = []
        oss_items: List[str] = []
        service_items: List[str] = []
        candidate_items: List[str] = []

        for sub in sub_entities:
            if not isinstance(sub, dict):
                continue
            raw_name = (sub.get("target_name") or "").strip()
            t_url = (sub.get("target_canonical_url") or "").strip()
            raw_ctx = (sub.get("mention_context") or "").strip()
            if not raw_name and not t_url and not raw_ctx:
                continue

            safe_url = t_url if is_valid_http_url(t_url) else ""
            t_name = html.escape(raw_name or "開源專案")
            ctx = html.escape(raw_ctx)
            link_markup = f"<a href=\"{html.escape(safe_url)}\">{t_name}</a>" if safe_url else f"<b>{t_name}</b>"

            if "[庫內競品]" in ctx:
                ctx_clean = ctx.replace("[庫內競品]", "").strip(" ·-")
                competitor_items.append(
                    f"• <b>同賽道競品</b>：{link_markup}" + (f"\n  <i>💡 {ctx_clean}</i>" if ctx_clean else "")
                )
            elif "[上位替代]" in ctx:
                ctx_clean = ctx.replace("[上位替代]", "").strip(" ·-")
                competitor_items.append(
                    f"• <b>上位替代</b>：{link_markup}" + (f"\n  <i>💡 {ctx_clean}</i>" if ctx_clean else "")
                )
            elif "[庫內重複]" in ctx:
                ctx_clean = ctx.replace("[庫內重複]", "").strip(" ·-")
                competitor_items.append(
                    f"• <b>重複收錄</b>：{link_markup}" + (f"\n  <i>💡 {ctx_clean}</i>" if ctx_clean else "")
                )
            elif "[原片來源]" in ctx:
                ctx_clean = ctx.replace("[原片來源]", "").strip(" ·-")
                original_video_items.append(
                    f"• {link_markup}" + (f" — {ctx_clean}" if ctx_clean else "")
                )
            elif "[台灣對等資源]" in ctx:
                ctx_clean = ctx.replace("[台灣對等資源]", "").strip(" ·-")
                taiwan_items.append(
                    f"• {link_markup}" + (f" — {ctx_clean}" if ctx_clean else "")
                )
            elif "[疑似候選]" in ctx or "[待確認]" in ctx:
                ctx_clean = ctx.replace("[疑似候選]", "").replace("[待確認]", "").strip(" ·-")
                candidate_items.append(
                    f"• {link_markup}" + (f" — {ctx_clean}" if ctx_clean else "")
                )
            else:
                line = f"• {link_markup}" + (f" — {ctx}" if ctx else "")
                is_oss = bool(
                    safe_url and (repo_from_url(safe_url) or "huggingface.co" in safe_url.lower())
                )
                if is_oss:
                    oss_items.append(line)
                elif safe_url:
                    service_items.append(line)
                else:
                    candidate_items.append(line)

        tools_section = ""
        if original_video_items:
            tools_section += "\n\n🎬 <b>原片來源</b>\n" + "\n".join(original_video_items[:2])

        if competitor_items:
            shown_comp = competitor_items if detail_mode else competitor_items[:3]
            tools_section += "\n\n⚖️ <b>庫內競品與關聯提醒</b>\n" + "\n".join(shown_comp)

        if taiwan_items:
            shown_tw = taiwan_items if detail_mode else taiwan_items[:3]
            tools_section += "\n\n🇹🇼 <b>台灣/在地對等資源</b>\n" + "\n".join(shown_tw)

        if oss_items:
            has_hf = any("huggingface.co" in x for x in oss_items)
            has_gh = any("github.com" in x for x in oss_items)
            count_suffix = f" ({len(oss_items)})" if (detail_mode or len(oss_items) > 1) else ""
            list_suffix = "清單" if detail_mode else ""
            if has_hf and has_gh:
                section_title = f"📦 🤗 <b>提及專案與 AI 模型{list_suffix}{count_suffix}</b>"
            elif has_hf:
                section_title = f"🤗 <b>提及 AI 模型 / 權重{list_suffix}{count_suffix}</b>"
            else:
                section_title = f"📦 <b>提及開源專案{list_suffix}{count_suffix}</b>"

            max_verified = len(oss_items) if detail_mode else 8
            tools_section += f"\n\n{section_title}\n" + "\n".join(oss_items[:max_verified])
            if not detail_mode and len(oss_items) > max_verified:
                rem = len(oss_items) - max_verified
                tools_section += f"\n<i>...以及另外 {rem} 個專案（可點擊「深入剖析」查看全貌）</i>"

        if service_items:
            count_svc = f" ({len(service_items)})" if (detail_mode or len(service_items) > 1) else ""
            list_suffix = "清單" if detail_mode else ""
            max_svc = len(service_items) if detail_mode else 6
            tools_section += f"\n\n🔧 <b>提及工具與服務{list_suffix}{count_svc}</b>\n" + "\n".join(service_items[:max_svc])
            if not detail_mode and len(service_items) > max_svc:
                rem_svc = len(service_items) - max_svc
                tools_section += f"\n<i>...以及另外 {rem_svc} 個工具與服務（可點擊「深入剖析」查看全貌）</i>"

        if candidate_items:
            count_cand = f" ({len(candidate_items)})" if len(candidate_items) > 1 else ""
            max_cand = len(candidate_items) if detail_mode else 5
            tools_section += f"\n\n🔍 <b>疑似提及專案（未確認{count_cand}）</b>\n" + "\n".join(candidate_items[:max_cand])
            if not detail_mode and len(candidate_items) > max_cand:
                rem_cand = len(candidate_items) - max_cand
                tools_section += f"\n<i>...以及另外 {rem_cand} 個候選專案</i>"

        return tools_section

    def build_item_card_html(self, item: Dict[str, Any]) -> str:
        title = html.escape(item.get("title_l1", "未命名的收藏"))
        category = html.escape(item.get("category_name", "INBOX")).upper()
        source = html.escape(item.get("source_type", "WEB")).upper()
        author = html.escape((item.get("author") or "").strip())
        summary = html.escape((item.get("summary_l1") or "").strip())

        # Extract user note: prefer items.user_note, fallback to content_raw section
        user_note = (item.get("user_note") or "").strip()
        if not user_note:
            content_raw = item.get("content_raw", "")
            if "## 使用者隨手筆記" in content_raw:
                m_note = re.search(r'## 使用者隨手筆記(?:/備忘)?\s*\n+(.*?)\n\n', content_raw, re.DOTALL)
                if m_note:
                    user_note = m_note.group(1).strip()

        active_lenses = parse_intent_lenses(item.get("intent") or "")
        lens_section = ""
        if active_lenses:
            lens_text = " · ".join(_LENS_SHORT_LABEL[k] for k in active_lenses)
            lens_section = f"\n\n🎯 <b>關注角度</b>：<code>{html.escape(lens_text)}</code>"

        # Metadata line: [CATEGORY] · Author · SOURCE
        meta_parts = [f"<code>{category}</code>"]
        if author and author.upper() not in (source, "WEB", "THREADS", "YOUTUBE", "BILIBILI"):
            meta_parts.append(author)
        meta_parts.append(source)
        meta_line = " · ".join(meta_parts)

        # Tech tags pills
        raw_tags = item.get("tech_tags", [])
        if isinstance(raw_tags, str):
            try:
                raw_tags = json.loads(raw_tags)
            except Exception:
                raw_tags = [t.strip() for t in raw_tags.split(",") if t.strip()]

        tags_section = ""
        if raw_tags:
            tag_pills = " ".join(f"<code>{html.escape(t)}</code>" for t in raw_tags[:6])
            tags_section = f"\n\n<b>關鍵技術</b>\n{tag_pills}"

        note_section = ""
        if user_note:
            note_preview = user_note if len(user_note) <= 500 else (user_note[:500] + "…")
            note_section = f"\n\n💡 <b>個人備忘</b>：<i>{html.escape(note_preview)}</i>"

        # Mentioned open-source tools & sub-entities
        tools_section = ""
        item_id = item.get("id")
        if item_id:
            try:
                sub_entities = get_sub_entities_for_parent(item_id)
                tools_section = self._render_sub_entities_sections(sub_entities, detail_mode=False)
            except Exception as e:
                logger.debug(f"[Telegram Card] Error getting sub-entities: {e}")

        # Kept while no AI was connected (app/pipeline.py NOT_ANALYSED): say what happens next.
        pending_section = ""
        if item.get("analysis_status") == "pending" and item.get("origin") != "radar":
            pending_section = "\n\n已收藏，還沒有經過 AI 分析。在 OmniKeep 的「設定 › AI」接上 AI 之後會自動補上。"

        card = (
            f"<b>{title}</b>\n"
            f"{meta_line}\n\n"
            f"<blockquote>{summary}</blockquote>"
            f"{lens_section}"
            f"{note_section}"
            f"{tools_section}"
            f"{tags_section}"
            f"{pending_section}"
        )
        return card

    def build_item_keyboard(self, item: Dict[str, Any], mode: str = "summary") -> Dict[str, Any]:
        item_id = item.get("id")
        is_starred = item.get("is_starred", 0)
        is_read = item.get("is_read", 0) or item.get("archived_at")

        star_btn = {
            "text": "★ 已加星" if is_starred else "☆ 加星",
            "callback_data": f"star:{item_id}"
        }
        archive_btn = {
            "text": "✓ 已封存" if is_read else "封存",
            "callback_data": f"archive:{item_id}"
        }
        
        if mode == "detail":
            toggle_btn = {
                "text": "▴ 收合摘要",
                "callback_data": f"collapse:{item_id}"
            }
        else:
            toggle_btn = {
                "text": "深入剖析 ▾",
                "callback_data": f"detail:{item_id}"
            }

        from app.parsers.github_repo import repo_from_url
        from app.research.tool_resolver import sanitize_telegram_button_url

        row1 = [toggle_btn]
        url = item.get("url", "")
        safe_main_url = sanitize_telegram_button_url(url)
        if safe_main_url:
            row1.append({
                "text": "原始來源 ↗",
                "url": safe_main_url
            })

        # Extra tool repository buttons if verified project/service attached (up to 4, max 2 per row)
        rows = [row1]
        if item_id:
            try:
                sub_entities = get_sub_entities_for_parent(item_id)
                orig_btn = None
                tool_btns = []
                for sub in sub_entities:
                    t_url = sanitize_telegram_button_url(sub.get("target_canonical_url") or "")
                    t_name = sub.get("target_name") or ""
                    ctx = sub.get("mention_context") or ""
                    if not t_url:
                        continue
                    if "[原片來源]" in ctx and orig_btn is None:
                        orig_btn = {"text": "🎬 原片 ↗", "url": t_url}
                        continue
                    if "[疑似候選]" not in ctx and "[待確認]" not in ctx:
                        clean_name = re.sub(r'^[📦🤗🔗\s]+', '', t_name).strip()
                        if "huggingface.co" in t_url.lower():
                            prefix = "🤗"
                        elif repo_from_url(t_url):
                            prefix = "📦"
                        else:
                            prefix = "🔗"
                        btn_label = f"{prefix} {clean_name[:12]} ↗"
                        tool_btns.append({
                            "text": btn_label,
                            "url": t_url
                        })
                        if len(tool_btns) >= 4:
                            break
                if orig_btn is not None:
                    row1.append(orig_btn)
                if tool_btns:
                    for i in range(0, len(tool_btns), 2):
                        rows.append(tool_btns[i:i + 2])
            except Exception:
                pass

        if item_id:
            active_lenses = set(parse_intent_lenses(item.get("intent") or ""))
            row_lenses = []
            for key, full_lbl, short_lbl in INTENT_LENS_OPTIONS:
                cb = f"lens:{key}:{item_id}"
                if len(cb.encode("utf-8")) <= 64:
                    row_lenses.append({
                        "text": f"✓{short_lbl}" if key in active_lenses else full_lbl,
                        "callback_data": cb,
                    })
            if row_lenses:
                rows.append(row_lenses)

        row_actions = [star_btn, archive_btn]
        rows.append(row_actions)

        return {"inline_keyboard": rows}

    async def handle_update(self, update: Dict[str, Any]):
        # 1. Callback query (Button click)
        if "callback_query" in update:
            await self.handle_callback(update["callback_query"])
            return

        # 2. Message (Text, link, forward)
        message = update.get("message")
        if not message:
            return

        chat_id = message["chat"]["id"]
        from_user = message.get("from", {})
        user_id = from_user.get("id", 0)
        text = (message.get("text") or message.get("caption") or "").strip()

        # A one-time pairing link from the web app arrives as "/start <code>".
        start = re.fullmatch(r"/start(?:@\w+)?\s+(\S+)", text)
        if start:
            await self.pair(message.get("chat", {}), user_id, start.group(1))
            return

        # Only owners get further. Messaging first binds nobody.
        if not self.is_authorized(user_id):
            if not settings.telegram_allowed_ids:
                msg = (
                    f"⚠️ <b>這個機器人還沒有綁定擁有者</b>\n\n"
                    f"請在 OmniKeep 網頁開啟「設定 › 收錄管道」，在 Telegram 區塊按「產生配對連結」，再用這個帳號開啟連結並按「開始」。\n"
                    f"你的 User ID 是 <code>{user_id}</code>。"
                )
            else:
                msg = f"⛔ <b>未授權的存取</b>。你的 User ID (<code>{user_id}</code>) 不在允許名單中。"
            await self.send_message(chat_id, msg)
            return

        # Commands
        if text.startswith("/start") or text.startswith("/help"):
            help_text = (
                f"<b>OmniKeep</b>\n\n"
                f"已成功驗證！你的 User ID: <code>{user_id}</code>\n\n"
                f"<b>使用方式：</b>\n"
                f"• <b>丟連結</b>：把網址、YouTube 或短影音連結傳過來，就會收藏並在讀完後回覆摘要。\n"
                f"• <b>指令支援：</b>\n"
                f"  /deck - 逐則篩選探索找到的內容（實驗功能）\n"
                f"  /proposals - 審閱專案監看的建議（實驗功能）\n"
                f"  /mode [heartbeat|quiet] - 切換即時心跳或安靜模式\n"
                f"  /stats - 收藏數量\n"
                f"  /profile [內容] - 查看或更新興趣設定檔（分析時會參考）\n"
                f"  /inbox - 最近 5 則還沒封存的收藏\n"
                f"  /search [關鍵字] - 搜尋收藏"
            )
            await self.send_message(chat_id, help_text)
            return

        if text.startswith("/mode"):
            parts = text.split()
            if len(parts) > 1:
                target_mode = parts[1].lower().strip()
                if target_mode in ("heartbeat", "quiet"):
                    set_user_setting(chat_id, target_mode)
                    desc = "即時心跳（原地更新處理進度）" if target_mode == "heartbeat" else "安靜模式（僅提示排隊，完成時一次性刷出情報卡片）"
                    await self.send_message(
                        chat_id,
                        f"⚙️ <b>互動模式已更新</b>\n\n目前設定為：<b>{target_mode.upper()}</b>\n說明：{desc}",
                        reply_markup=build_mode_keyboard(target_mode)
                    )
                    return
            current_mode = get_user_setting(chat_id)
            desc = "即時心跳（原地更新處理進度）" if current_mode == "heartbeat" else "安靜模式（僅提示排隊，完成時一次性刷出情報卡片）"
            msg = (
                f"⚙️ <b>OmniKeep 互動模式設定</b>\n\n"
                f"目前模式：<b>{current_mode.upper()}</b>\n"
                f"說明：{desc}\n\n"
                f"• <b>/mode heartbeat</b>：即時心跳（排隊、多模態解構、卡片輸出）\n"
                f"• <b>/mode quiet</b>：靜默模式（確認收件後一次性呈現卡片）\n\n"
                f"請點擊下方按鈕切換偏好："
            )
            await self.send_message(chat_id, msg, reply_markup=build_mode_keyboard(current_mode))
            return

        if text.startswith("/rules"):
            from app.database import get_all_rules
            rules = get_all_rules()
            if not rules:
                await self.send_message(chat_id, "⚙️ <b>硬規則引擎</b>\n\n目前尚未建立任何自動化規則。可在工作台設定或透過 API 建立。")
                return
            lines = [f"⚙️ <b>硬規則引擎（共 {len(rules)} 條）</b>\n"]
            for r in rules:
                status = "🟢" if r.get("is_active") else "⚪"
                name = html.escape(r.get("name", "未命名"))
                field = r.get("field")
                op = r.get("operator")
                val = html.escape(r.get("value", ""))
                act = r.get("action_type")
                act_v = html.escape(r.get("action_value", ""))
                lines.append(f"{status} <b>{name}</b> (優先級 {r.get('priority', 10)})\n   條件: <code>{field} {op} '{val}'</code>\n   動作: <code>{act} {act_v}</code>")
            await self.send_message(chat_id, "\n\n".join(lines))
            return

        if text.startswith("/stats"):
            stats = get_status_counts()
            stats_text = (
                f"<b>庫存狀態統計</b>\n\n"
                f"待讀收件匣：<b>{stats.get('inbox', 0)}</b> 篇\n"
                f"精選收藏：<b>{stats.get('starred', 0)}</b> 篇\n"
                f"已封存：<b>{stats.get('archived', 0)}</b> 篇\n"
                f"總計收錄：<b>{stats.get('total', 0)}</b> 篇"
            )
            await self.send_message(chat_id, stats_text)
            return

        if text.startswith("/inbox"):
            items = get_items(is_read=False, limit=5)
            if not items:
                await self.send_message(chat_id, "待讀收件匣目前為空。")
                return
            for item in items:
                card = self.build_item_card_html(item)
                kb = self.build_item_keyboard(item)
                await self.send_message(chat_id, card, reply_markup=kb)
            return

        if text.startswith("/search"):
            query = text.replace("/search", "", 1).strip()
            if not query:
                await self.send_message(chat_id, "請在指令後加上搜尋關鍵字，例如：<code>/search OpenHands</code>")
                return
            items = get_items(query=query, limit=5)
            if not items:
                await self.send_message(chat_id, f"找不到和「{html.escape(query)}」有關的收藏。")
                return
            await self.send_message(chat_id, f"找到 {len(items)} 則和「{html.escape(query)}」有關的收藏：")
            for item in items:
                card = self.build_item_card_html(item)
                kb = self.build_item_keyboard(item)
                await self.send_message(chat_id, card, reply_markup=kb)
            return

        if text.startswith("/deck"):
            deck = get_swipe_deck(limit=50)
            if not deck:
                await self.send_message(chat_id, "探索找到的內容都看完了。")
                return
            card = build_deck_card_html(deck[0], len(deck))
            await self.send_message(chat_id, card, reply_markup=build_deck_keyboard(deck[0]["id"]))
            return

        if text.startswith("/proposals"):
            props = get_proposals(status="pending", limit=3)
            if not props:
                await self.send_message(chat_id, "目前無待決提案。")
                return
            for p in props:
                item = get_item_by_id(p["item_id"]) or {}
                p["title_l1"] = item.get("title_l1", "")
                p["summary_l1"] = item.get("summary_l1", "")
                p["deep_analysis"] = item.get("deep_analysis", "")
                await self.send_message(chat_id, build_proposal_card_html(p),
                                        reply_markup=build_proposal_keyboard(p["id"]))
            return

        if text.startswith("/profile"):
            parts = text.split(maxsplit=1)
            if len(parts) > 1:
                new_profile = parts[1].strip()
                set_interest_profile(new_profile)
                await self.send_message(
                    chat_id,
                    f"✅ <b>興趣設定檔已更新</b>（{len(new_profile)} 字）：\n\n"
                    f"{html.escape(new_profile)}"
                )
            else:
                rec = get_interest_profile_record()
                prof = rec["profile"] or "（尚未設定）"
                updated = rec["updated_at"] or "無"
                await self.send_message(
                    chat_id,
                    f"📝 <b>當前興趣設定檔</b>（更新時間：{html.escape(str(updated))}）：\n\n"
                    f"{html.escape(prof)}\n\n"
                    f"<i>提示：輸入 <code>/profile 你的興趣與專案方向...</code> 可直接更新設定檔。</i>"
                )
            return

        if text.startswith("/dreampass"):
            from app.database import get_latest_dreampass_proposal
            from app.radar.dreampass import run_dreampass_reflection
            prop = get_latest_dreampass_proposal(status="pending")
            if not prop:
                await self.send_message(chat_id, "⏳ 正在分析近 7 天互動數據進行品味自省，請稍候...")
                prop = await run_dreampass_reflection(days=7)
            card = build_dreampass_card_html(prop)
            await self.send_message(chat_id, card, reply_markup=build_dreampass_keyboard(prop["id"]))
            return

        if text.startswith("/eval"):
            raw_arg = text[len("/eval"):].strip()
            eval_urls = re.findall(r'https?://[^\s<>"\'\)]+', raw_arg)
            if not eval_urls:
                await self.send_message(chat_id, "請附上要評估的網址與選填疑問，例如：<code>/eval https://github.com/owner/repo 看是否適合替換搜尋工具</code>")
                return
            target_url = eval_urls[0].rstrip(".,;:!?)]}>\"'")
            note = re.sub(r'\s+', ' ', raw_arg.replace(eval_urls[0], "")).strip()
            create_ingest_task(
                url=target_url,
                source="telegram",
                chat_id=chat_id,
                message_id=None,
                dedupe_key=f"eval:{message.get('message_id') or update.get('update_id')}",
                user_note=note,
                intent="agent_eval",
            )
            await self.send_message(
                chat_id,
                "🤖 已送進背景執行唯讀預研（L0/L1），完成後會推播至 OmniKeep App 請你拍板。"
            )
            return

        # Normal Content Ingestion (Multi-URL & Note extraction with Emoji Reaction)
        if not text:
            await self.send_message(chat_id, "請發送網址或文字段落。")
            return

        # Extract all URLs
        found_urls = re.findall(r'https?://[^\s<>"\'\)]+', text)
        clean_urls = []
        for u in found_urls:
            u = u.rstrip(".,;:!?)]}>\"'")
            if u and u not in clean_urls:
                clean_urls.append(u)

        user_msg_id = message.get("message_id")

        # 0. Reply to an existing OmniKeep card without URL -> idempotently append to items.user_note in place
        reply_to = message.get("reply_to_message")
        if reply_to and not clean_urls and not text.startswith("/"):
            target_item_id = _extract_item_id_from_reply_message(chat_id, reply_to)
            if target_item_id:
                dedupe_key = f"{chat_id}:{user_msg_id if user_msg_id is not None else update.get('update_id')}"
                note_res = append_telegram_reply_note(
                    target_item_id,
                    text,
                    dedupe_key=dedupe_key,
                    max_len=2000,
                )
                if note_res.get("ok"):
                    updated_item = note_res["item"]
                    reply_card_msg_id = reply_to.get("message_id")
                    if reply_card_msg_id:
                        try:
                            card = self.build_item_card_html(updated_item)
                            kb = self.build_item_keyboard(updated_item, mode="summary")
                            link_opts = None
                            if updated_item.get("cover_image"):
                                link_opts = {
                                    "is_disabled": False,
                                    "url": updated_item["cover_image"],
                                    "prefer_large_media": True,
                                    "show_above_text": True,
                                }
                            edit_res = await self.edit_message_text(
                                chat_id, int(reply_card_msg_id), card, reply_markup=kb, link_preview_options=link_opts
                            )
                            if isinstance(edit_res, dict) and edit_res.get("ok") is False:
                                logger.warning("In-place card refresh returned not-ok: %s", edit_res.get("description"))
                        except Exception as exc:
                            logger.warning("In-place card refresh after reply note failed: %s", exc)
                    if user_msg_id:
                        try:
                            await self.set_message_reaction(chat_id, user_msg_id, "👍")
                        except Exception:
                            pass
                    if not note_res.get("duplicate"):
                        title_escaped = html.escape((updated_item.get("title_l1") or target_item_id)[:60])
                        try:
                            await self.send_message(
                                chat_id,
                                f"💡 已將備註附加至「<b>{title_escaped}</b>」，後續整理與巡檢將優先對焦此重點。",
                                reply_to_message_id=user_msg_id,
                            )
                        except Exception as exc:
                            logger.warning("Reply note confirmation send failed (note already persisted): %s", exc)
                    return
                if note_res.get("reason") == "too_long":
                    try:
                        await self.send_message(
                            chat_id,
                            f"⚠️ 此收藏的個人備忘已達 {note_res.get('max_len', 2000)} 字上限，未再追加；可至網頁版精簡後再補充。",
                            reply_to_message_id=user_msg_id,
                        )
                    except Exception as exc:
                        logger.warning("Reply note too_long notice failed: %s", exc)
                    return

        mode = get_user_setting(chat_id)

        # 1. If URLs are present:
        if clean_urls:
            if user_msg_id:
                try:
                    await self.set_message_reaction(chat_id, user_msg_id, "⚡")
                except Exception:
                    pass

            # Extract residual text as user note
            residual = text
            for u in found_urls:
                residual = residual.replace(u, "")
            user_note = re.sub(r'\s+', ' ', residual).strip()

            tasks = []
            for idx, target_url in enumerate(clean_urls):
                url_with_note = target_url
                if user_note:
                    from urllib.parse import quote
                    url_with_note = f"{target_url}#note={quote(user_note)}"

                task_dedupe = str(user_msg_id or update.get("update_id"))
                if len(clean_urls) > 1:
                    task_dedupe += f"_{idx}"

                task = create_ingest_task(
                    url=url_with_note,
                    source="telegram",
                    chat_id=chat_id,
                    message_id=None,
                    dedupe_key=task_dedupe
                )
                if task.get("message_id") is not None:
                    # Replayed update already has a receipt attached
                    return
                tasks.append(task)

            if not tasks:
                return

            initial_status = "<b>[Queued] 已加入處理佇列，啟動解析...</b>" if len(clean_urls) == 1 else f"<b>[Queued] 已收到 {len(clean_urls)} 則連結，排入批次解析...</b>"
            try:
                wait_msg = await self.send_message(
                    chat_id,
                    initial_status,
                    reply_to_message_id=user_msg_id
                )
                wait_msg_id = wait_msg.get("result", {}).get("message_id")
                if wait_msg_id:
                    for t in tasks:
                        set_ingest_task_message_id(t["id"], wait_msg_id)
            except Exception:
                logger.exception("Telegram receipt failed for persisted task %s", tasks[0]["id"])
            return

        # 2. Pure text note (no URLs)
        if user_msg_id:
            try:
                await self.set_message_reaction(chat_id, user_msg_id, "⚡")
            except Exception:
                pass

        task = create_ingest_task(
            url=text,
            source="telegram",
            chat_id=chat_id,
            message_id=None,
            dedupe_key=str(user_msg_id or update.get("update_id"))
        )
        if task.get("message_id") is not None:
            return

        try:
            wait_msg = await self.send_message(
                chat_id,
                "<b>[Queued] 筆記已排入處理佇列...</b>",
                reply_to_message_id=user_msg_id
            )
            wait_msg_id = wait_msg.get("result", {}).get("message_id")
            if wait_msg_id:
                set_ingest_task_message_id(task["id"], wait_msg_id)
        except Exception:
            logger.exception("Telegram receipt failed for persisted task %s", task["id"])

    async def handle_callback(self, query: Dict[str, Any]):
        query_id = query["id"]
        from_user = query.get("from", {})
        user_id = from_user.get("id", 0)
        data = query.get("data", "")
        message = query.get("message", {})
        chat_id = message.get("chat", {}).get("id")
        message_id = message.get("message_id")

        if not self.is_authorized(user_id):
            await self.answer_callback_query(query_id, "未授權的操作", show_alert=True)
            return

        if ":" not in data:
            await self.answer_callback_query(query_id)
            return

        action, item_id = data.split(":", 1)

        # Mode toggle callback
        if action == "set_mode":
            target_mode = item_id.lower().strip()
            if target_mode in ("heartbeat", "quiet"):
                set_user_setting(chat_id, target_mode)
                await self.answer_callback_query(query_id, f"已切換為 {target_mode.upper()} 模式")
                desc = "即時心跳（原地更新處理進度）" if target_mode == "heartbeat" else "安靜模式（僅提示排隊，完成時一次性刷出情報卡片）"
                msg = (
                    f"⚙️ <b>OmniKeep 互動模式設定</b>\n\n"
                    f"目前模式：<b>{target_mode.upper()}</b>\n"
                    f"說明：{desc}\n\n"
                    f"• <b>/mode heartbeat</b>：即時心跳（排隊、多模態解構、卡片輸出）\n"
                    f"• <b>/mode quiet</b>：靜默模式（確認收件後一次性呈現卡片）\n\n"
                    f"請點擊下方按鈕切換偏好："
                )
                await self.send_api("editMessageText", {
                    "chat_id": chat_id,
                    "message_id": message_id,
                    "text": msg,
                    "parse_mode": "HTML",
                    "reply_markup": build_mode_keyboard(target_mode)
                })
            return

        # ── P1 swipe deck: 👍/👎/⭐ = training labels, 💤 snooze = re-queue only ──
        if action in ("swipe_up", "swipe_down", "swipe_star", "snooze"):
            item = get_item_by_id(item_id)
            if not item:
                await self.answer_callback_query(query_id, "找不到此項目", show_alert=True)
                return
            from app.database import record_swipe
            record_swipe(action, item_id, source="telegram")
            deck = get_swipe_deck(limit=50)
            if deck:
                await self.send_api("editMessageText", {
                    "chat_id": chat_id,
                    "message_id": message_id,
                    "text": build_deck_card_html(deck[0], len(deck)),
                    "parse_mode": "HTML",
                    "reply_markup": build_deck_keyboard(deck[0]["id"]),
                })
            else:
                await self.send_api("editMessageText", {
                    "chat_id": chat_id,
                    "message_id": message_id,
                    "text": "探索找到的內容都看完了。",
                    "parse_mode": "HTML",
                    "reply_markup": {"inline_keyboard": []},
                })
            toasts = {"swipe_up": "已保留", "swipe_star": "已收藏",
                      "swipe_down": "已略過", "snooze": "已保留於佇列"}
            await self.answer_callback_query(query_id, toasts[action])
            return

        # ── Proposal decide buttons: prop:<id>:approve|dismiss|snooze ──
        if action == "prop":
            prop_id, _, verb = item_id.partition(":")
            if verb not in ("approve", "dismiss", "snooze"):
                await self.answer_callback_query(query_id)
                return
            log_behavior_event(f"proposal_{verb}", proposal_id=prop_id, source="telegram")
            status_note = "稍後再議"
            if verb in ("approve", "dismiss"):
                decided = decide_proposal(prop_id, "approved" if verb == "approve" else "dismissed")
                status_note = "已核准" if verb == "approve" else "已忽略"
                if not decided:
                    await self.answer_callback_query(query_id, "提案不存在", show_alert=True)
                    return
            prop = get_proposal(prop_id)
            if prop:
                prop["title_l1"] = (get_item_by_id(prop["item_id"]) or {}).get("title_l1", "")
                await self.send_api("editMessageText", {
                    "chat_id": chat_id,
                    "message_id": message_id,
                    "text": build_proposal_card_html(prop) + f"\n\n<b>{status_note}</b>",
                    "parse_mode": "HTML",
                    "reply_markup": {"inline_keyboard": []},
                })
            await self.answer_callback_query(query_id, status_note)
            return

        # ── Dream Pass decide buttons: dreampass:<id>:apply|dismiss ──
        if action == "dreampass":
            prop_id_str, _, verb = item_id.partition(":")
            try:
                p_id = int(prop_id_str)
            except ValueError:
                await self.answer_callback_query(query_id, "無效的自省編號")
                return
            if verb == "apply":
                from app.database import apply_dreampass_proposal
                ok = apply_dreampass_proposal(p_id)
                msg = "✅ 已成功採用自省建議，興趣畫像已更新！" if ok else "自省提案已過期或已處理"
                await self.answer_callback_query(query_id, msg)
                await self.send_api("editMessageText", {
                    "chat_id": chat_id,
                    "message_id": message_id,
                    "text": f"<b>偏好畫像調整完成</b>\n\n{msg}",
                    "parse_mode": "HTML",
                    "reply_markup": {"inline_keyboard": []},
                })
            elif verb == "dismiss":
                from app.database import dismiss_dreampass_proposal
                dismiss_dreampass_proposal(p_id)
                await self.answer_callback_query(query_id, "已忽略此次建議")
                await self.send_api("editMessageText", {
                    "chat_id": chat_id,
                    "message_id": message_id,
                    "text": "<b>偏好畫像調整已忽略</b>\n\n保留原興趣畫像不變。",
                    "parse_mode": "HTML",
                    "reply_markup": {"inline_keyboard": []},
                })
            return

        if action == "retry_task":
            task_id = item_id
            t = get_ingest_task(task_id)
            if not t:
                await self.answer_callback_query(query_id, "找不到此任務", show_alert=True)
                return
            update_task_status(task_id, status="queued", error_message=None)
            conn = get_db_connection()
            conn.execute("UPDATE ingest_tasks SET retry_count = 0 WHERE id = ?", (task_id,))
            conn.commit()
            conn.close()
            await self.answer_callback_query(query_id, "已排入重試佇列")
            await self.edit_message_text(
                chat_id, message_id,
                f"<b>⏳ 正在重新排隊解析中...</b>\n\n<code>{html.escape(t.get('url', ''))}</code>",
                reply_markup={"inline_keyboard": []}
            )
            if t.get("message_id"):
                await self.set_message_reaction(chat_id, t["message_id"], "⚡")
            return

        if action == "delete_msg":
            target_msg_id = int(item_id) if item_id.isdigit() else message_id
            await self.delete_message(chat_id, target_msg_id)
            await self.answer_callback_query(query_id, "已清除訊息")
            return

        if action == "lens":
            lens_key, _, target_item_id = item_id.partition(":")
            if lens_key not in _VALID_LENS_KEYS or not target_item_id:
                await self.answer_callback_query(query_id, "無效的角度標記", show_alert=True)
                return
            item = get_item_by_id(target_item_id)
            if not item:
                await self.answer_callback_query(query_id, "找不到此項目", show_alert=True)
                return
            next_intent, enabled = toggle_intent_lens(item.get("intent") or "", lens_key)
            update_item_field(target_item_id, {"intent": next_intent})
            item["intent"] = next_intent
            is_detail = _reply_markup_is_detail_mode(message)
            kb = self.build_item_keyboard(item, mode="detail" if is_detail else "summary")
            try:
                if is_detail:
                    res = await self.send_api("editMessageReplyMarkup", {
                        "chat_id": chat_id,
                        "message_id": message_id,
                        "reply_markup": kb,
                    })
                else:
                    card = self.build_item_card_html(item)
                    link_opts = None
                    if item.get("cover_image"):
                        link_opts = {
                            "is_disabled": False,
                            "url": item["cover_image"],
                            "prefer_large_media": True,
                            "show_above_text": True,
                        }
                    res = await self.edit_message_text(
                        chat_id, message_id, card, reply_markup=kb, link_preview_options=link_opts
                    )
                if isinstance(res, dict) and res.get("ok") is False:
                    logger.warning("Lens callback UI refresh returned not-ok: %s", res.get("description"))
            except Exception as exc:
                logger.warning("Lens callback UI refresh failed (intent already saved): %s", exc)
            lbl = _LENS_SHORT_LABEL[lens_key]
            await self.answer_callback_query(query_id, f"已標記：{lbl}" if enabled else f"已取消：{lbl}")
            return

        item = get_item_by_id(item_id)
        if not item:
            await self.answer_callback_query(query_id, "找不到此項目", show_alert=True)
            return

        if action == "star":
            next_star = 0 if item.get("is_starred") else 1
            update_item_field(item_id, {"is_starred": next_star})
            item["is_starred"] = next_star
            kb = self.build_item_keyboard(item)
            await self.send_api("editMessageReplyMarkup", {
                "chat_id": chat_id,
                "message_id": message_id,
                "reply_markup": kb
            })
            await self.answer_callback_query(query_id, "已加入收藏" if next_star else "已取消收藏")

        elif action == "archive":
            next_read = 0 if item.get("is_read") or item.get("archived_at") else 1
            update_item_field(item_id, {"is_read": next_read})
            item["is_read"] = next_read
            if not next_read:
                item["archived_at"] = None
            kb = self.build_item_keyboard(item)
            await self.send_api("editMessageReplyMarkup", {
                "chat_id": chat_id,
                "message_id": message_id,
                "reply_markup": kb
            })
            await self.answer_callback_query(query_id, "已封存" if next_read else "已移回待讀")

        elif action == "detail":
            await self.answer_callback_query(query_id, "展開架構深析")
            deep = item.get("deep_analysis", "") or "此項目無深入剖析內容。"
            formatted_deep = markdown_to_telegram_html(deep)

            title = html.escape(item.get("title_l1", ""))
            category = html.escape(item.get("category_name", "INBOX")).upper()
            source = html.escape(item.get("source_type", "WEB")).upper()

            # 提及開源專案（深析模式全量呈現）
            tools_block = ""
            if item_id:
                try:
                    sub_entities = get_sub_entities_for_parent(item_id)
                    tools_block = self._render_sub_entities_sections(sub_entities, detail_mode=True)
                except Exception as e:
                    logger.debug(f"[Telegram Detail] Error getting sub-entities: {e}")

            max_deep_len = max(0, 3800 - len(tools_block))
            if len(formatted_deep) > max_deep_len:
                formatted_deep = formatted_deep[:max_deep_len] + "\n\n<i>...(全文篇幅較長，請於 Web 閱讀完整內容)...</i>"

            detail_card = (
                f"<b>{title}</b>\n"
                f"<code>{category}</code> · <b>架構深析</b> · {source}\n\n"
                f"{formatted_deep}"
                f"{tools_block}"
            )
            kb = self.build_item_keyboard(item, mode="detail")
            await self.send_api("editMessageText", {
                "chat_id": chat_id,
                "message_id": message_id,
                "text": detail_card,
                "parse_mode": "HTML",
                "reply_markup": kb,
                "disable_web_page_preview": True
            })

        elif action == "collapse":
            await self.answer_callback_query(query_id, "收合摘要")
            card = self.build_item_card_html(item)
            kb = self.build_item_keyboard(item, mode="summary")
            link_opts = None
            if item.get("cover_image"):
                link_opts = {
                    "is_disabled": False,
                    "url": item["cover_image"],
                    "prefer_large_media": True,
                    "show_above_text": True
                }
            await self.edit_message_text(
                chat_id, message_id, card, reply_markup=kb, link_preview_options=link_opts
            )



    # A message is skipped only when it keeps failing on its own: at least this many failures in
    # a row AND this long after the first one. A database locked for a minute (a backup, a big
    # recompute) fails every message 5 times in 15 s; before 2026-11-27 that dropped them (P1-4).
    MAX_CONSECUTIVE_UPDATE_FAILURES = 5
    MIN_FAILING_SECONDS_BEFORE_SKIP = 600

    @staticmethod
    def _clock() -> float:
        return time.monotonic()

    @staticmethod
    def _is_transient_failure(exc: BaseException) -> bool:
        """A locked database or a network hiccup is not the message's fault: never skip for it."""
        current: Optional[BaseException] = exc
        for _ in range(10):  # follow `raise ... from` / `during handling` a few levels
            if current is None:
                return False
            if isinstance(current, (sqlite3.OperationalError, httpx.TransportError)):
                return True
            current = current.__cause__ or current.__context__
        return False

    async def _alert_skipped_update(self, update_id: int, attempts: int, seconds: float, reason: str) -> None:
        from app import owner_alert
        key = f"telegram-skip-{update_id}"
        title = "Telegram 訊息連續失敗，已跳過"
        body = (f"訊息 update_id={update_id} 連續失敗 {attempts} 次、持續約 {int(seconds // 60)} 分鐘"
                f"（{reason}），已自動跳過以免卡住後續收錄。請檢查伺服器日誌或重新傳送連結。")
        if owner_alert.alert_once(key, title, body, tag="omnikeep-tg-skip"):
            return
        if owner_alert.sent_at(key) is not None:
            return  # already told about this one (replayed after a restart)
        # The once-only record could not be written, which is often why the message kept failing:
        # tell the owner anyway rather than leave only a line in the server log.
        try:
            await owner_alert.send(title, body, tag="omnikeep-tg-skip")
        except Exception as exc:  # noqa: BLE001 - send() never raises; polling must go on regardless
            logger.warning("Telegram skip alert could not be sent (%s)", type(exc).__name__)

    async def run_polling(self):
        self.running = True
        offset = 0
        failed_update_id: Optional[int] = None
        failed_attempts = 0
        failed_since = 0.0
        client = await self.get_client()

        logger.warning("Telegram polling started (authorized users: %d)", len(settings.telegram_allowed_ids))

        while self.running:
            try:
                resp = await client.get(
                    f"{self.api_url}/getUpdates",
                    params={"offset": offset, "timeout": 25}
                )
                if resp.status_code != 200:
                    logger.warning("Telegram polling HTTP status %s", resp.status_code)
                    await asyncio.sleep(3)
                    continue

                data = resp.json()
                if not data.get("ok"):
                    logger.error(f"Telegram API 錯誤: {data}")
                    await asyncio.sleep(3)
                    continue

                for update in data.get("result", []):
                    update_id = update.get("update_id")
                    try:
                        await self.handle_update(update)
                    except Exception as e:  # noqa: BLE001 - isolate poison update from crashing poller
                        transient = self._is_transient_failure(e)
                        if not transient:
                            now = self._clock()
                            if update_id is not None and update_id == failed_update_id:
                                failed_attempts += 1
                            else:
                                failed_update_id = update_id
                                failed_attempts = 1
                                failed_since = now
                            failing_for = now - failed_since

                            if (update_id is not None
                                    and failed_attempts >= self.MAX_CONSECUTIVE_UPDATE_FAILURES
                                    and failing_for >= self.MIN_FAILING_SECONDS_BEFORE_SKIP):
                                logger.error(
                                    "Telegram update %s failed %d consecutive times over %ds (%s); "
                                    "skipping to unblock polling",
                                    update_id, failed_attempts, int(failing_for), type(e).__name__,
                                )
                                await self._alert_skipped_update(update_id, failed_attempts, failing_for,
                                                                 type(e).__name__)
                                offset = update_id + 1
                                failed_update_id = None
                                failed_attempts = 0
                                continue

                        # Keep the failing update unacknowledged so it can be
                        # replayed; earlier updates have durable dedupe keys.
                        logger.exception(
                            "Telegram update %s not yet persisted (%s): %s",
                            update_id,
                            "transient, not counted" if transient else
                            f"attempt {failed_attempts}/{self.MAX_CONSECUTIVE_UPDATE_FAILURES}",
                            e,
                        )
                        await asyncio.sleep(3)
                        break
                    if update_id is not None:
                        offset = update_id + 1
                    failed_update_id = None
                    failed_attempts = 0

            except httpx.TimeoutException:
                continue
            except asyncio.CancelledError:
                self.running = False
                raise
            except Exception as e:
                logger.error("Polling 異常 (%s)", type(e).__name__)
                await asyncio.sleep(3)
        self.running = False

def run_bot():
    # Run on its own, this process must also pick up the token and owners saved in the app.
    from app.app_settings import apply_overrides
    apply_overrides()
    if not settings.TELEGRAM_BOT_TOKEN:
        print("=" * 60)
        print("OmniKeep Telegram Bot")
        print("請先在 OmniKeep 網頁的「設定 › 收錄管道」貼上機器人權杖（或在 .env 設定 TELEGRAM_BOT_TOKEN）。")
        print("教學請參閱 docs/telegram_bot.md")
        print("=" * 60)
        return

    from app.queue.worker import task_worker

    async def _main():
        bot = TelegramBot()
        global _bot_instance
        _bot_instance = bot
        # Start background queue worker
        from app.background import follow_up_pool
        follow_up_pool.start()
        worker_started = False
        try:
            task_worker.start()
            worker_started = True
            await bot.run_polling()
        finally:
            try:
                try:
                    if worker_started:
                        await task_worker.stop()
                finally:
                    await follow_up_pool.stop()
            finally:
                await bot.close()

    try:
        asyncio.run(_main())
    except KeyboardInterrupt:
        print("\nTelegram Bot 已安全停止。")

if __name__ == "__main__":
    run_bot()
