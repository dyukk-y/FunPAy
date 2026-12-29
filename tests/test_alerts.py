# -*- coding: utf-8 -*-
"""Раздел 6 и 4.8: вызов владельца в шести случаях, тихий режим, сводка, предохранитель, самопроверка."""
import asyncio
import time
from types import SimpleNamespace as NS

import pytest

from tests.test_ad_autopost import env  # noqa: F401  — фикстура с фейковыми FunPay и Telegram


@pytest.fixture
def owner(monkeypatch):
    """Сообщения владельцу: что ушло (текст, кнопки); delivered=0 — Telegram недоступен."""
    import modules.notifications as notif
    box = NS(sent=[], delivered=1)

    async def fake_all(text, markup=None, photo_url=None):
        if box.delivered:
            box.sent.append((text, markup))
        return box.delivered
    monkeypatch.setattr(notif, "_send_to_all", fake_all)
    return box


def autonomy(on=True):
    from config.settings import config_manager
    config_manager.settings.autonomy.enabled = on


def digest_notes(kind=None):
    from core import decisions
    return [d for d in decisions.recent(200) if d["kind"].startswith("digest_" + (kind or ""))]


# ─── Предохранитель ─────────────────────────────────────────────────────────

def test_breaker_opens_doubles_and_closes(monkeypatch):
    from core import breaker
    monkeypatch.setattr(breaker, "THRESHOLD", 3)
    b = breaker.Breaker("x")
    clock = [1000.0]
    monkeypatch.setattr(breaker.time, "time", lambda: clock[0])
    for _ in range(2):
        b.fail("err")
    assert b.allow()
    b.fail("err")
    assert not b.allow() and 29 <= b.remaining() <= 30
    clock[0] += 31
    assert b.allow()
    for _ in range(3):
        b.fail("err")
    assert 59 <= b.remaining() <= 60                    # вторая пауза вдвое длиннее
    for _ in range(20):
        clock[0] += 10_000
        for _ in range(3):
            b.fail("err")
    assert b.remaining() <= breaker.MAX_PAUSE          # не больше 10 минут
    b.ok()
    assert b.trips == 0 and b.fails == 0


def test_actions_wait_while_funpay_breaker_open(monkeypatch):
    from core import actions, breaker
    monkeypatch.setattr(breaker, "THRESHOLD", 2)
    calls = []

    async def failing(pl):
        calls.append(pl)
        raise ConnectionError("FunPay недоступен")
    actions.register("fp_test", failing)

    async def go():
        await actions.run("fp_test", "O1:t", {"n": 1}, order_id="O1")
        row = actions.get("O1:t")
        actions._set("O1:t", next_at=0)
        await actions._execute(actions.get("O1:t"))
        assert not breaker.allow(breaker.FUNPAY)       # две ошибки подряд — пауза
        n = len(calls)
        actions._set("O1:t", next_at=0)
        assert await actions._execute(actions.get("O1:t")) is False
        assert len(calls) == n                          # в паузе FunPay не дёргаем
        assert actions.get("O1:t")["next_at"] > time.time() + 20
        return row
    asyncio.run(go())


def test_ai_breaker_skips_calls_when_open(monkeypatch):
    from core import breaker
    from modules import ai_assistant
    monkeypatch.setattr(breaker, "THRESHOLD", 2)
    hits = []

    async def raw(api_key, model, system, user):
        hits.append(1)
        return None
    guarded = ai_assistant._ai_guard(raw)

    async def go():
        for _ in range(4):
            await guarded("k", "m", "s", "u")
    asyncio.run(go())
    assert len(hits) == 2 and not breaker.allow(breaker.AI)


