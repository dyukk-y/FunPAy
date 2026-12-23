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
    calls, resolved = [], []

    async def fake_call(case, text, markup=None, *, key="", order_id=None):
        calls.append((case, key, text))
        return True

    async def fake_resolve(case, key="", why=""):
        resolved.append((case, key))
        return True
    monkeypatch.setattr(alerts, "call_owner", fake_call)
    monkeypatch.setattr(alerts, "resolve", fake_resolve)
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
    for _ in range(60):                                  # 5 минут конфликта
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
    state["conflict"] = True                             # новый эпизод — снова можно позвать
    for _ in range(15):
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
    assert any(isinstance(m, ConflictWatch) for m in bot.session.middleware._middlewares)
