"""
↩️ Возвраты денег (раздел 5 задания, дефект 11).

refund(...) — единственная точка, через которую бот сам возвращает деньги:
  • теневой режим (автономия не включена) — решение только записывается, денег не трогаем → «shadow»;
  • REFUND_AUTO выключен или сумма выше REFUND_MAX_ORDER_RUB / дневной REFUND_MAX_DAY_RUB →
    одно сообщение владельцу с кнопкой «↩️ Вернуть» (раздел 6, случай 3) → «owner»;
  • иначе — возврат через очередь действий с ключом «<заказ>:refund»: ровно один раз, FunPay не ответил —
    повтор (и после перезапуска) → «done» / «queued».
Возврат запускается только по заказу с FunPay (ID заказа), никогда — по словам ИИ или покупателя.
"""
from __future__ import annotations

import asyncio
import html
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

from core import actions, decisions
from utils.logger import logger

MSK = timezone(timedelta(hours=3))
DONE, QUEUED, OWNER, SHADOW, ALREADY = "done", "queued", "owner", "shadow", "already"


def _cfg():
    from config.settings import config_manager
    return config_manager.settings.autonomy


def key_for(order_id: str) -> str:
    return f"{order_id}:refund"


def to_rub(value) -> float:
    try:
        return float(str(value).replace(",", ".").replace(" ", "").replace("₽", "") or 0)
    except ValueError:
        return 0.0


def day_total(now: Optional[float] = None) -> float:
    """Сумма возвратов бота за текущие сутки по МСК (выполненные и ждущие повтора)."""
    now = time.time() if now is None else now
    start = datetime.fromtimestamp(now, MSK).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    total = 0.0
    for (payload,) in actions._db().query(
            "SELECT payload FROM actions WHERE kind='fp_refund' AND status IN (?,?,?) AND created>=?",
            (actions.SENT, actions.PENDING, actions.UNKNOWN, start)):
        try:
            import json
            total += to_rub(json.loads(payload).get("amount", 0))
        except ValueError:
            pass
    return total


def status(order_id: str) -> Optional[str]:
    row = actions.get(key_for(order_id))
    return row["status"] if row else None


async def refund(order_id: str, acc: int, amount, reason: str, kind: str) -> str:
    """Решение «вернуть деньги» по заказу. → done / queued / owner / shadow / already."""
    order_id = str(order_id)
    if status(order_id) in (actions.SENT, actions.PENDING, actions.UNKNOWN):
        return ALREADY
    rub = to_rub(amount)
    if not await decisions.decide(order_id, f"refund:{kind}", f"{reason} ({rub:g} ₽)"):
        return SHADOW
    try:
        from modules import ad_autopost, ad_orders
        chat = str((ad_orders.get(order_id) or {}).get("chat_id") or "")
        if chat and ad_autopost.chat_held(chat):
            # Раздел 6, случай 2: по чату идёт спор/пишет модератор — необратимое только после владельца
            decisions.log(order_id, "refund:held_dispute", "по чату спор — возврат ждёт решения владельца")
            return OWNER
    except Exception as e:
        logger.debug(f"refunds: проверка спора: {e}")
    au = _cfg()
    why_owner = ""
    if not au.refund_auto:
        why_owner = "автовозвраты выключены (REFUND_AUTO)"
    elif rub > au.refund_max_order_rub:
        why_owner = f"сумма выше лимита на заказ ({au.refund_max_order_rub} ₽)"
    elif day_total() + rub > au.refund_max_day_rub:
        why_owner = f"за сегодня возвратов уже на {day_total():g} ₽ — лимит {au.refund_max_day_rub} ₽ в день"
    if why_owner:
        await ask_owner(order_id, acc, rub, reason, why_owner)
        return OWNER
    return await execute(order_id, acc, rub, reason)


async def execute(order_id: str, acc: int, amount, reason: str) -> str:
    """Сделать возврат (без проверки лимитов — их уже проверили или решил владелец)."""
    st, _ = await actions.run("fp_refund", key_for(order_id),
                              {"acc": acc or 0, "order_id": str(order_id), "amount": to_rub(amount), "reason": reason},
                              order_id=str(order_id))
    if st == actions.SENT:
        return DONE
    return QUEUED if st in (actions.PENDING, actions.UNKNOWN) else OWNER


async def _after_refund(order_id: str) -> None:
    """Заказ возвращён: публикации не будет, опубликованный пост — удалить (раздел 5)."""
    try:
        from modules import ad_autopost
        await ad_autopost.cancel_order(order_id, "возврат денег")
    except Exception as e:
        logger.debug(f"refunds: после возврата #{order_id}: {e}")


async def ask_owner(order_id: str, acc: int, rub: float, reason: str, why: str) -> None:
    """Раздел 6, случай 3: возврат выше лимита — одно сообщение с кнопкой (по заказу — один раз)."""
    db = actions._db()
    flag = f"refund_ask:{order_id}"
    if db.kv_get(flag):
        return
    db.kv_set(flag, {"acc": acc or 0, "amount": rub, "reason": reason, "ts": time.time()})
    try:
        from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

        from core import alerts
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text=f"↩️ Вернуть {rub:g} ₽", callback_data=f"rf:do:{order_id}"),
            InlineKeyboardButton(text="Не возвращать", callback_data=f"rf:no:{order_id}")]])
        await alerts.call_owner(alerts.REFUND_LIMIT,
                                f"↩️ <b>Нужен возврат по заказу #{html.escape(order_id)}</b> — {rub:g} ₽\n"
                                f"Причина: {html.escape(reason)}\nСам не вернул: {html.escape(why)}.",
                                kb, key=order_id, order_id=order_id)
    except Exception as e:
        logger.warning(f"refunds: сообщение владельцу: {e}")


async def owner_approved(order_id: str) -> str:
    info = actions._db().kv_get(f"refund_ask:{order_id}") or {}
    decisions.log(order_id, "refund:owner", "владелец нажал «Вернуть»")
    return await execute(order_id, info.get("acc", 0), info.get("amount", 0), info.get("reason", "решение владельца"))


# ──────────────────────────────────────────────────────────────────────────────
# Исполнитель очереди: возврат на FunPay
# ──────────────────────────────────────────────────────────────────────────────

async def _fp_refund(pl: dict) -> bool:
    client = actions._client(pl.get("acc"))
    if client is None or client.account is None:
        raise actions.Retry("FunPay не подключён")
    loop = asyncio.get_running_loop()
    try:
        await loop.run_in_executor(None, client.account.refund, pl["order_id"])
    except Exception as e:
        if not await _is_refunded(pl):          # уже возвращён (вами или раньше) — это тоже успех
            raise actions.Retry(f"FunPay не сделал возврат: {e}")
    logger.info(f"↩️ Возврат по заказу #{pl['order_id']} сделан ({pl.get('reason', '')})")
    await _after_refund(str(pl["order_id"]))   # и сразу, и при повторе из очереди (после перезапуска)
    return True


async def _is_refunded(pl: dict) -> Optional[bool]:
    client = actions._client(pl.get("acc"))
    if client is None or client.account is None:
        return None
    try:
        full = await asyncio.get_running_loop().run_in_executor(None, client.account.get_order, pl["order_id"])
    except Exception:
        return None
    st = getattr(getattr(full, "status", None), "name", str(getattr(full, "status", "")))
    return str(st).upper() == "REFUNDED"


actions.register("fp_refund", _fp_refund, _is_refunded)
