"""
🧭 Журнал решений бота и теневой режим.

Каждое самостоятельное решение (возврат молчащему покупателю, повторная публикация после сбоя и т.п.)
записывается в таблицу decisions базы state.db: когда, по какому заказу, что и почему.

Пока владелец не нажал «Включить» (settings.autonomy.enabled=False — теневой режим, этап 5 задания),
новые решения только записываются: decide() возвращает False, заказ ведётся прежним путём.
Решения, без которых заказ не выполнить (например, проверка, вышел ли пост), пишутся с mode="auto".
"""
from __future__ import annotations

import time
from typing import List, Optional

from utils.logger import logger

AUTO, SHADOW = "auto", "shadow"


def _db():
    from modules import ad_orders
    return ad_orders._store().db()


def enabled() -> bool:
    from config.settings import config_manager
    return bool(config_manager.settings.autonomy.enabled)


def log(order_id: Optional[str], kind: str, detail: str, mode: str = AUTO) -> None:
    try:
        _db().write([("INSERT INTO decisions (ts, order_id, kind, mode, detail) VALUES (?,?,?,?,?)",
                      (time.time(), order_id, kind, mode, (detail or "")[:500]))])
    except Exception as e:
        logger.debug(f"decisions: {e}")


async def decide(order_id: Optional[str], kind: str, reason: str) -> bool:
    """Записать решение. → True — исполнять (автономия включена), False — только записано (теневой режим)."""
    on = enabled()
    log(order_id, kind, reason, AUTO if on else SHADOW)
    logger.info(f"🧭 Решение по заказу #{order_id}: {kind} — {reason}" + ("" if on else " (теневой режим: только запись)"))
    return on


def recent(limit: int = 50) -> List[dict]:
    rows = _db().query("SELECT ts, order_id, kind, mode, detail FROM decisions ORDER BY id DESC LIMIT ?", (limit,))
    return [dict(zip(("ts", "order_id", "kind", "mode", "detail"), r)) for r in rows]
