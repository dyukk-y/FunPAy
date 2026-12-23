"""🕶 Теневой режим: /shadow — отчёт «что бот сделал бы сам», кнопка «✅ Включить» — автономия (этап 5)."""
from __future__ import annotations

from aiogram import F, Router, types
from aiogram.filters import Command

from bot.handlers.auth import is_admin

router = Router(name="shadow")


@router.message(Command("shadow"))
async def cmd_shadow(msg: types.Message) -> None:
    if not (msg.from_user and is_admin(msg.from_user.id)):
        return
    from core import shadow
    if shadow.enabled():
        await msg.answer("🚀 Автономия уже включена.\n\n✋ Ручной режим — /manual\n🤖 Автоматический без автономии — /auto\n"
                         "📰 Что было за сутки — /digest")
        return
    shadow.ensure_started()
    await msg.answer(shadow.report_text(), reply_markup=shadow.enable_markup())


@router.callback_query(F.data == "sh:on")
async def on_enable(c: types.CallbackQuery) -> None:
    if not (c.from_user and is_admin(c.from_user.id)):
        await c.answer("⛔ Только для админов", show_alert=True)
        return
    from core import shadow
    try:
        await c.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    if shadow.enabled():
        await c.answer("Уже включена")
        return
    text = shadow.enable()
    await c.answer("🚀 Автономия включена")
    await c.message.answer(text)