def test_send_with_photo_reports_delivery_and_feeds_breaker(monkeypatch):
    import modules.notifications as notif
    from core import breaker
    monkeypatch.setattr(breaker, "THRESHOLD", 2)

    class Bot:
        ok = True

        async def send_message(self, uid, text, **kw):
            if not self.ok:
                raise TimeoutError("сеть")

        send_photo = send_message
    bot = Bot()
    monkeypatch.setattr(notif, "_bot_ref", bot)
    monkeypatch.setattr(notif, "_all_recipients", lambda: [111, 222])
    assert asyncio.run(notif._send_to_all("привет")) == 2
    bot.ok = False
    assert asyncio.run(notif._send_to_all("привет")) == 0
    assert not breaker.allow(breaker.TELEGRAM)


# ─── Вызов владельца: одно сообщение, не чаще раза в 6 часов ────────────────

def test_call_owner_once_per_6h_and_resolve(owner, monkeypatch):
    from core import alerts
    clock = [1_000_000.0]
    monkeypatch.setattr(alerts.time, "time", lambda: clock[0])

    async def go():
        assert await alerts.call_owner(alerts.LAYOUT, "страница сломалась")
        assert not await alerts.call_owner(alerts.LAYOUT, "страница сломалась")
        clock[0] += 5 * 3600
        assert not await alerts.call_owner(alerts.LAYOUT, "страница сломалась")
        clock[0] += 3600 + 1
        assert await alerts.call_owner(alerts.LAYOUT, "страница сломалась")
        assert alerts.is_active(alerts.LAYOUT)
        assert await alerts.resolve(alerts.LAYOUT, why="починилось")
        assert not alerts.is_active(alerts.LAYOUT)
    asyncio.run(go())
    assert len(owner.sent) == 2
    assert owner.sent[0][0].startswith("🔔 <b>Нужно ваше решение</b>")
    assert owner.sent[0][1] is not None                        # всегда с кнопкой решения
    assert any("решено" in d["detail"] for d in digest_notes("alert_resolved"))


def test_call_owner_undelivered_is_retried(owner):
    from core import alerts
    owner.delivered = 0

    async def go():
        assert not await alerts.call_owner(alerts.RESOURCES, "мало места", key="disk")
        assert alerts.active()["resources:disk"]["undelivered"]
        owner.delivered = 1
        assert await alerts.retry_undelivered() == 1
        assert "undelivered" not in alerts.active()["resources:disk"]
        assert await alerts.retry_undelivered() == 0
    asyncio.run(go())
    assert len(owner.sent) == 1


def test_unknown_case_rejected():
    from core import alerts
    with pytest.raises(ValueError):
        asyncio.run(alerts.call_owner("что-то", "x"))


def test_inform_goes_to_digest_in_quiet_mode(owner):
    from core import alerts
    asyncio.run(alerts.inform("обычное событие", kind="backup"))
    assert len(owner.sent) == 1                                # автономия выключена — как раньше
    autonomy(True)
    asyncio.run(alerts.inform("обычное событие 2", kind="backup"))
    assert len(owner.sent) == 1
    assert [d["detail"] for d in digest_notes("backup")] == ["обычное событие 2"]
    asyncio.run(alerts.inform("карточка проверки", force=True))
    assert len(owner.sent) == 2


def test_quiet_mode_silences_routine_notifications(owner, monkeypatch):
    import modules.notifications as notif
    from config.settings import config_manager
    monkeypatch.setattr(config_manager.settings.notifications, "new_orders", True)
    order = NS(id="ABCD1234", description="Товар", price=100, buyer_username="Vasya", buyer_id=5)
    monkeypatch.setattr(notif, "_is_ad_order", lambda o: False, raising=False)
    sent = []

    async def fake_photo(uid, text, photo, markup=None):
        sent.append(text)
        return True
    monkeypatch.setattr(notif, "_send_with_photo", fake_photo)
    monkeypatch.setattr(notif, "_all_recipients", lambda: [111])
    autonomy(True)
    asyncio.run(notif.notify_new_order(order))
    assert sent == [] and owner.sent == []


# ─── Случай 1: golden_key ───────────────────────────────────────────────────

