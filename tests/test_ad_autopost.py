# -*- coding: utf-8 -*-
"""
Автопубликация рекламы из чата FunPay в Telegram-канал — сквозные сценарии
на фейковых FunPay и Telegram (без сети).
"""
import asyncio
import itertools
import sys
import time as _time
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

CHANNEL = -1002120185316
BUYER_ID = 555
ME = 1
_ids = itertools.count(1000)


class FakeBot:
    def __init__(self, admin=True):
        self.calls = []
        self.admin = admin
        self._mids = {}                 # как в Telegram: свои номера сообщений в каждом чате

    async def get_chat(self, chat_id):
        return NS(id=chat_id, username=None, title="Мой канал")

    async def get_me(self):
        return NS(id=42, username="help_bot")

    async def get_chat_member(self, chat_id, user_id):
        if not self.admin:
            return NS(status="member")
        return NS(status="administrator", can_post_messages=True, can_edit_messages=True, can_delete_messages=True)

    def _msg(self, chat_id=CHANNEL, text=None):
        m = NS(message_id=next(self._mids.setdefault(chat_id, itertools.count(10))))
        if chat_id == CHANNEL:
            self.stored = getattr(self, "stored", {})
            self.stored[m.message_id] = text or ""       # что лежит в канале (для проверки после сбоя)
        return m

    async def send_message(self, chat_id, text, **kw):
        if chat_id == CHANNEL:
            self._maybe_fail("post")
        self.calls.append(("send_message", chat_id, text, kw))
        return self._msg(chat_id, text)

    async def send_photo(self, chat_id, photo, caption=None, **kw):
        self.calls.append(("send_photo", chat_id, caption, kw))
        return self._msg(chat_id, caption)

    async def send_media_group(self, chat_id, media, **kw):
        self.calls.append(("send_media_group", chat_id, [(m.caption) for m in media], kw))
        return [self._msg(chat_id, m.caption) for m in media]

    async def edit_message_text(self, text=None, chat_id=None, message_id=None, **kw):
        self.calls.append(("edit", chat_id, text, kw))
        return True

    def card(self):
        """Последний текст живой карточки заказа (отправка или правка в чат админа)."""
        for c in reversed(self.calls):
            if c[0] in ("send_message", "edit") and c[1] == 111 and "Реклама · заказ" in (c[2] or ""):
                return c[2]
        return ""

    async def pin_chat_message(self, chat_id, message_id, **kw):
        self.calls.append(("pin", chat_id, message_id))

    async def unpin_chat_message(self, chat_id, message_id=None, **kw):
        self._maybe_fail("unpin")
        self.calls.append(("unpin", chat_id, message_id))

    async def forward_message(self, chat_id, from_chat_id, message_id, **kw):
        if from_chat_id == CHANNEL:                     # проверка канала после сбоя: пересылка в служебный чат
            stored = getattr(self, "stored", {})
            if message_id not in stored:
                raise RuntimeError("Telegram server says - Bad Request: message to forward not found")
            self.calls.append(("probe", chat_id, from_chat_id, message_id))
            m = self._msg(chat_id)
            m.text = stored[message_id]
            return m
        if getattr(self, "forward_fails", False):
            raise RuntimeError("Bad Request: message can't be forwarded")
        self._maybe_fail("forward")
        self.calls.append(("forward", chat_id, from_chat_id, message_id))
        return self._msg(chat_id)

    fail_ops = {}                       # операция → сколько раз подряд упасть (имитация сбоя сети)
    fail_exc = None

    def _maybe_fail(self, op):
        n = self.fail_ops.get(op, 0)
        if n:
            self.fail_ops[op] = n - 1
            raise (self.fail_exc or RuntimeError)("Telegram server says - Network error")

    async def delete_messages(self, chat_id, ids):
        self._maybe_fail("delete")
        self.calls.append(("delete", chat_id, list(ids)))

    async def delete_message(self, chat_id, mid):
        self._maybe_fail("delete")
        self.calls.append(("delete1", chat_id, mid))

    def channel_posts(self):
        return [c for c in self.calls if c[0] in ("send_message", "send_photo", "send_media_group", "forward")
                and c[1] == CHANNEL]


class FakeAccount:
    id = ME

    def __init__(self):
        self.sent = []
        self.proxy = None
        self.session = NS(get=lambda url, timeout=0, proxies=None: NS(status_code=200, content=b"\xff\xd8" + b"x" * 500))

    def send_message(self, cid, text, update_last_saved_message=False):
        self.sent.append((cid, text))

    def get_chat_by_name(self, name, make_request=False):
        return NS(id=777)

    order_status = "PAID"         # что FunPay ответит на проверку заказа

    def get_order(self, order_id):
        return NS(full_description="", lot_params_text="", short_description="", buyer_username="Vasya",
                  seller_id=ME, sum=500, status=NS(name=self.order_status))

    history = []

    def get_chat_history(self, chat_id, interlocutor_username=None):
        return list(self.history)

    def get_chats_histories(self, chats):
        """История чата: наши отправленные сообщения (для проверки «дошло ли» после сбоя)."""
        return {cid: [NS(author_id=ME, text=t) for c, t in self.sent if str(c) == str(cid)] for cid in chats}


@pytest.fixture
def env(tmp_path, monkeypatch):
    import modules.ad_autopost as ap
    import modules.ad_orders as ad
    import modules.notifications as notif
    import modules.order_reactions as orx
    from config.settings import (AdFlowSettings, AdPostSettings, AskReviewSettings, OrderConfirmReplySettings,
                                 config_manager)
    from core import funpay_client

    monkeypatch.setattr(ad, "STATE_PATH", tmp_path / "ad.json")
    monkeypatch.setattr(orx, "_PAID_DONE_PATH", tmp_path / "done.json")
    monkeypatch.setattr(config_manager, "save", lambda: None)
    s = config_manager.settings
    saved = (s.ad_flow, s.ad_post, s.order_confirm_reply, s.ask_review)
    s.ad_flow, s.ad_post = AdFlowSettings(), AdPostSettings()
    s.order_confirm_reply, s.ask_review = OrderConfirmReplySettings(), AskReviewSettings()
    ap._channel_cache.update(ts=0, ok=False, msg="")
    ap._tasks.clear()
    monkeypatch.setattr(s.telegram, "admin_ids", [111])

    acc = FakeAccount()
    cl = funpay_client.FunPayClient()
    cl.account = acc
    cl.acc_cfg = NS(account_id=ME, display_name=lambda: "me", enabled=True)
    for name in ("client_for", "get"):
        monkeypatch.setattr(funpay_client.accounts_manager, name, lambda *_a: cl)
    monkeypatch.setattr(funpay_client.accounts_manager, "active", lambda: cl)
    bot = FakeBot()
    bot.fail_ops = {}
    monkeypatch.setattr(notif, "_bot_ref", bot)
    monkeypatch.setattr(ap, "_retry_pause", lambda attempt: 0, raising=False)
    admin = []

    async def fake_all(text, markup=None, photo_url=None):
        admin.append(text)
    monkeypatch.setattr(notif, "_send_to_all", fake_all)

    clock = {"t": _time.time()}
    monkeypatch.setattr(ap.time, "time", lambda: clock["t"])

    import modules.ad_card as card_mod
    monkeypatch.setattr(card_mod, "schedule", lambda oid, delay=0: card_mod._pending.setdefault(
        oid, asyncio.get_running_loop().create_task(_refresh_now(oid))))

    async def _refresh_now(oid):
        card_mod._pending.pop(oid, None)
        await card_mod.refresh(oid)

    async def settle():
        for _ in range(20):
            await asyncio.sleep(0)
            pend = [t for t in list(ap._tasks) + list(orx._bg_tasks) + list(card_mod._pending.values())
                    if not t.done()]
            if pend:
                await asyncio.gather(*pend, return_exceptions=True)

    def run(coro):
        async def go():
            await coro
            await settle()
        asyncio.run(go())

    def pay(oid, title, chat=777, buyer="Vasya"):
        run(ad.on_paid(NS(id=oid, chat_id=chat, buyer_username=buyer, price=500, description=title)))

    def buyer(text=None, image=None, chat=777, mid=None, author="Vasya"):
        msg = NS(id=next(_ids) if mid is None else mid, chat_id=chat, author_id=BUYER_ID, author=author, chat_name=author,
                 text=text, image_link=image, by_bot=False, type=None)
        run(ap.on_new_message(msg))

    yield NS(ap=ap, ad=ad, orx=orx, acc=acc, bot=bot, admin=admin, clock=clock, run=run, pay=pay, buyer=buyer,
             cfg=s.ad_post)
    s.ad_flow, s.ad_post, s.order_confirm_reply, s.ask_review = saved


def fp_texts(env):
    return [t for _, t in env.acc.sent]


# ─── Сценарии ────────────────────────────────────────────────────────────────

