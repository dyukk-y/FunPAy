"""Две копии бота с одним токеном.

Если бот запущен дважды (хостинг поднял новый контейнер, не остановив старый, или бота запустили ещё и на
компьютере), Telegram на опрос отвечает 409 «Conflict: terminated by other getUpdates request». aiogram просто
повторяет запрос, а обе копии продолжают отвечать покупателям на FunPay — двойные ответы и риск двойной
публикации.

Какая из копий должна уступить, без общего хранилища надёжно не решить (можно остановить обе), поэтому
бот ничего не выключает сам: устойчивый конфликт (дольше минуты) — вызов владельца (случай «проблемы хостинга»),
конфликт пропал на 10 минут — вызов снимается сам.
"""
from __future__ import annotations

import time
from typing import Optional

from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.exceptions import TelegramConflictError
from aiogram.methods import GetUpdates

from utils.logger import logger

PERSIST_SEC = 60          # конфликт держится столько — это не случайный сбой
CLEAR_SEC = 600           # столько без конфликтов — вторая копия остановлена
KEY = "two_instances"
TEXT = ("🧩 <b>Похоже, бот запущен дважды</b> с одним токеном: Telegram отвечает «Conflict» на опрос уже "
        "больше минуты.\n\nДве копии отвечают покупателям дважды и могут дважды опубликовать пост. Остановите "
        "лишнюю: в панели BotHost (старый контейнер после пересборки) или на компьютере, если запускали бота "
        "там. Если не знаете, откуда вторая копия, — выпустите новый токен в @BotFather (/revoke) и задайте его "
        "в BOT_TOKEN.")

_state = {"first": 0.0, "last": 0.0, "alerted": False}


def seen(now: Optional[float] = None) -> bool:
    """Отметить конфликт. → пора ли звать владельца (один раз на эпизод)."""
    now = time.time() if now is None else now
    if not _state["first"] or now - _state["last"] > CLEAR_SEC:
        _state["first"] = now                       # новый эпизод
        _state["alerted"] = False
    _state["last"] = now
    if not _state["alerted"] and now - _state["first"] >= PERSIST_SEC:
        _state["alerted"] = True
        return True
    return False


def cleared(now: Optional[float] = None) -> bool:
    """Опрос прошёл без конфликта. → пора ли снять вызов."""
    now = time.time() if now is None else now
    if _state["alerted"] and now - _state["last"] >= CLEAR_SEC:
        _state.update(first=0.0, last=0.0, alerted=False)
        return True
    return False


def reset() -> None:
    _state.update(first=0.0, last=0.0, alerted=False)


async def _alert() -> None:
    logger.warning("Telegram: конфликт опроса держится больше минуты — похоже, запущены две копии бота")
    try:
        from core import alerts
        await alerts.call_owner(alerts.RESOURCES, TEXT, key=KEY)
    except Exception as e:
        logger.debug(f"conflict: вызов владельца: {e}")


async def _resolve() -> None:
    logger.info("Telegram: конфликта опроса больше нет — вторая копия бота остановлена")
    try:
        from core import alerts
        await alerts.resolve(alerts.RESOURCES, KEY, "вторая копия бота остановлена")
    except Exception as e:
        logger.debug(f"conflict: снятие вызова: {e}")


class ConflictWatch(BaseRequestMiddleware):
    """Смотрит только на опрос getUpdates; остальные запросы проходят как есть."""

    async def __call__(self, make_request, bot, method):
        if not isinstance(method, GetUpdates):
            return await make_request(bot, method)
        try:
            res = await make_request(bot, method)
        except TelegramConflictError:
            if seen():
                await _alert()
            raise
        if cleared():
            await _resolve()
        return res
