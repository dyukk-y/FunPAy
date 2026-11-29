"""
🤖/✋ Режим работы: автоматический или ручной — переключается одной кнопкой когда угодно.

🤖 Автоматический:
  • реклама: бот сам собирает пост у покупателя в чате FunPay, публикует в канал,
    отправляет ссылку и срок, удаляет по истечении срока;
  • автоответы: уверен — отвечает сам (вашими словами), не уверен — присылает вам варианты.

✋ Ручной:
  • реклама: бот присылает вам карточку заказа, пост публикуете вы и присылаете боту
    ссылку — он отправит её покупателю со сроком (и по-прежнему ответит после подтверждения);
  • автоответы: бот ничего не отправляет сам — только предлагает готовые ответы,
    отправляете вы одной кнопкой.

В обоих режимах работают: онлайн 24/7, автоподнятие, уведомления, обучение на ваших ответах,
благодарность и просьба об отзыве после подтверждения заказа.

Режим не хранится отдельно — он определяется настройками (автопубликация + режим
автоответов), поэтому не может «разъехаться» с ними. Если вы настроили их по-разному
вручную — режим показывается как «смешанный».
"""
from __future__ import annotations

from typing import List

from config.settings import config_manager
from utils.logger import logger

AUTO, MANUAL, MIXED = "auto", "manual", "mixed"


def current() -> str:
    s = config_manager.settings
    ad_auto = s.ad_post.enabled
    replies_auto = s.sales_brain.mode == "auto"
    if ad_auto and replies_auto:
        return AUTO
    if not ad_auto and not replies_auto:
        return MANUAL
    return MIXED


def label(mode: str = "") -> str:
    return {AUTO: "🤖 Автоматический", MANUAL: "✋ Ручной", MIXED: "🔀 Смешанный"}[mode or current()]


def describe(mode: str) -> List[str]:
    if mode == AUTO:
        return ["📣 Реклама: бот сам собирает пост в чате FunPay, публикует в канал, отправляет ссылку и срок, "
                "удаляет пост по сроку",
                "🧠 Автоответы: уверен — отвечает сам, не уверен — присылает вам варианты"]
    return ["📣 Реклама: бот присылает вам карточку заказа, пост публикуете вы и присылаете боту ссылку — "
            "он отправит её покупателю со сроком",
            "🧠 Автоответы: бот ничего не отправляет сам — только предлагает готовые ответы, вы жмёте номер"]


def apply(mode: str, in_flight: str = "finish") -> str:
    """
    Переключить режим. in_flight — что делать с заказами рекламы, которые бот сейчас ведёт сам
    (при переходе на ручной): «finish» — довести автоматически, «manual» — передать вам.
    → короткий отчёт.
    """
    from modules import ad_autopost as ap
    s = config_manager.settings
    if mode == AUTO:
        s.ad_post.enabled = True
        s.ad_flow.enabled = True
        s.sales_brain.mode = "auto"
    else:
        s.ad_post.enabled = False
        s.ad_flow.enabled = True          # карточки заказов и отправка ссылки покупателю остаются
        s.sales_brain.mode = "suggest"
    config_manager.save()
    note = ""
    if mode == MANUAL:
        orders = ap.in_flight_orders()
        if orders and in_flight == "manual":
            for e in orders:
                ap.to_manual(e["order_id"])
            note = f" Заказы в работе ({len(orders)}) переданы вам — пришлите по ним ссылки на посты."
        elif orders:
            note = f" Заказы, которые бот уже ведёт ({len(orders)}), он доведёт сам; новые — вручную."
    logger.info(f"Режим работы: {label(mode)}.{note}")
    return f"Режим: {label(mode)}.{note}"
