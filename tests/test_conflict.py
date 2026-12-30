# -*- coding: utf-8 -*-
"""Две копии бота с одним токеном: устойчивый 409 Conflict на опрос → один вызов владельца;
конфликт пропал на 10 минут → вызов снят. Короткий конфликт (перезапуск) владельца не тревожит."""
import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


@pytest.fixture
def watch(monkeypatch):
    from aiogram.exceptions import TelegramConflictError
    from aiogram.methods import GetMe, GetUpdates
    import core.alerts as alerts
    from core import conflict
    conflict.reset()
    clock = [1_000_000.0]
    monkeypatch.setattr(conflict.time, "time", lambda: clock[0])
    calls = []

    class Resolved(list):
        pass
    resolved = Resolved()

    async def fake_call(case, text, markup=None, *, key="", order_id=None):
        calls.append((case, key, text))
        return True

    async def fake_resolve(case, key="", why=""):
        resolved.append((case, key))
        return True
    told = []

    async def fake_inform(text, markup=None, **kw):
        told.append(text)
        return True
    monkeypatch.setattr(alerts, "call_owner", fake_call)
    monkeypatch.setattr(alerts, "resolve", fake_resolve)
    monkeypatch.setattr(alerts, "inform", fake_inform)
    resolved.told = told
    mw = conflict.ConflictWatch()
    state = {"conflict": True}

    async def make_request(bot, method):
        if isinstance(method, GetUpdates) and state["conflict"]:
            raise TelegramConflictError(method=method, message="Conflict: terminated by other getUpdates request")
        return []

    def poll():
        try:
            asyncio.run(mw(make_request, None, GetUpdates(timeout=1)))
        except TelegramConflictError:
            return "conflict"
        return "ok"
    yield conflict, clock, state, poll, calls, resolved, lambda: asyncio.run(mw(make_request, None, GetMe()))
    conflict.reset()


def test_short_conflict_is_ignored(watch):
    conflict, clock, state, poll, calls, _r, _ = watch
    for _ in range(5):                                   # 25 с конфликта — например, быстрый перезапуск
        assert poll() == "conflict"
        clock[0] += 5
    state["conflict"] = False
    clock[0] += 700
    assert poll() == "ok"
    assert not calls


def test_persistent_conflict_calls_owner_once_then_resolves(watch):
    import core.alerts as alerts
    conflict, clock, state, poll, calls, resolved, _ = watch
    for _ in range(36):                                  # 3 минуты — старый контейнер после пересборки BotHost
        poll()
        clock[0] += 5
    assert not calls
    for _ in range(26):                                  # больше 5 минут конфликта — это уже две копии
        poll()
        clock[0] += 5
    assert len(calls) == 1
    case, key, text = calls[0]
    assert case == alerts.RESOURCES and key == conflict.KEY and "дважды" in text and "BotHost" in text
    state["conflict"] = False
    poll()
    clock[0] += 300
    poll()
    assert not resolved                                  # 5 минут тишины — ещё рано
    clock[0] += 301
    poll()
    assert resolved == [(alerts.RESOURCES, conflict.KEY)]
    assert len(resolved.told) == 1 and "больше не мешает" in resolved.told[0]
    state["conflict"] = True                             # новый эпизод — снова можно позвать
    for _ in range(62):
        poll()
        clock[0] += 5
    assert len(calls) == 2


def test_other_requests_are_untouched(watch):
    *_rest, get_me = watch
    assert get_me() == []


def test_bot_session_has_watch(monkeypatch):
    from config.settings import config_manager
    from core import app
    from core.conflict import ConflictWatch
    monkeypatch.setattr(config_manager.settings.telegram, "token", "123456:TESTTOKEN")
    import bot.dispatcher as d
    monkeypatch.setattr(d, "setup_dispatcher", lambda dp: dp)          # роутеры уже заняты тестовым диспетчером
    bot, _dp = app.build_bot_and_dispatcher()
    from core.conflict import RetryAfterWait
    kinds = {type(m) for m in bot.session.middleware._middlewares}
    from core.conflict import SafeText
    assert ConflictWatch in kinds and RetryAfterWait in kinds and SafeText in kinds


def _flood(monkeypatch, waits):
    """make_request, который отвечает 429 с указанными паузами, потом успехом."""
    from aiogram.exceptions import TelegramRetryAfter
    from core import conflict
    slept = []

    async def fake_sleep(s):
        slept.append(s)
    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    left = list(waits)
    sent = []

    async def make_request(bot, method):
        sent.append(method)
        if left:
            raise TelegramRetryAfter(method=method, message="Too Many Requests", retry_after=left.pop(0))
        return "ok"
    return conflict.RetryAfterWait(), make_request, slept, sent


def test_flood_limit_waits_and_retries(monkeypatch):
    from aiogram.methods import SendMessage
    mw, make_request, slept, sent = _flood(monkeypatch, [3, 5])
    assert asyncio.run(mw(make_request, None, SendMessage(chat_id=1, text="x"))) == "ok"
    assert slept == [4, 6] and len(sent) == 3


