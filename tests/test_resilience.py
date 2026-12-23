# -*- coding: utf-8 -*-
"""Раздел 8: FunPay недоступен 6 часов, ответы 429, полный диск — заказы не теряются и не дублируются."""
import asyncio
import sqlite3
import time
from types import SimpleNamespace as NS

from tests.test_ad_autopost import auto, env, fp_texts, _hours  # noqa: F401
from tests.test_alerts import owner  # noqa: F401


class Http429(Exception):
    """Как RequestFailedError из FunPayAPI с кодом 429 (слишком много запросов)."""
    status_code = 429


def _funpay_down(env, monkeypatch, exc=ConnectionError("FunPay недоступен")):
    """Отправка сообщений в FunPay падает, пока state["down"]. → состояние и счётчик попыток."""
    state = {"down": True, "attempts": 0}
    real = env.acc.send_message

    def send(cid, text, update_last_saved_message=False, **kw):
        state["attempts"] += 1
        if state["down"]:
            raise exc
        return real(cid, text, update_last_saved_message)
    monkeypatch.setattr(env.acc, "send_message", send)
    monkeypatch.setattr(time, "sleep", lambda s: None)      # паузы между попытками внутри отправки
    return state


def test_funpay_down_6_hours_order_completes_once(auto, monkeypatch):  # noqa: F811
    """FunPay лежит 6 часов сразу после «да»: пост выходит (Telegram жив), ссылка ждёт в очереди и уходит
    один раз после восстановления; FunPay не долбим (предохранитель), владельца не зовём."""
    from core import alerts, breaker, decisions
    env = auto
    monkeypatch.setattr(breaker, "THRESHOLD", 5)
    env.pay("DOWN0001", "Пост 24ч")
    env.buyer("Реклама канала про путешествия, подписывайтесь")
    env.buyer("готово")
    state = _funpay_down(env, monkeypatch)
    env.buyer("да")
    assert len(env.bot.channel_posts()) == 1                       # публикация не зависит от FunPay
    _hours(env, 6, step=300)                                       # 6 часов, проверка каждые 5 минут
    attempts_down = state["attempts"]
    assert attempts_down < 6 * 3600 / 60                           # реже раза в минуту в среднем
    assert not any("t.me/c/" in t for t in fp_texts(env))
    state["down"] = False
    _hours(env, 1, step=300)
    links = [t for t in fp_texts(env) if "t.me/c/" in t]
    assert len(links) == 1                                         # ссылка ушла ровно один раз
    assert env.ad.get("DOWN0001")["post"]["stage"] == env.ap.PUBLISHED
    assert len(env.bot.channel_posts()) == 1                       # второй публикации нет
    assert not alerts.active()
    assert not [d for d in decisions.recent(500) if d["kind"].startswith("alert:")]
    assert breaker.allow(breaker.FUNPAY)


def test_funpay_429_is_retried_not_duplicated(auto, monkeypatch):  # noqa: F811
    from core import breaker
    env = auto
    monkeypatch.setattr(breaker, "THRESHOLD", 5)
    env.pay("RATE0001", "Пост 24ч")
    env.buyer("Реклама магазина чая, лучшие сорта")
    env.buyer("готово")
    state = _funpay_down(env, monkeypatch, Http429("429 Too Many Requests"))
    env.buyer("да")
    _hours(env, 0.5, step=60)
    state["down"] = False
    _hours(env, 0.5, step=60)
    assert sum("t.me/c/" in t for t in fp_texts(env)) == 1
    assert len(env.bot.channel_posts()) == 1


def test_selfcheck_does_not_treat_429_as_layout(monkeypatch):
    from core import selfcheck
    assert selfcheck.classify(Http429()) == "network"


def test_disk_full_bot_survives_and_continues(auto, owner, monkeypatch):  # noqa: F811
    """Диск заполнен: запись в базу падает. Бот не падает, вызывает владельца (после двух проверок),
    а когда место появилось — заказ продолжается с того же места."""
    from core import alerts, selfcheck, state_db
    from core.event_bus import Event, event_bus
    from utils import health
    env = auto
    monkeypatch.setattr(health, "rss_mb", lambda: 120.0)
    monkeypatch.setattr(health, "container_memory", lambda: (None, None))
    env.pay("DISK0001", "Пост 24ч")
    env.buyer("Реклама кофейни у дома, приходите")
    full = {"on": True}
    real_write = state_db.StateDB.write

    def write(self, stmts):
        if full["on"]:
            raise sqlite3.OperationalError("database or disk is full")
        return real_write(self, stmts)
    monkeypatch.setattr(state_db.StateDB, "write", write)
    real_write_bytes = selfcheck.Path.write_bytes

    def write_bytes(self, data):
        if full["on"] and self.name == ".selfcheck":
            raise OSError(28, "No space left on device")
        return real_write_bytes(self, data)
    monkeypatch.setattr(selfcheck.Path, "write_bytes", write_bytes)
    msg = NS(id=99001, chat_id=777, author_id=555, author="Vasya", chat_name="Vasya", text="готово",
             image_link=None, by_bot=False, type=None)
    env.run(event_bus.emit(Event.NEW_MESSAGE, msg))               # обработчик упал внутри — шина жива
    selfcheck._res_strikes = 0
    env.run(selfcheck.check_resources())
    env.run(selfcheck.check_resources())
    assert alerts.is_active(alerts.RESOURCES, "disk")
    assert any("не могу записать" in t for t, _ in owner.sent)
    full["on"] = False
    env.run(selfcheck.check_resources())
    assert not alerts.is_active(alerts.RESOURCES, "disk")
    env.buyer("готово")                                            # покупатель повторил — всё идёт дальше
    env.buyer("да")
    assert len(env.bot.channel_posts()) == 1
    assert env.ad.get("DISK0001")["post"]["stage"] == env.ap.PUBLISHED


def test_telegram_down_owner_alert_is_delivered_later(owner, monkeypatch):  # noqa: F811
    """Telegram недоступен в момент вызова владельца — вызов не теряется: ежечасная самопроверка дошлёт."""
    from core import alerts, selfcheck
    owner.delivered = 0
    asyncio.run(alerts.call_owner(alerts.CHANNEL, "нет прав"))
    assert owner.sent == []
    owner.delivered = 1

    async def fine():
        return True, ""
    for name in ("check_resources", "check_funpay", "check_channel"):
        monkeypatch.setattr(selfcheck, name, fine)
    asyncio.run(selfcheck.run_once())
    assert len(owner.sent) == 1 and "нет прав" in owner.sent[0][0]
    asyncio.run(selfcheck.run_once())
    assert len(owner.sent) == 1                                    # доставлен — больше не повторяет
