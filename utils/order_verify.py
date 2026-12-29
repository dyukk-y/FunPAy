"""
🔐 Проверка заказа на FunPay: «без оплаты — ничего».

Текст «Покупатель X оплатил заказ #…» может написать в чат кто угодно — поэтому
сообщение само по себе ничего не запускает. Перед тем как начать работу (или
ответить на подтверждение) бот спрашивает FunPay: такой заказ есть, он МОЙ (я продавец,
а не покупатель), покупатель тот же, статус — оплачен / подтверждён. Только тогда — действуем.
Продавец в ответе FunPay не указан или свой ID неизвестен — проверка не пройдена (без догадок).
"""
from __future__ import annotations

import asyncio
from typing import Iterable, Optional

from utils.logger import logger

PAID_STATES = ("PAID", "CLOSED")          # оплачен (или уже подтверждён — тоже был оплачен)
REFUND_STATES = ("REFUNDED", "PARTIALLY_REFUNDED")


def _client(acc=None):
    from core.funpay_client import accounts_manager
    if acc is not None:
        cl = accounts_manager.get(acc)
        if cl is not None:
            return cl
    return accounts_manager.active()


async def fetch(order_id: str, acc=None):
    """Полный заказ с FunPay или None (не нашли / FunPay недоступен)."""
    client = _client(acc)
    if client.account is None or not order_id:
        return None
    try:
        return await asyncio.get_running_loop().run_in_executor(None, client.account.get_order, str(order_id))
    except Exception as e:
        logger.info(f"order_verify: заказ #{order_id} не получен с FunPay: {type(e).__name__}: {str(e)[:120]}")
        return None


def _status(order) -> str:
    st = getattr(order, "status", None)
    return getattr(st, "name", str(st or ""))


async def verify(order_id: str, buyer: Optional[str] = None, states: Iterable[str] = PAID_STATES, acc=None):
    """Заказ существует, я продавец, покупатель совпадает, статус из states → заказ, иначе None."""
    order = await fetch(order_id, acc)
    if order is None:
        return None
    client = _client(acc)
    me = getattr(client.account, "id", None) or getattr(client, "own_id", None)
    if not me:
        logger.warning(f"🔐 Заказ #{order_id}: не знаю свой ID на FunPay — не могу проверить, игнорирую")
        return None
    if getattr(order, "buyer_id", None) == me:
        logger.info(f"🛍 Заказ #{order_id}: это ваша покупка (вы покупатель) — бот ничего не делает")
        return None
    if getattr(order, "seller_id", None) != me:
        logger.warning(f"🔐 Заказ #{order_id}: продавец не я — игнорирую")
        return None
    if buyer and (getattr(order, "buyer_username", "") or "").lower() != buyer.lower():
        logger.warning(f"🔐 Заказ #{order_id}: покупатель не совпадает ({buyer}) — игнорирую")
        return None
    if _status(order) not in tuple(states):
        logger.warning(f"🔐 Заказ #{order_id}: статус {_status(order)} — не подходит ({', '.join(states)})")
        return None
    return order


async def is_refunded(order_id: str, acc=None) -> Optional[bool]:
    """True — возвращён, False — нет, None — не удалось проверить."""
    order = await fetch(order_id, acc)
    if order is None:
        return None
    return _status(order) in REFUND_STATES
