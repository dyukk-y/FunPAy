# -*- coding: utf-8 -*-
"""
Бот не путает, где вы ПОКУПАЕТЕ (пишете продавцу, платите, оставляете отзыв ему),
а где ПРОДАЁТЕ (покупатель пишет вам, платит, оставляет отзыв вам).

Сообщения идут через настоящий FunPayClient._process_new_message и настоящую шину событий
со всеми модулями сразу — как в работе.
"""
import asyncio
import itertools
import sys
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

ME, MY_NAME = 100, "Yasha"
SELLER_ID, BUYER_ID = 200, 300
SHOP_CHAT, BUY_CHAT = 9001, 9002           # чат с покупателем / чат с продавцом, у которого покупаю я

MY_PAID = (f"Покупатель {MY_NAME} оплатил заказ #BUY00001. Steam, Ключ игры. {MY_NAME}, не забудьте потом "
           "нажать кнопку «Подтвердить выполнение заказа».")
MY_REVIEW = f"Покупатель {MY_NAME} написал отзыв к заказу #BUY00001."
BUYER_PAID = ("Покупатель Vasya оплатил заказ #SALE0001. Telegram, Реклама. Vasya, не забудьте потом "
              "нажать кнопку «Подтвердить выполнение заказа».")
BUYER_REVIEW = "Покупатель Vasya написал отзыв к заказу #SALE0001."


class Acc:
    id = ME
    username = MY_NAME

    def __init__(self):
        self.sent, self.reviews, self.hist_calls, self.order_calls = [], [], 0, 0
        self.histories = {}
        self.orders = {
            "BUY00001": NS(id="BUY00001", seller_id=SELLER_ID, buyer_id=ME, buyer_username=MY_NAME,
                           status=NS(name="PAID"), review=NS(stars=5, text="Отличный продавец", reply="",
                                                            reply_by_bot=False), sum=100, short_description="Ключ"),
            "SALE0001": NS(id="SALE0001", seller_id=ME, buyer_id=BUYER_ID, buyer_username="Vasya",
                           status=NS(name="CLOSED"), review=NS(stars=5, text="Всё <супер>", reply="",
                                                              reply_by_bot=False), sum=500, short_description="Пост"),
        }

    def send_message(self, chat_id, text, update_last_saved_message=False, **kw):
        self.sent.append((chat_id, text))

    def send_review(self, order_id, text, rating=5):
        self.reviews.append((order_id, text))

    def get_order(self, order_id):
        self.order_calls += 1
        return self.orders[order_id]

    def get_chat_history(self, chat_id, interlocutor_username=None):
        self.hist_calls += 1
        return list(self.histories.get(int(chat_id), []))

    def get_chat_by_name(self, name, make_request=False):
        return None


class Bot:
    def __init__(self):
        self.calls = []

    async def send_message(self, chat_id, text, **kw):
        self.calls.append((chat_id, text, kw.get("reply_markup")))
        return NS(message_id=len(self.calls))

    async def send_photo(self, chat_id, photo, caption=None, **kw):
        self.calls.append((chat_id, caption, kw.get("reply_markup")))
        return NS(message_id=len(self.calls))

    def texts(self):
        return [t for _, t, _ in self.calls]


_ids = itertools.count(50_000)


def msg(text, author_id, chat, author=None, mid=None, by_bot=False):
    from FunPayAPI.common.enums import MessageTypes
    from utils.fp_system import message_type_name
    name = {BUY_CHAT: "Seller", SHOP_CHAT: "Vasya"}.get(chat, "X")
    mtype = MessageTypes[message_type_name(text)] if author_id == 0 else MessageTypes.NON_SYSTEM
    return NS(id=mid or next(_ids), chat_id=chat, chat_name=name, author=author or ("FunPay" if author_id == 0 else name),
              author_id=author_id, text=text, image_link=None, by_bot=by_bot, type=mtype, badge=None,
              is_employee=False, is_autoreply=False)


