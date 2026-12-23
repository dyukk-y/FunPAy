# -*- coding: utf-8 -*-
"""
Связь с FunPay и сверка:
  Д1 — заказы, оплаченные при выключенном боте, и пропущенные сообщения;
  Д2 — FunPay недоступен при старте → фоновое переподключение без ограничения попыток;
  Д3 — опрос FunPay молча падает → переподключение через 3 мин, перезапуск через 10 мин.
"""
import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

ME = 1


def _order(oid, buyer="Vasya", buyer_id=555, desc="Пост 24ч"):
    from FunPayAPI.common.enums import OrderStatuses
    return NS(id=oid, description=desc, price=500, buyer_username=buyer, buyer_id=buyer_id,
              chat_id=f"users-{ME}-{buyer_id}", status=OrderStatuses.PAID)


class SalesAccount:
    id = ME
    username = "me"

    def __init__(self, pages, chats=None):
        self.pages = pages                    # [[orders page1], [orders page2], ...]
        self.chats = chats or {}              # chat_id → [messages]
        self.sales_calls = []

    def get_sales(self, start_from=None, include_paid=True, include_closed=True, include_refunded=True,
                  state=None, **kw):
        self.sales_calls.append((start_from, state, include_closed, include_refunded))
        i = int(start_from or 0)
        nxt = str(i + 1) if i + 1 < len(self.pages) else None
        return nxt, list(self.pages[i]) if self.pages else [], "ru", {}

    def get_chat_by_name(self, name, make_request=False):
        return NS(id={"Vasya": 777, "Bob": 888}.get(name, 999))

    def get_chat_history(self, chat_id, *a, **k):
        return list(self.chats.get(chat_id, []))

    def get_chats_histories(self, chats_data, include_runner_context=False):
        cid = next(iter(chats_data))
        return {cid: self.get_chat_history(cid)}


@pytest.fixture
def client():
    from core.funpay_client import FunPayClient
    cl = FunPayClient()
    cl.acc_cfg = NS(account_id=ME, display_name=lambda: "me", enabled=True, golden_key="k")
    cl.index = 0
    return cl


@pytest.fixture
def emitted(monkeypatch):
    from core import event_bus as eb
    got = []

    async def emit(name, *args, **kw):
        got.append((getattr(name, "value", name), args))
    monkeypatch.setattr(eb.event_bus, "emit", emit)
    return got


def _paid(emitted):
    return [a[0].id for n, a in emitted if n == "order_paid"]


# ─── Д1: сверка заказов ──────────────────────────────────────────────────────

def test_order_paid_while_bot_was_off_is_processed(client, emitted):
    from core import reconcile
    from core.state_db import default_db
    default_db().kv_set("reconcile_init:1", True)            # не первый запуск
    client.account = SalesAccount([[_order("OFF00001")]])
    asyncio.run(reconcile.reconcile_client(client))
    assert _paid(emitted) == ["OFF00001"]
    assert client.account.sales_calls[0][1] == "paid"
    asyncio.run(reconcile.reconcile_client(client))           # повторная сверка — без дублей
    assert _paid(emitted) == ["OFF00001"]


def test_reconcile_reads_all_pages(client, emitted):
    from core import reconcile
    from core.state_db import default_db
    default_db().kv_set("reconcile_init:1", True)
    client.account = SalesAccount([[_order("PG000001")], [_order("PG000002", "Bob", 556)]])
    asyncio.run(reconcile.reconcile_client(client))
    assert sorted(_paid(emitted)) == ["PG000001", "PG000002"]


def test_event_and_reconcile_do_not_double_process(client, emitted):
    """Заказ пришёл событием — сверка его не повторяет (и наоборот), даже после перезапуска."""
    from core import reconcile, state_db
    state_db.default_db().kv_set("reconcile_init:1", True)
    o = _order("EV000001")
    client.account = SalesAccount([[o]])
    assert client._should_emit_paid(o) is True
    client._emitted_paid.clear()                              # «перезапуск»: память процесса пуста
    asyncio.run(reconcile.reconcile_client(client))
    assert _paid(emitted) == []


def test_first_run_leaves_answered_orders_to_human(client, emitted):
    """Самый первый запуск: старые заказы, где продавец уже ответил, ведёт человек."""
    from core import reconcile
    from core.state_db import default_db
    chats = {
        777: [NS(id=10, author_id=0, text="Покупатель Vasya оплатил заказ #OLD00001. Пост 24ч."),
              NS(id=11, author_id=ME, text="Привет! Пришлите пост")],
        888: [NS(id=20, author_id=0, text="Покупатель Bob оплатил заказ #NEW00001. Пост 24ч.")],
    }
    client.account = SalesAccount([[_order("OLD00001"), _order("NEW00001", "Bob", 556)]], chats)
    asyncio.run(reconcile.reconcile_client(client))
    assert _paid(emitted) == ["NEW00001"]
    assert reconcile.order_mode(client, "OLD00001") == "human"
    assert default_db().kv_get("reconcile_init:1") is True


def test_reconcile_survives_funpay_errors(client, emitted):
    from core import reconcile

    class Down(SalesAccount):
        def get_sales(self, *a, **k):
            raise ConnectionError("FunPay недоступен")
    client.account = Down([])
    asyncio.run(reconcile.reconcile_client(client))           # не падает
    assert _paid(emitted) == []


