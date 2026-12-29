"""
📢 Живая карточка заказа рекламы — ОДНО сообщение вам на заказ, которое само обновляется.

  📢 Реклама · заказ #ORD00001
  👤 Vasya · 💰 700 ₽
  🛒 Telegram, Реклама, Пост в канале 1/24
  ⏱ 24 часа в канале · топ 1 ч · 📌 закреп
  ━━━━━━━━━━━━━━
  ✅ Оплачен · 08:24
  ✅ Пост получен: текст, 1 фото
  ✅ Покупатель проверил пост · 08:25
  ✅ Опубликован · 08:25 — https://t.me/…
  🔝 Топ до 09:25 · 🗑 удалю 08.12 в 08:25
  ✅ Покупателю отправлены ссылка и срок
  ⏳ Ждём, когда покупатель подтвердит заказ

Карточка правится на месте (без звука). Отдельными сообщениями (со звуком) приходит
только то, где нужно ваше действие: указать срок, опубликовать историю, сбой,
просьба покупателя об отмене, проверка поста.
"""
from __future__ import annotations

import asyncio
import html
import time
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional

from utils import ad_duration
from utils.logger import logger

MSK = timezone(timedelta(hours=3))
LINE = "━━━━━━━━━━━━━━"
DUR_PRESETS = [(12, "12 ч"), (24, "24 ч"), (48, "48 ч"), (72, "72 ч"), (24 * 7, "7 дней"),
               (ad_duration.FOREVER, "навсегда")]

_pending: Dict[str, asyncio.Task] = {}
_last: Dict[str, str] = {}          # что сейчас показано в карточке (не правим, если ничего не изменилось)
_LAST_MAX = 300                     # больше — старые записи забываем (худшее — одна лишняя правка карточки)


def _remember(order_id: str, key: str) -> None:
    _last.pop(order_id, None)        # переставляем в конец: порядок словаря = давность
    _last[order_id] = key
    while len(_last) > _LAST_MAX:
        _last.pop(next(iter(_last)))


def _t(ts: Optional[float]) -> str:
    if not ts:
        return ""
    d = datetime.fromtimestamp(ts, MSK)
    now = datetime.fromtimestamp(time.time(), MSK)
    if d.date() == now.date():
        return d.strftime("%H:%M")
    if d.date() == (now + timedelta(days=1)).date():
        return d.strftime("завтра в %H:%M")
    return d.strftime("%d.%m в %H:%M")


def _esc(x) -> str:
    return html.escape(str(x or ""))


def _a(url, text: str = "") -> str:
    """Ссылка кликабельно: «открыть пост ↗» вместо длинного адреса."""
    from utils import rich
    u = str(url or "")
    if not u:
        return ""
    if not text:
        text = "открыть ↗"
    return rich.link(text, u) if u.startswith(("https://", "http://")) else _esc(u)


def _dur_line(e: dict) -> str:
    if e.get("hours") is None:
        return "⏱ <b>Срок не указан в лоте</b> — выберите ниже 👇"
    d = ad_duration.Duration(int(e["hours"]), e.get("where") or "в канале", "", e.get("unit", ""))
    parts = [f"⏱ {ad_duration.human(d.hours, d.unit)} {_esc(d.where)}"]
    if e.get("top_hours"):
        parts.append(f"топ {e['top_hours']} ч")
    if e.get("pin"):
        parts.append("📌 закреп")
    return " · ".join(parts)