@pytest.fixture
def world(tmp_path, monkeypatch):
    import modules.notifications as notif
    import modules.order_reactions  # noqa: F401
    import modules.auto_response  # noqa: F401
    import modules.auto_greeting as greet
    import modules.ai_assistant as ai
    import modules.sales_brain as sb
    import modules.analytics  # noqa: F401
    import modules.auto_review_reply  # noqa: F401
    import modules.ad_autopost  # noqa: F401
    from config.settings import (AISettings, AutoGreetingSettings, AutoResponseSettings, AutoReviewReplySettings,
                                 SalesBrainSettings, config_manager)
    from core import deal_side, funpay_client

    monkeypatch.setattr(config_manager, "save", lambda: None)
    s = config_manager.settings
    monkeypatch.setattr(s, "auto_response", AutoResponseSettings(enabled=True, templates={"есть": "ШАБЛОН"}))
    monkeypatch.setattr(s, "auto_greeting", AutoGreetingSettings(enabled=True, text="ПРИВЕТСТВИЕ"))
    monkeypatch.setattr(s, "auto_review_reply", AutoReviewReplySettings(enabled=True, reply_5="Спасибо, $username!"))
    monkeypatch.setattr(s, "ai", AISettings(enabled=True, api_key="k"))
    monkeypatch.setattr(s, "sales_brain", SalesBrainSettings(mode="auto"))
    monkeypatch.setattr(s.notifications, "new_messages", True)
    monkeypatch.setattr(s.notifications, "new_reviews", True)
    monkeypatch.setattr(s.telegram, "admin_ids", [111])
    monkeypatch.setattr(s.telegram, "manager_ids", [])
    monkeypatch.setattr(greet, "GREETED_PATH", tmp_path / "greeted.json")
    monkeypatch.setattr(ai, "PENDING_PATH", tmp_path / "ai.json")
    monkeypatch.setattr(sb, "DB_PATH", tmp_path / "sb.db")
    sb.reset_connection()
    deal_side._hist_cache.clear()
    deal_side._verified.clear()
    deal_side._reviews.clear()

    acc = Acc()
    cl = funpay_client.FunPayClient()
    cl.account = acc
    cl.acc_cfg = NS(account_id=ME, username=MY_NAME, display_name=lambda: MY_NAME, enabled=True)
    am = funpay_client.accounts_manager
    monkeypatch.setattr(am, "client_for", lambda *_a: cl)
    monkeypatch.setattr(am, "get", lambda *_a: cl)
    monkeypatch.setattr(am, "active", lambda: cl)
    monkeypatch.setattr(am, "all", lambda: [cl])
    monkeypatch.setattr(am, "connected_clients", lambda: [cl])
    bot = Bot()
    monkeypatch.setattr(notif, "_bot_ref", bot)
    reacted = []

    async def fake_react(client, message, text, buyer):
        reacted.append((message.chat_id, text))
    monkeypatch.setattr(sb, "_react", fake_react)

    def feed(*messages):
        async def run():
            for m in messages:
                await cl._process_new_message(m)
            await asyncio.sleep(0)
            pend = [t for t in list(sb._tasks) if not t.done()]
            if pend:
                await asyncio.gather(*pend, return_exceptions=True)
        asyncio.run(run())

    w = NS(acc=acc, cl=cl, bot=bot, feed=feed, reacted=reacted, ai=ai, sb=sb, deal_side=deal_side)
    yield w
    sb.reset_connection()


def _pending(ai):
    return ai._load_pending()