def test_happy_path_with_pin_and_top(env):
    env.pay("ORD00001", "Реклама 1/24 с закрепом")
    assert "Пришлите сюда, в этот чат, текст рекламного поста" in fp_texts(env)[-1]
    assert "Реклама · заказ #ORD00001" in env.bot.card() and "Жду пост от покупателя" in env.bot.card()

    env.buyer("Лучший канал про котиков! Подписывайтесь 👉 @cats")
    assert "Принял" in fp_texts(env)[-1]
    env.buyer(image="https://sfunpay.com/s/chat/a.jpg")
    env.buyer("Готово!")
    preview = fp_texts(env)[-1]
    assert "Лучший канал про котиков" in preview and "Фото: 1" in preview and "«да»" in preview
    assert "первые 1 ч — в топе" in preview and "с закрепом" in preview
    assert env.bot.channel_posts() == []                       # до «да» ничего не публикуем

    env.buyer("да")
    posts = env.bot.channel_posts()
    assert len(posts) == 1 and posts[0][0] == "send_photo"
    assert posts[0][2] == "Лучший канал про котиков! Подписывайтесь 👉 @cats"   # без «готово»/«да»
    assert posts[0][3]["parse_mode"] is None
    assert ("pin", CHANNEL, 10) in env.bot.calls
    assert fp_texts(env)[-1] == ("https://t.me/c/2120185316/10 — реклама в канале.\n"
                                 "Подтвердить лот можете сейчас или по истечении 24 часов.")
    assert "✅ Опубликован" in env.bot.card() and "Покупателю отправлены ссылка и срок" in env.bot.card()
    e = env.ad.get("ORD00001")
    assert e["post"]["stage"] == "published" and e["post"]["top_until"] > env.clock["t"]
    assert abs(e["post"]["delete_at"] - env.clock["t"] - 24 * 3600) < 5


def test_queue_respects_top_of_previous_post(env):
    env.pay("ORD00001", "Реклама 1/24")
    env.buyer("Пост номер один"); env.buyer("готово"); env.buyer("да")
    env.pay("ORD00002", "Реклама 1/24", chat=888, buyer="Bob")
    env.buyer("Пост номер два", chat=888, author="Bob"); env.buyer("готово", chat=888, author="Bob")
    env.buyer("да", chat=888, author="Bob")
    assert len(env.bot.channel_posts()) == 1                   # первый ещё в топе
    assert "будет опубликован" in env.acc.sent[-1][1]
    e2 = env.ad.get("ORD00002")
    assert e2["post"]["stage"] == "queued"
    env.clock["t"] = e2["post"]["publish_at"] + 1                 # прошёл час
    env.run(env.ap._tick())
    posts = env.bot.channel_posts()
    assert len(posts) == 2 and posts[1][2] == "Пост номер два"


def test_long_text_with_one_photo_is_one_post(env):
    env.pay("ORD00003", "Пост 48 часов")
    long = "Очень длинный рекламный текст. " * 50
    env.buyer(long); env.buyer(image="https://sfunpay.com/s/chat/b.jpg"); env.buyer("готово"); env.buyer("да")
    post = env.bot.channel_posts()[0]
    assert post[0] == "send_message" and post[3]["link_preview_options"].url == "https://sfunpay.com/s/chat/b.jpg"
    assert post[3]["link_preview_options"].show_above_text


def test_album(env):
    env.pay("ORD00004", "Пост 24ч")
    for i in range(3):
        env.buyer(image=f"https://sfunpay.com/s/chat/{i}.jpg")
    env.buyer("Подпись к альбому"); env.buyer("готово"); env.buyer("да")
    post = env.bot.channel_posts()[0]
    assert post[0] == "send_media_group" and post[2] == ["Подпись к альбому", None, None]


def test_reset_empty_done_dupes_and_edit_after_preview(env):
    env.pay("ORD00005", "Пост 24ч")
    env.buyer("готово")
    assert "пока не получил текст" in fp_texts(env)[-1]
    env.buyer("Черновик", mid=9001)
    env.buyer("Черновик", mid=9001)                            # FunPay прислал дважды
    env.buyer("заново")
    env.buyer("Финальный текст"); env.buyer("готово")
    assert "Финальный текст" in fp_texts(env)[-1] and "Черновик" not in fp_texts(env)[-1]
    env.buyer("Добавьте: скидка 10%")                          # дописал после предпросмотра
    assert fp_texts(env)[-1].startswith("Добавил к посту")
    env.buyer("всё верно")
    assert env.bot.channel_posts()[0][2] == "Финальный текст\nскидка 10%"   # «Добавьте:» — не часть поста


def test_two_orders_in_same_chat_one_by_one(env):
    env.pay("ORD00006", "Пост 24ч")
    env.pay("ORD00007", "Пост 24ч")
    assert "Сначала опубликуем ваш предыдущий пост" in fp_texts(env)[-1]
    env.buyer("Первый пост"); env.buyer("готово"); env.buyer("да")
    assert any("Теперь пришлите пост для следующего заказа" in t for t in fp_texts(env))
    env.buyer("Второй пост"); env.buyer("готово"); env.buyer("да")
    assert [p[2] for p in env.bot.channel_posts()] == ["Первый пост", "Второй пост"]
    assert env.ad.get("ORD00007")["post"]["stage"] == "published"


def test_no_channel_rights_then_retry(env):
    env.bot.admin = False
    env.pay("ORD00008", "Пост 24ч")
    env.buyer("Текст"); env.buyer("готово"); env.buyer("да")
    assert env.bot.channel_posts() == []
    assert "не опубликован" in env.admin[-1] and "задерживается" in fp_texts(env)[-1]
    env.bot.admin = True
    env.clock["t"] += 11 * 60
    env.run(env.ap._tick())
    assert len(env.bot.channel_posts()) == 1


def test_delete_and_unpin_after_expiry_even_if_confirmed(env):
    env.pay("ORD00009", "Пост на 24 часа + закреп на 12 часов")
    env.buyer("Текст"); env.buyer("готово"); env.buyer("да")
    env.run(env.orx.handle_order_confirmed(NS(id="ORD00009", chat_id=777, buyer_username="Vasya")))
    assert "Был рад посотрудничать" in fp_texts(env)[-2] and "отзыв" in fp_texts(env)[-1]
    assert env.ad.get("ORD00009") is not None                  # запись живёт до удаления поста
    env.clock["t"] += 12 * 3600 + 30
    env.run(env.ap._tick())
    assert ("unpin", CHANNEL, 10) in env.bot.calls
    env.clock["t"] += 12 * 3600
    env.run(env.ap._tick())
    assert ("delete", CHANNEL, [10]) in env.bot.calls and "Пост удалён из канала" in env.bot.card()
    assert "🎉 Покупатель подтвердил заказ" in env.bot.card()


def test_approval_mode(env):
    env.cfg.require_approval = True
    env.pay("ORD00010", "Пост 24ч")
    env.buyer("Текст на проверку"); env.buyer("готово"); env.buyer("да")
    assert env.bot.channel_posts() == [] and "Пост на проверку" in env.admin[-1]
    assert "передан на проверку" in fp_texts(env)[-1]
    env.run(env.ap.request_publish("ORD00010", approved=True))
    assert env.bot.channel_posts()[0][2] == "Текст на проверку"


def test_quiet_hours(env):
    from datetime import datetime
    night = datetime(2026, 11, 28, 2, 0, tzinfo=env.ap.MSK).timestamp()
    env.clock["t"] = night
    env.cfg.quiet_from, env.cfg.quiet_to = 0, 8
    env.pay("ORD00011", "Пост 24ч")
    env.buyer("Ночной пост"); env.buyer("готово"); env.buyer("да")
    assert env.bot.channel_posts() == [] and "ночью посты не публикуются" in fp_texts(env)[-1]
    env.clock["t"] = datetime(2026, 11, 28, 8, 0, 30, tzinfo=env.ap.MSK).timestamp()
    env.run(env.ap._tick())
    assert len(env.bot.channel_posts()) == 1


def test_html_like_text_published_as_is_and_footer(env):
    env.cfg.footer = "#реклама"
    env.pay("ORD00012", "Пост 24ч")
    env.buyer("Скидки <50%> & подарки <b>"); env.buyer("готово"); env.buyer("да")
    post = env.bot.channel_posts()[0]
    assert post[2] == "Скидки <50%> & подарки <b>\n\n#реклама" and post[3]["parse_mode"] is None


def test_system_and_own_messages_ignored(env):
    env.pay("ORD00013", "Пост 24ч")
    from types import SimpleNamespace
    env.run(env.ap.on_new_message(SimpleNamespace(id=1, chat_id=777, author_id=0, text="Покупатель Vasya оплатил "
                                                  "заказ #ORD00013. Пост. Vasya, не забудьте…", image_link=None)))
    env.run(env.ap.on_new_message(SimpleNamespace(id=2, chat_id=777, author_id=ME, text="мой ответ",
                                                  image_link=None, by_bot=False)))
    env.buyer("готово")
    assert "пока не получил текст" in fp_texts(env)[-1]