def render(e: dict) -> str:
    """Текст карточки по текущему состоянию заказа."""
    from modules import ad_autopost as ap
    p = e.get("post")
    from utils import rich
    order_url = rich.order_url(e["order_id"])
    lines = [f"📢 <b>Реклама · заказ #{_esc(e['order_id'])}</b>" + (f" {rich.link('↗', order_url)}" if order_url else ""),
             f"👤 <b>{_esc(e.get('buyer') or '?')}</b>" + (f" · 💰 <b>{_esc(e['price'])} ₽</b>" if e.get("price") else ""),
             f"🛒 {_esc(e.get('lot') or 'лот')}",
             _dur_line(e), LINE, f"✅ Оплачен · {_t(e.get('ts'))}"]
    story = (e.get("where") or "") == "в истории"
    sent = e.get("status") == "sent" or bool(e.get("sent_ts"))

    if p is None:
        # ручной режим: пост публикуете вы
        if sent:
            lines.append(f"✅ Ссылка отправлена покупателю · {_t(e.get('sent_ts'))} — {_a(e.get('link'), 'пост ↗')}")
        elif e.get("status") == "need_duration":
            lines.append(f"🔗 Ссылка получена: {_a(e.get('link'), 'пост ↗')}\n⚠️ Укажите срок — и я отправлю её покупателю")
        else:
            lines.append("⏳ <b>Пост публикуете вы</b> — когда выйдет, просто пришлите мне ссылку")
    else:
        st = p.get("stage")
        has = bool(ap.post_text(p) or p.get("images") or p.get("kind") == "repost")
        if p.get("kind") == "repost":
            lines.append(f"✅ Репост: {_a(p['repost']['link'], 'что репостнуть ↗')}")
        elif has:
            got = []
            if ap.post_text(p):
                got.append("текст")
            if p.get("images"):
                got.append(f"{len(p['images'])} фото")
            done = st not in (ap.COLLECT, ap.PENDING)
            lines.append(("✅ Пост получен: " if done else "📝 Покупатель присылает пост: ") + ", ".join(got))
        if st == ap.PENDING:
            lines.append("⏳ Ждёт, пока опубликуем предыдущий пост этого покупателя")
        elif st == ap.COLLECT and not has:
            lines.append("⏳ <b>Жду пост от покупателя</b> в чате FunPay")
        elif st == ap.CONFIRM:
            lines.append("⏳ Покупатель проверяет предпросмотр — жду «да»")
        if p.get("approved_ts"):
            lines.append(f"✅ Покупатель проверил пост · {_t(p['approved_ts'])}")
        if p.get("want_at") and st not in (ap.PUBLISHED,):
            lines.append(f"🕒 Покупатель просит опубликовать {_t(p['want_at'])}")
        if st == ap.APPROVAL:
            lines.append("🔎 <b>Ждёт вашей проверки</b>")
        elif st == ap.QUEUED:
            lines.append(f"🕒 В очереди: {_t(p.get('publish_at'))}")
        elif st in (ap.READY, ap.PUBLISHING):
            lines.append("📤 Публикую…")
        elif st == ap.FAILED:
            lines.append(f"❌ <b>Не опубликован</b>: {_esc(p.get('fail_reason'))}")
        elif st == ap.PAUSED:
            lines.append("⏸ <b>Покупатель просит отменить</b> — публикация на паузе")
        elif st == ap.CANCELLED:
            lines.append("↩️ Возврат — публикации не будет")
        elif st == ap.MANUAL:
            if story or p.get("story"):
                lines.append("📲 <b>Историю публикуете вы</b> — пришлите мне ссылку на неё")
            elif sent:
                pass
            else:
                lines.append("✍️ <b>Публикуете вы</b> — пришлите мне ссылку на пост")
        if st == ap.PUBLISHED:
            lines.append(f"✅ Опубликован · {_t(p.get('published_ts'))} — {_a(p.get('link'), 'открыть пост ↗')}")
            extra = []
            if p.get("top_until") and p["top_until"] > time.time():
                extra.append(f"🔝 топ до {_t(p['top_until'])}")
            if p.get("pinned"):
                extra.append("📌 закреплён" + (f" до {_t(p['unpin_at'])}" if p.get("unpin_at") else ""))
            if p.get("delete_at") and not p.get("deleted"):
                extra.append(f"🗑 удалю {_t(p['delete_at'])}")
            if extra:
                lines.append(" · ".join(extra))
        if sent:
            if st != ap.PUBLISHED:
                lines.append(f"✅ Ссылка: {_a(e.get('link'), 'пост ↗')}")
            lines.append(f"✅ Покупателю отправлены ссылка и срок · {_t(e.get('sent_ts'))}")
        elif e.get("status") == "need_duration":
            lines.append("⚠️ Укажите срок — и я отправлю покупателю ссылку")
        if p.get("deleted"):
            lines.append(f"🗑 Пост удалён из канала · {_t(p.get('deleted_ts'))}")

    if e.get("confirmed_ts"):
        lines.append(f"🎉 Покупатель подтвердил заказ · {_t(e['confirmed_ts'])}")
    elif sent:
        lines.append("⏳ Ждём, когда покупатель подтвердит заказ")
    return "\n".join(lines)