# ──────────────────────────────────────────────────────────────────────────────
# Разбор системных сообщений
# ──────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("text,side", [
    (MY_PAID, "purchase"),
    (BUYER_PAID, "sale"),
    (MY_REVIEW, "purchase"),
    (BUYER_REVIEW, "sale"),
    (f"Покупатель {MY_NAME} подтвердил успешное выполнение заказа #BUY00001 и отправил деньги продавцу Seller.",
     "purchase"),
    (f"Продавец Seller вернул деньги покупателю {MY_NAME} по заказу #BUY00001.", "purchase"),
    (f"Продавец {MY_NAME} вернул деньги покупателю Vasya по заказу #SALE0001.", "sale"),
    (f"Продавец Seller ответил на отзыв к заказу #BUY00001.", "purchase"),
    (f"Продавец {MY_NAME} ответил на отзыв к заказу #SALE0001.", "sale"),
    (f"Администратор Admin вернул деньги покупателю {MY_NAME} по заказу #BUY00001.", "purchase"),
    (f"The buyer {MY_NAME.lower()} has paid for order #BUY00001. Steam", "purchase"),
    (f"Покупець {MY_NAME} сплатив замовлення #BUY00001.", "purchase"),
])
def test_parse_side(text, side):
    from core.deal_side import parse_side
    assert parse_side(text, {MY_NAME.lower()}) == (side, text.split("#")[1][:8])


def test_parse_side_needs_order_and_role():
    from core.deal_side import parse_feedback, parse_side
    assert parse_side("Привет! Есть в наличии?", {"yasha"}) is None
    assert parse_side("Заказ #ABCD1234 открыт повторно.", {"yasha"}) is None       # чей — неизвестно: не меняем
    assert parse_side("Администратор Admin написал что-то про #ABCD1234", {"yasha"}) is None
    assert parse_feedback(MY_REVIEW) == (MY_NAME, "BUY00001", "new")
    assert parse_feedback("Покупатель Vasya изменил отзыв к заказу #SALE0001.") == ("Vasya", "SALE0001", "changed")


# ──────────────────────────────────────────────────────────────────────────────
# Ваша покупка: бот молчит
# ──────────────────────────────────────────────────────────────────────────────

def test_my_purchase_chat_bot_stays_silent(world):
    w = world
    w.feed(msg(MY_PAID, 0, BUY_CHAT))
    assert w.deal_side.side_of(w.cl, BUY_CHAT) == "purchase"
    assert w.acc.order_calls == 0                         # своя покупка видна по нику — FunPay не дёргаем
    w.feed(msg("Здравствуйте! Ключ есть, сейчас пришлю", SELLER_ID, BUY_CHAT))
    assert w.acc.sent == []                               # ни приветствия, ни шаблона «есть»
    assert str(BUY_CHAT) not in _pending(w.ai)            # ИИ не готовит ответ продавцу
    assert w.reacted == []                                # «мозг продаж» не отвечает и не подсказывает
    texts = w.bot.texts()
    assert any("🛍 <b>Вы купили</b>" in t and "BUY00001" in t for t in texts), texts
    assert not any("Новая продажа" in t for t in texts)
    seller_note = [t for t in texts if "Ключ есть" in t]
    assert seller_note and "🛍 Ваша покупка #BUY00001" in seller_note[0] and "🏪" in seller_note[0]
    # ваши ответы продавцу не попадают в обучение
    w.feed(msg("Логин: myacc, пароль: secret123", ME, BUY_CHAT, author=MY_NAME))
    assert all(ch["chat_id"] != str(BUY_CHAT) for ch in w.sb.recent_buyer_chats())
    assert not any(p.chat_id == str(BUY_CHAT) for p in w.sb.all_pairs())


def test_my_review_is_never_touched(world):
    w = world
    w.feed(msg(MY_PAID, 0, BUY_CHAT))
    w.bot.calls.clear()
    w.feed(msg(MY_REVIEW, 0, BUY_CHAT))
    assert w.acc.reviews == []                            # send_review перезаписал бы ВАШ отзыв продавцу
    assert not any("Новый отзыв" in t for t in w.bot.texts())


