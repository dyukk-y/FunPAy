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
    # Настройки: сохранение — во временную папку (тесты не должны менять data/config.json репозитория),
    # автономия — по умолчанию выключена (теневой режим), если тест не включит её сам
    from config.settings import AutonomySettings, config_manager
    (tmp_path / "_cfg").mkdir()
    monkeypatch.setattr(config_manager, "path", tmp_path / "_cfg" / "config.json")
    monkeypatch.setattr(config_manager.settings, "autonomy", AutonomySettings())
    # Проверка содержания: без сети (ссылки «открываются» как есть) и без ИИ (недоступен), если тест не решит иначе
    from core import moderation

    async def _no_ai(system, user):
        return None
    monkeypatch.setattr(moderation, "resolve", lambda url: (url, None, ""))
    monkeypatch.setattr(moderation, "_ask_ai", _no_ai)
    # Предохранитель (раздел 4.8): у каждого теста свой; в старых тестах «FunPay лежит 72 ч» — выключен,
    # его проверяют отдельные тесты (tests/test_selfcheck.py)
    from core import alerts, breaker
    breaker.reset()
    alerts._mem.clear()
    monkeypatch.setattr(breaker, "THRESHOLD", 10 ** 9)
    import modules.notifications as notif
    notif._sale_seen.clear()                     # «карточка продажи уже была» — у каждого теста своя
    from core import selfcheck
    selfcheck._res_strikes, selfcheck._mem_since = 0, None
    selfcheck._suspect.clear()
    monkeypatch.delenv("MEMORY_LIMIT_MB", raising=False)
    yield
    state_db.close_all()
    # Автомат состояний: ни один сценарий не должен делать запрещённых переходов
    bad, ad_fsm.bad_transitions[:] = list(ad_fsm.bad_transitions), []
    assert not bad, f"недопустимые переходы состояний заказа: {bad}"
