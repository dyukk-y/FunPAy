"""
🕶 Теневой режим и запуск автономии (этап 5 задания).

SHADOW_DAYS дней (по умолчанию 3) бот записывает, что сделал бы сам — возврат, отказ в публикации, ответ ИИ, —
но не исполняет: заказы ведутся прежним путём, уведомления приходят как раньше. Отсчёт начинается при первом
запуске этой версии (settings.autonomy.shadow_started). Затем — один отчёт владельцу с одной кнопкой
«✅ Включить». Отчёт в любой момент — /shadow; включить раньше — там же или «🚀 Автономный» в выборе режима.
Вернуть как было — /manual (мгновенно) или /auto.
"""
from __future__ import annotations

import asyncio
import html
import re
import time
from collections import Counter
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

from utils.logger import logger

ENABLE_CB = "sh:on"
CHECK_EVERY_SEC = 600
REPORT_KV = "shadow_report_sent"
MSK_OFFSET = 3 * 3600

REFUND_REASONS = {
    "silent": "покупатель молчал", "cancel": "покупатель отменил", "content": "пост не прошёл проверку 3 раза",
    "out_of_stock": "кончились ключи автовыдачи",
}
MOD_ACTIONS = {"fix": "попросил бы исправить пост", "reject": "отказал бы в публикации",
               "wait": "пост ждал бы ИИ-проверку"}


def _settings():
    from config.settings import config_manager
    return config_manager


def _au():
    return _settings().settings.autonomy


def _db():
    from core import state_db
    return state_db.default_db()


# ─── Период ─────────────────────────────────────────────────────────────────

def started_ts() -> float:
    raw = (_au().shadow_started or "").strip()
    if not raw:
        return 0.0
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return 0.0


def ensure_started(now: Optional[float] = None) -> float:
    """Отсчёт теневого режима начинается при первом запуске (или если дата испорчена). → начало."""
    now = time.time() if now is None else now
    ts = started_ts()
    if ts and ts <= now + 60:
        return ts
    _au().shadow_started = datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="seconds")
    _settings().save()
    logger.info(f"🕶 Теневой режим: {days()} дн. бот записывает решения, но не исполняет")
    return now


def days() -> int:
    try:
        return max(0, int(_au().shadow_days or 0))
    except (TypeError, ValueError):
        return 3


def ends_ts() -> float:
    return started_ts() + days() * 86400


def enabled() -> bool:
    return bool(_au().enabled)


def recording(now: Optional[float] = None) -> bool:
    """Идёт теневой период (автономия выключена, срок не вышел)."""
    now = time.time() if now is None else now
    return not enabled() and bool(started_ts()) and now < ends_ts()


def _fmt_day(ts: float) -> str:
    return datetime.fromtimestamp(ts + MSK_OFFSET, timezone.utc).strftime("%d.%m")