def test_chat_matched_by_buyer_name_when_chat_id_unknown(env, monkeypatch):
    monkeypatch.setattr(FakeAccount, "get_chat_by_name", lambda self, n, m=False: None)
    env.pay("ORD00014", "Пост 24ч", chat="users-1-555")
    env.buyer("Текст", chat=999); env.buyer("готово", chat=999); env.buyer("да", chat=999)
    assert env.ad.get("ORD00014")["chat_id"] == 999 and len(env.bot.channel_posts()) == 1


def test_too_long_text_rejected(env):
    env.pay("ORD00015", "Пост 24ч")
    env.buyer("а" * 5000); env.buyer("готово")
    assert "слишком длинным" in fp_texts(env)[-1]
    assert env.ad.get("ORD00015")["post"]["stage"] == "collect"


def H(mid, author_id, text=None, image=None):
    return NS(id=mid, author_id=author_id, text=text, image_link=image)


def test_post_sent_before_payment_is_found(env):
    env.acc.history = [
        H(1, ME, "Здравствуйте! Пришлите текст, как будете готовы"),
        H(2, BUYER_ID, "Привет! Вот мой пост: Лучший магазин аксессуаров, скидки до 50% всю неделю 🔥"),
        H(3, BUYER_ID, image="https://sfunpay.com/s/chat/pre.jpg"),
        H(4, 0, "Покупатель Vasya оплатил заказ #PRE00001. Пост 24ч. Vasya, не забудьте потом нажать кнопку "
                "«Подтвердить выполнение заказа»."),
    ]
    env.pay("PRE00001", "Пост 24ч")
    texts = fp_texts(env)
    assert "уже прислали текст поста выше" in texts[-2] and "Лучший магазин аксессуаров" in texts[-1]
    assert "Фото: 1" in texts[-1] and "пришлите новый текст" in texts[-1]
    env.buyer("да")
    assert env.bot.channel_posts()[0][0] == "send_photo"


def test_prefilled_replaced_by_new_text(env):
    env.acc.history = [H(1, BUYER_ID, "Старый вариант поста, который покупатель передумал публиковать вообще")]
    env.pay("PRE00002", "Пост 24ч")
    env.buyer("Новый текст поста")
    assert "Новый текст поста" in fp_texts(env)[-1] and "Старый вариант" not in fp_texts(env)[-1]
    env.buyer("да")
    assert env.bot.channel_posts()[0][2] == "Новый текст поста"


def test_sent_above_phrase(env):
    env.pay("PRE00003", "Пост 24ч")                 # в истории пусто — бот просит прислать пост
    env.acc.history = [H(5, BUYER_ID, "Рекламный текст, отправленный до того, как бот попросил, достаточно длинный")]
    env.buyer("я же отправил выше")
    assert "Рекламный текст, отправленный" in fp_texts(env)[-1]


def test_question_not_added_and_trailing_done(env):
    env.pay("Q0000001", "Пост 24ч")
    env.buyer("А когда выйдет пост?")
    assert fp_texts(env)[-1].startswith("Сразу, как пришлёте пост")      # частый вопрос — бот отвечает сам
    env.buyer("Текст рекламы\nвторая строка\nготово")
    preview = fp_texts(env)[-1]
    assert "Текст рекламы\nвторая строка" in preview and "когда выйдет" not in preview and "«да»" in preview
    env.buyer("да")
    assert env.bot.channel_posts()[0][2] == "Текст рекламы\nвторая строка"


def test_duration_set_after_publish_schedules_delete(env):
    env.pay("DUR00001", "Пост в канале")               # срока в лоте нет
    assert "Срок не указан" in env.bot.card()                     # бот сразу просит срок в карточке
    env.buyer("Текст"); env.buyer("готово"); env.buyer("да")
    # покупатель не ждёт: ссылка уходит сразу
    assert fp_texts(env)[-1].endswith("Подтвердить лот можете сейчас или после окончания размещения.")
    e = env.ad.get("DUR00001")
    assert e["post"]["stage"] == "published" and "delete_at" not in e["post"]
    n = len(fp_texts(env))
    asyncio.run(env.ad.set_duration("DUR00001", 48))
    assert len(fp_texts(env)) == n                               # второй раз покупателю не пишем
    e = env.ad.get("DUR00001")
    assert abs(e["post"]["delete_at"] - e["post"]["published_ts"] - 48 * 3600) < 2


def test_non_ad_order_goes_usual_way(env):
    from config.settings import OrderPaidReplySettings, config_manager
    saved = config_manager.settings.order_paid_reply
    config_manager.settings.order_paid_reply = OrderPaidReplySettings(delay_sec=0, text="Спасибо за покупку!")
    try:
        order = NS(id="KEY00001", chat_id=777, buyer_username="Vasya", price=100, description="Steam ключ Cyberpunk")
        env.run(env.orx.handle_order_paid(order))
        assert env.ad.get("KEY00001") is None                       # не реклама — пост не собираем
        assert fp_texts(env) == ["Спасибо за покупку!"]             # обычный ответ после оплаты
        assert not any("Куплена реклама" in t for t in env.admin)
    finally:
        config_manager.settings.order_paid_reply = saved


def test_polite_replies_and_early_yes(env):
    env.pay("ACK00001", "Пост 24ч")
    n = len(fp_texts(env))
    env.buyer("Хорошо, сейчас пришлю")
    env.buyer("да")                                  # «да» без текста — не пост
    assert len(fp_texts(env)) == n                   # бот молча ждёт сам пост
    env.buyer("Реклама нашего магазина: скидки на всё")
    env.buyer("да")                                  # прислал текст и сразу «да» = «готово»
    assert "Проверьте, пожалуйста, пост" in fp_texts(env)[-1]
    env.buyer("да")
    assert env.bot.channel_posts()[0][2] == "Реклама нашего магазина: скидки на всё"


def test_split_long_funpay_message():
    from core.funpay_client import FunPayClient
    chunks = FunPayClient._split_message("слово " * 1000)
    assert len(chunks) >= 3 and all(len(c) <= 1800 for c in chunks)
    assert FunPayClient._split_message("a\nb") == ["a\nb"]
    assert len(FunPayClient._split_message("\n".join(["x"] * 45))) == 3


def test_confirm_stage_ignores_thanks_and_questions(env):
    env.pay("CNF00001", "Пост 24ч")
    env.buyer("Наш пост"); env.buyer("готово")
    env.buyer("Спасибо")
    env.buyer("А во сколько выйдет?")
    assert fp_texts(env)[-1].startswith("Сразу после вашего «да»")
    env.buyer("Хорошо")                                    # «хорошо» = согласие
    assert env.bot.channel_posts()[0][2] == "Наш пост"


def test_reset_while_queued(env):
    env.pay("QQ000001", "Реклама 1/24")
    env.buyer("Первый"); env.buyer("готово"); env.buyer("да")
    env.pay("QQ000002", "Реклама 1/24", chat=888, buyer="Bob")
    env.buyer("Второй", chat=888, author="Bob"); env.buyer("готово", chat=888, author="Bob")
    env.buyer("да", chat=888, author="Bob")
    assert env.ad.get("QQ000002")["post"]["stage"] == "queued"
    env.buyer("заново", chat=888, author="Bob")
    assert env.ad.get("QQ000002")["post"]["stage"] == "collect" and "отменил" in env.acc.sent[-1][1]
    env.buyer("Второй исправленный", chat=888, author="Bob"); env.buyer("готово", chat=888, author="Bob")
    env.buyer("да", chat=888, author="Bob")
    e = env.ad.get("QQ000002")
    env.clock["t"] = e["post"]["publish_at"] + 1
    env.run(env.ap._tick())
    assert env.bot.channel_posts()[-1][2] == "Второй исправленный"


def test_channel_status_messages(env):
    ok, msg = asyncio.run(env.ap.channel_status(force=True))
    assert ok and "Мой канал" in msg and "только у подписчиков" in msg      # канал без @username
    env.bot.admin = False
    ok, msg = asyncio.run(env.ap.channel_status(force=True))
    assert not ok and "администратором" in msg


def test_public_channel_link(env, monkeypatch):
    async def chat(chat_id):
        return NS(id=chat_id, username="mychannel", title="Мой канал")
    monkeypatch.setattr(env.bot, "get_chat", chat)
    env.pay("PUB00001", "Пост 24ч")
    env.buyer("Текст"); env.buyer("готово"); env.buyer("да")
    assert fp_texts(env)[-1].startswith("https://t.me/mychannel/10 — реклама в канале.")


# ─── Репост, история, время, кнопки ──────────────────────────────────────────

