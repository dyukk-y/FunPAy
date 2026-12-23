# -*- coding: utf-8 -*-
"""Очередь исходящих действий (раздел 4.3): ровно один раз, повторы, порядок в чате, перезапуск."""
import asyncio
from types import SimpleNamespace as NS

import pytest


class Account:
    id = 1

    def __init__(self):
        self.sent = []
        self.down = 0            # сколько следующих отправок FunPay не примет
        self.history = []

    def send_message(self, cid, text, update_last_saved_message=False):
        if self.down:
            self.down -= 1
            raise ConnectionError("FunPay недоступен")
        self.sent.append((cid, text))
        self.history.append(NS(author_id=self.id, text=text))
        return True

    def get_chats_histories(self, chats):
        return {cid: list(self.history) for cid in chats}


@pytest.fixture
def q(monkeypatch):
    from core import actions, funpay_client
    acc = Account()
    cl = funpay_client.FunPayClient()
    cl.account = acc
    cl.acc_cfg = NS(account_id=1, display_name=lambda: "me", enabled=True)
    monkeypatch.setattr(funpay_client.accounts_manager, "get", lambda *_a: cl)
    monkeypatch.setattr(funpay_client.accounts_manager, "active", lambda: cl)
    monkeypatch.setattr(cl, "_send_chunk", lambda cid, text, attempts=3: acc.send_message(cid, text) or True, raising=False)
    clock = {"t": 1_000_000.0}
    monkeypatch.setattr(actions, "now", lambda: clock["t"])
    actions._inflight.clear()
    actions._chat_locks.clear()
    yield NS(a=actions, acc=acc, cl=cl, clock=clock, run=lambda c: asyncio.run(c))


def send(q, text, key=None, chat=777, delay=0):
    return q.run(q.a.send_fp(0, chat, text, key=key, order_id="O1", raw=True, delay=delay))


def test_same_key_is_sent_once(q):
    assert send(q, "Ссылка на пост", key="O1:link") == "sent"
    assert send(q, "Ссылка на пост", key="O1:link") == "sent"
    assert q.acc.sent == [(777, "Ссылка на пост")]


def test_funpay_down_message_is_queued_and_delivered_later(q):
    q.acc.down = 1
    assert send(q, "Ссылка", key="O1:link") == "pending"
    assert q.acc.sent == []
    q.clock["t"] += 31
    q.run(q.a.process_due())
    assert q.acc.sent == [(777, "Ссылка")]
    q.run(q.a.process_due())
    assert send(q, "Ссылка", key="O1:link") == "sent" and len(q.acc.sent) == 1


def test_queue_survives_restart(q):
    from core import state_db
    q.acc.down = 1
    send(q, "Ссылка", key="O1:link")
    state_db.close_all()                       # бот перезапустился: память пуста, база на месте
    q.a._inflight.clear()
    q.acc.down = 0
    q.clock["t"] += 31
    q.run(q.a.process_due())
    assert q.acc.sent == [(777, "Ссылка")]


def test_messages_in_one_chat_keep_order(q):
    q.acc.down = 1
    assert send(q, "первое") == "pending"
    assert send(q, "второе") == "pending"       # ждёт первое, хотя FunPay уже принимает
    assert q.acc.sent == []
    q.clock["t"] += 31
    q.run(q.a.process_due())
    assert [t for _, t in q.acc.sent] == ["первое", "второе"]


def test_other_chat_is_not_blocked(q):
    q.acc.down = 1
    send(q, "первое", chat=777)
    assert send(q, "другой чат", chat=888) == "sent"


def test_crash_during_send_checks_history_before_resending(q):
    """Бот упал во время отправки (статус «неизвестно»): сообщение уже в чате — второй раз не шлём."""
    q.a._add("O1:link", "fp_msg", {"acc": 0, "chat_id": 777, "text": "Ссылка", "raw": True}, "O1", "0:777")
    q.a._set("O1:link", status=q.a.UNKNOWN, attempts=1)
    q.acc.history.append(NS(author_id=1, text="Ссылка"))
    q.run(q.a.process_due())
    assert q.acc.sent == [] and q.a.get("O1:link")["status"] == q.a.SENT


