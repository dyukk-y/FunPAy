"""
🔔 Вызов владельца — только в шести случаях (раздел 6 задания). Всё остальное — в ежедневную сводку.

  1. golden_key отклонён                       GOLDEN_KEY
  2. спор, модератор/поддержка/арбитраж, ограничение аккаунта   DISPUTE
  3. возврат больше лимита                     REFUND_LIMIT
  4. потеряны права в канале                   CHANNEL
  5. FunPay изменил страницу, запасной разбор не помог          LAYOUT
  6. нет места на диске / памяти, база не восстановилась        RESOURCES

Правила:
  • одно сообщение с кнопкой решения; тот же случай (и тот же заказ/чат) — не чаще раза в 6 часов;
  • пока владелец не ответил, бот делает всё остальное; если случай мешает выполнять заказы
    (нет прав в канале) — выключает рекламные лоты, предупреждает покупателей в работе и включает
    лоты обратно сам, когда всё восстановилось;
  • «тихий режим» (автономия включена) — прочие уведомления не приходят, они в сводке (core/digest.py).
"""
from __future__ import annotations

import html
import re
import time
from typing import Dict, List, Optional

from utils.logger import logger

GOLDEN_KEY, DISPUTE, REFUND_LIMIT, CHANNEL, LAYOUT, RESOURCES = (
    "golden_key", "dispute", "refund_limit", "channel", "layout", "resources")
CASES = {
    GOLDEN_KEY: "golden_key не принимается",
    DISPUTE: "спор / модератор / ограничение аккаунта",
    REFUND_LIMIT: "возврат больше лимита",
    CHANNEL: "нет прав в канале",
    LAYOUT: "FunPay изменил страницу",
    RESOURCES: "проблемы хостинга",
}
REPEAT_SEC = 6 * 3600


def _db():
    from modules import ad_orders
    return ad_orders._store().db()


# База не пишется (диск полон, случай 6) — состояние вызовов держим в памяти, чтобы правило
# «не чаще раза в 6 часов» работало и тогда; запишется в базу при следующем удачном сохранении
_mem: Dict[str, object] = {}


def _kv_get(key: str, default=None):
    if key in _mem:
        return _mem[key]
    try:
        v = _db().kv_get(key)
        return default if v is None else v
    except Exception:
        return default


def _kv_set(key: str, value) -> None:
    try:
        _db().kv_set(key, value)
        _mem.pop(key, None)
    except Exception as e:
        _mem[key] = value
        logger.warning(f"alerts: база не пишется ({type(e).__name__}) — помню в памяти")


def _log(kind: str, detail: str, order_id: Optional[str] = None) -> None:
    try:
        from core import decisions
        decisions.log(order_id, kind, detail)
    except Exception:
        pass


def strip_html(text: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", text or "")).strip()


# ─── Тихий режим ────────────────────────────────────────────────────────────

def quiet() -> bool:
    """Автономия включена и владелец не просил присылать всё подряд → только шесть случаев и сводка."""
    try:
        from core import simple
        if simple.on():
            return False            # простой режим: сообщения покупателей и продажи — сразу вам
        from config.settings import config_manager
        au = config_manager.settings.autonomy
        return bool(au.enabled and au.quiet_owner)
    except Exception:
        return False


def _simple_silent() -> bool:
    try:
        from core import simple
        return simple.on()
    except Exception:
        return False


def note(kind: str, text: str, order_id: Optional[str] = None) -> None:
    """В ежедневную сводку (раздел «что было без вас»)."""
    _log(f"digest_{kind}", strip_html(text)[:500], order_id)


async def inform(text: str, markup=None, *, kind: str = "info", order_id: Optional[str] = None,
                 force: bool = False) -> bool:
    """Обычное сообщение владельцу: в тихом режиме — только в сводку. → отправлено ли сейчас."""
    if _simple_silent():
        logger.info(f"🟢 простой режим — служебное сообщение не отправляю ({kind}): {strip_html(text)[:120]}")
        return False
    if quiet() and not force:
        note(kind, text, order_id)
        return False
    from modules.notifications import _send_to_all
    await _send_to_all(text, markup)
    return True


# ─── Вызов владельца ────────────────────────────────────────────────────────

def active() -> Dict[str, dict]:
    """Нерешённые вызовы: {"case:key": {"case", "key", "since", "text"}}."""
    d = _kv_get("alerts_active", {})
    return dict(d) if isinstance(d, dict) else {}


def _save_active(d: Dict[str, dict]) -> None:
    _kv_set("alerts_active", d)


def is_active(case: str, key: str = "") -> bool:
    return f"{case}:{key}" in active()


def default_markup(case: str, key: str = ""):
    """Кнопка решения по умолчанию для случая."""
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
    b = {
        GOLDEN_KEY: [("🔑 Прислать новый golden_key", "gk:ask")],
        CHANNEL: [("🔄 Проверить канал", "ap:check")],
        LAYOUT: [("🔄 Проверить снова", f"al:check:{case}"), ("✅ Понятно", f"al:ok:{case}:{key}")],
        RESOURCES: [("✅ Понятно", f"al:ok:{case}:{key}")],
        DISPUTE: [("✅ Разобрался", f"al:ok:{case}:{key}")],
    }.get(case, [("✅ Понятно", f"al:ok:{case}:{key}")])
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=t, callback_data=cb[:64])
                                                  for t, cb in b]])


