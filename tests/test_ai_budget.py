# -*- coding: utf-8 -*-
"""Дневной предел запросов к ИИ: сверх него ИИ «недоступен» (посты ждут, вопросы — владельцу),
владелец узнаёт один раз в день, предохранитель ошибок не срабатывает, в полночь МСК счёт с нуля."""
import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


@pytest.fixture
def budget(monkeypatch):
    from config.settings import config_manager
    from core import breaker
    from core.state_db import default_db
    import core.alerts as alerts
    from modules import ai_assistant as ai
    monkeypatch.setattr(config_manager.settings.autonomy, "ai_daily_limit", 3)
    db = default_db()
    db.kv_set("ai_calls", None)
    db.kv_set("ai_limit_warned", None)
    breaker.reset()
    day = ["2026-12-23"]
    monkeypatch.setattr(ai, "_msk_day", lambda: day[0])
    told = []

    async def fake_inform(text, markup=None, **kw):
        told.append(text)
        return True
    monkeypatch.setattr(alerts, "inform", fake_inform)
    calls = []

    async def provider(api_key, model, system, user):
        calls.append(user)
        return "ответ"
    yield ai, ai._ai_guard(provider), calls, told, day
    db.kv_set("ai_calls", None)
    db.kv_set("ai_limit_warned", None)
    breaker.reset()


def test_limit_stops_calls_and_warns_once(budget):
    ai, call, calls, told, _day = budget
    res = [asyncio.run(call("k", "m", "s", f"q{i}")) for i in range(6)]
    assert res[:3] == ["ответ"] * 3 and res[3:] == [None] * 3
    assert len(calls) == 3                                             # сверх предела к провайдеру не ходим
    assert len(told) == 1 and "AI_DAILY_LIMIT" in told[0]
    assert ai.ai_calls_today() == (3, 3)


def test_limit_does_not_trip_error_breaker(budget):
    from core import breaker
    _ai, call, _calls, _told, _day = budget
    for i in range(20):
        asyncio.run(call("k", "m", "s", f"q{i}"))
    assert breaker.allow(breaker.AI)                                   # это не «ИИ сломался»


def test_new_day_resets_counter(budget):
    ai, call, calls, told, day = budget
    for i in range(4):
        asyncio.run(call("k", "m", "s", f"q{i}"))
    day[0] = "2026-12-24"
    assert asyncio.run(call("k", "m", "s", "утро")) == "ответ"
    assert ai.ai_calls_today() == (1, 3)
    for i in range(5):
        asyncio.run(call("k", "m", "s", f"x{i}"))
    assert len(told) == 2                                              # предупреждение — раз в день


def test_zero_means_no_limit(budget, monkeypatch):
    from config.settings import config_manager
    _ai, call, calls, _told, _day = budget
    monkeypatch.setattr(config_manager.settings.autonomy, "ai_daily_limit", 0)
    for i in range(50):
        assert asyncio.run(call("k", "m", "s", f"q{i}")) == "ответ"
    assert len(calls) == 50


def test_env_sets_limit(monkeypatch):
    from config.settings import config_manager
    from utils import env_config
    monkeypatch.setattr(config_manager, "save", lambda: None)
    monkeypatch.setenv("AI_DAILY_LIMIT", "120")
    saved = config_manager.settings.autonomy.ai_daily_limit
    try:
        env_config.apply_env_overrides()
        assert config_manager.settings.autonomy.ai_daily_limit == 120
    finally:
        config_manager.settings.autonomy.ai_daily_limit = saved


def test_digest_shows_ai_usage(budget, monkeypatch):
    from config.settings import config_manager
    from core import digest
    _ai, call, _calls, _told, _day = budget
    monkeypatch.setattr(config_manager.settings.ai, "api_key", "test-key")
    asyncio.run(call("k", "m", "s", "q"))
    text = "\n".join(digest.system_state())
    assert "ИИ: запросов сегодня 1 из 3" in text
