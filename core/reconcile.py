"""
🔄 Сверка с FunPay: правду определяет FunPay, события только ускоряют реакцию.

Раньше бот узнавал о заказах только из событий опроса. Заказ, оплаченный пока бот
был выключен (перезапуск, пересборка на хостинге, сбой связи), не обрабатывался
никогда, а сообщения покупателей за это время пропадали.

Теперь при подключении и затем каждые 3 минуты:
  1. Берём все оплаченные незакрытые заказы со страницы продаж (все страницы).
     Заказа нет в базе → запускаем обычный путь (как будто пришло событие оплаты).
     Самый первый запуск: старые заказы, где продавец уже ответил после оплаты,
     вносим как «ведёт человек» и не трогаем.
  2. По активным чатам (заказы рекламы в работе) дочитываем историю после последнего
     обработанного сообщения и прогоняем пропущенные сообщения через обычную обработку.

Дубли исключены: «заказ уже видели» и «до какого сообщения дочитан чат» хранятся в
data/state.db и проверяются атомарно — и для событий опроса, и для сверки.
"""
from __future__ import annotations

import asyncio
import time
from typing import Any, List, Optional

from utils.logger import logger

INTERVAL_SEC = 180
FIRST_DELAY_SEC = 20
MAX_PAGES = 20
ACTIVE_STAGES = ("pending", "collect", "confirm", "ready", "approval", "queued", "failed", "paused")

_tasks: dict = {}


def _db():
    from core.state_db import default_db
    return default_db()


def acc_key(cl) -> int:
    """Ключ аккаунта в базе — ID аккаунта FunPay (индекс в списке может меняться)."""
    for v in (getattr(cl, "own_id", None), getattr(getattr(cl, "account", None), "id", None)):
        try:
            if v:
                return int(v)
        except (TypeError, ValueError):
            pass
    return -1 - int(getattr(cl, "index", 0) or 0)


# ──────────────────────────────────────────────────────────────────────────────
# Заказы: «уже видели»
# ──────────────────────────────────────────────────────────────────────────────

def claim_order(cl, order_id: str, mode: str = "auto") -> bool:
    """True — заказ видим впервые (и он отмечен). Атомарно: событие и сверка не обработают его дважды."""
    db = _db()
    with db._lock:
        if db.query("SELECT 1 FROM seen_orders WHERE acc=? AND order_id=?", (acc_key(cl), str(order_id))):
            return False
        db.write([("INSERT OR IGNORE INTO seen_orders (acc, order_id, ts, mode) VALUES (?,?,?,?)",
                   (acc_key(cl), str(order_id), time.time(), mode))])
        return True


def order_mode(cl, order_id: str) -> Optional[str]:
    rows = _db().query("SELECT mode FROM seen_orders WHERE acc=? AND order_id=?", (acc_key(cl), str(order_id)))
    return rows[0][0] if rows else None


# ──────────────────────────────────────────────────────────────────────────────
# Сообщения: «до какого дочитан чат»
# ──────────────────────────────────────────────────────────────────────────────

def chat_mark(cl, chat_id) -> Optional[int]:
    rows = _db().query("SELECT last_id FROM chat_marks WHERE acc=? AND chat_id=?", (acc_key(cl), str(chat_id)))
    return int(rows[0][0]) if rows else None


def set_chat_mark(cl, chat_id, last_id: int) -> None:
    _db().write([("INSERT INTO chat_marks (acc, chat_id, last_id, ts) VALUES (?,?,?,?) "
                  "ON CONFLICT(acc, chat_id) DO UPDATE SET last_id=excluded.last_id, ts=excluded.ts",
                  (acc_key(cl), str(chat_id), int(last_id), time.time()))])


def claim_message(cl, chat_id, msg_id) -> bool:
    """True — сообщение ещё не обрабатывали (и отметка сдвинута). Сообщения без номера пропускаем как есть."""
    try:
        mid = int(msg_id or 0)
    except (TypeError, ValueError):
        return True
    if mid <= 0 or chat_id in (None, ""):
        return True
    db = _db()
    with db._lock:
        cur = chat_mark(cl, chat_id)
        if cur is not None and mid <= cur:
            return False
        set_chat_mark(cl, chat_id, mid)
        return True


# ──────────────────────────────────────────────────────────────────────────────
# Сверка
# ──────────────────────────────────────────────────────────────────────────────

def _fetch_paid(account) -> List[Any]:
    """Все оплаченные незакрытые заказы (все страницы списка продаж)."""
    out, start = [], None
    for _ in range(MAX_PAGES):
        res = account.get_sales(start_from=start, include_paid=True, include_closed=False,
                                include_refunded=False, state="paid")
        nxt, orders = res[0], res[1]
        for o in orders or []:
            st = getattr(getattr(o, "status", None), "name", str(getattr(o, "status", "")))
            if st in ("PAID", "", "None"):
                out.append(o)
        if not nxt or not orders:
            break
        start = nxt
    return out