# ─── Д1: пропущенные сообщения ───────────────────────────────────────────────

def _ad_in_flight(chat=777, oid="AD000001"):
    import modules.ad_orders as ad
    ad._save({oid: {"order_id": oid, "chat_id": chat, "buyer": "Vasya", "ts": 9e9, "acc": 0, "status": "waiting",
                    "post": {"stage": "collect", "texts": [], "images": []}}})


def test_missed_messages_in_active_chat_are_replayed_once(client, emitted):
    from core import reconcile, state_db
    state_db.default_db().kv_set("reconcile_init:1", True)
    _ad_in_flight()
    msgs = [NS(id=i, author_id=555, author="Vasya", text=f"m{i}", chat_id=None) for i in range(4, 9)]
    client.account = SalesAccount([[]], {777: msgs})
    reconcile.set_chat_mark(client, 777, 5)
    asyncio.run(reconcile.reconcile_client(client))
    got = [a[0].id for n, a in emitted if n == "new_message"]
    assert got == [6, 7, 8]
    assert all(a[0].chat_id == 777 and a[0]._palto_acc == 0 for n, a in emitted if n == "new_message")
    asyncio.run(reconcile.reconcile_client(client))
    assert [a[0].id for n, a in emitted if n == "new_message"] == [6, 7, 8]
    # то же сообщение пришло ещё и событием от FunPay — второй раз не обрабатываем
    asyncio.run(client._process_new_message(NS(id=8, chat_id=777, author="Vasya", author_id=555, text="m8", type=None)))
    assert [a[0].id for n, a in emitted if n == "new_message"] == [6, 7, 8]


def test_unknown_chat_history_is_not_replayed(client, emitted):
    from core import reconcile, state_db
    state_db.default_db().kv_set("reconcile_init:1", True)
    _ad_in_flight()
    client.account = SalesAccount([[]], {777: [NS(id=1, author_id=555, text="старое", chat_id=None)]})
    asyncio.run(reconcile.reconcile_client(client))
    assert [n for n, a in emitted if n == "new_message"] == []
    assert reconcile.chat_mark(client, 777) == 1


# ─── Д2: переподключение ─────────────────────────────────────────────────────

def test_funpay_down_at_start_reconnects_in_background(client, monkeypatch, emitted):
    from core import funpay_client as fc
    attempts, pauses, polled = [], [], []

    def connect():
        attempts.append(1)
        if len(attempts) < 4:
            return False, "ConnectionError: FunPay недоступен"
        client.account = SalesAccount([[]])
        return True, "ok"

    async def start_polling():
        polled.append(1)

    real_sleep = asyncio.sleep

    async def fast_sleep(s):
        pauses.append(s)
        await real_sleep(0)
    monkeypatch.setattr(client, "connect", connect)
    monkeypatch.setattr(client, "start_polling", start_polling)
    monkeypatch.setattr(fc.asyncio, "sleep", fast_sleep)
    mgr = fc.FunPayAccountsManager()
    mgr.clients = [client]

    async def go():
        res = await mgr.start_all()
        assert res[0][1] is False                                 # первая попытка не удалась
        for _ in range(300):
            await real_sleep(0.01)
            if polled:
                break
    asyncio.run(go())
    assert len(attempts) == 4 and polled == [1]
    assert pauses[:3] == [10, 20, 40]
    assert any(n == "funpay_connected" for n, a in emitted)


def test_reconnect_pause_is_capped_at_10_minutes():
    from core.funpay_client import reconnect_delays
    d = reconnect_delays()
    seq = [next(d) for _ in range(12)]
    assert seq[0] == 10 and max(seq) == 600 and seq[-1] == 600


# ─── Д3: опрос FunPay молча падает ───────────────────────────────────────────

def test_silent_polling_failure_reconnects_then_restarts(client, monkeypatch):
    refreshed, restarted = [], []
    client.account = NS(get=lambda update_phpsessid=False: refreshed.append(update_phpsessid))
    client._running = True
    monkeypatch.setattr(client, "_restart_process", lambda why: restarted.append(why))
    now = 100000.0
    client.last_poll_ok = now - 60
    assert client._poll_watch_step(now) == "ok"
    client.last_poll_ok = now - 200                              # 3+ минуты без ответа
    assert client._poll_watch_step(now) == "reconnect" and refreshed == [True]
    assert client._poll_watch_step(now + 30) == "wait"           # не дёргаем FunPay каждые 15 с
    client.last_poll_ok = now - 700                              # 10+ минут
    assert client._poll_watch_step(now) == "restart" and restarted


def test_successful_poll_is_recorded(client):
    calls = []

    class R:
        def get_updates(self):
            calls.append(1)
            return {"objects": []}
    r = R()
    client.last_poll_ok = 0
    client._track_polling(r)
    r.get_updates()
    assert calls and client.last_poll_ok > 0


@pytest.mark.parametrize("reason,human", [
    ("❌ FunPay не принимает golden_key.\nВозможные причины: ...", True),
    ("golden_key ещё не задан.", True),
    ("FunPay разлогинил аккаунт — бот не в сети", True),
    ("Ошибка: HTTPSConnectionPool(host='funpay.com'): Max retries exceeded", False),
    ("Ошибка: ReadTimeout", False),
])
def test_owner_is_called_only_for_key_problems(reason, human):
    from bot.handlers.golden_key import is_auth_problem
    assert is_auth_problem(reason) is human
