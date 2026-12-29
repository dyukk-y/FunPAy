"""
Автоответ на отзывы по звёздам.

Контекстные переменные: $order_id, $stars, $review_text (доп. к базовым)
"""
from __future__ import annotations

import asyncio

from config.settings import config_manager
from core.event_bus import Event, event_bus
from core.funpay_client import accounts_manager
from utils.logger import logger


def _truncate_review_text(text: str, max_chars: int = 999, max_lines: int = 10) -> str:
    """
    Обрезает текст до лимитов FunPay для ответов на отзывы:
      - не более 999 символов
      - не более 10 строк

    Обрезает по границе предложения (. ! ?) или строки, как делает Cardinal.
    """
    # Обрезаем по количеству строк
    lines = text.splitlines()
    if len(lines) > max_lines:
        text = "\n".join(lines[:max_lines])

    # Обрезаем по количеству символов
    if len(text) <= max_chars:
        return text

    truncated = text[:max_chars]
    # Ищем последнюю границу предложения
    for sep in (".", "!", "?", "\n"):
        pos = truncated.rfind(sep)
        if pos > max_chars // 2:  # отрезаем не больше половины
            return truncated[:pos + 1].strip()

    # Крайний случай — просто режем по символу
    return truncated.strip()


def ad_facts(order_id: str) -> str:
    """Факты по заказу рекламы для ответа на плохой отзыв (без оценок и обещаний)."""
    try:
        from modules import ad_orders
        e = ad_orders.get(order_id) or {}
    except Exception:
        return ""
    p = e.get("post") or {}
    if not p.get("published_ts") or not p.get("link"):
        return ""
    import time as _t
    when = _t.strftime("%d.%m.%Y %H:%M", _t.gmtime(float(p["published_ts"]) + 3 * 3600))
    stood = ""
    if p.get("deleted_ts"):
        stood = f" и простоял {max(1, round((float(p['deleted_ts']) - float(p['published_ts'])) / 3600))} ч"
    return f"Пост по заказу был опубликован в канале {when} МСК{stood}."


@event_bus.on(Event.NEW_REVIEW)
async def handle_review(review) -> None:
    try:
        await _handle_review(review)
    except Exception as e:
        logger.exception(f"review_reply: {e}")


async def _handle_review(review) -> None:
    cfg = config_manager.settings.auto_review_reply
    autonomy_on = bool(config_manager.settings.autonomy.enabled)
    if not cfg.enabled and not autonomy_on:
        return
    # Чей отзыв: системное сообщение «Покупатель X написал отзыв к заказу #ID» → заказ с FunPay.
    # Ваш отзыв продавцу (вы покупатель) не трогаем: ответ через send_review ПЕРЕЗАПИСАЛ бы ваш отзыв.
    from core import deal_side
    info = await deal_side.review_info(review)
    if info is None:
        return
    order_id, stars = info.order_id, info.stars
    if info.mine:
        logger.info(f"🛍 Отзыв к заказу #{order_id} — это ваш отзыв продавцу (вы покупатель): бот его не трогает")
        return
    if not info.verified:
        logger.warning(f"🔐 Отзыв к заказу #{order_id}: FunPay не подтвердил, что заказ ваш — без ответа")
        return
    if not (1 <= stars <= 5):
        logger.info(f"review_reply: у отзыва к заказу #{order_id} нет оценки — без ответа")
        return
    if info.reply and not info.reply_by_bot:
        logger.info(f"review_reply: на отзыв к заказу #{order_id} вы уже ответили сами — не перезаписываю")
        return
    autonomy_bad = autonomy_on and 1 <= stars <= 3
    if not cfg.enabled and not autonomy_bad:
        return

    text = {1: cfg.reply_1, 2: cfg.reply_2, 3: cfg.reply_3,
            4: cfg.reply_4, 5: cfg.reply_5}[stars]
    if autonomy_bad:
        # Раздел 5: плохой отзыв — вежливый ответ по фактам, без возврата; строка в сводку
        facts = ad_facts(order_id)
        text = ("Спасибо за отзыв. " + (facts + " " if facts else "")
                + "Жаль, что остались недовольны — напишите нам в чат, обязательно разберёмся.")
        from core import decisions
        decisions.log(order_id, "digest_bad_review", f"{stars}★: {(info.text or '')[:200]}")
    if not text:
        return

    # Отвечаем через аккаунт, на который пришёл отзыв (мультиаккаунт)
    client = accounts_manager.client_for(review)
    if client.account is None:
        return

    # Подстановка переменных (send_review — не send_message, делаем sub вручную)
    from utils.variables import substitute
    text = substitute(
        text,
        username=info.buyer,
        order_id=order_id,
        stars=str(stars),
        review_text=info.text,
    )

    # Ограничения FunPay: 999 символов, 10 строк. Превышение → ошибка API.
    text = _truncate_review_text(text)
    if not text.strip():
        return

    # Ответ продавца на отзыв — тот же метод send_review (как в FunPay Cardinal).
    loop = asyncio.get_running_loop()
    try:
        await loop.run_in_executor(None, client.account.send_review, order_id, text)
        logger.info(f"review_reply → заказ {order_id} ({stars}★)")
    except Exception as e:
        logger.warning(f"review_reply ({order_id}): {e}")
