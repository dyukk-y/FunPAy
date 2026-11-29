"""🤖/✋ Переключатель режима: /auto, /manual, кнопка в главном меню."""
from __future__ import annotations

import html

from aiogram import F, Router, types
from aiogram.filters import Command
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.handlers.auth import is_admin
from modules import ad_autopost as ap
from modules import work_mode as wm

router = Router(name="work_mode")


def _kb(rows) -> types.InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for row in rows:
        for text, cb in row:
            b.button(text=text, callback_data=cb)
    b.adjust(*[len(r) for r in rows])
    return b.as_markup()


def screen_text(extra: str = "") -> str:
    cur = wm.current()
    lines = [f"⚙️ <b>Режим работы: {wm.label(cur)}</b>", ""]
    if cur == wm.MIXED:
        lines += ["Вы настроили рекламу и автоответы по-разному — выберите один режим, чтобы всё было единообразно.", ""]
    lines += ["<b>🤖 Автоматический</b>"] + [f"• {x}" for x in wm.describe(wm.AUTO)]
    lines += ["", "<b>✋ Ручной</b>"] + [f"• {x}" for x in wm.describe(wm.MANUAL)]
    lines += ["", "<i>В обоих режимах: онлайн 24/7, автоподнятие, уведомления, обучение на ваших ответах, "
              "благодарность и просьба об отзыве после подтверждения. Переключать можно когда угодно: "
              "/auto и /manual.</i>"]
    if extra:
        lines += ["", f"✅ {html.escape(extra)}"]
    return "\n".join(lines)


def screen_kb() -> types.InlineKeyboardMarkup:
    cur = wm.current()
    return _kb([
        [(("✅ " if cur == wm.AUTO else "") + "🤖 Автоматический", "wm:set:auto"),
         (("✅ " if cur == wm.MANUAL else "") + "✋ Ручной", "wm:set:manual")],
        [("⬅️ В главное меню", "menu:main")],
    ])


async def _show(target, extra: str = "", edit: bool = False) -> None:
    if edit:
        try:
            await target.edit_text(screen_text(extra), reply_markup=screen_kb())
            return
        except Exception:
            pass
    await target.answer(screen_text(extra), reply_markup=screen_kb())


def _inflight_question():
    orders = ap.in_flight_orders()
    if not orders:
        return None
    names = "\n".join(f"• {html.escape(e.get('buyer') or '?')} #{e['order_id']} — {html.escape(ap.stage_line(e))}"
                      for e in orders[:8])
    text = (f"✋ Переключаю на ручной режим.\n\nБот сейчас сам ведёт заказы рекламы ({len(orders)}):\n{names}\n\n"
            "Что с ними сделать? Новые заказы в любом случае пойдут вручную.")
    kb = _kb([[("🤖 Пусть бот доведёт их сам", "wm:man:finish")],
              [("✋ Передать их мне", "wm:man:manual")],
              [("❌ Не переключать", "wm:menu")]])
    return text, kb


async def _switch(target, mode: str, edit: bool) -> None:
    if mode == wm.MANUAL:
        q = _inflight_question()
        if q:
            if edit:
                try:
                    await target.edit_text(q[0], reply_markup=q[1])
                    return
                except Exception:
                    pass
            await target.answer(q[0], reply_markup=q[1])
            return
    await _show(target, wm.apply(mode), edit)


@router.message(Command("auto"))
async def cmd_auto(msg: types.Message) -> None:
    if msg.from_user and is_admin(msg.from_user.id):
        await _switch(msg, wm.AUTO, edit=False)


@router.message(Command("manual"))
async def cmd_manual(msg: types.Message) -> None:
    if msg.from_user and is_admin(msg.from_user.id):
        await _switch(msg, wm.MANUAL, edit=False)


@router.message(Command("mode"))
async def cmd_mode(msg: types.Message) -> None:
    if msg.from_user and is_admin(msg.from_user.id):
        await _show(msg)


@router.callback_query(F.data == "wm:menu")
async def wm_menu(c: types.CallbackQuery) -> None:
    if not (c.from_user and is_admin(c.from_user.id)):
        await c.answer("⛔ Только для админов", show_alert=True); return
    await _show(c.message, edit=True)
    await c.answer()


@router.callback_query(F.data.startswith("wm:set:"))
async def wm_set(c: types.CallbackQuery) -> None:
    if not (c.from_user and is_admin(c.from_user.id)):
        await c.answer("⛔ Только для админов", show_alert=True); return
    mode = c.data.split(":")[2]
    if mode == wm.current():
        await c.answer(f"Уже включён: {wm.label(mode)}"); return
    await _switch(c.message, mode, edit=True)
    await c.answer()


@router.callback_query(F.data.startswith("wm:man:"))
async def wm_manual_inflight(c: types.CallbackQuery) -> None:
    if not (c.from_user and is_admin(c.from_user.id)):
        await c.answer("⛔ Только для админов", show_alert=True); return
    res = wm.apply(wm.MANUAL, in_flight=c.data.split(":")[2])
    await _show(c.message, res, edit=True)
    await c.answer("✋ Ручной режим")