def test_repost(env):
    env.pay("RPT00001", "Репост в канал 1/24 с закрепом")
    assert "ссылку на пост, который нужно переслать" in fp_texts(env)[-1]
    env.buyer("https://t.me/buyerchan/321")
    preview = fp_texts(env)[-1]
    assert "Репост поста: https://t.me/buyerchan/321" in preview and "«да»" in preview
    env.buyer("да")
    post = env.bot.channel_posts()[0]
    assert post == ("forward", CHANNEL, "@buyerchan", 321)
    assert ("pin", CHANNEL, 10) in env.bot.calls                       # закреп работает и для репоста
    assert fp_texts(env)[-1].startswith("https://t.me/c/2120185316/10 — реклама в канале.")
    e = env.ad.get("RPT00001")
    assert e["post"]["delete_at"] and e["post"]["top_until"]


def test_repost_in_regular_ad_lot_and_change_of_mind(env):
    env.pay("RPT00002", "Пост 24ч")
    env.buyer("Сделайте, пожалуйста, репост https://t.me/buyerchan/5")
    assert "Репост поста" in fp_texts(env)[-1]
    env.buyer("Хотя нет, вот текст поста для публикации")             # передумал: обычный пост
    assert "Репост" not in fp_texts(env)[-1] and "вот текст поста" in fp_texts(env)[-1]
    env.buyer("да")
    assert env.bot.channel_posts()[0][0] == "send_message"


def test_repost_impossible(env):
    """Дефект 7 (изменённый тест): пересылка запрещена → просим текст и фото и публикуем обычным постом."""
    env.bot.forward_fails = True
    env.pay("RPT00003", "Репост 24ч")
    env.buyer("https://t.me/protected_chan/9"); env.buyer("да")
    assert env.bot.channel_posts() == []
    assert "Пришлите, пожалуйста, текст поста" in fp_texts(env)[-1]
    assert env.ad.get("RPT00003")["post"]["stage"] == "collect"
    env.clock["t"] += 3600
    env.run(env.ap._tick())                                            # не долбим Telegram повторами
    assert env.bot.channel_posts() == []
    env.buyer("Мой канал про рыбалку @fish"); env.buyer("готово"); env.buyer("да")
    posts = env.bot.channel_posts()
    assert len(posts) == 1 and posts[0][0] == "send_message" and posts[0][2] == "Мой канал про рыбалку @fish"
    assert fp_texts(env)[-1].startswith("https://t.me/c/2120185316/")


def test_private_channel_link(env):
    env.pay("RPT00004", "Пост 24ч")
    env.buyer("t.me/c/1234567/89")
    assert "закрытом канале" in fp_texts(env)[-1]


def test_story_goes_to_you(env, monkeypatch):
    from config.settings import config_manager
    monkeypatch.setattr(config_manager.settings.telegram, "admin_ids", [111])
    env.pay("STR00001", "Реклама в истории")
    assert "для рекламы в истории" in fp_texts(env)[-1]
    env.buyer("Текст для истории"); env.buyer(image="https://sfunpay.com/s/chat/st.jpg"); env.buyer("готово")
    assert "реклама в истории" in fp_texts(env)[-1].lower()
    env.buyer("да")
    assert env.bot.channel_posts() == []                               # в ленту не публикуем
    assert "Реклама в истории" in env.admin[-1] and "Текст для истории" in env.admin[-1]
    assert any(c[0] == "send_photo" and c[1] == 111 for c in env.bot.calls)   # картинка для истории — вам
    assert "Историю опубликую" in fp_texts(env)[-1]
    assert [e["order_id"] for e in env.ad.manual_waiting()] == ["STR00001"]
    status, _ = asyncio.run(env.ad.attach_link("STR00001", "https://t.me/mychannel/s/3"))
    assert status == "sent" and "реклама в истории" in fp_texts(env)[-1]


def test_requested_time(env):
    from datetime import datetime
    env.clock["t"] = datetime(2026, 11, 29, 15, 0, tzinfo=env.ap.MSK).timestamp()
    env.pay("TIM00001", "Пост 24ч")
    env.buyer("Текст поста")
    env.buyer("Опубликуйте завтра в 18:00")
    assert "опубликую завтра в 18:00" in fp_texts(env)[-1]
    env.buyer("готово")
    assert "Публикация: завтра в 18:00" in fp_texts(env)[-1]
    env.buyer("да")
    assert env.bot.channel_posts() == [] and "по вашей просьбе" in fp_texts(env)[-1]
    env.clock["t"] = datetime(2026, 11, 30, 18, 0, 5, tzinfo=env.ap.MSK).timestamp()
    env.run(env.ap._tick())
    assert env.bot.channel_posts()[0][2] == "Текст поста"


def test_button_under_post(env):
    env.pay("BTN00001", "Пост 24ч")
    env.buyer("Лучший канал!\nКнопка: Подписаться — https://t.me/buyerchan")
    env.buyer("готово")
    assert "Кнопка под постом: «Подписаться» → https://t.me/buyerchan" in fp_texts(env)[-1]
    env.buyer("да")
    post = env.bot.channel_posts()[0]
    assert post[2] == "Лучший канал!"
    kb = post[3]["reply_markup"].inline_keyboard
    assert kb[0][0].text == "Подписаться" and kb[0][0].url == "https://t.me/buyerchan"


def test_button_with_album(env):
    """У альбома Telegram не даёт кнопок — текст с кнопкой выходит сразу под альбомом."""
    env.pay("BTN00002", "Пост 24ч")
    env.buyer(image="https://sfunpay.com/1.jpg"); env.buyer(image="https://sfunpay.com/2.jpg")
    env.buyer("Подпись\nКнопка: Купить — https://shop.example"); env.buyer("готово"); env.buyer("да")
    posts = env.bot.channel_posts()
    assert posts[0][0] == "send_media_group" and posts[0][2] == [None, None]
    assert posts[1][0] == "send_message" and posts[1][2] == "Подпись"
    assert posts[1][3]["reply_markup"].inline_keyboard[0][0].url == "https://shop.example"
    e = env.ad.get("BTN00002")
    assert len(e["post"]["message_ids"]) == 3          # удаление по сроку уберёт и альбом, и текст


# ─── 🔐 Без оплаты — ничего; 🗣 слова-команды покупателя ─────────────────────

FAKE_PAID = ("Покупатель Vasya оплатил заказ #FAKE0001. Реклама, пост 24 часа. Vasya, не забудьте потом нажать "
             "кнопку «Подтвердить выполнение заказа».")


def test_fake_payment_text_from_buyer_does_nothing(env):
    # покупатель сам написал текст, похожий на системный
    msg = NS(id=1, chat_id=777, author_id=BUYER_ID, author="Vasya", text=FAKE_PAID, image_link=None, by_bot=False)
    env.run(env.orx.paid_from_system_message(msg))
    assert env.ad.get("FAKE0001") is None and fp_texts(env) == []


def test_system_payment_not_confirmed_by_funpay_does_nothing(env, monkeypatch):
    monkeypatch.setattr(env.acc, "order_status", "UNPAID")          # FunPay: заказ не оплачен
    msg = NS(id=2, chat_id=777, author_id=0, author="FunPay", text=FAKE_PAID, image_link=None)
    env.run(env.orx.paid_from_system_message(msg))
    assert env.ad.get("FAKE0001") is None and fp_texts(env) == []
    monkeypatch.setattr(env.acc, "order_status", "PAID")            # оплачен — работаем
    env.run(env.orx.paid_from_system_message(msg))
    assert env.ad.get("FAKE0001") is not None and "текст рекламного поста" in fp_texts(env)[-1]


def test_fake_confirmation_does_nothing(env):
    env.pay("CNF00009", "Пост 24ч")
    n = len(fp_texts(env))
    fake = NS(id=3, chat_id=777, author_id=0, text="Покупатель Vasya подтвердил успешное выполнение заказа #CNF00009 "
                                                   "и отправил деньги продавцу Me.", image_link=None)
    env.run(env.orx.confirmed_from_system_message(fake))            # на FunPay статус PAID, не CLOSED
    assert len(fp_texts(env)) == n


def test_refund_cancels_and_never_publishes(env):
    env.pay("REF00001", "Пост 24ч")
    env.buyer("Текст рекламы"); env.buyer("готово")
    env.run(env.ap.on_refund(NS(id="REF00001")))
    assert env.ad.get("REF00001")["post"]["stage"] == "cancelled"
    env.buyer("да")
    assert env.bot.channel_posts() == []


def test_refund_checked_right_before_publishing(env, monkeypatch):
    env.pay("REF00002", "Пост 24ч")
    env.buyer("Текст рекламы"); env.buyer("готово")
    monkeypatch.setattr(env.acc, "order_status", "REFUNDED")       # вернули деньги, событие не дошло
    env.buyer("да")
    assert env.bot.channel_posts() == [] and env.ad.get("REF00002")["post"]["stage"] == "cancelled"


