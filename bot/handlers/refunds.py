"""↩️ Возврат выше лимита (раздел 6, случай 3): кнопки «Вернуть» / «Не возвращать»."""
from __future__ import annotations

import html

from aiogram import F, Router, types

from bot.handlers.auth import is_admin

router = Router(name="refunds")


@router.callback_query(F.data.startswith("rf:"))
async def on_refund_button(c: types.CallbackQuery) -> None:
    if not (c.from_user and is_admin(c.from_user.id)):
        await c.answer("⛔ Только для админов", show_alert=True)
        return
    _, what, oid = (c.data.split(":", 2) + ["", ""])[:3]
    try:
        await c.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    from core import alerts, decisions, refunds
    alerts.touch(oid, f"возврат: {what}")
    await alerts.resolve(alerts.REFUND_LIMIT, oid, "владелец ответил")
    if what == "no":
        decisions.log(oid, "refund:owner_declined", "владелец решил не возвращать")
        await c.answer("Хорошо, без возврата")
        await c.message.answer(f"Ок, возврат по заказу #{html.escape(oid)} не делаю.")
        return
    res = await refunds.owner_approved(oid)
    await c.answer()
    await c.message.answer({refunds.DONE: f"✅ Возврат по заказу #{html.escape(oid)} сделан.",
                            refunds.QUEUED: f"🕒 FunPay сейчас не отвечает — возврат по заказу #{html.escape(oid)} "
                                            "сделаю сам, как только он ответит."}.get(
        res, f"❌ Не получилось сделать возврат по заказу #{html.escape(oid)} — сделайте его на FunPay."))