def test_buyer_review_on_my_sale_gets_reply_and_notice(world):
    w = world
    w.feed(msg(BUYER_REVIEW, 0, SHOP_CHAT))
    assert w.deal_side.side_of(w.cl, SHOP_CHAT) == "sale"
    assert w.acc.reviews == [("SALE0001", "Спасибо, Vasya!")]
    notes = [t for t in w.bot.texts() if "Новый отзыв" in t]
    assert len(notes) == 1 and "⭐⭐⭐⭐⭐" in notes[0] and "Всё &lt;супер&gt;" in notes[0]
    assert w.acc.order_calls == 1                          # один запрос к FunPay на два обработчика


def test_review_manual_reply_not_overwritten(world):
    w = world
    w.acc.orders["SALE0001"].review.reply = "Спасибо, друг! (написал сам)"
    w.feed(msg(BUYER_REVIEW, 0, SHOP_CHAT))
    assert w.acc.reviews == []


def test_review_order_not_mine_is_ignored(world):
    w = world
    w.acc.orders["SALE0001"].seller_id = 777                # FunPay: продавец не вы
    w.feed(msg(BUYER_REVIEW, 0, SHOP_CHAT))
    assert w.acc.reviews == []


def test_fake_review_text_from_buyer_does_nothing(world):
    """Покупатель вписал в чат текст «… написал отзыв …» — это не системное сообщение."""
    w = world
    w.feed(msg(BUYER_REVIEW, BUYER_ID, SHOP_CHAT))
    assert w.acc.reviews == [] and w.acc.order_calls == 0


# ──────────────────────────────────────────────────────────────────────────────
# Ваша продажа: бот работает как обычно
# ──────────────────────────────────────────────────────────────────────────────

def test_sale_chat_bot_answers(world):
    w = world
    w.feed(msg(BUYER_REVIEW, 0, SHOP_CHAT))      # системное сообщение по вашей продаже (не реклама)
    assert w.deal_side.side_of(w.cl, SHOP_CHAT) == "sale"
    w.feed(msg("А пост ещё есть?", BUYER_ID, SHOP_CHAT))
    sent = [t for c, t in w.acc.sent if c == SHOP_CHAT]
    assert "ПРИВЕТСТВИЕ" in sent and "ШАБЛОН" in sent
    assert str(SHOP_CHAT) in _pending(w.ai)
    note = [t for t in w.bot.texts() if "пост ещё есть" in t]
    assert note and "Ваша покупка" not in note[0]


def test_buyer_buys_from_me_later_chat_becomes_sale(world):
    """Сначала вы купили у человека, потом он купил у вас — последнее событие решает."""
    w = world
    w.feed(msg(MY_PAID, 0, BUY_CHAT))
    w.feed(msg(BUYER_PAID.replace("Vasya", "Seller"), 0, BUY_CHAT))
    assert w.deal_side.side_of(w.cl, BUY_CHAT) == "sale"
    # а старое сообщение из истории (номер меньше) уже не перебьёт новое
    w.deal_side.learn_history(w.cl, BUY_CHAT, [msg(MY_PAID, 0, BUY_CHAT, mid=1)])
    assert w.deal_side.side_of(w.cl, BUY_CHAT) == "sale"


# ──────────────────────────────────────────────────────────────────────────────
# Чат без заказов: кто начал переписку (история читается один раз)
# ──────────────────────────────────────────────────────────────────────────────

def test_i_wrote_first_to_seller_means_purchase(world):
    w = world
    w.acc.histories[BUY_CHAT] = [msg("Здравствуйте, ключ есть в наличии?", ME, BUY_CHAT, author=MY_NAME, mid=10),
                                 msg("Да, есть", SELLER_ID, BUY_CHAT, mid=11)]
    w.feed(msg("Да, есть", SELLER_ID, BUY_CHAT, mid=11))
    assert w.deal_side.side_of(w.cl, BUY_CHAT) == "purchase"
    assert w.acc.sent == [] and str(BUY_CHAT) not in _pending(w.ai) and w.reacted == []
    assert w.acc.hist_calls == 1                     # приветствие, шаблоны, ИИ и «мозг» — одна история на всех