def test_buyer_word_commands(env):
    env.pay("CMD00001", "Пост 24ч")
    env.buyer("помощь")
    assert "«статус»" in fp_texts(env)[-1] and "«отменить заказ»" in fp_texts(env)[-1]
    env.buyer("статус")
    assert "Жду текст поста" in fp_texts(env)[-1]
    env.buyer("Реклама моего магазина"); env.buyer(image="https://sfunpay.com/a.jpg")
    env.buyer("статус")
    assert "текст (22 символов), фото: 1" in fp_texts(env)[-1]
    env.buyer("без фото")
    assert "Убрал фото (1)" in fp_texts(env)[-1]
    env.buyer("пост")
    assert "Реклама моего магазина" in fp_texts(env)[-1] and "Фото" not in fp_texts(env)[-1]
    env.buyer("ссылка")
    assert "ещё не опубликован" in fp_texts(env)[-1]
    env.buyer("готово"); env.buyer("да")
    env.buyer("ссылка")
    assert fp_texts(env)[-1] == "Ссылка на ваш пост: https://t.me/c/2120185316/10"
    env.buyer("статус")
    assert "опубликован ✅" in fp_texts(env)[-1] and "Размещение до" in fp_texts(env)[-1]
    assert env.bot.channel_posts()[0][2] == "Реклама моего магазина"


def test_cancel_request_pauses_until_you_decide(env):
    env.pay("CAN00001", "Пост 24ч")
    env.buyer("Текст рекламы"); env.buyer("готово")
    env.buyer("отменить заказ")
    assert "Публикацию пока приостановил" in fp_texts(env)[-1]
    assert "просит отменить заказ" in env.admin[-1]
    env.buyer("да")                                   # пока на паузе — ничего не публикуем
    assert env.bot.channel_posts() == []
    env.run(env.ap.resume("CAN00001"))                # вы решили продолжить
    assert "Продолжаем" in fp_texts(env)[-1]
    env.buyer("да")
    assert len(env.bot.channel_posts()) == 1


def test_publish_asap_from_queue(env):
    from datetime import datetime
    env.clock["t"] = datetime(2026, 11, 29, 15, 0, tzinfo=env.ap.MSK).timestamp()
    env.pay("NOW00001", "Пост 24ч")
    env.buyer("Текст"); env.buyer("завтра в 18:00"); env.buyer("готово"); env.buyer("да")
    assert env.ad.get("NOW00001")["post"]["stage"] == "queued"
    env.buyer("как можно скорее")
    assert len(env.bot.channel_posts()) == 1


def test_no_commands_without_order(env):
    msg = NS(id=99, chat_id=4242, author_id=BUYER_ID, author="Stranger", text="статус", image_link=None, by_bot=False)
    env.run(env.ap.on_new_message(msg))
    assert fp_texts(env) == []                        # нет оплаченного заказа — бот молчит
    assert not env.ap.is_buyer_command("статус", 4242)


def test_faq_answers_and_unknown_question_goes_to_you(env):
    env.pay("FAQ00001", "Реклама 1/24 с закрепом")
    env.buyer("сколько будет висеть?")
    assert fp_texts(env)[-1] == "Пост будет в канале 24 часа, первые 1 ч — в топе (без других постов после него), с закрепом 🙂"
    env.buyer("можно с видео?")
    assert "Видео в чат FunPay" in fp_texts(env)[-1]
    env.buyer("а кнопку можно?")
    assert "Кнопка: Подписаться" in fp_texts(env)[-1]
    from modules.ad_autopost import notification_policy
    known = NS(chat_id=777, text="сколько будет висеть?")
    unknown = NS(chat_id=777, text="а у вас сколько подписчиков?")
    assert notification_policy(known) == (False, None)                 # бот ответил — вам не пересылаем
    assert notification_policy(unknown)[0] and "Вопрос по заказу" in notification_policy(unknown)[1]
    env.buyer("а у вас сколько подписчиков?")
    assert fp_texts(env)[-1].startswith("Передал вопрос продавцу")
    assert notification_policy(NS(chat_id=777, text="готово")) == (False, None)   # служебное — не пересылаем
    env.buyer("Реклама кофейни ☕"); env.buyer("когда опубликуете?")
    assert fp_texts(env)[-1].startswith("Уже получил: текст")          # «статус» — точнее общего ответа


def test_manual_mode_post_text_is_labeled(env):
    import modules.work_mode as wm
    from modules.ad_autopost import notification_policy
    wm.apply(wm.MANUAL)
    env.run(env.orx.handle_order_paid(NS(id="LBL00001", chat_id=777, buyer_username="Vasya", price=500,
                                         description="Реклама, пост 24 часа")))
    forward, label = notification_policy(NS(chat_id=777, text="Вот мой пост: реклама кофейни"))
    assert forward and label == "📝 Заказ рекламы #LBL00001 — пост публикуете вы"


def test_natural_yes_and_revisions(env):
    env.pay("NAT00001", "Пост 24ч")
    old = "Канал про путешествия. Лучшие туры по Азии со скидкой. Подписывайтесь на канал @travel"
    env.buyer(old); env.buyer("готово")
    # прислал исправленную версию целиком — заменяем, а не склеиваем два текста
    new = "Канал про путешествия! Лучшие туры по Азии и Европе со скидкой 20%. Подписывайтесь @travel"
    env.buyer(new)
    assert fp_texts(env)[-1].startswith("Заменил текст поста") and old not in fp_texts(env)[-1]
    # «да, но поменяйте ссылку» — просьба изменить, а не текст поста
    env.buyer("да, но поменяйте ссылку")
    assert "Пришлите исправленный текст поста целиком" in fp_texts(env)[-1]
    env.buyer("Канал про путешествия! Туры по Азии и Европе. Подписывайтесь @travel_new")
    assert fp_texts(env)[-1].startswith("Заменил текст поста") and "@travel_new" in fp_texts(env)[-1]
    env.buyer("Да, всё верно, публикуйте!")
    assert env.bot.channel_posts()[0][2] == "Канал про путешествия! Туры по Азии и Европе. Подписывайтесь @travel_new"


def test_thumbs_up_publishes(env):
    env.pay("NAT00002", "Пост 24ч")
    env.buyer("Реклама нашего магазина цветов"); env.buyer("готово")
    env.buyer("👍")
    assert len(env.bot.channel_posts()) == 1


def test_revision_before_done_replaces(env):
    env.pay("NAT00003", "Пост 24ч")
    env.buyer("Магазин цветов: розы и тюльпаны с доставкой по городу")
    env.buyer("Магазин цветов: розы, тюльпаны и пионы с доставкой по городу 24/7")   # передумал до «готово»
    env.buyer("готово")
    preview = fp_texts(env)[-1]
    assert "пионы" in preview and "розы и тюльпаны с доставкой по городу\n" not in preview


def test_thumbs_up_before_post_is_ignored(env):
    env.pay("NAT00004", "Пост 24ч")
    n = len(fp_texts(env))
    env.buyer("👍"); env.buyer("ок")
    assert len(fp_texts(env)) == n                          # не пост — ждём текст молча
    env.buyer("Реклама студии йоги"); env.buyer("👍")       # теперь «👍» = «готово»
    assert "Проверьте, пожалуйста, пост" in fp_texts(env)[-1] and "Реклама студии йоги" in fp_texts(env)[-1]


# ─── 🔐 Дыры, закрытые при проверке ──────────────────────────────────────────

def test_never_publish_after_cancel_or_refund(env):
    """Отмена / возврат / ручной режим: публикации нет — ни из планировщика, ни по кнопке."""
    env.cfg.require_approval = True                 # пост остановится на проверке
    env.pay("SAFE0001", "Пост 24ч")
    env.buyer("Текст рекламы, достаточно длинный, чтобы быть постом"); env.buyer("готово"); env.buyer("да")
    assert env.ad.get("SAFE0001")["post"]["stage"] == env.ap.APPROVAL
    env.buyer("отменить заказ")
    assert env.ad.get("SAFE0001")["post"]["stage"] == env.ap.PAUSED
    env.run(env.ap.request_publish("SAFE0001", approved=True))
    env.run(env.ap.request_publish("SAFE0001", approved=True, now=True))
    assert env.bot.channel_posts() == []
    env.run(env.ap.cancel_order("SAFE0001"))
    p = env.ad.get("SAFE0001")["post"]
    p.update(stage=env.ap.FAILED, retries=0, stage_ts=0)   # старая кнопка «🔁 Повторить» после возврата
    env.ap._save_post("SAFE0001", dict(p, stage=env.ap.CANCELLED))
    env.run(env.ap.request_publish("SAFE0001", approved=True, now=True))
    env.run(env.ap._tick())
    assert env.bot.channel_posts() == []


def test_buyer_text_is_not_executed_as_variables(env):
    """«$sleep=…» / «$username» в посте покупателя — просто текст, а не команды бота."""
    env.pay("VARS0001", "Пост 24ч")
    env.buyer("Скидка $sleep=5 только сегодня, пишите $username в лс — лучший магазин")
    env.buyer("готово")
    assert "Скидка $sleep=5 только сегодня, пишите $username в лс" in fp_texts(env)[-1]