def status_line(now: Optional[float] = None) -> str:
    """Строка для главного экрана, выбора режима и сводки. Пусто — автономия включена или отсчёт не начат."""
    now = time.time() if now is None else now
    if enabled() or not started_ts():
        return ""
    if now < ends_ts():
        n = min(days(), int((now - started_ts()) // 86400) + 1)
        return (f"🕶 Теневой режим: день {n} из {days()} — бот записывает, что сделал бы сам, но не исполняет. "
                f"Отчёт с кнопкой «Включить» — {_fmt_day(ends_ts())}")
    return "🕶 Теневой режим окончен — отчёт и кнопка «Включить»: /shadow"


# ─── Отчёт ──────────────────────────────────────────────────────────────────

_RUB = re.compile(r"\(([\d.,]+)\s*₽\)\s*$")


def _rub(detail: str) -> float:
    m = _RUB.search(detail or "")
    try:
        return float(m.group(1).replace(",", ".")) if m else 0.0
    except ValueError:
        return 0.0


def collect(since: float, until: float) -> Dict:
    from core import digest
    decs = digest._decisions(since, until)
    shadow = [d for d in decs if d["mode"] == "shadow"]
    au = _au()
    refunds, mods, ai, other = [], Counter(), {"answer": 0, "pass": 0}, Counter()
    day_sum: Dict[str, float] = {}
    over = 0
    for d in shadow:
        k = d["kind"]
        if k.startswith("refund:"):
            rub = _rub(d["detail"])
            day = _fmt_day(d["ts"])
            day_sum[day] = day_sum.get(day, 0.0) + rub
            if (not au.refund_auto or rub > au.refund_max_order_rub or day_sum[day] > au.refund_max_day_rub):
                over += 1
            refunds.append((k.split(":", 1)[1], rub))
        elif k.startswith("moderation:"):
            mods[k.split(":", 1)[1]] += 1
        elif k == "ai_answer":
            ai["answer" if not (d["detail"] or "").endswith("→ передал бы вам") else "pass"] += 1
        else:
            other[k] += 1
    stats = digest.collect(since, until)
    return {
        "since": since, "until": until, "orders": stats["orders"], "revenue": stats["revenue"],
        "no_human_share": stats["no_human_share"], "with_human": stats["with_human"],
        "refunds": refunds, "refunds_over_limit": over, "moderation": dict(mods), "ai": ai,
        "other": dict(other), "alerts": len(stats["alerts"]), "total": len(shadow),
    }


def readiness() -> List[Tuple[bool, str]]:
    """Что проверить перед включением: (в порядке ли, текст)."""
    s = _settings().settings
    out: List[Tuple[bool, str]] = []
    try:
        from core.funpay_client import accounts_manager
        ok = bool(accounts_manager.connected_clients())
        out.append((ok, "FunPay подключён" if ok else "FunPay не подключён — пришлите golden_key (/golden_key)"))
    except Exception:
        pass
    has_ai = bool(s.ai.api_key)
    out.append((has_ai, "Ключ ИИ есть — посты и вопросы бот проверит сам" if has_ai else
                "Нет ключа ИИ — без него в автономии посты будут ЖДАТЬ проверки и не выйдут. "
                "Добавьте: /menu → ⚙️ Все настройки → 🤖 Автоматизация → 🧠 ИИ-помощник → 🔑 Ключ"))
    if not s.ad_post.channel_id:
        out.append((False, "Канал для рекламы не задан — реклама пойдёт вручную. Задайте: /ads → 📡 Канал "
                           "или AD_CHANNEL_ID"))
    else:
        try:
            from modules import ad_channel
            ch_ok = ad_channel._channel_cache.get("ok")
            if ch_ok is not None and ad_channel._channel_cache.get("msg"):
                out.append((bool(ch_ok), "Права в канале в порядке" if ch_ok else
                            "У бота нет прав в канале — /ads → 🔄 Проверить канал"))
        except Exception:
            pass
    try:
        from utils.tg_backup import backup_key
        bk = bool(backup_key())
        out.append((bk, "Резервная копия шифруется (BACKUP_KEY)" if bk else
                    "BACKUP_KEY не задан — копия без секретов; желательно задать в панели хостинга"))
    except Exception:
        pass
    au = s.autonomy
    out.append((True, (f"Возвраты сам: до {au.refund_max_order_rub} ₽ за заказ и {au.refund_max_day_rub} ₽ в день, "
                       "больше — спросит вас") if au.refund_auto else "Возвраты: всегда спрашивает вас (REFUND_AUTO=false)"))
    out.append((True, f"Сводка каждый день в {au.digest_at} МСК; автовывод денег бот сам не включает"))
    return out


def _money(x: float) -> str:
    return f"{x:,.0f} ₽".replace(",", " ")


def render(r: Dict) -> str:
    since, until = r["since"], r["until"]
    if until < since + days() * 86400:
        n = min(days(), int((until - since) // 86400) + 1)
        head = f"🕶 <b>Теневой режим: день {n} из {days()} (с {_fmt_day(since)})</b>"
    else:
        head = f"🕶 <b>Теневой режим: {max(1, round((until - since) / 86400))} дн. ({_fmt_day(since)}–{_fmt_day(until)})</b>"
    out = [head, "Бот вёл заказы как раньше и записывал, что сделал бы сам. Вот итог.", ""]
    out.append(f"🛒 Заказов: <b>{r['orders']}</b> на {_money(r['revenue'])}")
    if r["no_human_share"] is not None:
        out.append(f"🤖 Довёл без вас: <b>{round(r['no_human_share'] * 100)}%</b>"
                   + (f" (с вами — {r['with_human']})" if r["with_human"] else ""))
    if r["refunds"]:
        total = sum(x for _, x in r["refunds"])
        by = Counter(k for k, _ in r["refunds"])
        parts = ", ".join(f"{REFUND_REASONS.get(k, k)} — {v}" for k, v in by.most_common())
        out.append(f"↩️ Вернул бы деньги: <b>{len(r['refunds'])}</b> раз на {_money(total)} ({html.escape(parts)})")
        if r["refunds_over_limit"]:
            out.append(f"   из них спросил бы вас (выше лимита): {r['refunds_over_limit']}")
    else:
        out.append("↩️ Возвратов не понадобилось бы")
    for k, v in sorted(r["moderation"].items()):
        out.append(f"🛡 {MOD_ACTIONS.get(k, k)}: {v}")
    if r["ai"]["answer"] or r["ai"]["pass"]:
        out.append(f"💬 Ответил бы покупателям по данным лота: {r['ai']['answer']}"
                   + (f", передал бы вам: {r['ai']['pass']}" if r["ai"]["pass"] else ""))
    if r["alerts"]:
        out.append(f"🔔 Вызовов вас (6 случаев): {r['alerts']}")
    rest = sum(r["other"].values())
    if rest:
        out.append(f"📝 Других решений: {rest}")
    if not r["total"]:
        out.append("Решений без вас пока не понадобилось бы." if not r["orders"] else
                   "Ни одного решения без вас не понадобилось бы — заказы прошли обычным путём.")
    out += ["", "<b>Перед включением</b>"]
    out += [("✅ " if ok else "⚠️ ") + html.escape(t) for ok, t in readiness()]
    out += ["", "После «Включить» бот работает сам и пишет вам только в 6 случаях, остальное — в сводке. "
                "Передумаете — /manual мгновенно вернёт ручной режим, /auto — автоматический без автономии."]
    return "\n".join(out)


def enable_markup():
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="✅ Включить", callback_data=ENABLE_CB)]])


