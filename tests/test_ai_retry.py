# -*- coding: utf-8 -*-
"""Висящий чат, на который ИИ не смог ответить: раньше тот же вопрос уходил в ИИ каждую минуту (деньги и
строки в сводке). Теперь — пауза с удвоением, готовый ответ только переотправляется, ИИ — не больше 3 раз."""
import asyncio
import json

import pytest

from modules import ai_assistant as ai


@pytest.fixture
def env(monkeypatch, tmp_path):
    from config.settings import config_manager
    st = config_manager.settings
    monkeypatch.setattr(ai, "PENDING_PATH", tmp_path / "ai_pending.json")
    monkeypatch.setattr(st.ai, "enabled", True)
    monkeypatch.setattr(st.ai, "api_key", "test-key")
    monkeypatch.setattr(st.ai, "auto_reply_after_hours", 0)
    monkeypatch.setattr(st.autonomy, "enabled", False)
    clock = [1_000_000.0]
    monkeypatch.setattr(ai.time, "time", lambda: clock[0])
    llm = {"answer": None, "calls": 0}

    async def fake_llm(*a, **kw):
        llm["calls"] += 1
        return llm["answer"]
    monkeypatch.setattr(ai.AIAssistant, "_ask_llm", staticmethod(fake_llm))

    class Client:
        index = 0
        ok = False
        sent = []

        async def asend_message(self, chat_id, text):
            self.sent.append((chat_id, text))
            return self.ok
    client = Client()
    client.sent = []
    monkeypatch.setattr(ai.accounts_manager, "get", lambda idx: client)
    ai._save_pending({"77": {"ts": clock[0], "username": "Vasya", "text": "есть скидка?", "ai_replied": False,
                             "acc": 0}})
    bot = ai.AIAssistant()

    def tick(minutes=1):
        clock[0] += minutes * 60
        asyncio.run(bot._tick())
    return tick, llm, client, clock


def _entry():
    return ai._load_pending().get("77")


def test_silent_ai_is_asked_three_times_then_left_to_owner(env):
    tick, llm, client, _clock = env
    for _ in range(120):                                  # два часа тиков раз в минуту
        tick()
    assert llm["calls"] == 3                              # было бы 120
    e = _entry()
    assert e["ai_replied"] and e["ai_gave_up"] and not client.sent


def test_answer_that_failed_to_send_is_resent_without_new_ai_call(env):
    tick, llm, client, _clock = env
    llm["answer"] = "Скидок нет, но есть пакет «неделя» 🙂"
    tick()
    assert llm["calls"] == 1 and len(client.sent) == 1 and not _entry()["ai_replied"]
    for _ in range(4):                                    # пауза 5 минут — раньше не повторяем
        tick()
    assert len(client.sent) == 1
    client.ok = True
    tick()
    assert len(client.sent) == 2 and llm["calls"] == 1    # тот же ответ, ИИ второй раз не спрашивали
    assert client.sent[1][1] == "Скидок нет, но есть пакет «неделя» 🙂"
    assert _entry()["ai_replied"]


def test_new_buyer_message_starts_over(env):
    tick, llm, client, clock = env
    tick()
    tick(6)
    assert _entry()["ai_tries"] == 2
    p = ai._load_pending()
    p["77"] = {"ts": clock[0], "username": "Vasya", "text": "ау?", "ai_replied": False, "acc": 0}   # track_message
    ai._save_pending(p)
    llm["answer"] = "Здравствуйте! Скидок нет."
    client.ok = True
    tick()
    assert _entry()["ai_replied"] and client.sent[-1][1] == "Здравствуйте! Скидок нет."


def test_unsent_answer_is_dropped_after_a_day(env):
    tick, llm, client, _clock = env
    llm["answer"] = "Ответ"
    for _ in range(30):
        tick(60)                                          # FunPay сутки не принимает сообщения
    e = _entry()
    assert e["ai_replied"] and e["ai_gave_up"] and llm["calls"] == 1
    assert len(client.sent) <= 26                         # пауза до часа, а не каждую минуту


def test_pending_file_drops_week_old_entries_and_writes_atomically(env):
    _tick, _llm, _client, clock = env
    p = ai._load_pending()
    p["old"] = {"ts": clock[0] - 8 * 24 * 3600, "ai_replied": True}
    ai._save_pending(p)
    data = json.loads(ai.PENDING_PATH.read_text(encoding="utf-8"))
    assert "old" not in data and "77" in data
    assert not ai.PENDING_PATH.with_suffix(".tmp").exists()
