"""🤖/✋/🚀 Переключатель режима: /auto, /manual, /autonomy, кнопка в главном меню и «✋ Ручной режим»
под вызовами и сводкой. Переход на ручной — мгновенный: автономия выключается до любых вопросов."""
from __future__ import annotations

import html

from aiogram import F, Router, types
from aiogram.filters import Command
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.handlers.auth import is_admin
from modules import ad_autopost as ap
from modules import work_mode as wm

router = Router(name="work_mode")
STOP_CB = "wm:stop"           # «✋ Ручной режим» под вызовом/сводкой: мгновенно, новым сообщением


def _kb(rows) -> types.InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for row in rows:
        for text, cb in row:
            b.button(text=text, callback_data=cb)
    b.adjust(*[len(r) for r in rows])
    return b.as_markup()


def stop_button_row():
    """Ряд с кнопкой «✋ Ручной режим» для сообщений владельцу, пока работает автономия."""
    return [types.InlineKeyboardButton(text="✋ Ручной режим", callback_data=STOP_CB)]


def screen_text(extra: str = "") -> str:
    cur = wm.current()
    lines = [f"⚙️ <b>Режим работы: {wm.label(cur)}</b>", ""]
    if cur == wm.MIXED:
        lines += ["Реклама, автоответы и автономия настроены по-разному — выберите один режим, "
                  "чтобы всё было единообразно.", ""]
    for mode in wm.MODES:
        lines += [f"<b>{wm.label(mode)}</b>"] + [f"• {x}" for x in wm.describe(mode)] + [""]
    try:
        from core import shadow
        sl = shadow.status_line()
        if sl:
            lines += [html.escape(sl), ""]
    except Exception:
        pass
    lines += ["<i>Переключать можно когда угодно: /autonomy, /auto, /manual. ✋ Ручной включается мгновенно — "
              "бот сразу перестаёт решать что-либо без вас.</i>"]
    if extra:
        lines += ["", f"✅ {html.escape(extra)}"]
    return "\n".join(lines)


def screen_kb() -> types.InlineKeyboardMarkup:
    cur = wm.current()
    return _kb([[(("✅ " if cur == m else "") + wm.label(m), f"wm:set:{m}")] for m in wm.MODES]
               + [[("⬅️ В главное меню", "menu:main")]])


async def _show(target, extra: str = "", edit: bool = False) -> None:
    if edit:
        try:
            await target.edit_text(screen_text(extra), reply_markup=screen_kb())
            return
        except Exception:
            pass
    await target.answer(screen_text(extra), reply_markup=screen_kb())


async def _reply(target, text: str, kb=None, edit: bool = False) -> None:
    if edit:
        try:
            await target.edit_text(text, reply_markup=kb)
            return
        except Exception:
            pass
    await target.answer(text, reply_markup=kb)


async def go_manual(target, edit: bool) -> None:
    """Сразу ручной режим (автономия выкл.), потом — что делать с заказами, которые бот уже ведёт."""
    prev = wm.current()
    res = wm.apply(wm.MANUAL, in_flight="finish")
    try:
        from core import refunds
        await refunds.ask_held()                 # остановленные возвраты — вам кнопками
    except Exception:
        pass
    orders = ap.in_flight_orders()
    if not orders:
        await _show(target, res, edit)
        return
    names = "\n".join(f"• {html.escape(e.get('buyer') or '?')} #{e['order_id']} — {html.escape(ap.stage_line(e))}"
                      for e in orders[:8])
    text = (f"✋ <b>Ручной режим включён.</b> Автономия выключена, новые заказы ведёте вы.\n\n"
            f"Бот сейчас ведёт заказы рекламы ({len(orders)}):\n{names}\n\n"
            "Он доведёт их сам (возвраты по ним — только с вашего согласия). Или передать их вам?")
    rows = [[("✋ Передать их мне", "wm:man:manual")], [("👌 Пусть доводит сам", "wm:man:finish")]]
    if prev in wm.MODES and prev != wm.MANUAL:
        rows.append([(f"↩️ Вернуть {wm.label(prev)}", f"wm:set:{prev}")])
    await _reply(target, text, _kb(rows), edit)