def test_buyer_wrote_first_means_sale(world):
    w = world
    w.acc.histories[SHOP_CHAT] = [msg("Здравствуйте, место есть?", BUYER_ID, SHOP_CHAT, mid=20)]
    w.feed(msg("Здравствуйте, место есть?", BUYER_ID, SHOP_CHAT, mid=20))
    assert w.deal_side.side_of(w.cl, SHOP_CHAT) == "sale"
    assert "ШАБЛОН" in [t for _, t in w.acc.sent] and w.reacted


def test_long_history_without_orders_defaults_to_sale(world):
    w = world
    w.acc.histories[SHOP_CHAT] = ([msg("я первый", ME, SHOP_CHAT, author=MY_NAME, mid=1)]
                                  + [msg(f"m{i}", BUYER_ID, SHOP_CHAT, mid=2 + i) for i in range(99)])
    w.feed(msg("ну что, есть?", BUYER_ID, SHOP_CHAT))
    cur = w.deal_side.get(w.cl, SHOP_CHAT)
    assert cur.side == "sale" and cur.how == "default"      # начало переписки не видно — не выдумываем


def test_history_unavailable_keeps_answering_and_retries(world, monkeypatch):
    w = world

    def boom(*a, **k):
        raise ConnectionError("FunPay недоступен")
    monkeypatch.setattr(w.acc, "get_chat_history", boom)
    w.feed(msg("есть?", BUYER_ID, SHOP_CHAT))
    assert "ШАБЛОН" in [t for _, t in w.acc.sent]            # покупатель не остаётся без ответа
    assert w.deal_side.get(w.cl, SHOP_CHAT) is None           # «неизвестно» не запоминаем


# ──────────────────────────────────────────────────────────────────────────────
# Подделки и проверка заказа
# ──────────────────────────────────────────────────────────────────────────────

def test_fallback_fake_system_text_is_checked_on_funpay(world):
    """Запасной режим: «системность» только по тексту. Продавец пишет «Покупатель Seller оплатил заказ…»,
    чтобы бот снова начал ему отвечать, — сверяемся с FunPay: покупатель в заказе вы → чат остаётся покупкой."""
    w = world
    w.feed(msg(MY_PAID, 0, BUY_CHAT))
    fake = msg(MY_PAID.replace(MY_NAME, "Seller"), 0, BUY_CHAT, mid=0)
    fake._palto_text_only = True
    asyncio.run(w.deal_side.observe(w.cl, fake))
    assert w.deal_side.side_of(w.cl, BUY_CHAT) == "purchase" and w.acc.order_calls == 1


def test_my_purchase_system_messages_start_nothing(world):
    w = world
    import modules.ad_orders as ad
    w.feed(msg(MY_PAID, 0, BUY_CHAT),
           msg(f"Покупатель {MY_NAME} подтвердил успешное выполнение заказа #BUY00001 и отправил деньги "
               f"продавцу Seller.", 0, BUY_CHAT))
    assert w.acc.order_calls == 0 and ad.get("BUY00001") is None and w.acc.sent == []


def test_verify_rejects_purchases_and_unknown_seller(world):
    w = world
    from utils.order_verify import verify
    assert asyncio.run(verify("BUY00001", MY_NAME)) is None             # вы покупатель
    w.acc.orders["SALE0001"].seller_id = None
    assert asyncio.run(verify("SALE0001", "Vasya", states=("CLOSED",))) is None   # продавец неизвестен
    w.acc.orders["SALE0001"].seller_id = ME
    assert asyncio.run(verify("SALE0001", "Vasya", states=("CLOSED",))) is not None


# ──────────────────────────────────────────────────────────────────────────────
# Ваше решение кнопкой
# ──────────────────────────────────────────────────────────────────────────────

