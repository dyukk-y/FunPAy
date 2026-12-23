"""
📒 Закрытые заказы — для счётчика «успешно продали N размещений» (дефект 14).

Счётчик в лотах прибавляет ровно столько, сколько заказов реально закрыто с прошлого обновления:
  • событие FunPay «заказ подтверждён» → запись в таблицу closed_orders (без дублей);
  • перед обновлением — сверка с FunPay (страница закрытых продаж), чтобы не потерять подтверждения,
    пришедшие, пока бот был выключен;
  • учитываются только заказы, закрытые после начала учёта: всё, что раньше, уже вошло в число в лоте.
Без новых продаж число не меняется — обновляется только дата.
"""
from __future__ import annotations

import asyncio
import time
from typing import List, Optional

from core.event_bus import Event, event_bus
from utils.logger import logger


def _db():
    from core import state_db
    return state_db.default_db()


def started() -> float:
    """Когда начался учёт (первый запуск этой версии)."""
    db = _db()
    ts = db.kv_get("sales_ledger_started")
    if not ts:
        ts = time.time()
        db.kv_set("sales_ledger_started", ts)
    return float(ts)


def record(order_id: str, ts: Optional[float] = None) -> bool:
    """Заказ закрыт. → True, если записан впервые."""
    order_id = str(order_id or "").lstrip("#")
    if not order_id:
        return False
    started()
    db = _db()
    if db.query("SELECT 1 FROM closed_orders WHERE order_id=?", (order_id,)):
        return False
    db.write([("INSERT OR IGNORE INTO closed_orders (order_id, ts, counted) VALUES (?,?,0)",
               (order_id, ts or time.time()))])
    return True


def uncounted() -> List[str]:
    return [r[0] for r in _db().query("SELECT order_id FROM closed_orders WHERE counted=0 ORDER BY ts")]


def mark_counted(order_ids: List[str]) -> None:
    if order_ids:
        _db().write([("UPDATE closed_orders SET counted=1 WHERE order_id=?", (oid,)) for oid in order_ids])


async def sync_from_funpay() -> int:
    """Сверка с FunPay: закрытые продажи после начала учёта, о которых бот не узнал (был выключен).
    → сколько добавлено. Ошибка сети — 0 (посчитаем при следующем обновлении)."""
    from core.funpay_client import accounts_manager
    since = started()
    added = 0
    for client in accounts_manager.connected_clients():
        acc = getattr(client, "account", None)
        if acc is None:
            continue
        try:
            _next, orders, *_ = await asyncio.get_running_loop().run_in_executor(
                None, lambda: acc.get_sales(state="closed"))
        except Exception as e:
            logger.info(f"sales_ledger: сверка с FunPay не удалась ({type(e).__name__}) — посчитаю в следующий раз")
            continue
        for o in orders or []:
            d = getattr(o, "date", None)
            ts = d.timestamp() if hasattr(d, "timestamp") else 0
            if ts and ts < since:
                continue                 # закрыт до начала учёта — уже в числе в лоте
            if record(getattr(o, "id", ""), ts or None):
                added += 1
    return added


@event_bus.on(Event.ORDER_CONFIRMED)
async def _on_confirmed(order) -> None:
    try:
        record(getattr(order, "id", ""))
    except Exception as e:
        logger.debug(f"sales_ledger: {e}")
