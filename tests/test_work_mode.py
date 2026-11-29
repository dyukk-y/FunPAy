# -*- coding: utf-8 -*-
"""🤖/✋ Автоматический и ручной режим: переключение когда угодно, без путаницы с заказами в работе."""
import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace as NS

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from test_ad_autopost import env, fp_texts  # noqa: E402,F401  (фикстура со всем окружением)


def test_switch_modes(env):
    import modules.work_mode as wm
    from config.settings import config_manager
    s = config_manager.settings
    s.sales_brain.mode = "auto"
    assert wm.current() == wm.AUTO
    wm.apply(wm.MANUAL)
    assert wm.current() == wm.MANUAL and not s.ad_post.enabled and s.sales_brain.mode == "suggest"
    wm.apply(wm.AUTO)
    assert wm.current() == wm.AUTO and s.ad_post.enabled and s.sales_brain.mode == "auto"
    s.sales_brain.mode = "suggest"
    assert wm.current() == wm.MIXED


def test_manual_mode_new_order_waits_for_your_link(env):
    import modules.work_mode as wm
    wm.apply(wm.MANUAL)
    env.run(env.orx.handle_order_paid(NS(id="MAN00001", chat_id=777, buyer_username="Vasya", price=500,
                                         description="Реклама, пост 24 часа")))
    assert "Пришлите сюда, в этот чат, текст рекламного поста" in fp_texts(env)[-1]   # обычный ответ после оплаты
    assert not env.ad.get("MAN00001").get("post")                                     # автопубликация не начата
    assert "просто пришлите мне ссылку" in env.admin[-1]                             # карточка: пост публикуете вы
    env.buyer("Мой пост")                                                             # бот сам ничего не собирает
    assert env.bot.channel_posts() == []
    status, text = asyncio.run(env.ad.attach_link("MAN00001", "https://t.me/mychan/5"))
    assert status == "sent" and "по истечении 24 часов" in fp_texts(env)[-1]


def test_switch_to_manual_finishes_started_orders(env):
    import modules.work_mode as wm
    env.pay("FIN00001", "Пост 24ч")
    env.buyer("Текст поста")
    wm.apply(wm.MANUAL, in_flight="finish")                    # бот доводит начатое
    env.buyer("готово"); env.buyer("да")
    assert len(env.bot.channel_posts()) == 1


def test_switch_to_manual_hands_over_started_orders(env):
    import modules.work_mode as wm
    env.pay("HND00001", "Пост 24ч")
    env.buyer("Текст поста")
    wm.apply(wm.MANUAL, in_flight="manual")                    # передать вам
    env.buyer("готово"); env.buyer("да")
    assert env.bot.channel_posts() == []
    assert env.ad.get("HND00001")["post"]["stage"] == "manual"
    assert [e["order_id"] for e in env.ad.manual_waiting()] == ["HND00001"]


def test_back_to_auto_new_orders_are_automatic(env):
    import modules.work_mode as wm
    wm.apply(wm.MANUAL)
    wm.apply(wm.AUTO)
    env.pay("AUT00001", "Пост 24ч")
    env.buyer("Реклама нашего канала"); env.buyer("готово"); env.buyer("да")
    assert len(env.bot.channel_posts()) == 1
