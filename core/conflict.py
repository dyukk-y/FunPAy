"""Наблюдение за запросами к Telegram: две копии бота с одним токеном и лимит частоты (429).

Две копии бота с одним токеном.

Если бот запущен дважды (хостинг поднял новый контейнер, не остановив старый, или бота запустили ещё и на
компьютере), Telegram на опрос отвечает 409 «Conflict: terminated by other getUpdates request». aiogram просто
повторяет запрос, а обе копии продолжают отвечать покупателям на FunPay — двойные ответы и риск двойной
публикации.

Какая из копий должна уступить, без общего хранилища надёжно не решить (можно остановить обе), поэтому
бот ничего не выключает сам: устойчивый конфликт (дольше 5 минут: при пересборке на BotHost старый контейнер
работает ещё 1–3 минуты, это не повод тревожить) — вызов владельца (случай «проблемы хостинга»),
конфликт пропал на 10 минут — вызов снимается сам.
"""
from __future__ import annotations

import time
from typing import Optional

from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.exceptions import TelegramBadRequest, TelegramConflictError, TelegramRetryAfter
from aiogram.methods import GetUpdates

from utils.logger import logger

PERSIST_SEC = 300         # конфликт держится столько — это не пересборка (старый контейнер BotHost гасит за 1–3 мин)
CLEAR_SEC = 600           # столько без конфликтов — вторая копия остановлена
KEY = "two_instances"
TEXT = ("🧩 <b>Похоже, бот запущен дважды</b> с одним токеном: Telegram отвечает «Conflict» на опрос уже "
        "больше 5 минут.\n\nДве копии отвечают покупателям дважды и могут дважды опубликовать пост. Остановите "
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
    logger.warning("Telegram: конфликт опроса держится больше 5 минут — похоже, запущены две копии бота")
    try:
        from core import alerts
        await alerts.call_owner(alerts.RESOURCES, TEXT, key=KEY)
    except Exception as e:
        logger.debug(f"conflict: вызов владельца: {e}")


async def _resolve() -> None:
    logger.info("Telegram: конфликта опроса больше нет — вторая копия бота остановлена")
    try:
        from core import alerts
        if await alerts.resolve(alerts.RESOURCES, KEY, "вторая копия бота остановлена"):
            await alerts.inform("✅ Вторая копия бота больше не мешает: Telegram 10 минут отвечает без «Conflict».",
                                kind="conflict")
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


# ─── Лимит частоты Telegram (429) ───────────────────────────────────────────
# Пачка уведомлений (после сбоя сверка находит сразу много заказов) упирается в лимит Telegram
# «Too Many Requests: retry after N». Раньше такое уведомление терялось, а пять 429 подряд ещё и ставили весь
# Telegram на паузу (предохранитель). 429 значит «запрос не выполнен», поэтому подождать и повторить безопасно:
# двойного сообщения или двойной публикации не будет.

RETRY_MAX_WAIT = 60       # дольше не ждём: ошибка уйдёт вызывающему, как раньше
RETRY_TIMES = 2


class RetryAfterWait(BaseRequestMiddleware):
    async def __call__(self, make_request, bot, method):
        if isinstance(method, GetUpdates):
            return await make_request(bot, method)
        import asyncio
        for attempt in range(RETRY_TIMES + 1):
            try:
                return await make_request(bot, method)
            except TelegramRetryAfter as e:
                wait = int(getattr(e, "retry_after", 0) or 0)
                if attempt >= RETRY_TIMES or wait > RETRY_MAX_WAIT:
                    raise
                logger.info(f"Telegram: лимит частоты на {type(method).__name__}, жду {wait + 1} с и повторяю")
                await asyncio.sleep(wait + 1)


# ─── Сообщение не теряется из-за разметки или длины ─────────────────────────
# Сообщения бота размечены HTML. Если в текст попал «<» (например, текст ошибки «<urllib3… object at 0x…>»
# или шаблон владельца), Telegram отвечает «can't parse entities» — и сообщение не доходит вовсе. То же со
# слишком длинным текстом. Такой отказ значит «не выполнено», поэтому повтор простым текстом безопасен.

import html as _html
import re as _re

_TG_TAGS = _re.compile(r"</?(?:b|strong|i|em|u|ins|s|strike|del|code|pre|a|tg-spoiler|tg-emoji|span|blockquote)"
                       r"(?:\s[^<>]*)?>", _re.I)
TEXT_LIMIT, CAPTION_LIMIT, ALERT_LIMIT = 4096, 1024, 200


def plain(text: str) -> str:
    """HTML-разметку Telegram — в простой текст; прочие «<…>» остаются как есть."""
    return _html.unescape(_TG_TAGS.sub("", text or ""))


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _private(method) -> bool:
    """Только личные чаты (владелец, менеджеры). Пост покупателя в канале урезать или лишать ссылок нельзя —
    там свой путь обработки ошибок (публикация не удалась → повтор/владелец)."""
    cid = getattr(method, "chat_id", None)
    try:
        return int(cid) > 0
    except (TypeError, ValueError):
        return False


def _plain_copy(method):
    from aiogram.methods import EditMessageCaption, EditMessageText, SendDocument, SendMessage, SendPhoto
    if not _private(method):
        return None
    if isinstance(method, (SendMessage, EditMessageText)) and method.text:
        return method.model_copy(update={"text": _cut(plain(method.text), TEXT_LIMIT), "parse_mode": None,
                                         "entities": None})
    if isinstance(method, (SendPhoto, SendDocument, EditMessageCaption)) and method.caption:
        return method.model_copy(update={"caption": _cut(plain(method.caption), CAPTION_LIMIT), "parse_mode": None,
                                         "caption_entities": None})
    return None


class SafeText(BaseRequestMiddleware):
    async def __call__(self, make_request, bot, method):
        from aiogram.methods import AnswerCallbackQuery
        if isinstance(method, AnswerCallbackQuery) and method.text and len(method.text) > ALERT_LIMIT:
            method = method.model_copy(update={"text": _cut(method.text, ALERT_LIMIT)})
        try:
            return await make_request(bot, method)
        except TelegramBadRequest as e:
            err = str(e).lower()
            parse = "can't parse entities" in err
            if not (parse or "too long" in err or "message_too_long" in err):
                raise
            if not parse and "caption" in err:
                raise          # длинная подпись: у вызывающего есть путь лучше — весь текст отдельным сообщением
            fixed = _plain_copy(method)
            if fixed is None:
                raise
            logger.warning(f"Telegram не принял {type(method).__name__} ({str(e)[:120]}) — отправляю простым текстом")
            return await make_request(bot, fixed)
