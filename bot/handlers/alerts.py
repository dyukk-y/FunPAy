"""🔔 Кнопки вызова владельца (раздел 6): «Понятно / Разобрался», «Проверить снова»."""
from __future__ import annotations

from aiogram import F, Router, types

from bot.handlers.auth import is_admin

router = Router(name="alerts")


@router.callback_query(F.data.startswith("al:"))
async def on_alert_button(c: types.CallbackQuery) -> None:
    if not (c.from_user and is_admin(c.from_user.id)):
        await c.answer("⛔ Только для админов", show_alert=True)
        return
    from core import alerts
    parts = (c.data.split(":", 3) + ["", "", ""])[:4]
    _, what, case, key = parts
    if what == "ok":
        await alerts.resolve(case, key, "владелец отметил «понятно»")
        try:
            await c.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        await c.answer("Принято. Если повторится — напомню не раньше чем через 6 часов.", show_alert=True)
        return
    if what == "check":
        from core import selfcheck
        ok, text = await selfcheck.recheck(case)
        if ok:
            try:
                await c.message.edit_reply_markup(reply_markup=None)
            except Exception:
                pass
        await c.answer(text[:190], show_alert=True)
        return
    await c.answer()