async def call_owner(case: str, text: str, markup=None, *, key: str = "", order_id: Optional[str] = None) -> bool:
    """Позвать владельца. Тот же случай с тем же key — не чаще раза в 6 часов. → отправлено ли."""
    if case not in CASES:
        raise ValueError(f"неизвестный случай вызова: {case}")
    if case != GOLDEN_KEY and _simple_silent():
        # Простой режим: из вызовов остаётся только golden_key — без него не работают онлайн и пересылка
        logger.info(f"🟢 простой режим — вызов «{CASES[case]}» не отправляю: {strip_html(text)[:120]}")
        return False
    k = f"{case}:{key}"
    now = time.time()
    last = float(_kv_get(f"alert_last:{k}", 0) or 0)
    acts = active()
    acts.setdefault(k, {"case": case, "key": key, "since": now})
    acts[k]["text"] = strip_html(text)[:300]
    _save_active(acts)
    if now - last < REPEAT_SEC:
        logger.info(f"🔔 {CASES[case]}: уже сообщал {int((now - last) // 60)} мин назад — не повторяю")
        return False
    if markup is None:
        markup = default_markup(case, key)
    markup = with_stop_button(markup)
    from modules.notifications import _send_to_all
    head = f"🔔 <b>Нужно ваше решение</b> · <i>{html.escape(CASES[case])}</i>\n\n"
    delivered = await _send_to_all(head + text, markup)
    if not delivered:
        # Telegram недоступен — не считаем, что сообщили: самопроверка (core/selfcheck.py) повторит
        acts = active()
        if k in acts:
            acts[k]["undelivered"] = text
            _save_active(acts)
        logger.warning(f"🔔 Вызов владельца ({CASES[case]}) не доставлен — повторю, когда Telegram ответит")
        return False
    _kv_set(f"alert_last:{k}", now)
    acts = active()
    if k in acts and acts[k].pop("undelivered", None) is not None:
        _save_active(acts)
    _log(f"alert:{case}", strip_html(text)[:500], order_id)
    logger.warning(f"🔔 Вызов владельца ({CASES[case]}): {strip_html(text)[:200]}")
    return True


def with_stop_button(markup):
    """Пока работает автономия — под сообщением владельцу кнопка «✋ Ручной режим» (мгновенно выключает)."""
    try:
        from config.settings import config_manager
        if not config_manager.settings.autonomy.enabled:
            return markup
        from aiogram.types import InlineKeyboardMarkup

        from bot.handlers.work_mode import STOP_CB, stop_button_row
        rows = [list(r) for r in (markup.inline_keyboard if markup is not None else [])]
        if any(getattr(b, "callback_data", None) == STOP_CB for r in rows for b in r):
            return markup
        return InlineKeyboardMarkup(inline_keyboard=rows + [stop_button_row()])
    except Exception as e:
        logger.debug(f"alerts: кнопка ручного режима: {e}")
        return markup


def markup_for(case: str, key: str = ""):
    """Кнопки для повторной доставки вызова (разметку в базе не храним)."""
    if case == REFUND_LIMIT and key:
        from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
        return InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="↩️ Вернуть деньги", callback_data=f"rf:do:{key}"),
            InlineKeyboardButton(text="✋ Не возвращать", callback_data=f"rf:no:{key}")]])
    return default_markup(case, key)


async def retry_undelivered() -> int:
    """Повторить вызовы, которые не дошли (Telegram был недоступен). → сколько доставлено."""
    n = 0
    for k, a in list(active().items()):
        text = a.get("undelivered")
        if text:
            n += bool(await call_owner(a["case"], text, markup_for(a["case"], a.get("key", "")), key=a.get("key", "")))
    return n