def _crash_during(env, monkeypatch, fn_name):
    """Имитация kill -9: функция обрывает работу (процесс «умер»), запись заказа остаётся как была."""
    real = getattr(env.ap, fn_name)

    async def die(*a, **kw):
        if fn_name == "_after_published":
            raise asyncio.CancelledError()            # пост уже в канале, а записать не успели
        raise asyncio.CancelledError()
    monkeypatch.setattr(env.ap, fn_name, die)
    return lambda: monkeypatch.setattr(env.ap, fn_name, real)


def _publish_one(env, oid, text):
    env.pay(oid, "Пост 24ч")
    env.buyer(text); env.buyer("готово"); env.buyer("да")


def test_interrupted_publish_post_missing_publishes_once(env, monkeypatch):
    """Дефект 9: бот упал ДО отправки поста — после запуска сам видит, что поста нет, и публикует (один раз)."""
    _publish_one(env, "BASE0001", "Первый пост в канале, чтобы бот знал номер последнего сообщения")
    restore = _crash_during(env, monkeypatch, "_send_post")
    env.pay("HALT0001", "Пост 24ч")
    env.buyer("Текст рекламы, достаточно длинный, чтобы быть постом"); env.buyer("готово")
    try:
        env.buyer("да")
    except asyncio.CancelledError:
        pass
    restore()
    assert env.ad.get("HALT0001")["post"]["stage"] == env.ap.PUBLISHING
    env.clock["t"] += 700
    env.run(env.ap._tick())
    env.run(env.ap._tick())
    posts = [c for c in env.bot.channel_posts() if "Текст рекламы" in (c[2] or "")]
    assert len(posts) == 1
    assert env.ad.get("HALT0001")["post"]["stage"] == env.ap.PUBLISHED
    assert any("t.me/" in t for t in fp_texts(env)[-3:])
    assert not any("прервалась" in a for a in env.admin)          # вас не дёргаем


def test_interrupted_publish_post_already_out_is_not_repeated(env, monkeypatch):
    """Дефект 9: бот упал ПОСЛЕ отправки, но до записи — пост уже в канале: второй не публикуем,
    покупателю уходит ссылка на найденный пост."""
    _publish_one(env, "BASE0002", "Первый пост в канале, чтобы бот знал номер последнего сообщения")
    restore = _crash_during(env, monkeypatch, "_after_published")
    env.pay("HALT0002", "Пост 24ч")
    env.buyer("Реклама магазина котиков, лучшие котики тут"); env.buyer("готово")
    try:
        env.buyer("да")
    except asyncio.CancelledError:
        pass
    restore()
    posts = [c for c in env.bot.channel_posts() if "котиков" in (c[2] or "")]
    assert len(posts) == 1 and env.ad.get("HALT0002")["post"]["stage"] == env.ap.PUBLISHING
    env.clock["t"] += 700
    env.run(env.ap._tick())
    env.run(env.ap._tick())
    assert len([c for c in env.bot.channel_posts() if "котиков" in (c[2] or "")]) == 1
    p = env.ad.get("HALT0002")["post"]
    assert p["stage"] == env.ap.PUBLISHED and p["message_ids"] == [11]
    assert p["link"].endswith("/11") and any(p["link"] in t for t in fp_texts(env))
    assert not any(c[0] == "probe" and c[1] == CHANNEL for c in env.bot.calls)


def test_interrupted_publish_found_on_public_page(env, monkeypatch):
    """Открытый канал: пост ищется на странице t.me/s/<канал>."""
    from core import channel_probe

    async def public_chat(chat_id):
        return NS(id=chat_id, username="mychan", title="Мой канал")
    monkeypatch.setattr(env.bot, "get_chat", public_chat)
    restore = _crash_during(env, monkeypatch, "_after_published")
    env.pay("HALT0003", "Пост 24ч")
    env.buyer("Магазин скинов для игр, скидки каждый день"); env.buyer("готово")
    try:
        env.buyer("да")
    except asyncio.CancelledError:
        pass
    restore()
    page = ('<div class="tgme_widget_message" data-post="mychan/10"><div class="tgme_widget_message_text">'
            'Магазин скинов для <b>игр</b>, скидки каждый день</div><time datetime="2030-01-01T00:00:00+00:00"></time></div>')
    monkeypatch.setattr(channel_probe, "_fetch", lambda url: page)
    env.clock["t"] += 700
    env.run(env.ap._tick())
    p = env.ad.get("HALT0003")["post"]
    assert p["stage"] == env.ap.PUBLISHED and p["link"] == "https://t.me/mychan/10"
    assert len(env.bot.channel_posts()) == 1


def test_messages_in_queue_reach_you(env):
    """Пост ждёт публикации — правка или вопрос покупателя не теряются: подсказка ему и сообщение вам."""
    env.pay("QMSG0001", "Пост 24ч")
    env.buyer("Текст рекламы, достаточно длинный, чтобы быть постом"); env.buyer("завтра в 18:00")
    env.buyer("готово"); env.buyer("да")
    assert env.ad.get("QMSG0001")["post"]["stage"] == env.ap.QUEUED
    env.buyer("Поменяйте пожалуйста цену в тексте на 500 рублей")
    assert "напишите «заново»" in fp_texts(env)[-1]
    msg = NS(chat_id=777, text="Поменяйте пожалуйста цену в тексте на 500 рублей")
    assert env.ap.notification_policy(msg) == (True, "💬 Сообщение по заказу рекламы #QMSG0001")
    assert env.ap.notification_policy(NS(chat_id=777, text="спасибо")) == (False, None)


def test_repost_can_be_published_now_by_button(env):
    import asyncio as aio
    from bot.handlers import ad_autopost as h
    env.pay("RPNOW001", "Репост в канал 24ч")
    env.buyer("https://t.me/somechannel/55")
    answers = []

    class C:
        data = "ap:go:RPNOW001"
        from_user = NS(id=111)
        message = None

        async def answer(self, text="", show_alert=False):
            answers.append(text)
    env.run(h.ap_go(C()))
    assert answers == ["Публикую…"]
    assert env.bot.channel_posts()[0][0] == "forward"


def test_fallback_mode_reads_full_messages_from_history(env, monkeypatch):
    """Запасной режим FunPay (сообщение без ID, текст из превью): берём полный текст и фото из истории."""
    env.pay("FALL0001", "Пост 24ч")
    full = "Длинный рекламный текст " * 20
    monkeypatch.setattr(FakeAccount, "history", [
        NS(id=900, author_id=ME, text="Спасибо за покупку!", image_link=None, chat_id=777, author="me"),
        NS(id=901, author_id=BUYER_ID, text=full, image_link=None, chat_id=777, author="Vasya"),
        NS(id=902, author_id=BUYER_ID, text=None, image_link="https://sfunpay.com/a.jpg", chat_id=777, author="Vasya"),
    ])
    env.buyer("Изображение", mid=0)                  # так выглядит фото в превью списка чатов
    p = env.ad.get("FALL0001")["post"]
    assert env.ap.post_text(p) == full.strip() and p["images"] == ["https://sfunpay.com/a.jpg"]
    env.buyer("Изображение", mid=0)                  # повтор того же события — ничего не дублируется
    p = env.ad.get("FALL0001")["post"]
    assert len(p["texts"]) == 1 and len(p["images"]) == 1


def test_buyer_confirms_before_publication(env):
    """Покупатель подтвердил заказ раньше, чем вышел пост: пост всё равно публикуем,
    ссылку шлём без «Подтвердить лот можете…», карточка остаётся рабочей."""
    env.pay("EARLY001", "Пост 24ч")
    env.run(env.orx.handle_order_confirmed(NS(id="EARLY001", chat_id=777, buyer_username="Vasya")))
    from modules.ad_card import keyboard
    kb = keyboard(env.ad.get("EARLY001"))
    assert kb and any(b.callback_data == "ap:manual:EARLY001" for row in kb.inline_keyboard for b in row)
    env.buyer("Текст рекламы, достаточно длинный, чтобы быть постом"); env.buyer("готово"); env.buyer("да")
    assert env.bot.channel_posts()
    last = fp_texts(env)[-1]
    assert last.startswith("https://t.me/") and "Подтвердить" not in last
    assert env.ad.get("EARLY001")["status"] == "confirmed"


# ─── 🗣 Живой язык покупателя ────────────────────────────────────────────────

def test_intro_and_go_phrases_are_not_post_text(env):
    env.pay("TALK0001", "Пост 24ч")
    env.buyer("Вот текст:")
    env.buyer("🔥 Лучший магазин аккаунтов! Скидки до 50% только сегодня. Заходи 👉 @best_shop")
    env.buyer("всё, отправляйте")
    assert "Проверьте, пожалуйста, пост" in fp_texts(env)[-1]
    env.buyer("ага")
    assert env.bot.channel_posts()[0][2] == "🔥 Лучший магазин аккаунтов! Скидки до 50% только сегодня. Заходи 👉 @best_shop"


