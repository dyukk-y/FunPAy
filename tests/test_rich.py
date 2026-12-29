# -*- coding: utf-8 -*-
"""Вид сообщений владельцу (utils/rich.py): цитаты, ссылки, обрезка, эффекты, превью, карточки."""
import asyncio
import sys
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from utils import rich  # noqa: E402

TG_TAGS = {"b", "strong", "i", "em", "u", "ins", "s", "strike", "del", "a", "code", "pre", "blockquote",
           "tg-spoiler", "span"}


class _Check(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack, self.bad = [], []

    def handle_starttag(self, tag, attrs):
        if tag not in TG_TAGS:
            self.bad.append(f"тег <{tag}>")
        if tag == "blockquote" and "blockquote" in self.stack:
            self.bad.append("цитата в цитате")
        if tag == "a":
            href = dict(attrs).get("href", "")
            if not href.startswith(("https://", "http://", "tg://")):
                self.bad.append(f"ссылка {href!r}")
        self.stack.append(tag)

    def handle_endtag(self, tag):
        if not self.stack or self.stack[-1] != tag:
            self.bad.append(f"лишний </{tag}>")
        else:
            self.stack.pop()


def assert_tg_html(text: str, limit: int = rich.TEXT_LIMIT) -> None:
    """Разметку примет Telegram: только его теги, всё закрыто, длина в пределах."""
    c = _Check()
    c.feed(text)
    c.close()
    assert not c.bad and not c.stack, (c.bad, c.stack, text)
    assert rich.visible_len(text) <= limit, rich.visible_len(text)


# ─── Блоки ──────────────────────────────────────────────────────────────────

def test_quote_escapes_and_folds_long_text():
    q = rich.quote("<b>жирно</b> & <script>")
    assert q == "<blockquote>&lt;b&gt;жирно&lt;/b&gt; &amp; &lt;script&gt;</blockquote>"
    long = rich.quote("слово " * 100)
    assert long.startswith("<blockquote expandable>")
    assert rich.quote("a\nb\nc\nd\ne\nf").startswith("<blockquote expandable>")      # много строк
    assert rich.quote("   ") == ""
    assert rich.visible_len(rich.quote("x" * 5000, limit=1000)) <= 1001
    assert_tg_html(long)


def test_links_are_safe():
    assert rich.link("тык", "javascript:alert(1)") == "тык"
    assert rich.link('a"b', 'https://x.y/?q="1"') == '<a href="https://x.y/?q=&quot;1&quot;">a"b</a>'
    assert rich.order_link("ABCD1234") == '<a href="https://funpay.com/orders/ABCD1234/">#ABCD1234</a>'
    assert rich.order_link("#ABCD1234") == rich.order_link("ABCD1234")
    assert rich.order_link("../x") == "#../x"                       # не номер заказа — без ссылки
    assert rich.user_link("Vasya<3", 42) == '<a href="https://funpay.com/users/42/">Vasya&lt;3</a>'
    assert rich.user_link("Vasya", "x") == "<b>Vasya</b>"
    assert rich.chat_url("users-1-2") and rich.chat_url("123") and rich.chat_url("1\"><b>") is None


def test_numbers():
    assert rich.money(1234.5) == "1 234,5 ₽" and rich.money(700) == "700 ₽" and rich.money("700.00") == "700 ₽"
    assert rich.money(5, "$") == "5 $" and rich.money(None) == ""
    assert rich.stars(4) == "⭐⭐⭐⭐☆" and rich.stars(0) == "" and rich.stars("x") == ""
    assert rich.bar(0.9) == "▰▰▰▰▰▰▰▰▰▱" and rich.bar(2) == "▰" * 10
    assert rich.tree(["a", None, "b", ("💵", "c")]) == "├ a\n├ b\n└ 💵 c"


def test_fit_keeps_markup_valid():
    big = "<b>Заголовок</b>\n" + rich.quote("длинный &amp; текст " * 600, limit=20000) + "\n<i>хвост</i>"
    out = rich.fit(big, 1000)
    assert_tg_html(out, 1000)
    assert out.endswith("</blockquote>") and "…" in out
    assert rich.fit("<b>коротко</b>", 1000) == "<b>коротко</b>"
    # обрезка не режет сущность &amp; пополам
    out = rich.fit("&amp;" * 50, 10)
    assert "&am…" not in out and rich.visible_len(out) <= 10


# ─── Отправка ───────────────────────────────────────────────────────────────

class _Bot:
    def __init__(self, fail_effect=False):
        self.calls, self.fail_effect = [], fail_effect

    async def send_message(self, uid, text, **kw):
        if kw.get("message_effect_id") and self.fail_effect:
            raise RuntimeError("Telegram server says - Bad Request: EFFECT_ID_INVALID")
        self.calls.append(("text", uid, text, kw))

    async def send_photo(self, uid, photo, caption=None, **kw):
        if kw.get("message_effect_id") and self.fail_effect:
            raise RuntimeError("Bad Request: EFFECT_ID_INVALID")
        self.calls.append(("photo", uid, caption, kw))


@pytest.fixture
def bot(monkeypatch):
    import modules.notifications as n
    b = _Bot()
    monkeypatch.setattr(n, "_bot_ref", b)
    monkeypatch.setattr(n, "_all_recipients", lambda: [111])
    return n, b


def test_effect_sent_and_dropped_if_rejected(bot, monkeypatch):
    n, b = bot
    assert asyncio.run(n._send_to_all("<b>продажа</b>", effect=rich.EFFECT_PARTY)) == 1
    assert b.calls[-1][3]["message_effect_id"] == rich.EFFECT_PARTY
    b.fail_effect = True
    assert asyncio.run(n._send_to_all("<b>продажа</b>", effect=rich.EFFECT_PARTY)) == 1   # без эффекта, но дошло
    assert "message_effect_id" not in b.calls[-1][3] and b.calls[-1][2] == "<b>продажа</b>"
    from config.settings import config_manager
    monkeypatch.setattr(config_manager.settings.notification_style, "effects", False)
    b.fail_effect = False
    asyncio.run(n._send_to_all("x", effect=rich.EFFECT_PARTY))
    assert "message_effect_id" not in b.calls[-1][3]                  # эффекты выключены в настройках


def test_long_caption_becomes_text_with_big_preview(bot):
    n, b = bot
    photo = "https://sfunpay.com/s/chat/ab/cd.jpg"
    asyncio.run(n._send_with_photo(111, "коротко", photo))
    assert b.calls[-1][0] == "photo"
    asyncio.run(n._send_with_photo(111, "<b>длинно</b> " + "слово " * 300, photo))
    kind, _, text, kw = b.calls[-1]
    lp = kw["link_preview_options"]
    assert kind == "text" and lp.url == photo and lp.show_above_text and lp.prefer_large_media


def test_too_long_text_is_cut_not_lost(bot):
    n, b = bot
    asyncio.run(n._send_to_all(rich.quote("а" * 9000, limit=9000)))
    assert_tg_html(b.calls[-1][2])


# ─── Карточки ───────────────────────────────────────────────────────────────

@pytest.fixture
def cards(monkeypatch):
    import modules.notifications as n
    from config.settings import config_manager
    from core import funpay_client
    out = []

    async def fake_all(text, markup=None, photo_url=None, effect=None):
        out.append(NS(text=text, markup=markup, effect=effect))
        return 1

    async def fake_photo(uid, text, photo, markup=None, effect=None):
        out.append(NS(text=text, markup=markup, effect=effect, photo=photo))
        return True
    client = NS(own_id=1, acc_cfg=None, index=0, account=None, is_recent_outgoing=lambda *a: False)
    monkeypatch.setattr(n, "_send_to_all", fake_all)
    monkeypatch.setattr(n, "_send_with_photo", fake_photo)
    monkeypatch.setattr(n, "_all_recipients", lambda: [111])
    monkeypatch.setattr(funpay_client.accounts_manager, "client_for", lambda m: client)
    monkeypatch.setattr(funpay_client.accounts_manager, "tag", lambda *a, **k: "")
    st = config_manager.settings
    monkeypatch.setattr(st.notifications, "new_messages", True)
    monkeypatch.setattr(st.ad_flow, "enabled", False)
    return n, out


def _review(monkeypatch, stars, text="Всё супер", verified=True, mine=False):
    from core import deal_side

    async def info(msg):
        return deal_side.ReviewInfo(order_id="ABCD1234", buyer="Vasya", kind="new", mine=mine, verified=verified,
                                    stars=stars, text=text)
    monkeypatch.setattr(deal_side, "review_info", info)


def test_review_card(cards, monkeypatch):
    n, out = cards
    _review(monkeypatch, 5)
    asyncio.run(n.notify_review(NS(text="...")))
    c = out[-1]
    assert c.text.startswith("⭐ <b>Новый отзыв</b> · <a href=\"https://funpay.com/orders/ABCD1234/\">")
    assert "⭐⭐⭐⭐⭐  <b>5 из 5</b>" in c.text and "<blockquote>Всё супер</blockquote>" in c.text
    assert c.effect == rich.EFFECT_HEART and c.markup.inline_keyboard[0][0].url.endswith("/orders/ABCD1234/")
    assert_tg_html(c.text)
    _review(monkeypatch, 2, text="Долго <b>ждал</b>")
    asyncio.run(n.notify_review(NS(text="...")))
    c = out[-1]
    assert c.text.startswith("⚠️ <b>Новый отзыв</b>") and c.effect is None and "&lt;b&gt;ждал" in c.text
    _review(monkeypatch, 0, verified=False)
    asyncio.run(n.notify_review(NS(text="...")))
    assert "Оценку не удалось получить" in out[-1].text and out[-1].effect is None


def test_delivery_hidden_under_spoiler(cards):
    n, out = cards
    order = NS(id="ABCD1234", description="Ключ Steam", buyer_username="Vasya", buyer_id=42, price=100)
    asyncio.run(n.notify_delivery(order, "KEY-1234-<5678>"))
    t = out[-1].text
    assert "🔐 <tg-spoiler>KEY-1234-&lt;5678&gt;</tg-spoiler>" in t and "Товар выдан" in t
    assert_tg_html(t)


def test_buyer_message_card(cards):
    n, out = cards
    msg = NS(author_id=42, author="Vasya<3", text="Привет <b>жирный</b>", chat_id=5, chat_name="Vasya<3",
             by_bot=False, image_link=None)
    asyncio.run(n.notify_message(msg))
    t = out[-1].text
    assert t.startswith('🛒 <b><a href="https://funpay.com/users/42/">Vasya&lt;3</a></b>\n<blockquote>')
    assert "Привет &lt;b&gt;жирный&lt;/b&gt;" in t and out[-1].effect is None
    assert_tg_html(t)
    msg.text = "очень длинный вопрос " * 40
    asyncio.run(n.notify_message(msg))
    assert "<blockquote expandable>" in out[-1].text                  # длинное — сворачивается
    msg.text, msg.image_link = "", "https://sfunpay.com/s/chat/ab/cd.jpg"
    asyncio.run(n.notify_message(msg))
    assert out[-1].photo == msg.image_link and "Открыть фото" in out[-1].text


def test_order_cards_valid(cards):
    n, out = cards
    order = NS(id="ABCD1234", description="Пост <24ч>", price=700.0, currency=NS(name="RUB"),
               buyer_username="Vasya", buyer_id=42, chat_id="users-1-42", _palto_acc=0)
    asyncio.run(n.notify_order_confirmed(order))
    asyncio.run(n.notify_order_refunded(order))
    assert out[-2].text.startswith("✅ <b>Заказ подтверждён</b>") and "деньги ваши" in out[-2].text
    assert out[-1].text.startswith("↩️ <b>Возврат средств</b>") and "Пост &lt;24ч&gt;" in out[-1].text
    for c in out:
        assert_tg_html(c.text)


def test_started_is_one_card(cards, monkeypatch):
    n, out = cards
    from config.settings import config_manager
    from core.funpay_client import accounts_manager
    monkeypatch.setattr(config_manager.settings.notifications, "bot_started_stopped", True)
    monkeypatch.setattr(accounts_manager, "all", lambda: [NS(account=NS(username="Yasha"), acc_cfg=None)])
    asyncio.run(n.notify_started())
    assert len(out) == 1
    t = out[0].text
    assert "запущен" in t and "Вы используете аккаунт <b>Yasha</b>" in t and "Режим:" in t
    assert_tg_html(t)


def test_digest_is_valid_and_folds_lists():
    from core import digest
    d = {"since": 0, "until": 86400, "orders": 3, "revenue": 2100.0, "closed": 2, "closed_rub": 1400.0,
         "refunds": 0, "refunds_rub": 0, "no_human_share": 1.0, "with_human": 0, "rejected": [], "alerts": [],
         "shadow": [], "notes": {"question": [f"«Покупатель {i}»: вопрос <{i}>" for i in range(9)]}}
    t = digest.render(d)
    assert "▰▰▰▰▰▰▰▰▰▰" in t and "<blockquote expandable>" in t and "… и ещё 3" in t and "&lt;0&gt;" in t
    assert_tg_html(t)
