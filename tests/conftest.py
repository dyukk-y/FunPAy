# -*- coding: utf-8 -*-
"""Общее для тестов: хранилище состояния — во временной папке, а не в data/ репозитория."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path, monkeypatch):
    import modules.ad_orders as ad
    import modules.auto_delivery as dl
    import modules.order_reactions as orx
    from core import state_db
    state_db.close_all()
    base = tmp_path / "_state"
    base.mkdir()
    monkeypatch.setattr(ad, "STATE_PATH", base / "ad_orders.json")
    monkeypatch.setattr(orx, "_PAID_DONE_PATH", base / "paid_replied.json")
    monkeypatch.setattr(dl, "DELIVERED_ORDERS_PATH", base / "delivered_orders.json")
    monkeypatch.setattr(state_db, "default_db", lambda: state_db.db_at(base))
    from modules import ad_fsm
    ad_fsm.bad_transitions.clear()
    yield
    state_db.close_all()
    # Автомат состояний: ни один сценарий не должен делать запрещённых переходов
    bad, ad_fsm.bad_transitions[:] = list(ad_fsm.bad_transitions), []
    assert not bad, f"недопустимые переходы состояний заказа: {bad}"