def keyboard(e: dict):
    """Кнопки карточки — только то, что имеет смысл сейчас."""
    from aiogram.types import InlineKeyboardButton as B, InlineKeyboardMarkup as M
    from modules import ad_autopost as ap
    oid = e["order_id"]
    rows: List[list] = []
    if e.get("hours") is None and not e.get("confirmed_ts"):
        rows.append([B(text=t, callback_data=f"ad:h:{oid}:{h}") for h, t in DUR_PRESETS[:3]])
        rows.append([B(text=t, callback_data=f"ad:h:{oid}:{h}") for h, t in DUR_PRESETS[3:]])
    p = e.get("post")
    st = p.get("stage") if p else None
    chat = [B(text="💬 Написать покупателю", callback_data=f"qr:reply:{e.get('chat_id')}@{e.get('acc', 0)}")]
    sent = e.get("status") == "sent" or bool(e.get("sent_ts"))
    # Заказ закрыт: возврат, или подтверждён и пост уже отдан (подтвердил раньше публикации — доводим пост)
    owed = (p is None and not sent) or (p is not None and st in ap.IN_FLIGHT + (ap.MANUAL, ap.PAUSED, ap.PUBLISHING))
    if st == ap.CANCELLED or (e.get("confirmed_ts") and not owed):
        if st == ap.PUBLISHED and not p.get("deleted"):
            rows.append([B(text="🗑 Удалить пост", callback_data=f"ap:del:{oid}")])
        return M(inline_keyboard=rows) if rows else None
    if p is None or st == ap.MANUAL:
        if not sent:
            rows.append([B(text="🔗 Прислать ссылку", callback_data=f"ad:link:{oid}")] + chat)
        return M(inline_keyboard=rows) if rows else None
    if st == ap.PUBLISHED:
        if not p.get("deleted"):
            rows.append([B(text="📍 Открепить" if p.get("pinned") else "📌 Закрепить",
                           callback_data=f"ap:{'unpin' if p.get('pinned') else 'pin'}:{oid}"),
                         B(text="🗑 Удалить пост", callback_data=f"ap:del:{oid}")])
        if p.get("link"):
            rows.append([B(text="👀 Открыть пост", url=p["link"])])
        return M(inline_keyboard=rows) if rows else None
    if st == ap.PAUSED:
        rows.append([B(text="▶️ Продолжить", callback_data=f"ap:resume:{oid}"),
                     B(text="✍️ Опубликую сам", callback_data=f"ap:manual:{oid}")])
    elif st == ap.FAILED:
        rows.append([B(text="🔁 Повторить", callback_data=f"ap:go:{oid}"),
                     B(text="✍️ Опубликую сам", callback_data=f"ap:manual:{oid}")])
    elif st == ap.APPROVAL:
        rows.append([B(text="✅ Опубликовать", callback_data=f"ap:ok:{oid}"),
                     B(text="🔄 Попросить переделать", callback_data=f"ap:reset:{oid}")])
    else:
        has = bool(ap.post_text(p) or p.get("images") or p.get("kind") == "repost")
        row = []
        if has and st in (ap.COLLECT, ap.CONFIRM, ap.QUEUED):
            row.append(B(text="📣 Опубликовать сейчас", callback_data=f"ap:go:{oid}"))
        row.append(B(text="✍️ Опубликую сам", callback_data=f"ap:manual:{oid}"))
        rows.append(row)
    rows.append(chat)
    return M(inline_keyboard=rows)


