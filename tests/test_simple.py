# -*- coding: utf-8 -*-
"""🟢 Простой режим: только онлайн, поднятие лотов и ответы покупателям через бота (core/simple.py)."""
import asyncio
from types import SimpleNamespace as NS

import pytest

from tests.test_ad_autopost import BUYER_ID, env  # noqa: F401
from tests.test_alerts import owner  # noqa: F401


def _simple(on=True):
    from config.settings import config_manager
    config_manager.settings.simple_mode.enabled = on


@pytest.fixture
def simple_env(env, monkeypatch):  # noqa: F811
    """Фейковые FunPay и Telegram; события идут через настоящую шину; сообщения владельцу — в box."""
    import modules.notifications as notif
    from config.settings import (AutoGreetingSettings, AutoResponseSettings, AutoReviewReplySettings,
                                 config_manager)
    box = NS(all=[])

    async def fake_all(text, markup=None, photo_url=None, effect=None):
        box.all.append((text, markup))
        return 1
    monkeypatch.setattr(notif, "_send_to_all", fake_all)
    monkeypatch.setattr(notif, "_all_recipients", lambda: [111])
    s = config_manager.settings
    # всё, что может ответить покупателю само, включено — простой режим должен выключить это без исключений
    monkeypatch.setattr(s, "auto_response", AutoResponseSettings(enabled=True))
    monkeypatch.setattr(s, "auto_greeting", AutoGreetingSettings(enabled=True))
    monkeypatch.setattr(s, "auto_review_reply", AutoReviewReplySettings(enabled=True))
    monkeypatch.setattr(s.sales_brain, "mode", "auto")
    monkeypatch.setattr(s.notification_style, "show_balance_after_order", False)
    s.notifications.new_messages = True
    from core import funpay_client
    cl = funpay_client.accounts_manager.active()
    cl.acc_cfg = NS(account_id=1, display_name=lambda: "me", enabled=True, username="me")
    monkeypatch.setattr(funpay_client.accounts_manager, "tag", lambda *a, **k: "")
    yield NS(env=env, box=box, notif=notif)
    _simple(False)


def emit(env, name, *args):  # noqa: F811
    from core.event_bus import event_bus
    env.run(event_bus.emit(name, *args))


def tg_to_owner(env):  # noqa: F811
    return [c for c in env.bot.calls if c[0] in ("send_message", "send_photo") and c[1] == 111]


def _order(oid="ADS00001", title="Реклама 1/24", chat=777):
    return NS(id=oid, chat_id=chat, buyer_username="Vasya", buyer_id=BUYER_ID, price=500, description=title,
              title=title, amount=1, currency="₽", status=NS(name="PAID"))


def _msg(text, chat=777, mid=None):
    import itertools
    _msg.ids = getattr(_msg, "ids", itertools.count(50_000))
    return NS(id=mid or next(_msg.ids), chat_id=chat, author_id=BUYER_ID, author="Vasya", chat_name="Vasya",
              text=text, image_link=None, by_bot=False, type=None)


# ─── Шина событий ───────────────────────────────────────────────────────────

def test_event_bus_lets_through_only_forwarding_and_passive_counters():
    from core import simple
    from core.event_bus import event_bus
    got = []

    async def foreign_handler(*a):          # любой модуль, в том числе новый, — в простом режиме молчит
        got.append("foreign")

    async def on_connected(*a):
        got.append("connected")
    event_bus.subscribe("new_message", foreign_handler)
    event_bus.subscribe("funpay_connected", on_connected)
    try:
        _simple(True)
        asyncio.run(event_bus.emit("new_message", NS()))
        asyncio.run(event_bus.emit("funpay_connected", NS()))
        assert got == ["connected"]
        _simple(False)
        asyncio.run(event_bus.emit("new_message", NS()))
        assert got == ["connected", "foreign"]
    finally:
        event_bus.unsubscribe("new_message", foreign_handler)
        event_bus.unsubscribe("funpay_connected", on_connected)
    import modules.notifications as n
    assert simple.allowed("new_message", n.notify_message)
    assert not simple.allowed("new_message", n.watch_disputes)
    import modules.auto_response as ar
    import modules.sales_brain as sb
    assert not simple.allowed("new_message", ar.handle_new_message)
    assert not simple.allowed("new_message", sb.on_new_message)


# ─── Покупатель пишет и платит — бот только пересылает ──────────────────────

def test_buyer_message_is_forwarded_with_reply_button_and_nothing_goes_to_buyer(simple_env):
    env = simple_env.env
    _simple(True)
    emit(env, "new_message", _msg("Здравствуйте! Сколько стоит реклама на неделю?"))
    assert env.acc.sent == []                                         # ни автоответа, ни приветствия
    owner_msgs = tg_to_owner(env)
    assert len(owner_msgs) == 1 and "Сколько стоит реклама" in owner_msgs[0][2]
    kb = owner_msgs[0][3]["reply_markup"]
    cbs = [b.callback_data for row in kb.inline_keyboard for b in row if b.callback_data]
    assert any(c.startswith("qr:reply:") for c in cbs)                # «📨 Ответить»
    assert not any(c.startswith("qr:side:") for c in cbs)             # «пусть бот отвечает» — не в простом режиме


