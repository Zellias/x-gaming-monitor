"""Daily 5-Button Interactive To-Do Checklist with Auto-Pin for Telegram."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx

from config import BASE_DIR, Config

logger = logging.getLogger("daily_todo")

STATE_PATH = BASE_DIR / "daily_todo_state.json"

try:
    from zoneinfo import ZoneInfo

    TEHRAN_TZ = ZoneInfo("Asia/Tehran")
except Exception:
    TEHRAN_TZ = timezone(timedelta(hours=3, minutes=30))


def now_tehran() -> datetime:
    return datetime.now(TEHRAN_TZ)


DAILY_TASKS = [
    ("t1", "10–15 Fast Replies (<30m) on primary sources"),
    ("t2", "1–2 Quote Posts on today's Tier-S/A hot topics"),
    ("t3", "1 Native Original Post (0 links, Show More / Table)"),
    ("t4", "Reply back to all comments within 30m (20x Mutual)"),
    ("t5", "Engage & follow 5–10 active gaming peers (UserCredV2)"),
]


def _load_state() -> dict[str, Any]:
    if STATE_PATH.exists():
        try:
            return json.loads(STATE_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def _save_state(state: dict[str, Any]) -> None:
    STATE_PATH.write_text(json.dumps(state, indent=2), encoding="utf-8")


def _build_todo_payload(date_str: str, done_keys: list[str]) -> tuple[str, dict[str, Any]]:
    done_set = set(done_keys)
    done_count = len(done_set)
    bar = "🟩" * done_count + "⬜" * (len(DAILY_TASKS) - done_count)
    status_line = "🔥 *ALL DONE FOR TODAY\\!*" if done_count == len(DAILY_TASKS) else f"Progress: *{done_count}/5*"

    text = (
        f"📋 *DAILY GAMING X GROWTH PLAYBOOK*\n"
        f"🗓️ `{date_str}`  ·  {status_line}\n"
        f"{bar}\n\n"
        f">Tap any button below to check off your daily X 2026 algorithm tasks\\.\n"
        f">Keep 4–6h spacing between main posts \\& zero external links in root posts\\."
    )

    keyboard = []
    for key, label in DAILY_TASKS:
        icon = "✅" if key in done_set else "⬜"
        keyboard.append(
            [{"text": f"{icon} {label}", "callback_data": f"todo:{date_str}:{key}"}]
        )

    return text, {"inline_keyboard": keyboard}


async def post_and_pin_daily_todo(cfg: Config, force: bool = False) -> bool:
    """Post today's 5-button checklist (Tehran date) to the Telegram group and auto-pin it."""
    if not cfg.telegram_bot_token or not cfg.telegram_chat_id:
        logger.warning("Telegram credentials missing; cannot post daily to-do.")
        return False

    today = now_tehran().strftime("%Y-%m-%d")
    state = _load_state()
    if not force and state.get("date") == today and state.get("message_id"):
        return False

    text, reply_markup = _build_todo_payload(today, [])
    base_url = f"https://api.telegram.org/bot{cfg.telegram_bot_token}"

    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.post(
            f"{base_url}/sendMessage",
            json={
                "chat_id": cfg.telegram_chat_id,
                "text": text,
                "parse_mode": "MarkdownV2",
                "reply_markup": reply_markup,
            },
        )
        if resp.status_code != 200 or not resp.json().get("ok"):
            logger.error("Failed sending daily to-do: %s", resp.text)
            return False

        msg_id = resp.json()["result"]["message_id"]
        pin_resp = await client.post(
            f"{base_url}/pinChatMessage",
            json={
                "chat_id": cfg.telegram_chat_id,
                "message_id": msg_id,
                "disable_notification": False,
            },
        )
        if pin_resp.status_code != 200 or not pin_resp.json().get("ok"):
            logger.warning("Sent to-do (id=%s) but pinChatMessage returned: %s", msg_id, pin_resp.text)
        else:
            logger.info("Posted and pinned daily to-do message_id=%s", msg_id)
            # Cleanly delete Telegram's "pinned a message" service notification (usually msg_id + 1)
            await asyncio.sleep(0.5)
            await client.post(
                f"{base_url}/deleteMessage",
                json={"chat_id": cfg.telegram_chat_id, "message_id": msg_id + 1},
            )

    _save_state({"date": today, "message_id": msg_id, "done": []})
    return True


async def poll_todo_callbacks_loop(cfg: Config) -> None:
    """Background loop that toggles ⬜ <-> ✅ on button clicks and auto-deletes pin service notices."""
    if not cfg.telegram_bot_token:
        return

    base_url = f"https://api.telegram.org/bot{cfg.telegram_bot_token}"
    offset = 0

    async with httpx.AsyncClient(timeout=35.0) as client:
        while True:
            try:
                resp = await client.get(
                    f"{base_url}/getUpdates",
                    params={
                        "offset": offset,
                        "timeout": 25,
                        "allowed_updates": json.dumps(["callback_query", "message"]),
                    },
                )
                if resp.status_code != 200:
                    await asyncio.sleep(3)
                    continue

                for upd in resp.json().get("result", []):
                    offset = upd["update_id"] + 1

                    # Auto-delete any "pinned a message" service notification
                    service_msg = upd.get("message")
                    if service_msg and "pinned_message" in service_msg:
                        s_chat = (service_msg.get("chat") or {}).get("id")
                        s_mid = service_msg.get("message_id")
                        if s_chat and s_mid:
                            await client.post(
                                f"{base_url}/deleteMessage",
                                json={"chat_id": s_chat, "message_id": s_mid},
                            )
                        continue

                    cq = upd.get("callback_query")
                    if not cq:
                        continue
                    cb_data = str(cq.get("data") or "")
                    if not cb_data.startswith("todo:"):
                        continue

                    parts = cb_data.split(":")
                    if len(parts) != 3:
                        continue
                    _, date_str, task_key = parts
                    msg = cq.get("message") or {}
                    chat_id = (msg.get("chat") or {}).get("id")
                    msg_id = msg.get("message_id")
                    if not chat_id or not msg_id:
                        continue

                    state = _load_state()
                    if state.get("date") != date_str:
                        state = {"date": date_str, "message_id": msg_id, "done": []}
                    done_list: list[str] = list(state.get("done") or [])
                    if task_key in done_list:
                        done_list.remove(task_key)
                    else:
                        done_list.append(task_key)
                    state["done"] = done_list
                    state["message_id"] = msg_id
                    _save_state(state)

                    new_text, new_markup = _build_todo_payload(date_str, done_list)
                    await client.post(
                        f"{base_url}/editMessageText",
                        json={
                            "chat_id": chat_id,
                            "message_id": msg_id,
                            "text": new_text,
                            "parse_mode": "MarkdownV2",
                            "reply_markup": new_markup,
                        },
                    )
                    await client.post(
                        f"{base_url}/answerCallbackQuery",
                        json={"callback_query_id": cq["id"], "text": f"Updated ({len(done_list)}/5)"},
                    )
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.debug("Callback poll warning: %s", exc)
                await asyncio.sleep(3)
