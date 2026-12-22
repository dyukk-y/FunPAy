# -*- coding: utf-8 -*-
"""Автомат состояний заказа рекламы (раздел 4.5): у каждого состояния есть выход, переходы — по таблице."""
import time

import pytest

from modules import ad_fsm as f

NOW = 1_800_000_000.0


def entry(stage, **post):
    p = {"stage": stage, "stage_ts": NOW, "texts": [], "images": []}
    p.update(post)
    return {"order_id": "X1", "ts": NOW, "post": p}


TYPICAL = {
    f.PENDING: {}, f.COLLECT: {}, f.CONFIRM: {}, f.READY: {}, f.QUEUED: {"publish_at": NOW + 60},
    f.PUBLISHING: {}, f.FAILED: {"retries": 1}, f.PUBLISHED: {"delete_at": NOW + 3600},
    f.APPROVAL: {}, f.MANUAL: {}, f.PAUSED: {}, f.CANCELLED: {},
}


def test_table_covers_all_states():
    assert set(f.OWNER) == set(f.STATES) == set(TYPICAL)
    assert set(f.TRANSITIONS) - {None} == set(f.STATES)
    for src, dst in f.TRANSITIONS.items():
        assert dst <= set(f.STATES), src


@pytest.mark.parametrize("stage", [s for s in f.STATES if f.OWNER[s] == f.BOT])
def test_every_bot_state_has_exit(stage):
    """Состояние, которое ведёт бот, без таймера = заказ мог бы зависнуть навсегда."""
    e = entry(stage, **TYPICAL[stage])
    t = f.timer(e, NOW)
    assert t is not None and t.action, stage
    assert t.at < NOW + 100 * 3600, stage


def test_silent_buyer_reminders_then_refund_decision():
    """Раздел 5: напоминания (через remind_after_min, затем 12, 24, 48 ч), после 72 ч тишины — решение."""
    e = entry(f.COLLECT)
    log = []
    for want in (None, 12, 24, 48):
        t = f.timer(e, NOW)
        assert t.action == "remind" and (want is None or t.at == NOW + want * 3600)
        log.append(t.at)
        e["post"]["remind_log"] = list(log)
    t = f.timer(e, NOW)
    assert t.action == "silent_buyer" and t.at == NOW + 72 * 3600


@pytest.mark.parametrize("stage", f.STATES)
def test_terminal_or_human_reachable(stage):
    """Из любого состояния по разрешённым переходам достижимо завершение или передача человеку."""
    seen, todo = set(), [stage]
    while todo:
        s = todo.pop()
        if s in seen:
            continue
        seen.add(s)
        todo += list(f.TRANSITIONS.get(s, ()))
    assert seen & {f.CANCELLED, f.PUBLISHED, f.MANUAL}


def test_published_without_cleanup_is_done():
    assert f.owner(entry(f.PUBLISHED)) == f.END and f.timer(entry(f.PUBLISHED), NOW) is None
    assert f.owner(entry(f.PUBLISHED, delete_at=NOW + 10, deleted=True)) == f.END


def test_failed_retries_back_off_and_end_with_owner():
    pauses = [f.failed_pause(n) for n in range(1, f.MAX_AUTO_RETRIES + 1)]
    assert pauses[0] == 600 and max(pauses) == 3600
    assert sum(pauses) > 6 * 3600                      # переживаем долгий сбой Telegram
    assert f.owner(entry(f.FAILED, retries=f.MAX_AUTO_RETRIES)) == f.HUMAN


def test_forbidden_transition_is_recorded():
    f.on_saved("X1", f.PUBLISHED, entry(f.COLLECT))
    assert f.bad_transitions == [("X1", f.PUBLISHED, f.COLLECT)]
    f.bad_transitions.clear()


def test_orders_table_mirrors_state_and_timer():
    from modules import ad_orders
    e = entry(f.QUEUED, publish_at=NOW + 60)
    f.on_saved("X1", f.READY, e)
    row = ad_orders._store().db().query("SELECT state, timer_action, timer_at FROM orders WHERE order_id='X1'")
    assert row == [(f.QUEUED, "publish_approved", NOW + 60)]
    ev = ad_orders._store().db().query("SELECT kind, data FROM events WHERE order_id='X1'")
    assert ev and ev[-1][0] == "transition"


def test_stuck_detector():
    assert f.stuck([entry(s, **TYPICAL[s]) for s in f.STATES]) == []