# ──────────────────────────────────────────────────────────────────────────────
# Отправка и обновление
# ──────────────────────────────────────────────────────────────────────────────

def _bot():
    from modules import notifications
    return notifications._bot_ref


def _admins() -> List[int]:
    from config.settings import config_manager
    return list(config_manager.settings.telegram.admin_ids)


def _quiet_skip(e: dict) -> bool:
    """Автономия (тихий режим): заказ ведёт бот — карточку не присылаем (всё есть в /ads и в сводке).
    Заказ передан вам (проверка, «опубликую сам», автоповторы закончились) — присылаем."""
    try:
        from core import alerts
        from modules import ad_fsm
        return alerts.quiet() and ad_fsm.owner(e) != ad_fsm.HUMAN
    except Exception:
        return False


async def send(order_id: str) -> None:
    """Первая отправка карточки (после оплаты)."""
    from modules import ad_orders as ad
    e = ad.get(order_id)
    bot = _bot()
    if not e or bot is None:
        return
    if _quiet_skip(e):
        return
    msgs = dict(e.get("card_msgs") or {})
    for uid in _admins():
        if str(uid) in msgs:
            continue
        try:
            kb = keyboard(e)
            m = await bot.send_message(uid, render(e), reply_markup=kb, parse_mode="HTML",
                                       disable_web_page_preview=True)
            _remember(order_id, render(e) + "|" + (kb.model_dump_json() if kb is not None else ""))
            msgs[str(uid)] = m.message_id
        except Exception as ex:
            logger.warning(f"ad_card: не отправил карточку {uid}: {ex}")
    ad.update(order_id, card_msgs=msgs, _no_card=True)


async def refresh(order_id: str) -> None:
    """Обновить карточку на месте (без звука). Нет карточки — отправить."""
    from modules import ad_orders as ad
    e = ad.get(order_id)
    bot = _bot()
    if not e or bot is None:
        return
    msgs = e.get("card_msgs") or {}
    if not msgs:
        await send(order_id)
        return
    text, kb = render(e), keyboard(e)
    key = text + "|" + (kb.model_dump_json() if kb is not None else "")
    if _last.get(order_id) == key:
        return
    _remember(order_id, key)
    lost = []
    for uid, mid in msgs.items():
        try:
            await bot.edit_message_text(text=text, chat_id=int(uid), message_id=int(mid), reply_markup=kb,
                                        parse_mode="HTML", disable_web_page_preview=True)
        except Exception as ex:
            err = str(ex).lower()
            if "not modified" in err:
                continue
            if "not found" in err or "can't be edited" in err or "message_id_invalid" in err:
                lost.append(uid)          # карточку удалили в чате — пришлём новую
            logger.debug(f"ad_card: правка карточки #{order_id}: {ex}")
    if lost:
        ad.update(order_id, card_msgs={u: m for u, m in msgs.items() if u not in lost}, _no_card=True)
        await send(order_id)


def schedule(order_id: str, delay: float = 0.7) -> None:
    """Обновить карточку чуть позже (несколько изменений подряд — одна правка)."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    old = _pending.get(order_id)
    if old and not old.done():
        return

    async def run():
        await asyncio.sleep(delay)
        _pending.pop(order_id, None)
        try:
            await refresh(order_id)
        except Exception as ex:
            logger.debug(f"ad_card refresh: {ex}")
    _pending[order_id] = loop.create_task(run())


async def flush() -> None:
    """Дождаться отложенных обновлений (для тестов и аккуратного завершения)."""
    while _pending:
        await asyncio.gather(*list(_pending.values()), return_exceptions=True)