def _autonomy_confirm():
    """Автономию просят раньше конца теневого режима — одно подтверждение с отчётом «что бот сделал бы»."""
    try:
        from core import shadow
        if shadow.enabled() or not shadow.recording():
            return None
        return (shadow.report_text() + "\n\n<b>Теневой режим ещё идёт.</b> Включить автономию уже сейчас?",
                shadow.enable_markup())
    except Exception:
        return None


async def _switch(target, mode: str, edit: bool) -> None:
    if mode == wm.MANUAL:
        await go_manual(target, edit)
        return
    if mode == wm.AUTONOMY:
        q = _autonomy_confirm()
        if q:
            await _reply(target, q[0], q[1], edit)
            return
        from core import shadow
        await _reply(target, shadow.enable(), None, edit)
        return
    res = wm.apply(mode)
    try:
        from core import refunds
        await refunds.ask_held()
    except Exception:
        pass
    await _show(target, res, edit)


def _admin(msg) -> bool:
    return bool(msg.from_user and is_admin(msg.from_user.id))


@router.message(Command("auto"))
async def cmd_auto(msg: types.Message) -> None:
    if _admin(msg):
        await _switch(msg, wm.AUTO, edit=False)


@router.message(Command("manual"))
async def cmd_manual(msg: types.Message) -> None:
    if _admin(msg):
        await _switch(msg, wm.MANUAL, edit=False)


@router.message(Command("autonomy"))
async def cmd_autonomy(msg: types.Message) -> None:
    if _admin(msg):
        if wm.current() == wm.AUTONOMY:
            await _show(msg, "Автономия уже включена.")
            return
        await _switch(msg, wm.AUTONOMY, edit=False)


@router.message(Command("mode"))
async def cmd_mode(msg: types.Message) -> None:
    if _admin(msg):
        await _show(msg)


@router.callback_query(F.data == "wm:menu")
async def wm_menu(c: types.CallbackQuery) -> None:
    if not _admin(c):
        await c.answer("⛔ Только для админов", show_alert=True); return
    await _show(c.message, edit=True)
    await c.answer()


@router.callback_query(F.data == STOP_CB)
async def wm_stop(c: types.CallbackQuery) -> None:
    """«✋ Ручной режим» под вызовом или сводкой: исходное сообщение не трогаем, ответ — новым."""
    if not _admin(c):
        await c.answer("⛔ Только для админов", show_alert=True); return
    if wm.current() == wm.MANUAL:
        await c.answer("Уже включён ✋ ручной режим"); return
    await go_manual(c.message, edit=False)
    await c.answer("✋ Ручной режим")


@router.callback_query(F.data.startswith("wm:set:"))
async def wm_set(c: types.CallbackQuery) -> None:
    if not _admin(c):
        await c.answer("⛔ Только для админов", show_alert=True); return
    mode = c.data.split(":")[2]
    if mode not in wm.MODES:
        await c.answer(); return
    if mode == wm.current():
        await c.answer(f"Уже включён: {wm.label(mode)}"); return
    await _switch(c.message, mode, edit=True)
    await c.answer()


@router.callback_query(F.data.startswith("wm:man:"))
async def wm_manual_inflight(c: types.CallbackQuery) -> None:
    if not _admin(c):
        await c.answer("⛔ Только для админов", show_alert=True); return
    what = c.data.split(":")[2]
    if wm.current() != wm.MANUAL:
        await c.answer("Режим уже сменили"); await _show(c.message, edit=True); return
    res = wm.apply(wm.MANUAL, in_flight="manual" if what == "manual" else "finish")
    await _show(c.message, res, edit=True)
    await c.answer("✋ Ручной режим")