def report_text(now: Optional[float] = None) -> str:
    now = time.time() if now is None else now
    since = started_ts() or (now - days() * 86400)
    return render(collect(since, now))


async def send_report(now: Optional[float] = None) -> bool:
    from modules.notifications import _send_to_all
    return bool(await _send_to_all(report_text(now), enable_markup()))


async def tick(now: Optional[float] = None) -> bool:
    """Теневой период вышел — один отчёт с кнопкой «Включить». → отправлен ли сейчас."""
    now = time.time() if now is None else now
    if enabled():
        return False
    ensure_started(now)
    if now < ends_ts():
        return False
    db = _db()
    if db.kv_get(REPORT_KV):
        return False
    if await send_report(now):
        db.kv_set(REPORT_KV, now)
        logger.info("🕶 Отчёт теневого режима отправлен владельцу")
        return True
    return False


def enable() -> str:
    """Кнопка «Включить»: автономный режим (реклама и автоответы — автоматически, решения — сами)."""
    from modules import work_mode
    res = work_mode.apply(work_mode.AUTONOMY)
    try:
        _db().kv_set(REPORT_KV, _db().kv_get(REPORT_KV) or time.time())
    except Exception:
        pass
    warn = [t for ok, t in readiness() if not ok]
    text = ("🚀 <b>Автономия включена.</b>\n\nБот ведёт заказы сам и пишет вам только в 6 случаях "
            "(спор, возврат выше лимита, golden_key, права в канале, FunPay изменился, место/память). "
            f"Всё остальное — в сводке в {html.escape(_au().digest_at)} МСК.\n\n"
            "✋ Вернуть ручной режим мгновенно — /manual\n🤖 Автоматический без автономии — /auto")
    if warn:
        text += "\n\n<b>Обратите внимание:</b>\n" + "\n".join(f"⚠️ {html.escape(t)}" for t in warn)
    logger.info(res)
    return text


_task: Optional[asyncio.Task] = None


async def _loop() -> None:
    while True:
        try:
            await tick()
        except Exception as e:
            logger.warning(f"shadow: {e}")
        await asyncio.sleep(CHECK_EVERY_SEC)


def start() -> None:
    global _task
    if _task is None or _task.done():
        try:
            if not enabled():
                ensure_started()
        except Exception as e:
            logger.warning(f"shadow: {e}")
        _task = asyncio.create_task(_loop())