def test_flood_limit_gives_up_on_long_wait_or_many_times(monkeypatch):
    from aiogram.exceptions import TelegramRetryAfter
    from aiogram.methods import GetUpdates, SendMessage
    mw, make_request, slept, sent = _flood(monkeypatch, [600])
    with pytest.raises(TelegramRetryAfter):                # 10 минут ждать не будем
        asyncio.run(mw(make_request, None, SendMessage(chat_id=1, text="x")))
    assert not slept and len(sent) == 1
    mw, make_request, slept, sent = _flood(monkeypatch, [1, 1, 1, 1])
    with pytest.raises(TelegramRetryAfter):
        asyncio.run(mw(make_request, None, SendMessage(chat_id=1, text="x")))
    assert len(sent) == 3
    mw, make_request, slept, sent = _flood(monkeypatch, [1])
    with pytest.raises(TelegramRetryAfter):                # опрос не трогаем — у aiogram свой повтор
        asyncio.run(mw(make_request, None, GetUpdates()))


def _bad_request(match):
    """make_request: отвечает 400 (как Telegram), пока условие match(method) истинно."""
    from aiogram.exceptions import TelegramBadRequest
    sent = []

    async def make_request(bot, method):
        sent.append(method)
        err = match(method)
        if err:
            raise TelegramBadRequest(method=method, message=err)
        return "ok"
    return make_request, sent


def test_html_error_falls_back_to_plain_text():
    from aiogram.methods import SendMessage
    from core.conflict import SafeText
    text = "❌ <b>Ошибка</b>: NewConnectionError('<urllib3.connection.HTTPSConnection object at 0x7f>') &amp; ещё"
    make_request, sent = _bad_request(
        lambda m: "Bad Request: can't parse entities: unsupported start tag" if m.parse_mode is not None else "")
    assert asyncio.run(SafeText()(make_request, None, SendMessage(chat_id=1, text=text))) == "ok"
    assert len(sent) == 2 and sent[1].parse_mode is None
    assert sent[1].text == "❌ Ошибка: NewConnectionError('<urllib3.connection.HTTPSConnection object at 0x7f>') & ещё"


def test_too_long_message_and_caption_are_cut():
    from aiogram.methods import SendMessage, SendPhoto
    from core.conflict import SafeText
    make_request, sent = _bad_request(lambda m: "Bad Request: message is too long" if len(m.text) > 4096 else "")
    asyncio.run(SafeText()(make_request, None, SendMessage(chat_id=1, text="<b>я</b>" * 3000)))
    assert sent[-1].text == "я" * 3000                      # без разметки влезло целиком
    asyncio.run(SafeText()(make_request, None, SendMessage(chat_id=1, text="я" * 5000)))
    assert len(sent[-1].text) == 4096 and sent[-1].text.endswith("…")
    from aiogram.exceptions import TelegramBadRequest
    make_request, sent = _bad_request(
        lambda m: "Bad Request: message caption is too long" if len(m.caption) > 1024 else "")
    with pytest.raises(TelegramBadRequest):     # подпись не режем: уведомления пришлют весь текст сообщением
        asyncio.run(SafeText()(make_request, None, SendPhoto(chat_id=1, photo="x", caption="п" * 2000)))
    assert len(sent) == 1
    make_request, sent = _bad_request(
        lambda m: "Bad Request: can't parse entities" if m.parse_mode is not None else "")
    asyncio.run(SafeText()(make_request, None, SendPhoto(chat_id=1, photo="x", caption="<b>цена</b> <5 мин>")))
    assert sent[-1].caption == "цена <5 мин>" and sent[-1].parse_mode is None


def test_alert_is_cut_before_sending_and_other_errors_pass_through():
    from aiogram.exceptions import TelegramBadRequest
    from aiogram.methods import AnswerCallbackQuery, SendMessage
    from core.conflict import SafeText
    make_request, sent = _bad_request(lambda m: "")
    asyncio.run(SafeText()(make_request, None, AnswerCallbackQuery(callback_query_id="1", text="о" * 500,
                                                                     show_alert=True)))
    assert len(sent[0].text) == 200
    make_request, sent = _bad_request(lambda m: "Bad Request: chat not found")
    with pytest.raises(TelegramBadRequest):                 # чужие ошибки не маскируем и не повторяем
        asyncio.run(SafeText()(make_request, None, SendMessage(chat_id=1, text="x")))
    assert len(sent) == 1


def test_channel_posts_are_never_cut_or_stripped():
    """Пост покупателя в канале: при отказе Telegram — ошибка вызывающему, а не урезанный пост без ссылок."""
    from aiogram.exceptions import TelegramBadRequest
    from aiogram.methods import SendMessage
    from core.conflict import SafeText
    make_request, sent = _bad_request(lambda m: "Bad Request: message is too long")
    for ch in (-1001234567890, "@my_channel"):
        with pytest.raises(TelegramBadRequest):
            asyncio.run(SafeText()(make_request, None, SendMessage(chat_id=ch, text="<a href='x'>реклама</a>" * 900)))
    assert len(sent) == 2                                   # по одной попытке, без «упрощённого» повтора
