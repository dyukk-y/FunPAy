# -*- coding: utf-8 -*-
"""Этап 5: теневой режим, отчёт с одной кнопкой «Включить», мгновенный переход на ручной режим."""
import asyncio
import json
import time
from types import SimpleNamespace as NS

from tests.test_ad_autopost import _hours, auto, env, fp_texts  # noqa: F401
from tests.test_alerts import owner  # noqa: F401


def _cfg():
    from config.settings import config_manager
    return config_manager.settings


class Target:
    """Сообщение/экран в Telegram: что бот ответил и с какими кнопками."""

    def __init__(self):
        self.out = []

    async def answer(self, text, reply_markup=None):
        self.out.append((text, reply_markup))

    async def edit_text(self, text, reply_markup=None):
        self.out.append((text, reply_markup))


def _cbs(markup):
    return [b.callback_data for row in (markup.inline_keyboard if markup else []) for b in row]


# ─── Отсчёт и отчёт ─────────────────────────────────────────────────────────

def test_shadow_period_then_one_report_with_single_enable_button(owner):  # noqa: F811
    from core import shadow
    t0 = 1_800_000_000.0
    assert shadow.ensure_started(t0) == t0 and _cfg().autonomy.shadow_started
    assert shadow.recording(t0 + 3600)
    assert "день 1 из 3" in shadow.status_line(t0 + 3600)
    assert not asyncio.run(shadow.tick(t0 + 2 * 86400)) and owner.sent == []     # срок не вышел
    assert asyncio.run(shadow.tick(t0 + 3 * 86400 + 60))
    text, kb = owner.sent[0]
    assert "Теневой режим" in text and _cbs(kb) == ["sh:on"]                      # одна кнопка
    assert kb.inline_keyboard[0][0].text == "✅ Включить"
    assert not asyncio.run(shadow.tick(t0 + 4 * 86400)) and len(owner.sent) == 1  # не повторяет
    assert "окончен" in shadow.status_line(t0 + 4 * 86400)


def test_report_undelivered_is_sent_later(owner):  # noqa: F811
    from core import shadow
    t0 = 1_800_000_000.0
    shadow.ensure_started(t0)
    owner.delivered = 0
    assert not asyncio.run(shadow.tick(t0 + 3 * 86400 + 60))
    owner.delivered = 1
    assert asyncio.run(shadow.tick(t0 + 3 * 86400 + 700)) and len(owner.sent) == 1


def test_shadow_days_zero_reports_at_once(owner, monkeypatch):  # noqa: F811
    from core import shadow
    monkeypatch.setattr(_cfg().autonomy, "shadow_days", 0)
    assert asyncio.run(shadow.tick(time.time())) and len(owner.sent) == 1


def test_broken_start_date_restarts_count():
    from core import shadow
    _cfg().autonomy.shadow_started = "вчера"
    now = 1_800_000_000.0
    assert shadow.ensure_started(now) == now
    _cfg().autonomy.shadow_started = "2099-01-01T00:00:00+00:00"          # дата из будущего — тоже испорчена
    assert shadow.ensure_started(now) == now


def test_report_tells_what_bot_would_have_done(monkeypatch):
    from core import decisions, shadow
    from core.state_db import default_db
    t0 = time.time() - 3 * 86400
    _cfg().autonomy.shadow_started = ""
    shadow.ensure_started(t0)
    db = default_db()

    def add(kind, detail, oid="A1", mode="shadow"):
        db.write([("INSERT INTO decisions (ts, order_id, kind, mode, detail) VALUES (?,?,?,?,?)",
                   (t0 + 3600, oid, kind, mode, detail))])
    add("refund:silent", "покупатель не прислал пост за 72 ч (500 ₽)", "A1")
    add("refund:cancel", "покупатель попросил отменить (1500 ₽)", "A2")        # выше лимита 1000 ₽
    add("moderation:reject", "rules: реклама наркотиков запрещена", "A3")
    add("ai_answer", "чат 5 (x): «когда?» → «Сразу после оплаты»", None)
    add("ai_answer", "чат 6 (y): «скидка?» → передал бы вам", None)
    add("refund:owner", "владелец нажал «Вернуть»", "A4", mode=decisions.AUTO)  # не теневое — не считаем
    text = shadow.report_text()
    assert "Вернул бы деньги: <b>2</b> раз на 2 000 ₽" in text
    assert "покупатель молчал — 1" in text and "покупатель отменил — 1" in text
    assert "спросил бы вас (выше лимита): 1" in text
    assert "отказал бы в публикации: 1" in text
    assert "Ответил бы покупателям по данным лота: 1, передал бы вам: 1" in text
    assert "Нет ключа ИИ" in text                                             # ключа нет — предупреждение
    assert "/manual" in text


def test_report_without_decisions_is_reassuring():
    from core import shadow
    assert "Решений без вас пока не понадобилось бы" in shadow.report_text()