def test_golden_key_alert_once_and_resolved_on_connect(owner):
    from bot.handlers import golden_key
    from core import alerts

    async def go():
        await golden_key.notify_funpay_down("FunPay не принимает golden_key")
        await golden_key.notify_funpay_down("FunPay не принимает golden_key")
        await golden_key.notify_funpay_down("ConnectionError: timeout")   # сеть — не к владельцу
        assert alerts.is_active(alerts.GOLDEN_KEY)
        alerts._installed = False
        alerts.install()
        from core.event_bus import event_bus
        await event_bus.emit("funpay_connected", None)
        assert not alerts.is_active(alerts.GOLDEN_KEY)
    asyncio.run(go())
    assert len(owner.sent) == 1 and "golden_key" in owner.sent[0][0]
    assert owner.sent[0][1].inline_keyboard[0][0].callback_data == "gk:ask"


# ─── Случай 3: возврат больше лимита ────────────────────────────────────────

def test_refund_over_limit_calls_owner_with_buttons(owner):
    from core import alerts, refunds
    autonomy(True)

    async def go():
        return await refunds.refund("BIG00001", 0, 5000, "покупатель молчит", "silent_buyer")
    assert asyncio.run(go()) == refunds.OWNER
    assert len(owner.sent) == 1 and "BIG00001" in owner.sent[0][0]
    cbs = [b.callback_data for b in owner.sent[0][1].inline_keyboard[0]]
    assert cbs == ["rf:do:BIG00001", "rf:no:BIG00001"]
    assert alerts.is_active(alerts.REFUND_LIMIT, "BIG00001")


# ─── Случай 2: спор / модератор ─────────────────────────────────────────────

def test_dispute_detection_by_badge_not_nickname(monkeypatch):
    import modules.notifications as notif
    sysmsg = NS(text="Заказ #ABCD1234 открыт повторно.", author_id=0, author="", chat_id=1)
    assert "повторно" in notif.dispute_reason(sysmsg)
    assert notif.dispute_reason(NS(text="Здравствуйте", author_id=9, author="Модерация", chat_id=1,
                                   is_moderation=True)) == "в чате пишет модератор FunPay"
    assert notif.dispute_reason(NS(text="привет", author_id=9, author="Kadmin", chat_id=1)) is None
    assert notif.dispute_reason(NS(text="Покупатель X оплатил заказ #ABCD1234. Лот.", author_id=0,
                                   author="", chat_id=1)) is None
    assert "ограничен" in notif.dispute_reason(NS(text="Ваш аккаунт ограничен до выяснения.", author_id=0,
                                                  author="", chat_id=1))


def test_dispute_holds_chat_orders_and_refunds_until_owner(env, owner):  # noqa: F811
    import modules.notifications as notif
    from core import alerts, refunds
    autonomy(True)
    env.pay("ORD00001", "Реклама 1/24")
    env.buyer("Пост про котиков")
    assert env.ad.get("ORD00001")["post"]["stage"] == "collect"
    msg = NS(text="Здравствуйте, это арбитраж. Опишите проблему.", author_id=77, author="Арбитраж",
             chat_id=777, chat_name="Vasya", is_arbitration=True)
    env.run(notif.watch_disputes(msg))
    assert len(owner.sent) == 1 and "арбитраж" in owner.sent[0][0]
    assert owner.sent[0][1].inline_keyboard[0][0].url.endswith("node=777")
    p = env.ad.get("ORD00001")["post"]
    assert p["stage"] == "paused" and p["handoff"] == "dispute"
    assert asyncio.run(refunds.refund("ORD00001", 0, 500, "тест", "cancel")) == refunds.OWNER
    assert refunds.status("ORD00001") is None                   # возврат не сделан
    env.run(notif.watch_disputes(msg))
    assert len(owner.sent) == 1                                 # повтор — не раньше чем через 6 ч
    env.run(alerts.resolve(alerts.DISPUTE, "777", "владелец разобрался"))
    assert env.ad.get("ORD00001")["post"]["stage"] == "collect"
    assert "Продолжаем работу" in env.acc.sent[-1][1]