def _seller_replied(cl, order) -> bool:
    """Продавец уже писал покупателю после оплаты этого заказа? Не смогли проверить — считаем «да» (не трогаем)."""
    try:
        chat_id = cl.order_chat_id(order)
        msgs = cl.account.get_chat_history(chat_id)
    except Exception as e:
        logger.debug(f"reconcile: история для #{getattr(order, 'id', '?')} не получена: {e}")
        return True
    oid = str(getattr(order, "id", ""))
    paid_at = None
    for m in msgs or []:
        if paid_at is None and f"#{oid}" in (getattr(m, "text", "") or "") and "оплатил" in (getattr(m, "text", "") or ""):
            paid_at = int(getattr(m, "id", 0) or 0)
    if paid_at is None:
        return True                     # оплата за пределами последних 100 сообщений — заказ старый
    me = acc_key(cl)
    return any(int(getattr(m, "id", 0) or 0) > paid_at and getattr(m, "author_id", None) == me for m in msgs)


def _active_chats(cl) -> List[Any]:
    try:
        from modules import ad_orders as ad
        with ad._lock:
            entries = list(ad._load().values())
    except Exception as e:
        logger.debug(f"reconcile: заказы рекламы не прочитаны: {e}")
        return []
    chats = []
    for e in entries:
        p = e.get("post") or {}
        if p.get("stage") not in ACTIVE_STAGES:
            continue
        if int(e.get("acc") or 0) != int(getattr(cl, "index", 0) or 0):
            continue
        cid = e.get("chat_id")
        if cid not in (None, "", 0) and cid not in chats:
            chats.append(cid)
    return chats


async def _catch_up_chat(cl, chat_id) -> int:
    loop = asyncio.get_running_loop()
    try:
        msgs = await loop.run_in_executor(None, cl.account.get_chat_history, chat_id)
    except Exception as e:
        logger.debug(f"reconcile: история чата {chat_id} не получена: {e}")
        return 0
    msgs = sorted([m for m in msgs or [] if int(getattr(m, "id", 0) or 0) > 0], key=lambda m: int(m.id))
    if not msgs:
        return 0
    mark = chat_mark(cl, chat_id)
    if mark is None:
        set_chat_mark(cl, chat_id, int(msgs[-1].id))      # чат видим впервые — старую историю не гоняем
        return 0
    n = 0
    for m in msgs:
        if int(m.id) <= mark:
            continue
        try:
            m.chat_id = chat_id
            m._palto_acc = cl.index
        except Exception:
            pass
        await cl._process_new_message(m)                    # там же — атомарная отметка (без дублей с событиями)
        n += 1
    if n:
        logger.info(f"🔄 Сверка: в чате {chat_id} дочитано пропущенных сообщений: {n}")
    return n


async def reconcile_client(cl) -> dict:
    """Одна сверка аккаунта. Ошибки FunPay не роняют бота — просто попробуем в следующий раз."""
    stats = {"orders": 0, "human": 0, "messages": 0}
    if getattr(cl, "account", None) is None:
        return stats
    loop = asyncio.get_running_loop()
    db = _db()
    init_key = f"reconcile_init:{acc_key(cl)}"
    first = not db.kv_get(init_key, False)
    try:
        orders = await loop.run_in_executor(None, _fetch_paid, cl.account)
    except Exception as e:
        logger.info(f"🔄 Сверка заказов не удалась ({type(e).__name__}: {str(e)[:100]}) — повторю позже")
        orders = None
    if orders is not None:
        for o in orders:
            oid = str(getattr(o, "id", "") or "")
            if not oid or order_mode(cl, oid) is not None:
                continue
            if first and await loop.run_in_executor(None, _seller_replied, cl, o):
                if claim_order(cl, oid, mode="human"):
                    stats["human"] += 1
                continue
            try:
                setattr(o, "_palto_acc", cl.index)
            except Exception:
                pass
            if await cl.emit_paid_order(o, source="сверка"):
                stats["orders"] += 1
        if first:
            db.kv_set(init_key, True)
    for chat_id in _active_chats(cl):
        stats["messages"] += await _catch_up_chat(cl, chat_id)
    if stats["orders"] or stats["human"]:
        logger.info(f"🔄 Сверка: новых заказов {stats['orders']}, оставлено вам (первый запуск) {stats['human']}")
    return stats


async def _loop(cl) -> None:
    await asyncio.sleep(FIRST_DELAY_SEC)
    while getattr(cl, "_running", False):
        try:
            await reconcile_client(cl)
        except Exception as e:
            logger.warning(f"reconcile: {type(e).__name__}: {e}")
        await asyncio.sleep(INTERVAL_SEC)


def start(cl) -> None:
    """Запустить сверку для аккаунта (при подключении). Повторный вызов не плодит задачи."""
    t = _tasks.get(id(cl))
    if t is not None and not t.done():
        return
    _tasks[id(cl)] = asyncio.get_running_loop().create_task(_loop(cl), name=f"reconcile-{acc_key(cl)}")