def test_paid_ad_order_gets_a_sale_card_and_no_ad_flow(simple_env):
    env = simple_env.env
    _simple(True)
    emit(env, "order_paid", _order())
    assert env.acc.sent == []                                         # бот не просит пост у покупателя
    assert env.bot.channel_posts() == [] and env.ad.get("ADS00001") is None
    cards = [t for t, _ in simple_env.box.all if "Новая продажа" in t]
    assert len(cards) == 1 and "#ADS00001" in cards[0]                # продажа видна — обычной карточкой


def test_confirmed_order_and_review_get_no_reply(simple_env):
    env = simple_env.env
    _simple(True)
    emit(env, "order_confirmed", _order())
    emit(env, "new_review", NS(order_id="ADS00001", stars=5, text="Отлично", author="Vasya", author_id=BUYER_ID,
                               chat_id=777, reply=None, by_bot=False))
    assert env.acc.sent == []                                         # ни «спасибо», ни просьбы об отзыве, ни ответа


def test_ad_order_the_bot_was_leading_is_now_forwarded(simple_env):
    env = simple_env.env
    env.pay("ADS00002", "Реклама 1/24")                              # до простого режима бот вёл заказ сам
    sent_before = len(env.acc.sent)
    _simple(True)
    emit(env, "new_message", _msg("Вот мой пост: лучший канал про котиков"))
    assert len(env.acc.sent) == sent_before                           # бот заказ не ведёт
    assert any("лучший канал про котиков" in c[2] for c in tg_to_owner(env))   # переписка — вам


# ─── Системные сообщения ────────────────────────────────────────────────────

def test_no_system_messages_except_golden_key(owner, monkeypatch):  # noqa: F811
    from core import alerts
    from utils import error_reporter
    _simple(True)
    try:
        for case in (alerts.RESOURCES, alerts.LAYOUT, alerts.CHANNEL, alerts.DISPUTE, alerts.REFUND_LIMIT):
            assert not asyncio.run(alerts.call_owner(case, "что-то случилось", key="x"))
        assert not asyncio.run(alerts.inform("♻️ служебное"))
        asyncio.run(error_reporter.report_error(RuntimeError("boom"), context="t", important=True))
        assert owner.sent == []
        assert asyncio.run(alerts.call_owner(alerts.GOLDEN_KEY, "нужен новый golden_key"))
        assert len(owner.sent) == 1 and "golden_key" in owner.sent[0][0]
    finally:
        _simple(False)


def test_quiet_autonomy_does_not_hide_messages_in_simple_mode():
    from config.settings import config_manager
    from core import alerts
    config_manager.settings.autonomy.enabled = True
    _simple(True)
    try:
        assert not alerts.quiet()
    finally:
        _simple(False)


def test_crash_report_only_to_log(owner, monkeypatch):  # noqa: F811
    from core import app
    from utils import health
    monkeypatch.setattr(health, "pop_crash_report", lambda: "⚠️ <b>Бот перезапустился после сбоя</b>")
    _simple(True)
    try:
        for _ in range(3):
            asyncio.run(app.report_last_crash())
        assert owner.sent == []
    finally:
        _simple(False)


# ─── Что запускается ────────────────────────────────────────────────────────

def test_only_online_and_lift_start(monkeypatch):
    from core import app
    from modules.auto_lift import auto_lift
    from modules.online_keeper import online_keeper
    started = []

    def rec(name):
        async def f(*a, **k):
            started.append(name)
        return f
    monkeypatch.setattr(online_keeper, "start", rec("online"))
    monkeypatch.setattr(auto_lift, "start", rec("lift"))
    from modules import ad_autopost, lot_texts, sales_brain
    from modules.ai_assistant import ai_assistant
    monkeypatch.setattr(lot_texts.lot_texts_scheduler, "start", rec("lot_texts"))
    monkeypatch.setattr(sales_brain, "start_learning", rec("learning"))
    monkeypatch.setattr(ad_autopost, "start", rec("ads"))
    monkeypatch.setattr(ai_assistant, "start", rec("ai"))
    _simple(True)
    try:
        asyncio.run(app.start_background_modules())
        assert started == ["online", "lift"]
    finally:
        _simple(False)