def test_owner_override_beats_history_but_not_new_order(world):
    w = world
    ds = w.deal_side
    w.feed(msg(MY_PAID, 0, BUY_CHAT))
    ds.note(w.cl, BUY_CHAT, ds.SALE, ds.BY_OWNER)
    assert ds.side_of(w.cl, BUY_CHAT) == "sale"
    assert w.sb.chat_started_by(0, BUY_CHAT) == "buyer"                   # снова учимся и отвечаем
    ds.learn_history(w.cl, BUY_CHAT, [msg(MY_PAID, 0, BUY_CHAT)])         # старая история — не перебивает
    assert ds.side_of(w.cl, BUY_CHAT) == "sale"
    w.feed(msg(MY_PAID.replace("BUY00001", "BUY00002"), 0, BUY_CHAT))     # новая покупка — перебивает
    assert ds.side_of(w.cl, BUY_CHAT) == "purchase"


def test_purchase_notice_has_fix_button_and_dispute_is_soft(world, monkeypatch):
    w = world
    from core import alerts
    called = []

    async def fake_call(*a, **k):
        called.append(a)
    monkeypatch.setattr(alerts, "call_owner", fake_call)
    w.feed(msg(MY_PAID, 0, BUY_CHAT))
    markup = [m for _, t, m in w.bot.calls if "Вы купили" in t][0]
    datas = [b.callback_data for row in markup.inline_keyboard for b in row if b.callback_data]
    assert f"qr:side:{BUY_CHAT}@0:s" in datas
    w.feed(msg("Заказ #BUY00001 открыт повторно.", 0, BUY_CHAT))
    assert called == []                                                   # не «спор в магазине»
    assert any("По вашей покупке" in t for t in w.bot.texts())


def test_sender_role_not_by_nickname():
    from modules.notifications import _detect_sender_role
    m = NS(author="FunPay_Support", author_id=5, is_support=False)
    assert _detect_sender_role(m) == ("🛒", "FunPay_Support")
    assert _detect_sender_role(NS(author="x", author_id=6, is_support=True))[1] == "Поддержка FunPay"


# ──────────────────────────────────────────────────────────────────────────────
# Приветствие: только новым диалогам
# ──────────────────────────────────────────────────────────────────────────────

def test_greeting_not_sent_to_existing_chats_on_start(world):
    w = world
    import modules.auto_greeting as g
    asyncio.run(g.handle_new_chat(NS(id=SHOP_CHAT, name="Vasya", last_by_bot=False)))
    assert w.acc.sent == []
    w.feed(msg("я тут", BUYER_ID, SHOP_CHAT))
    assert "ПРИВЕТСТВИЕ" not in [t for _, t in w.acc.sent]                # диалог уже шёл до запуска


def test_greeting_once_per_new_dialog(world):
    w = world
    w.feed(msg("Здравствуйте", BUYER_ID, SHOP_CHAT), msg("Ещё вопрос", BUYER_ID, SHOP_CHAT))
    assert [t for _, t in w.acc.sent].count("ПРИВЕТСТВИЕ") == 1


def test_fake_dispute_text_in_fallback_mode_is_checked(world, monkeypatch):
    """Запасной режим: покупатель пишет «Заказ #… открыт повторно» — тревога только если FunPay подтвердит."""
    w = world
    from core import alerts
    called = []

    async def fake_call(*a, **k):
        called.append(a)
    monkeypatch.setattr(alerts, "call_owner", fake_call)
    import modules.notifications as notif
    fake = msg("Заказ #SALE0001 открыт повторно.", 0, SHOP_CHAT, mid=0)
    fake._palto_text_only = True
    asyncio.run(notif.watch_disputes(fake))                 # на FunPay заказ закрыт (CLOSED) — подделка
    assert called == []
    w.acc.orders["SALE0001"].status = NS(name="PAID")       # заказ правда открыт повторно
    asyncio.run(notif.watch_disputes(fake))
    assert len(called) == 1
    restrict = msg("Ваш аккаунт заблокирован администрацией", 0, SHOP_CHAT, mid=0)
    restrict._palto_text_only = True
    asyncio.run(notif.watch_disputes(restrict))             # без номера заказа — по тексту не верим
    assert len(called) == 1
