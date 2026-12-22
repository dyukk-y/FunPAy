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
from utils.variables import send_with_vars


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
    cfg = config_manager.settings.auto_review_reply
    stars    = int(getattr(review, "stars", 0) or 0)
    order_id = str(getattr(review, "order_id", None) or getattr(review, "id", "") or "")
    autonomy_bad = bool(config_manager.settings.autonomy.enabled) and 1 <= stars <= 3
    if not cfg.enabled and not autonomy_bad:
        return
    if not (1 <= stars <= 5) or not order_id:
        return

    text = {1: cfg.reply_1, 2: cfg.reply_2, 3: cfg.reply_3,
            4: cfg.reply_4, 5: cfg.reply_5}[stars]
    if autonomy_bad:
        # Раздел 5: плохой отзыв — вежливый ответ по фактам, без возврата; строка в сводку
        facts = ad_facts(order_id)
        text = ("Спасибо за отзыв. " + (facts + " " if facts else "")
                + "Жаль, что остались недовольны — напишите нам в чат, обязательно разберёмся.")
        from core import decisions
        decisions.log(order_id, "digest_bad_review", f"{stars}★: {(getattr(review, 'text', '') or '')[:200]}")
    if not text:
        return

    reviewer    = getattr(review, "author", "") or getattr(review, "buyer_username", "") or ""
    review_text = getattr(review, "text", "") or ""

    # Отвечаем через аккаунт, на который пришёл отзыв (мультиаккаунт)
    client = accounts_manager.client_for(review)
    if client.account is None:
        return

    # Подстановка переменных (send_review — не send_message, делаем sub вручную)
    from utils.variables import substitute
    text = substitute(
        text,
        username=reviewer,
        order_id=order_id,
        stars=str(stars),
        review_text=review_text,
    )

    # Ограничения FunPay: 999 символов, 10 строк. Превышение → ошибка API.
    text = _truncate_review_text(text)

    # Ответ продавца на отзыв — тот же метод send_review (как в FunPay Cardinal).
    # Раньше тут было stars=… — такого параметра нет, ответ не отправлялся никогда.
    loop = asyncio.get_running_loop()
    try:
        await loop.run_in_executor(None, client.account.send_review, order_id, text)
        logger.info(f"review_reply → заказ {order_id} ({stars}★)")
    except Exception as e:
        logger.warning(f"review_reply ({order_id}): {e}")