# ─── Случай 4: права в канале ───────────────────────────────────────────────

def test_channel_rights_lost_pauses_lots_warns_buyers_and_recovers(env, owner, monkeypatch):  # noqa: F811
    from core import alerts
    autonomy(True)
    paused, resumed = [], []

    async def fake_pause(case, lot_ids=None):
        paused.append(case)
        alerts._kv_set(f"alert_lots:{case}", [{"lot": 5, "acc": 0}])
        return [5]

    async def fake_resume(case):
        resumed.append(case)
        alerts._kv_set(f"alert_lots:{case}", [])
        return [5]
    monkeypatch.setattr(alerts, "pause_lots", fake_pause)
    monkeypatch.setattr(alerts, "resume_lots", fake_resume)
    env.pay("ORD00001", "Реклама 1/24")
    env.buyer("Пост номер один")
    env.buyer("готово")
    env.bot.admin = False
    env.buyer("да")                                    # публикация не вышла: прав нет
    env.run(env.ap.channel_status(force=True))
    assert paused == [alerts.CHANNEL] and alerts.is_active(alerts.CHANNEL)
    assert sum("нет прав в канале" in t or "Бот не может публиковать" in t for t, _ in owner.sent) == 1
    told = [t for _, t in env.acc.sent if "задерживается" in t]
    assert len(told) == 1
    env.run(env.ap.channel_status(force=True))         # повторная проверка — без новых сообщений
    assert len([t for _, t in env.acc.sent if "задерживается" in t]) == 1
    env.bot.admin = True
    env.run(env.ap.channel_status(force=True))
    assert resumed == [alerts.CHANNEL] and not alerts.is_active(alerts.CHANNEL)


def test_channel_network_error_does_not_call_owner(env, owner):  # noqa: F811
    autonomy(True)

    async def boom(*a, **k):
        raise TimeoutError("нет сети")
    env.bot.get_chat_member = boom
    ok, _ = asyncio.run(env.ap.channel_status(force=True))
    env.run(asyncio.sleep(0))
    assert not ok and owner.sent == []


# ─── Вопросы без ответа → сводка ────────────────────────────────────────────

def test_unanswered_question_goes_to_digest():
    import modules.notifications as notif
    from core.funpay_client import note_reply
    notif._unanswered_noted.clear()
    assert asyncio.run(notif._note_if_unanswered(501, "Петя", "А скидка есть?", wait=0))
    assert not asyncio.run(notif._note_if_unanswered(501, "Петя", "А скидка есть?", wait=0))   # раз в 3 ч

    async def answered():
        t = asyncio.create_task(notif._note_if_unanswered(502, "Оля", "Когда?", wait=0.05))
        await asyncio.sleep(0.01)
        note_reply(502)
        return await t
    assert not asyncio.run(answered())
    assert [d["detail"] for d in digest_notes("question")] == ["«Петя»: А скидка есть?"]


# ─── Ежедневная сводка ──────────────────────────────────────────────────────

def test_digest_counts_and_share_without_human():
    from core import decisions, digest
    now = time.time()
    for i in range(10):
        digest.record("order_new", f"ORD0000{i}", {"rub": 500})
    digest.record("order_new", "ORD00000", {"rub": 500})               # дубль не считается
    digest.record("order_refunded", "ORD00001", {"rub": 500})
    decisions.log("ORD00002", "owner_touch", "владелец нажал кнопку")
    decisions.log(None, "digest_question", "«Петя»: А скидка есть?")
    decisions.log("ORD00003", "refund:silent", "молчит", mode="shadow")
    d = digest.collect(now - 60, time.time() + 1)
    assert d["orders"] == 10 and d["revenue"] == 5000 and d["refunds"] == 1
    assert d["with_human"] == 1 and abs(d["no_human_share"] - 0.9) < 1e-9
    text = digest.render(d)
    assert "Заказов: <b>10</b> на <b>5 000 ₽</b>" in text and "Без вашего участия: <b>90%</b>" in text
    assert "▰▰▰▰▰▰▰▰▰▱" in text and "<blockquote" in text                     # полоска и сворачиваемые списки
    assert "Вопросы без ответа" in text and "А скидка есть?" in text
    assert "Теневой режим: решений записано 1" in text and "⚙️ Система" in text