# ─── «Включить» и режимы ────────────────────────────────────────────────────

def test_enable_turns_on_autonomous_mode():
    import modules.work_mode as wm
    from core import decisions, shadow
    wm.apply(wm.MANUAL)
    text = shadow.enable()
    s = _cfg()
    assert wm.current() == wm.AUTONOMY
    assert s.autonomy.enabled and s.ad_post.enabled and s.sales_brain.mode == "auto"
    assert "Автономия включена" in text and "/manual" in text and "Нет ключа ИИ" in text
    assert any(d["kind"] == "mode:autonomy" for d in decisions.recent(20))


def test_three_modes_and_mixed():
    import modules.work_mode as wm
    s = _cfg()
    wm.apply(wm.AUTONOMY)
    assert wm.current() == wm.AUTONOMY and s.autonomy.enabled
    wm.apply(wm.AUTO)
    assert wm.current() == wm.AUTO and not s.autonomy.enabled and s.ad_post.enabled
    wm.apply(wm.MANUAL)
    assert wm.current() == wm.MANUAL and not s.autonomy.enabled and not s.ad_post.enabled
    s.autonomy.enabled = True                     # руками включили автономию при ручном — это не «ручной»
    assert wm.current() == wm.MIXED


def test_manual_stops_autonomy_at_once_and_holds_queued_refunds(auto, owner):  # noqa: F811
    import modules.work_mode as wm
    from core import actions, refunds
    env = auto
    env.acc.refund_fails = 100                                  # FunPay не принимает возврат
    env.pay("HOLD0001", "Пост 24ч")
    env.buyer("отменить заказ")
    assert refunds.status("HOLD0001") == actions.PENDING      # возврат решён ботом и ждёт в очереди
    res = wm.apply(wm.MANUAL)
    assert not _cfg().autonomy.enabled and "остановлены" in res
    assert refunds.status("HOLD0001") is None                   # из очереди снят
    env.acc.refund_fails = 0
    _hours(env, 2, step=60)
    assert env.acc.refunds == []                                # без владельца денег не трогаем
    assert asyncio.run(refunds.ask_held()) == 1
    text, kb = owner.sent[-1]
    assert "HOLD0001" in text and "выключили автономию" in text
    assert _cbs(kb)[:2] == ["rf:do:HOLD0001", "rf:no:HOLD0001"]
    assert "wm:stop" not in _cbs(kb)                            # автономия уже выключена
    assert asyncio.run(refunds.ask_held()) == 0                 # второй раз не спрашивает
    assert asyncio.run(refunds.owner_approved("HOLD0001")) == refunds.DONE    # владелец нажал «Вернуть»
    assert env.acc.refunds == ["HOLD0001"]


def test_owner_approved_refund_is_not_held(auto, owner):  # noqa: F811
    import modules.work_mode as wm
    from core import actions, refunds
    env = auto
    env.acc.refund_fails = 100
    _cfg().autonomy.refund_max_order_rub = 100                 # 500 ₽ — выше лимита: спросит владельца
    env.pay("APRV0001", "Пост 24ч")
    env.buyer("отменить заказ")
    assert asyncio.run(refunds.owner_approved("APRV0001")) == refunds.QUEUED  # одобрил, FunPay пока не отвечает
    wm.apply(wm.MANUAL)
    assert refunds.status("APRV0001") == actions.PENDING      # решение владельца — не отменяем
    env.acc.refund_fails = 0
    _hours(env, 2, step=60)
    assert env.acc.refunds == ["APRV0001"]


def test_manual_command_with_orders_in_work(auto):  # noqa: F811
    from bot.handlers import work_mode as h
    import modules.work_mode as wm
    env = auto
    _cfg().sales_brain.mode = "auto"                            # автономный режим целиком
    env.pay("INWK0001", "Пост 24ч")
    env.buyer("Текст поста про путешествия")
    t = Target()
    env.run(h.go_manual(t, edit=False))
    assert wm.current() == wm.MANUAL and not _cfg().autonomy.enabled   # выключено до ответа на вопрос
    text, kb = t.out[-1]
    assert "Ручной режим включён" in text and "INWK0001" in text
    assert _cbs(kb) == ["wm:man:manual", "wm:man:finish", "wm:set:autonomy"]
    env.buyer("готово"); env.buyer("да")                       # не ответили — бот доводит начатое
    assert len(env.bot.channel_posts()) == 1


def test_manual_hand_over_after_instant_switch(auto, monkeypatch):  # noqa: F811
    from bot.handlers import work_mode as h
    env = auto
    env.pay("INWK0002", "Пост 24ч")
    env.buyer("Текст поста")
    env.run(h.go_manual(Target(), edit=False))
    cb = NS(data="wm:man:manual", from_user=NS(id=1), message=Target(), answered=[])

    async def ans(text="", show_alert=False):
        cb.answered.append(text)
    cb.answer = ans
    monkeypatch.setattr(h, "is_admin", lambda uid: True)
    env.run(h.wm_manual_inflight(cb))
    assert env.ad.get("INWK0002")["post"]["stage"] == "manual"
    env.buyer("готово"); env.buyer("да")
    assert env.bot.channel_posts() == []