def test_after_telegram_starts_only_backup_and_send_queue(monkeypatch):
    from core import actions, app, digest, selfcheck, shadow
    from utils import branding, tg_backup, updater
    started = []

    def rec(name, coro=True):
        if coro:
            async def f(*a, **k):
                started.append(name)
            return f
        return lambda *a, **k: started.append(name)
    monkeypatch.setattr(branding, "apply", rec("branding"))
    monkeypatch.setattr(tg_backup, "start", rec("backup"))
    monkeypatch.setattr(actions, "start", rec("actions", coro=False))
    for mod, name in ((digest, "digest"), (selfcheck, "selfcheck"), (shadow, "shadow"), (updater, "updater")):
        monkeypatch.setattr(mod, "start", rec(name, coro=False))
    monkeypatch.setattr(app, "scrub_audit_once", lambda: 0)
    _simple(True)

    async def go():
        await app.start_after_telegram(NS())
        await asyncio.gather(*app.app_tasks, return_exceptions=True)
        app.app_tasks.clear()
    try:
        asyncio.run(go())
        assert sorted(started) == ["actions", "backup", "branding"]
    finally:
        _simple(False)


# ─── Переключение ───────────────────────────────────────────────────────────

class Target:
    def __init__(self):
        self.out = []

    async def answer(self, text, reply_markup=None, **kw):
        self.out.append((text, reply_markup))

    async def edit_text(self, text, reply_markup=None, **kw):
        self.out.append((text, reply_markup))


@pytest.fixture
def switch(monkeypatch):
    from config.settings import config_manager
    from utils import restart
    restarts = []
    monkeypatch.setattr(restart, "restart_soon", lambda delay=1.5: restarts.append(delay))
    monkeypatch.setattr(config_manager, "save", lambda: None)
    yield restarts
    _simple(False)


def test_enter_and_leave_simple_mode_restores_previous_mode(switch):
    from bot.handlers import work_mode as h
    from config.settings import config_manager
    import modules.work_mode as wm
    s = config_manager.settings
    wm.apply(wm.AUTO)
    s.auto_response.enabled = True
    t = Target()
    asyncio.run(h._switch(t, wm.SIMPLE, edit=False))
    assert wm.current() == wm.SIMPLE and s.simple_mode.previous == wm.AUTO and not s.autonomy.enabled
    assert switch == [h.RESTART_DELAY] and "Перезапускаюсь" in t.out[-1][0]
    assert s.auto_response.enabled and s.ad_post.enabled                 # настройки модулей не тронуты
    kb = h.screen_kb()
    assert kb.inline_keyboard[0][0].callback_data == "wm:set:auto"       # «↩️ Выйти из простого → 🤖 …»
    asyncio.run(h._switch(t, wm.AUTO, edit=False))
    assert wm.current() == wm.AUTO and not s.simple_mode.enabled and len(switch) == 2


def test_enter_warns_about_ad_orders_in_progress(env, switch):  # noqa: F811
    from bot.handlers import work_mode as h
    import modules.work_mode as wm
    env.pay("ADS00003", "Реклама 1/24")
    t = Target()
    asyncio.run(h._switch(t, wm.SIMPLE, edit=False))
    text, kb = t.out[-1]
    assert "Заказы рекламы в работе (1)" in text and wm.current() != wm.SIMPLE and switch == []
    assert kb.inline_keyboard[0][0].callback_data == h.SIMPLE_YES_CB
    asyncio.run(h._enter_simple(t, edit=True, confirmed=True))
    assert wm.current() == wm.SIMPLE and switch == [h.RESTART_DELAY]


def test_env_variable_turns_it_on_and_explains_how_to_leave(switch, monkeypatch):
    from bot.handlers import work_mode as h
    import modules.work_mode as wm
    monkeypatch.setenv("SIMPLE_MODE", "1")
    assert wm.current() == wm.SIMPLE
    t = Target()
    asyncio.run(h._switch(t, wm.AUTO, edit=False))
    assert "SIMPLE_MODE" in t.out[-1][0] and switch == [] and wm.current() == wm.SIMPLE


def test_main_menu_shows_only_what_works():
    from bot import keyboards as kb
    from bot.handlers import menu
    _simple(True)
    try:
        cbs = [b.callback_data for row in kb.kb_main_menu().inline_keyboard for b in row]
        assert cbs == ["wm:menu", "auto:lift", "sys:notifs", "gk:ask", "menu:more"]
        text = menu.main_text()
        assert "🟢 Простой" in text and "📨 Ответить" in text and "Автоответы" not in text.split("\n")[2]
    finally:
        _simple(False)


def test_owner_reply_from_telegram_reaches_the_buyer(simple_env, monkeypatch):
    """«📨 Ответить» → текст уходит покупателю в чат FunPay (через тот же аккаунт)."""
    from bot.handlers import quick_reply as qr
    from core import funpay_client
    env = simple_env.env
    cl = funpay_client.accounts_manager.active()
    monkeypatch.setattr(qr, "_client_from_token", lambda tok: (tok.split("@")[0], cl))
    _simple(True)
    ok = asyncio.run(qr._send_to_funpay("777@0", "Здравствуйте! Неделя — 2000 ₽.", username="Vasya"))
    assert ok and any("Неделя — 2000 ₽" in t for _, t in env.acc.sent)
