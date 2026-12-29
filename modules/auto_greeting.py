"""
Авто-приветствие новых диалогов.

Когда: покупатель написал в новый чат — или вернулся после паузы дольше «кулдауна» (N дней без
переписки). Раньше приветствие уходило только при запуске бота — сразу во все чаты из списка
(в том числе продавцам, у которых покупаете вы), а новым покупателям не приходило вовсе.

Не приветствуем: продавца в чате вашей покупки (core/deal_side.py), системные сообщения FunPay,
свои сообщения, чёрный список, покупателя рекламы, который уже присылает пост.

Хранилище data/greeted.json: чат → время последней переписки (не чаще отметки раз в 10 минут).

Базовые переменные + $chat_id, $chat_name, $username.
"""
from __future__ import annotations

from typing import Dict
import json
import time
from pathlib import Path

from config.settings import config_manager
from core.event_bus import Event, event_bus
from core.funpay_client import accounts_manager
from utils.atomic import write_json
from utils.logger import logger
from utils.variables import send_with_vars

GREETED_PATH = Path(__file__).resolve().parent.parent / "data" / "greeted.json"
GREETED_PATH.parent.mkdir(parents=True, exist_ok=True)


def _load_greeted() -> Dict[str, float]:
    if not GREETED_PATH.exists():
        return {}
    try:
        return json.loads(GREETED_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_greeted(data: Dict[str, float]) -> None:
    write_json(GREETED_PATH, data)


TOUCH_EVERY_SEC = 600     # отметку «была переписка» обновляем не чаще раза в 10 минут


def _touch(greeted: Dict[str, float], chat_id, now: float, cooldown_sec: float) -> None:
    """Запомнить переписку в чате (и выбросить отметки старше паузы — они ничего не решают)."""
    key = str(chat_id)
    if now - float(greeted.get(key, 0) or 0) < TOUCH_EVERY_SEC:
        return
    fresh = {k: v for k, v in greeted.items() if now - float(v or 0) < cooldown_sec}
    fresh[key] = now
    greeted.clear()
    greeted.update(fresh)
    _save_greeted(greeted)


@event_bus.on("initial_chat")
async def handle_new_chat(chat) -> None:
    """Запуск бота: чаты из списка — уже идущие диалоги. Не приветствуем, только запоминаем."""
    cfg = config_manager.settings.auto_greeting
    if not cfg.enabled:
        return
    chat_id = getattr(chat, "id", None)
    if not chat_id:
        return
    greeted = _load_greeted()
    if str(chat_id) not in greeted:
        _touch(greeted, chat_id, time.time(), max(1, cfg.cooldown_days) * 86400)


@event_bus.on(Event.NEW_MESSAGE)
async def greet_on_message(message) -> None:
    try:
        await _greet_on_message(message)
    except Exception as e:
        logger.warning(f"greeting: {e}")


async def _greet_on_message(message) -> None:
    cfg = config_manager.settings.auto_greeting
    if not cfg.enabled or not (cfg.text or "").strip():
        return
    chat_id = getattr(message, "chat_id", None)
    if not chat_id:
        return
    client = accounts_manager.client_for(message)
    author_id = getattr(message, "author_id", None)
    cooldown_sec = cfg.cooldown_days * 86400
    now = time.time()
    greeted = _load_greeted()
    last_ts = float(greeted.get(str(chat_id), 0) or 0)

    from utils.fp_system import is_system_text
    if author_id == 0 or is_system_text(getattr(message, "text", "") or ""):
        return                                   # системные сообщения FunPay — не диалог
    if author_id == client.own_id or getattr(message, "by_bot", False):
        if cooldown_sec > 0:
            _touch(greeted, chat_id, now, cooldown_sec)    # вы сами ведёте этот диалог
        return
    if now - last_ts < cooldown_sec:
        _touch(greeted, chat_id, now, cooldown_sec)
        return

    chat_name = getattr(message, "chat_name", "") or getattr(message, "author", "") or ""
    bl = config_manager.settings.blacklist
    if bl.enabled and chat_name in bl.nicknames:
        logger.info(f"greeting: пропуск {chat_name} (чёрный список)")
        return
    # Покупатель уже оплатил рекламу — инструкция бота и так начинается со «Спасибо за покупку»
    try:
        from modules.ad_orders import chats_waiting_post
        if str(chat_id) in chats_waiting_post():
            return
    except Exception:
        pass
    # Чат вашей покупки — продавцу приветствие магазина не шлём
    from core import deal_side
    if not await deal_side.bot_may_answer(message, client):
        if cooldown_sec > 0:
            _touch(greeted, chat_id, now, cooldown_sec)
        return

    ok = await send_with_vars(
        cfg.text,
        client.send_message,
        chat_id,
        account=client.account,
        username=chat_name,
        chat_name=chat_name,
    )
    if ok:
        greeted = _load_greeted()
        greeted.pop(str(chat_id), None)
        _touch(greeted, chat_id, time.time(), max(cooldown_sec, 1))
        logger.info(f"greeting → {chat_name} ({chat_id})")
