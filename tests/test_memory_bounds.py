# -*- coding: utf-8 -*-
"""Память не растёт с числом заказов и чатов: словари «на заказ/чат» ограничены, а замки по ключу
по-прежнему не пускают две задачи к одному заказу одновременно."""
import asyncio
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def test_keyed_locks_drop_only_free_locks():
    from utils.keyed_locks import KeyedLocks

    async def main():
        locks = KeyedLocks(limit=10)
        held = locks["held"]
        await held.acquire()
        waiting = asyncio.create_task(locks["held"].acquire())   # кто-то ждёт тот же замок
        await asyncio.sleep(0)
        for i in range(100):
            async with locks[f"k{i}"]:
                pass
        assert len(locks) <= 11
        assert "held" in locks and locks["held"] is held               # занятый не убран и не подменён
        held.release()
        await waiting
        held.release()
    asyncio.run(main())


def test_keyed_locks_keep_mutual_exclusion_while_pruning():
    """Много задач, мало ключей, крошечный предел: в одной критической секции по ключу — не больше одной."""
    from utils.keyed_locks import KeyedLocks

    async def main():
        locks = KeyedLocks(limit=3)
        inside = {}
        violations = []

        async def worker(n):
            key = f"order{n % 7}"
            async with locks[key]:
                inside[key] = inside.get(key, 0) + 1
                if inside[key] > 1:
                    violations.append(key)
                await asyncio.sleep(random.random() / 1000)
                inside[key] -= 1
            for j in range(3):                                          # заодно плодим чужие ключи
                async with locks[f"tmp{n}-{j}"]:
                    pass
        await asyncio.gather(*(worker(n) for n in range(400)))
        assert not violations
        assert len(locks) <= 3 + 7
    asyncio.run(main())


def test_order_and_chat_locks_do_not_grow_with_orders():
    from core import actions
    from modules import ad_autopost as ap
    from modules import auto_delivery as dl
    from utils.keyed_locks import KeyedLocks
    for reg in (ap._locks, actions._chat_locks, dl._lot_locks):
        assert isinstance(reg, KeyedLocks)

    async def main():
        for i in range(2000):
            async with ap._locks[f"ORDER{i}"]:
                pass
            async with actions._chat_locks[str(i)]:
                pass
    asyncio.run(main())
    assert len(ap._locks) <= ap._locks.limit and len(actions._chat_locks) <= actions._chat_locks.limit


def test_card_memory_is_bounded():
    from modules import ad_card
    ad_card._last.clear()
    for i in range(1000):
        ad_card._remember(f"O{i}", "x" * 50)
    assert len(ad_card._last) == ad_card._LAST_MAX
    assert "O999" in ad_card._last and "O0" not in ad_card._last          # забываются самые старые
    ad_card._remember("O700", "y")                                       # освежённая запись — в конец
    for i in range(1000, 1000 + ad_card._LAST_MAX - 1):
        ad_card._remember(f"O{i}", "z")
    assert "O700" in ad_card._last
    ad_card._last.clear()


def test_unanswered_marks_are_bounded(monkeypatch):
    import modules.notifications as notif
    from core import decisions
    import core.funpay_client as fc
    monkeypatch.setattr(decisions, "log", lambda *a, **k: None)
    monkeypatch.setattr(fc, "last_reply", lambda chat_id: 0.0)
    monkeypatch.setattr(notif, "_unanswered_noted", {})
    clock = [1_000_000.0]
    import time as _t
    monkeypatch.setattr(_t, "time", lambda: clock[0])

    async def main():
        for i in range(3000):
            clock[0] += 10                                                # по сообщению раз в 10 с
            await notif._note_if_unanswered(i, f"chat{i}", "вопрос", wait=0)
    asyncio.run(main())
    assert len(notif._unanswered_noted) <= 500 + 3 * 3600 // 10 + 1


def test_error_rate_limit_keys_are_bounded(monkeypatch):
    import utils.error_reporter as er
    monkeypatch.setattr(er, "_last_sent", {})
    sent = []

    async def fake_send(*a, **k):
        sent.append(1)
    monkeypatch.setattr(er, "_is_important", lambda e: True)
    import modules.notifications as notif
    monkeypatch.setattr(notif, "_send_to_all", fake_send, raising=False)
    clock = [1_000_000.0]
    monkeypatch.setattr(er.time, "time", lambda: clock[0])

    async def main():
        for i in range(2000):
            clock[0] += er._RATE_LIMIT_SEC                                # каждая ошибка уникальна по тексту
            await er.report_error(RuntimeError(f"заказ #{i} не найден"), context="test")
    asyncio.run(main())
    assert len(sent) == 2000                                              # каждая действительно ушла
    assert len(er._last_sent) <= 301
