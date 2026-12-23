# -*- coding: utf-8 -*-
"""Дефект 11: автовыдача — настоящий возврат, когда ключей нет; повтор отправки через очередь; лот выключается
на последнем ключе (до следующей продажи)."""
import asyncio
from types import SimpleNamespace as NS

import pytest


class FakeAcc:
    def __init__(self):
        self.refunds, self.saved_lots, self.fail_refund = [], [], 0
        self.order_status = "PAID"

    def refund(self, oid):
        if self.fail_refund:
            self.fail_refund -= 1
            raise ConnectionError("FunPay недоступен")
        self.refunds.append(oid)
        self.order_status = "REFUNDED"

    def get_order(self, oid):
        return NS(status=NS(name=self.order_status))

    def get_lot_fields(self, lot_id):
        return NS(lot_id=lot_id, active=True)

    def save_lot(self, fields):
        self.saved_lots.append((fields.lot_id, fields.active))


@pytest.fixture
def dl(tmp_path, monkeypatch):
    import modules.auto_deactivation as deact
    import modules.auto_delivery as dlm
    from config.settings import AutoDeliverySettings, AutonomySettings, config_manager
    from core import actions, funpay_client

    s = config_manager.settings
    monkeypatch.setattr(s, "auto_delivery", AutoDeliverySettings(enabled=True))
    monkeypatch.setattr(s, "autonomy", AutonomySettings(enabled=True))
    monkeypatch.setattr(dlm, "DELIVERY_FILES_DIR", tmp_path / "files")
    monkeypatch.setattr(deact, "_load", lambda: [])
    monkeypatch.setattr(deact, "_save", lambda d: None)
    (tmp_path / "files").mkdir()
    acc = FakeAcc()
    out = {"sent": [], "fail": 0}

    def send_message(cid, text, attempts=3):
        if out["fail"]:
            out["fail"] -= 1
            return False
        out["sent"].append((cid, text))
        return True

    async def chat_id(order):
        return 55

    client = NS(account=acc, index=0, alias="main", send_message=send_message, order_chat_id_async=chat_id,
                _delivered_per_history=lambda *a, **k: False)
    for name in ("client_for", "get"):
        monkeypatch.setattr(funpay_client.accounts_manager, name, lambda *_a: client)
    monkeypatch.setattr(funpay_client.accounts_manager, "active", lambda: client)
    admin = []

    async def fake_all(text, markup=None, photo_url=None):
        admin.append(text)
    import modules.notifications as notif
    monkeypatch.setattr(notif, "_send_to_all", fake_all)
    clock = {"t": 1_800_000_000.0}
    monkeypatch.setattr(actions, "now", lambda: clock["t"])
    dlm.add_lot_file("1001", ["KEY-1", "KEY-2"])
    s.auto_delivery.lots["1001"]["match_text"] = "Ключ Steam"
    yield NS(dl=dlm, acc=acc, out=out, admin=admin, clock=clock, actions=actions, s=s)


def _pay(env, oid, title="Ключ Steam", price=300):
    asyncio.run(env.dl.handle_order_paid(NS(id=oid, chat_id=55, buyer_username="Bob", description=title,
                                            price=price, amount=1)))


def test_last_key_turns_lot_off_before_next_sale(dl):
    _pay(dl, "ORD00001")
    assert dl.acc.saved_lots == []
    _pay(dl, "ORD00002")
    assert [t for _, t in dl.out["sent"]] == ["KEY-1", "KEY-2"]
    assert dl.acc.saved_lots == [(1001, False)]                  # выключен сразу после последнего ключа
    assert dl.acc.refunds == []


def test_no_keys_real_refund_and_honest_text(dl):
    for oid in ("ORD00001", "ORD00002"):
        _pay(dl, oid)
    _pay(dl, "ORD00003")                                         # купили, пока лот выключался
    assert dl.acc.refunds == ["ORD00003"]
    assert dl.out["sent"][-1][1] == dl.dl.OUT_OF_STOCK_REFUNDED


def test_no_keys_refund_queued_when_funpay_down(dl):
    for oid in ("ORD00001", "ORD00002"):
        _pay(dl, oid)
    dl.acc.fail_refund = 1
    _pay(dl, "ORD00003")
    assert dl.acc.refunds == [] and dl.out["sent"][-1][1] == dl.dl.OUT_OF_STOCK_QUEUED
    dl.clock["t"] += 60
    asyncio.run(dl.actions.process_due())
    assert dl.acc.refunds == ["ORD00003"]


def test_no_keys_above_limit_no_false_promise(dl):
    dl.s.autonomy.refund_max_order_rub = 100
    for oid in ("ORD00001", "ORD00002"):
        _pay(dl, oid)
    _pay(dl, "ORD00003", price=500)
    assert dl.acc.refunds == [] and any("Нужен возврат" in a for a in dl.admin)
    last = dl.out["sent"][-1][1]
    assert "верн" not in last.lower() and "возврат" not in last.lower()


def test_send_failure_retried_by_queue_not_lost(dl):
    dl.out["fail"] = 1                                           # FunPay не принял сообщение с ключом
    _pay(dl, "ORD00001")
    assert dl.out["sent"] == [] and dl.dl._is_delivered("ORD00001")
    _pay(dl, "ORD00001")                                          # дубль события — ключ не тратится второй раз
    dl.clock["t"] += 60
    asyncio.run(dl.actions.process_due())
    assert [t for _, t in dl.out["sent"]] == ["KEY-1"]
    assert dl.dl.get_remaining_keys("1001") == 1


def test_duplicate_paid_event_delivers_once(dl):
    _pay(dl, "ORD00001")
    _pay(dl, "ORD00001")
    assert [t for _, t in dl.out["sent"]] == ["KEY-1"]


def test_old_default_text_does_not_promise_refund(dl):
    from core import refunds
    cfg = NS(out_of_stock_message="К сожалению, товар временно закончился. Деньги будут возвращены автоматически.")
    assert dl.dl._out_of_stock_text(cfg, refunds.OWNER) == dl.dl.OUT_OF_STOCK_WAIT
    assert dl.dl._out_of_stock_text(cfg, refunds.DONE) == dl.dl.OUT_OF_STOCK_REFUNDED