def test_intro_inside_message_is_stripped(env):
    env.pay("TALK0002", "Пост 24ч")
    env.buyer("Текст поста:\nКанал о путешествиях ✈️ Подпишись: @travel")
    env.buyer("готово"); env.buyer("да")
    assert env.bot.channel_posts()[0][2] == "Канал о путешествиях ✈️ Подпишись: @travel"


def test_short_unclear_phrase_on_preview_is_not_added(env):
    env.pay("TALK0003", "Пост 24ч")
    env.buyer("Канал о путешествиях ✈️ Подпишись: @travel"); env.buyer("готово")
    env.buyer("хм а это точно сегодня")
    assert "Если пост верный — напишите «да»" in fp_texts(env)[-1]
    assert env.ap.post_text(env.ad.get("TALK0003")["post"]) == "Канал о путешествиях ✈️ Подпишись: @travel"


def test_repost_request_words_after_link_mean_repost(env):
    env.pay("TALK0004", "Пост 24ч")
    env.buyer("https://t.me/mychannel/123")
    env.buyer("перешлите этот пост пожалуйста")
    assert env.bot.channel_posts()[0][0] == "forward"


def test_reschedule_while_queued(env):
    from datetime import datetime
    env.clock["t"] = datetime(2026, 11, 27, 14, 0, tzinfo=env.ap.MSK).timestamp()   # не зависеть от времени запуска
    env.pay("TALK0005", "Пост 24ч")
    env.buyer("Канал о путешествиях ✈️ Подпишись: @travel"); env.buyer("завтра в 12:00")
    env.buyer("готово"); env.buyer("да")
    first = env.ad.get("TALK0005")["post"]["publish_at"]
    env.buyer("а можно в 10 утра вместо 12?")
    p = env.ad.get("TALK0005")["post"]
    assert p["stage"] == env.ap.QUEUED and p["publish_at"] == first - 2 * 3600
    assert fp_texts(env)[-1].startswith("Хорошо, перенёс")
    assert env.ap.notification_policy(NS(chat_id=777, text="а можно в 10 утра вместо 12?")) == (False, None)


def test_second_order_while_first_is_queued(env):
    """Первый пост ждёт в очереди — сообщения для второго заказа идут ко второму."""
    env.pay("TWO00001", "Пост 24ч")
    env.buyer("Канал о путешествиях ✈️ Подпишись: @travel"); env.buyer("завтра в 12:00")
    env.buyer("готово"); env.buyer("да")
    env.pay("TWO00002", "Пост 48ч")
    env.buyer("Магазин скинов CS2 — дешево и быстро! @skins"); env.buyer("готово")
    assert "Магазин скинов" in fp_texts(env)[-1]
    assert env.ad.get("TWO00002")["post"]["stage"] == env.ap.CONFIRM
    assert env.ad.get("TWO00001")["post"]["stage"] == env.ap.QUEUED


@pytest.mark.parametrize("text,ok", [("перенесите на 15:00", True), ("через 30 минут", True), ("через час", True),
                                     ("Лучший канал 2024 года", False)])
def test_time_request_phrases(text, ok):
    from modules.ad_autopost import time_request
    assert bool(time_request(text)) is ok


# ─── Этап 1: надёжная публикация ─────────────────────────────────────────────

def _publish_simple(env, oid="REL00001", title="Пост на 24 часа + закреп на 12 часов"):
    env.pay(oid, title)
    env.buyer("Текст рекламы"); env.buyer("готово"); env.buyer("да")
    assert env.ad.get(oid)["post"]["stage"] == "published"


def test_delete_retries_after_network_error(env):
    """Дефект 5: сбой сети при удалении — повторы, срок не стирается, пост не висит вечно."""
    _publish_simple(env)
    env.bot.fail_ops["delete"] = 6                        # bulk + поштучно → несколько циклов подряд падают
    env.clock["t"] += 24 * 3600 + 30
    env.run(env.ap._tick())
    p = env.ad.get("REL00001")["post"]
    assert not p.get("deleted") and p.get("delete_at")    # срок не стёрт
    for _ in range(10):
        env.clock["t"] += 3600
        env.run(env.ap._tick())
    assert env.ad.get("REL00001")["post"].get("deleted")
    assert not any("удалить пост не вышло" in a for a in env.admin)   # справился сам — вас не дёргал


def test_unpin_retries_after_network_error(env):
    _publish_simple(env)
    env.bot.fail_ops["unpin"] = 2
    env.clock["t"] += 12 * 3600 + 30
    env.run(env.ap._tick())
    assert env.ad.get("REL00001")["post"].get("pinned")
    for _ in range(3):
        env.clock["t"] += 3600
        env.run(env.ap._tick())
    assert not env.ad.get("REL00001")["post"].get("pinned")
    assert ("unpin", CHANNEL, 10) in env.bot.calls


def test_delete_gives_up_after_72h_and_tells_you(env):
    _publish_simple(env)
    env.bot.fail_ops["delete"] = 10 ** 6
    env.clock["t"] += 24 * 3600 + 30
    for _ in range(80):
        env.run(env.ap._tick())
        env.clock["t"] += 3600
    p = env.ad.get("REL00001")["post"]
    assert not p.get("delete_at")                          # бросил после 72 ч
    assert sum("удалить пост не вышло" in a for a in env.admin) == 1


def test_already_deleted_post_counts_as_deleted(env):
    _publish_simple(env)

    async def gone(*a, **k):
        raise RuntimeError("Bad Request: message to delete not found")
    env.bot.delete_messages = gone
    env.bot.delete_message = gone
    env.clock["t"] += 24 * 3600 + 30
    env.run(env.ap._tick())
    assert env.ad.get("REL00001")["post"].get("deleted")


def test_photo_download_failure_never_publishes_without_photo(env):
    """Дефект 6: фото не скачалось → повторы, затем просьба прислать фото. Без фото не публикуем."""
    from types import SimpleNamespace as NS2
    ok = NS2(status_code=200, content=b"\xff\xd8" + b"x" * 500)
    env.acc.session = NS2(get=lambda url, timeout=0, proxies=None: NS2(status_code=502, content=b""))
    env.pay("PH000001", "Пост 24ч")
    env.buyer("Текст с фото"); env.buyer(image="https://sfunpay.com/s/chat/p.jpg"); env.buyer("готово")
    env.buyer("да")
    assert env.bot.channel_posts() == []
    for _ in range(4):
        env.clock["t"] += 11 * 60
        env.run(env.ap._tick())
    assert env.bot.channel_posts() == []                   # без фото — не публикуем
    assert "фото ещё раз" in fp_texts(env)[-1]
    e = env.ad.get("PH000001")
    assert e["post"]["stage"] == "collect" and post_text_of(env, e) == "Текст с фото"
    env.acc.session = NS2(get=lambda url, timeout=0, proxies=None: ok)
    env.buyer(image="https://sfunpay.com/s/chat/p2.jpg"); env.buyer("готово"); env.buyer("да")
    posts = env.bot.channel_posts()
    assert len(posts) == 1 and posts[0][0] == "send_photo" and posts[0][2] == "Текст с фото"


def test_photo_link_gone_asks_buyer_at_once(env):
    from types import SimpleNamespace as NS2
    env.acc.session = NS2(get=lambda url, timeout=0, proxies=None: NS2(status_code=404, content=b""))
    env.pay("PH000002", "Пост 24ч")
    env.buyer("Текст"); env.buyer(image="https://sfunpay.com/s/chat/x.jpg"); env.buyer("готово"); env.buyer("да")
    assert env.bot.channel_posts() == []
    assert "фото ещё раз" in fp_texts(env)[-1]


def post_text_of(env, e):
    return env.ap.post_text(e["post"])


def test_repost_network_error_is_retried(env):
    """Дефект 7: обрыв сети при пересылке — не окончательная ошибка, повторяем."""
    env.bot.fail_ops["forward"] = 1
    env.pay("RPN00001", "Репост 24ч")
    env.buyer("https://t.me/somechan/5"); env.buyer("да")
    assert env.bot.channel_posts() == []
    env.clock["t"] += 11 * 60
    env.run(env.ap._tick())
    assert env.bot.channel_posts()[0][0] == "forward"
    assert fp_texts(env)[-1].startswith("https://t.me/c/2120185316/")


def test_photo_downloaded_via_order_account(env, monkeypatch):
    """Дефект 13: фото качается через аккаунт заказа, а не через активный."""
    from types import SimpleNamespace as NS2
    from core import funpay_client
    env.pay("ACC00001", "Пост 24ч")
    good, used = funpay_client.accounts_manager.get(0), []
    broken = NS2(account=NS2(session=NS2(get=lambda *a, **k: used.append("active") or NS2(status_code=403, content=b"")),
                             proxy=None))
    orig_get = good.account.session.get
    good.account.session = NS2(get=lambda *a, **k: used.append("order") or orig_get(*a, **k))
    monkeypatch.setattr(funpay_client.accounts_manager, "active", lambda: broken)
    monkeypatch.setattr(funpay_client.accounts_manager, "get", lambda i: good if i == 0 else None)
    env.ad.update("ACC00001", acc=0)
    env.buyer("Текст"); env.buyer(image="https://sfunpay.com/s/chat/a.jpg"); env.buyer("готово"); env.buyer("да")
    assert env.bot.channel_posts()[0][0] == "send_photo"
    assert "order" in used and "active" not in used