def test_crash_during_send_resends_if_not_in_chat(q):
    q.a._add("O1:link", "fp_msg", {"acc": 0, "chat_id": 777, "text": "Ссылка", "raw": True}, "O1", "0:777")
    q.a._set("O1:link", status=q.a.UNKNOWN, attempts=1)
    q.run(q.a.process_due())
    assert q.acc.sent == [(777, "Ссылка")]


def test_gives_up_after_72h_and_journals(q):
    q.acc.down = 10 ** 6
    send(q, "Ссылка", key="O1:link")
    for _ in range(100):
        q.clock["t"] += 3600
        q.run(q.a.process_due())
    row = q.a.get("O1:link")
    assert row["status"] == q.a.FAILED
    rows = q.a._db().query("SELECT kind FROM decisions WHERE order_id='O1'")
    assert ("action_failed",) in rows


def test_stuck_message_stops_blocking_chat(q):
    q.acc.down = 3
    send(q, "застряло")
    for _ in range(2):
        q.clock["t"] += 3600
        q.run(q.a.process_due())
    q.acc.down = 10 ** 6                           # это сообщение FunPay не принимает никогда
    q.clock["t"] += 3600
    q.run(q.a.process_due())
    q.acc.down = 0
    # «застрявшее» после 3 неудач не держит новые сообщения чата
    row = q.a.get(q.a._db().query("SELECT key FROM actions")[0][0])
    assert row["attempts"] >= 3
    assert send(q, "новое") == "sent"


def test_delayed_review_survives_restart_and_does_not_block(q):
    from core import state_db
    assert send(q, "Оставьте отзыв", key="O1:review", delay=600) == "pending"
    assert send(q, "сообщение по другому заказу") == "sent"    # отложенное не держит очередь чата
    state_db.close_all()
    q.clock["t"] += 601
    q.run(q.a.process_due())
    assert [t for _, t in q.acc.sent] == ["сообщение по другому заказу", "Оставьте отзыв"]


def test_cleanup_keeps_journals_bounded(q):
    """Журналы событий и решений старше 90 дней удаляются вместе со старыми выполненными действиями;
    свежие записи и невыполненные действия остаются."""
    db = q.a._db()
    t = q.clock["t"]
    old, fresh = t - 60 * 86400, t - 50 * 86400          # после сдвига на 31 день: 91 и 81 день
    db.write([("INSERT INTO events (ts, order_id, kind, data) VALUES (?,?,?,?)", (old, "OLD", "new_order", "{}")),
              ("INSERT INTO events (ts, order_id, kind, data) VALUES (?,?,?,?)", (fresh, "NEW", "new_order", "{}")),
              ("INSERT INTO decisions (ts, order_id, kind, mode, detail) VALUES (?,?,?,?,?)",
               (old, "OLD", "refund", "auto", "")),
              ("INSERT INTO decisions (ts, order_id, kind, mode, detail) VALUES (?,?,?,?,?)",
               (fresh, "NEW", "refund", "auto", ""))])
    send(q, "привет", key="k-done")
    q.clock["t"] += 31 * 86400
    q.a.cleanup()
    assert [r[0] for r in db.query("SELECT order_id FROM events WHERE order_id IN ('OLD','NEW')")] == ["NEW"]
    assert [r[0] for r in db.query("SELECT order_id FROM decisions WHERE order_id IN ('OLD','NEW')")] == ["NEW"]
    assert not db.query("SELECT 1 FROM actions WHERE key='k-done'")


def test_cleanup_runs_soon_after_start(q, monkeypatch):
    calls = []
    monkeypatch.setattr(q.a, "cleanup", lambda *a, **k: calls.append(1))
    monkeypatch.setattr(q.a, "WORKER_SEC", 0)

    async def nothing():
        return None
    monkeypatch.setattr(q.a, "process_due", nothing)

    async def run():
        t = asyncio.create_task(q.a._loop())
        for _ in range(50):
            await asyncio.sleep(0)
            if calls:
                break
        t.cancel()
    q.run(run())
    assert calls                                    # не ждём 1000 циклов (5,5 ч) — частые перезапуски не мешают