async def resolve(case: str, key: str = "", why: str = "") -> bool:
    """Случай разрешился (владелец ответил или всё восстановилось само). Лоты, выключенные из-за него, —
    обратно в продажу. → был ли вызов активен."""
    k = f"{case}:{key}"
    acts = active()
    was = acts.pop(k, None)
    if was is None:
        if _lots(case) and not any(a.get("case") == case for a in acts.values()):
            await resume_lots(case)          # вызов уже снят, а лоты остались выключенными — включаем
        return False
    _save_active(acts)
    _kv_set(f"alert_last:{k}", 0)
    note("alert_resolved", f"{CASES.get(case, case)}: решено" + (f" — {why}" if why else ""))
    logger.info(f"🔔 {CASES.get(case, case)}: решено{(' — ' + why) if why else ''}")
    await resume_lots(case)
    if case == DISPUTE and key:
        try:
            from modules import ad_autopost
            await ad_autopost.release_chat(key)
        except Exception as e:
            logger.warning(f"alerts: снять паузу с чата {key}: {e}")
    return True


# ─── Лоты, которые нельзя выполнить ─────────────────────────────────────────

def _lots(case: str) -> List[dict]:
    v = _kv_get(f"alert_lots:{case}", [])
    return [x for x in v if isinstance(x, dict) and "lot" in x] if isinstance(v, list) else []


async def _ad_lot_ids(client) -> List[int]:
    import asyncio

    from utils.ad_duration import is_ad_lot
    loop = asyncio.get_running_loop()
    profile = await loop.run_in_executor(None, client.account.get_user, client.account.id)
    out = []
    for _subcat, lots in (profile.get_sorted_lots(2) or {}).items():
        for lot_id, lot in lots.items():
            if is_ad_lot(getattr(lot, "description", None) or getattr(lot, "title", "") or ""):
                out.append(int(lot_id))
    return out


async def pause_lots(case: str, lot_ids: Optional[List[int]] = None) -> List[int]:
    """Выключить рекламные лоты на время случая (новые покупатели не оплатят то, что бот не выполнит)."""
    from core.funpay_client import accounts_manager
    from modules.auto_deactivation import deactivate_lot
    paused = _lots(case)
    done = []
    for cl in accounts_manager.connected_clients():
        try:
            ids = lot_ids if lot_ids is not None else await _ad_lot_ids(cl)
        except Exception as e:
            logger.warning(f"alerts: не получил лоты [{cl.alias}]: {e}")
            continue
        for lid in ids:
            if any(x["lot"] == lid for x in paused):
                continue
            if await deactivate_lot(str(lid), client=cl, force=True):
                paused.append({"lot": lid, "acc": cl.index})
                done.append(lid)
    _kv_set(f"alert_lots:{case}", paused)
    if done:
        note("lots_paused", f"{CASES.get(case, case)}: выключил лоты {', '.join(map(str, done))} до восстановления")
    return done


async def resume_lots(case: str) -> List[int]:
    from core.funpay_client import accounts_manager
    from modules.auto_deactivation import activate_lot
    paused = _lots(case)
    if not paused:
        return []
    left, back = [], []
    for x in paused:
        cl = accounts_manager.get(x.get("acc", -1)) or accounts_manager.active()
        if cl is not None and await activate_lot(str(x["lot"]), client=cl):
            back.append(x["lot"])
        else:
            left.append(x)
    _kv_set(f"alert_lots:{case}", left)
    if back:
        note("lots_resumed", f"{CASES.get(case, case)}: лоты {', '.join(map(str, back))} снова в продаже")
    return back


async def resume_orphan_lots() -> List[int]:
    """Лоты, выключенные из-за случая, который уже решён (включить не вышло сразу), — повторить."""
    back = []
    acts = active()
    for case in CASES:
        if _lots(case) and not any(a.get("case") == case for a in acts.values()):
            back += await resume_lots(case)
    return back


def paused_lots() -> Dict[str, list]:
    return {c: _lots(c) for c in CASES}


# ─── Касание владельца (для доли заказов без человека в сводке) ─────────────

def touch(order_id: Optional[str], why: str) -> None:
    """Владелец вмешался в заказ (нажал кнопку, прислал ссылку, решил возврат)."""
    if order_id:
        _log("owner_touch", why, order_id)


# ─── Подписки ───────────────────────────────────────────────────────────────

_installed = False


def install() -> None:
    """FunPay снова подключился → вызов «golden_key» решён сам."""
    global _installed
    if _installed:
        return
    _installed = True
    from core.event_bus import event_bus

    async def _on_connected(_cl=None) -> None:
        await resolve(GOLDEN_KEY, why="FunPay снова подключён")
    event_bus.subscribe("funpay_connected", _on_connected)