# ─── Этап 2: очередь действий в сценарии заказа ─────────────────────────────

def test_link_reaches_buyer_after_funpay_outage_exactly_once(env, monkeypatch):
    """FunPay не принял ссылку на пост — она в очереди и уходит сама, ровно один раз; вас не дёргаем."""
    from core import actions
    real = actions._executors["fp_msg"]
    down = {"n": 0}

    async def flaky(pl):
        if down["n"]:
            down["n"] -= 1
            raise actions.Retry("FunPay недоступен")
        return await real(pl)
    monkeypatch.setitem(actions._executors, "fp_msg", flaky)
    env.pay("OUTG0001", "Пост 24ч")
    env.buyer("Текст рекламы, достаточно длинный, чтобы быть постом"); env.buyer("готово")
    down["n"] = 1
    env.buyer("да")
    assert len(env.bot.channel_posts()) == 1
    assert not any("t.me/" in t for t in fp_texts(env))           # ссылка пока не ушла
    assert not any("не удалось" in a.lower() for a in env.admin)   # и вас не просят слать вручную
    env.clock["t"] += 31
    env.run(actions.process_due())
    env.run(actions.process_due())
    env.run(env.ad.attach_link("OUTG0001", env.ad.get("OUTG0001")["link"]))   # повторная попытка — без дубля
    assert sum("t.me/" in t for t in fp_texts(env)) == 1



def test_telegram_down_two_hours_post_still_published(env, monkeypatch):
    """Telegram недоступен 2 часа: бот повторяет сам (паузы растут), пост выходит, вас не дёргаем."""
    real_sleep = asyncio.sleep

    async def fast_sleep(d=0, *a, **kw):
        await real_sleep(0)
    monkeypatch.setattr(env.ap.asyncio, "sleep", fast_sleep)
    env.pay("TGDOWN01", "Пост 24ч")
    env.buyer("Текст рекламы, достаточно длинный, чтобы быть постом"); env.buyer("готово")
    env.bot.fail_ops = {"post": 10 ** 6}
    env.buyer("да")
    start = env.clock["t"]
    while env.clock["t"] - start < 2 * 3600:
        env.clock["t"] += 300
        env.run(env.ap._tick())
    assert env.bot.channel_posts() == [] and env.ad.get("TGDOWN01")["post"]["stage"] == env.ap.FAILED
    env.bot.fail_ops = {}
    for _ in range(14):
        env.clock["t"] += 300
        env.run(env.ap._tick())
    assert len(env.bot.channel_posts()) == 1
    assert env.ad.get("TGDOWN01")["post"]["stage"] == env.ap.PUBLISHED
    assert not any("не опубликован" in a for a in env.admin)
    assert sum("задерживается" in t for t in fp_texts(env)) == 1       # покупателю — один раз


def test_silent_buyer_decision_is_recorded(env):
    """Покупатель молчит 72 ч: решение «возврат» записано; пока автономия не включена — заказ остаётся вам."""
    from core import decisions
    env.pay("SILENT01", "Пост 24ч")
    for _ in range(4):
        env.clock["t"] += 24 * 3600
        env.run(env.ap._tick())
    reminders = [t for t in fp_texts(env) if "Напоминаю" in t]
    assert len(reminders) == 1
    rows = decisions.recent()
    assert rows and rows[0]["kind"] == "refund_silent_buyer" and rows[0]["mode"] == "shadow"
    p = env.ad.get("SILENT01")["post"]
    assert p["handoff"] == "silent" and p["stage"] == env.ap.COLLECT
    env.clock["t"] += 24 * 3600
    env.run(env.ap._tick())
    assert len(decisions.recent()) == 1                                 # решение — один раз
    env.buyer("Ой, извините, вот текст поста для рекламы канала")      # покупатель вернулся — работаем дальше
    env.buyer("готово")
    assert env.ad.get("SILENT01")["post"]["stage"] == env.ap.CONFIRM


def test_pending_order_starts_when_previous_is_cancelled(env):
    """Второй заказ ждал первый, а первый вернули — второй не зависает."""
    env.pay("PEND0001", "Пост 24ч")
    env.pay("PEND0002", "Пост 24ч")
    assert env.ad.get("PEND0002")["post"]["stage"] == env.ap.PENDING
    env.run(env.ap.cancel_order("PEND0001"))
    assert env.ad.get("PEND0002")["post"]["stage"] == env.ap.COLLECT
    # и если отмена прошла мимо (например, при выключенном боте) — таймер автомата сам начнёт заказ
    env.pay("PEND0003", "Пост 24ч")
    assert env.ad.get("PEND0003")["post"]["stage"] == env.ap.PENDING
    e1 = env.ad.get("PEND0002")
    p1 = e1["post"]
    p1.update(stage=env.ap.CANCELLED)
    env.ad.update("PEND0002", post=p1)                                  # «тихая» отмена, без события
    env.clock["t"] += 31 * 60
    env.run(env.ap._tick())
    assert env.ad.get("PEND0003")["post"]["stage"] == env.ap.COLLECT



# ─── Раздел 8: аварийная остановка на каждом шаге заказа ────────────────────

CRASH_POINTS = ["after_pay", "after_text", "after_done", "before_send", "after_send", "link_unknown", "before_delete"]


def _restart(env):
    """Процесс умер и запустился заново: память пуста, база на диске."""
    from core import actions, state_db
    state_db.close_all()
    env.ap._locks.clear()
    env.ap._tasks.clear()
    actions._inflight.clear()
    actions._chat_locks.clear()
    env.ap._channel_cache.update(ts=0, ok=False, msg="")


def _drive(env, hours, step=300):
    from core import actions
    end = env.clock["t"] + hours * 3600
    while env.clock["t"] < end:
        env.clock["t"] += step
        env.run(env.ap._tick())
        env.run(actions.process_due())


@pytest.mark.parametrize("point", CRASH_POINTS)
def test_kill9_at_every_step_order_completes_without_duplicates(env, monkeypatch, point):
    from core import actions
    oid, text = "KILL0001", "Реклама канала про путешествия, подписывайтесь сейчас"

    def die_in(target, attr):
        real = getattr(target, attr)

        async def die(*a, **kw):
            setattr(target, attr, real)
            raise asyncio.CancelledError()
        monkeypatch.setattr(target, attr, die)

    def step(fn):
        try:
            fn()
        except asyncio.CancelledError:
            pass

    # Бот уже публиковал в этот канал (знает номер последнего сообщения) — обычная работа
    _publish_one(env, "KILLBASE", "Предыдущий заказ, уже опубликован в канале")
    env.run(env.orx.handle_order_confirmed(NS(id="KILLBASE", chat_id=777, buyer_username="Vasya")))
    env.acc.sent.clear()
    if point == "before_send":
        die_in(env.ap, "_send_post")
    elif point == "after_send":
        die_in(env.ap, "_after_published")
    elif point == "link_unknown":
        # FunPay принял ссылку, а бот упал, не записав «отправлено» (статус «неизвестно»)
        real_exec = actions._executors["fp_msg"]

        async def accept_then_die(pl):
            if "t.me/" in pl["text"]:
                monkeypatch.setitem(actions._executors, "fp_msg", real_exec)
                await real_exec(pl)
                raise asyncio.CancelledError()
            return await real_exec(pl)
        monkeypatch.setitem(actions._executors, "fp_msg", accept_then_die)

    step(lambda: env.pay(oid, "Пост на 24 часа"))
    if point == "after_pay":
        _restart(env)
    step(lambda: env.buyer(text))
    if point == "after_text":
        _restart(env)
    step(lambda: env.buyer("готово"))
    if point == "after_done":
        _restart(env)
    step(lambda: env.buyer("да"))
    if point in ("before_send", "after_send", "link_unknown"):
        _restart(env)
    if point == "before_delete":
        die_in(env.ap, "delete_post")
    try:
        _drive(env, 25)
    except asyncio.CancelledError:
        _restart(env)
        _drive(env, 2)

    posts = [c for c in env.bot.channel_posts() if "путешествия" in (c[2] or "")]
    links = [t for t in fp_texts(env) if "t.me/" in t]
    assert len(posts) == 1, f"{point}: постов {len(posts)}"
    assert len(links) == 1, f"{point}: ссылок покупателю {len(links)}"
    p = env.ad.get(oid)["post"]
    assert p["stage"] == env.ap.PUBLISHED and p.get("deleted"), point
    assert sum(1 for c in env.bot.calls if c[0] in ("delete", "delete1") and c[1] == CHANNEL
               and 10 not in (c[2] if isinstance(c[2], list) else [c[2]])) == 1      # удалён ровно один раз