def test_digest_schedule_once_a_day(owner, monkeypatch):
    from config.settings import config_manager
    from core import digest
    monkeypatch.setattr(config_manager.settings.autonomy, "digest_at", "10:00")
    base = digest.last_due(time.time()) + 3600                    # через час после срока
    assert not asyncio.run(digest.tick(base))                      # первый запуск — только отсчёт
    assert not asyncio.run(digest.tick(base + 600))
    assert asyncio.run(digest.tick(base + 86400))                  # следующий день — сводка
    assert not asyncio.run(digest.tick(base + 86400 + 60))         # не дважды
    assert len(owner.sent) == 1 and owner.sent[0][0].startswith("📰")
    owner.delivered = 0
    assert not asyncio.run(digest.tick(base + 2 * 86400))          # не доставлена — повторит
    owner.delivered = 1
    assert asyncio.run(digest.tick(base + 2 * 86400 + 60))


def test_digest_bad_time_falls_back(monkeypatch):
    from config.settings import config_manager
    from core import digest
    monkeypatch.setattr(config_manager.settings.autonomy, "digest_at", "25:99")
    assert digest._at() == (10, 0)


def test_ad_card_not_sent_in_quiet_mode(env):  # noqa: F811
    autonomy(True)
    env.pay("ORD00001", "Реклама 1/24")
    assert not any(c[0] == "send_message" and c[1] == 111 for c in env.bot.calls if isinstance(c, tuple))


# ─── Случай 6: ресурсы ──────────────────────────────────────────────────────

def test_low_disk_calls_owner_after_two_checks(owner, monkeypatch):
    from core import selfcheck
    from utils import health
    monkeypatch.setattr(health, "rss_mb", lambda: 120.0)
    monkeypatch.setattr(health, "container_memory", lambda: (200.0, 512.0))
    monkeypatch.setattr(selfcheck.shutil, "disk_usage", lambda p: NS(total=1, used=1, free=5 * 1024 * 1024))
    selfcheck._res_strikes = 0
    ok, text = asyncio.run(selfcheck.check_resources())
    assert not ok and owner.sent == []
    ok, text = asyncio.run(selfcheck.check_resources())
    assert not ok and "5 МБ" in owner.sent[0][0]
    monkeypatch.setattr(selfcheck.shutil, "disk_usage", lambda p: NS(total=1, used=1, free=500 * 1024 * 1024))
    from core import alerts
    assert asyncio.run(selfcheck.check_resources())[0] and not alerts.is_active(alerts.RESOURCES, "disk")


def test_repeated_crashes_call_owner(owner, monkeypatch):
    from core import app
    from utils import health
    monkeypatch.setattr(health, "pop_crash_report", lambda: "⚠️ <b>Бот был остановлен аварийно</b>")
    autonomy(True)
    asyncio.run(app.report_last_crash())
    asyncio.run(app.report_last_crash())
    assert owner.sent == []                                        # в сводку
    asyncio.run(app.report_last_crash())
    assert len(owner.sent) == 1 and "аварийных" in owner.sent[0][0]


def test_memory_problem_detected(monkeypatch):
    from core import selfcheck
    from utils import health
    monkeypatch.setattr(health, "rss_mb", lambda: 178.0)
    assert "178 МБ" in selfcheck.resources_problem()
    monkeypatch.setattr(health, "rss_mb", lambda: 120.0)
    monkeypatch.setattr(health, "container_memory", lambda: (500.0, 512.0))
    assert "500 из 512" in selfcheck.resources_problem()