def test_mode_screen_lists_modes_and_shadow_line():
    from bot.handlers import work_mode as h
    from core import shadow
    shadow.ensure_started()
    text = h.screen_text()
    for name in ("🚀 Автономный", "🤖 Автоматический", "✋ Ручной", "🟢 Простой"):
        assert name in text
    assert "Теневой режим: день 1" in text
    assert _cbs(h.screen_kb()) == ["wm:set:autonomy", "wm:set:auto", "wm:set:manual", "wm:set:simple", "menu:main"]


def test_autonomy_before_shadow_end_asks_once(owner):  # noqa: F811
    from bot.handlers import work_mode as h
    import modules.work_mode as wm
    from core import shadow
    shadow.ensure_started()
    t = Target()
    asyncio.run(h._switch(t, wm.AUTONOMY, edit=False))
    assert wm.current() != wm.AUTONOMY                          # сначала подтверждение
    assert "Теневой режим ещё идёт" in t.out[-1][0] and _cbs(t.out[-1][1]) == ["sh:on"]


# ─── Кнопка «✋ Ручной режим» под вызовами и сводкой ─────────────────────────

def test_stop_button_only_while_autonomy(owner):  # noqa: F811
    from core import alerts, digest
    _cfg().autonomy.enabled = True
    asyncio.run(alerts.call_owner(alerts.CHANNEL, "нет прав", key="x"))
    assert _cbs(owner.sent[-1][1])[-1] == "wm:stop"
    asyncio.run(digest.send())
    assert _cbs(owner.sent[-1][1]) == ["wm:stop"]
    _cfg().autonomy.enabled = False
    asyncio.run(alerts.call_owner(alerts.LAYOUT, "страница", key="y"))
    assert "wm:stop" not in _cbs(owner.sent[-1][1])
    asyncio.run(digest.send())
    assert owner.sent[-1][1] is None


def test_digest_shows_shadow_progress(owner):  # noqa: F811
    from core import digest, shadow
    shadow.ensure_started()
    asyncio.run(digest.send())
    assert "Теневой режим: день 1 из 3" in owner.sent[-1][0]


# ─── Ответ ИИ в теневом режиме ──────────────────────────────────────────────

def test_ai_answer_in_shadow_is_recorded_not_sent(monkeypatch, tmp_path):
    from core import decisions, moderation, shadow
    from modules import ai_assistant as ai
    s = _cfg()
    monkeypatch.setattr(s.ai, "api_key", "test-key")
    monkeypatch.setattr(s.ai, "enabled", False)
    shadow.ensure_started()
    assert ai._shadow() and ai._active() and not ai._autonomy()
    monkeypatch.setattr(ai, "PENDING_PATH", tmp_path / "ai_pending.json")
    (tmp_path / "ai_pending.json").write_text(json.dumps({"555": {
        "ts": time.time() - 20 * 60, "username": "buyer", "text": "Когда выйдет пост?", "ai_replied": False, "acc": 0}}))
    monkeypatch.setattr(ai, "chat_facts", lambda chat_id: ["Лот: пост на 24 часа, выходит сразу после «да»"])

    async def fake_ai(system, user):
        return '{"intent": "answer", "text": "Пост выходит сразу после вашего «да»."}'
    monkeypatch.setattr(moderation, "_ask_ai", fake_ai)

    def no_send(*a, **k):
        raise AssertionError("в теневом режиме ИИ ничего не отправляет")
    monkeypatch.setattr(ai.accounts_manager, "get", no_send)
    monkeypatch.setattr(ai.accounts_manager, "active", no_send)
    asyncio.run(ai.ai_assistant._tick())
    d = [x for x in decisions.recent(10) if x["kind"] == "ai_answer"]
    assert d and d[0]["mode"] == decisions.SHADOW and "сразу после вашего «да»" in d[0]["detail"]
    assert json.loads((tmp_path / "ai_pending.json").read_text())["555"]["ai_replied"]
    asyncio.run(ai.ai_assistant._tick())                       # по тому же сообщению ИИ больше не спрашивает
    assert len([x for x in decisions.recent(10) if x["kind"] == "ai_answer"]) == 1


def test_new_message_handler_is_track_message():
    """Ошибка этапа 3: подписка на новые сообщения висела на _autonomy, ИИ-помощник не видел сообщений."""
    from core.event_bus import Event, event_bus
    from modules import ai_assistant as ai
    handlers = event_bus._handlers.get(Event.NEW_MESSAGE, [])
    assert ai.track_message in handlers and ai._autonomy not in handlers
