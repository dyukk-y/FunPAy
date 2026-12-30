"""
📰 Ежедневная сводка владельцу (раздел 6 задания).

Раз в день в DIGEST_AT (МСК) — одно сообщение: заказы, выручка, возвраты, отклонённые посты, вопросы без
ответа, доля заказов без человека, состояние системы. Всё, что не входит в шесть случаев «нужен человек»
(core/alerts.py), при включённой автономии приходит сюда, а не отдельными сообщениями.

Учёт продаж — в таблице events базы state.db (не зависит от настроек аналитики):
  order_new / order_closed / order_refunded — по одной записи на заказ (дубли не пишутся).
Не пришла вовремя (бот был выключен в DIGEST_AT) — приходит при следующем запуске, за пропущенный период.
"""
from __future__ import annotations

import asyncio
import html
import json
import time
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

from core.event_bus import Event, event_bus
from utils.logger import logger

MSK = timezone(timedelta(hours=3))
CHECK_EVERY_SEC = 60
MAX_PERIOD_SEC = 7 * 86400        # пропущено много дней — сводка всё равно за неделю, не больше

# Заказ «с участием человека», если по нему было хоть одно из этого
HUMAN_KINDS = ("owner_touch", "handoff", "alert:")


def _db():
    from core import state_db
    return state_db.default_db()


# ─── Учёт продаж ─────────────────────────────────────────────────────────────

def _oid(order) -> str:
    return str(getattr(order, "id", "") or "").lstrip("#")


def record(kind: str, order_id: str, data: Optional[dict] = None, ts: Optional[float] = None) -> bool:
    """Запись о заказе (одна на заказ и вид). → True, если новая."""
    if not order_id:
        return False
    db = _db()
    if db.query("SELECT 1 FROM events WHERE order_id=? AND kind=? LIMIT 1", (order_id, kind)):
        return False
    db.write([("INSERT INTO events (ts, order_id, kind, data) VALUES (?,?,?,?)",
               (ts or time.time(), order_id, kind, json.dumps(data or {}, ensure_ascii=False)))])
    return True


def _amount(order) -> float:
    try:
        from core.refunds import to_rub
        return float(to_rub(getattr(order, "price", 0) or getattr(order, "sum", 0) or 0))
    except Exception:
        return 0.0


@event_bus.on(Event.NEW_ORDER)
async def _on_new_order(order) -> None:
    try:
        record("order_new", _oid(order), {"rub": _amount(order),
                                          "title": str(getattr(order, "description", "") or "")[:120]})
    except Exception as e:
        logger.debug(f"digest: {e}")


@event_bus.on(Event.ORDER_CONFIRMED)
async def _on_confirmed(order) -> None:
    try:
        record("order_closed", _oid(order), {"rub": _amount(order)})
    except Exception as e:
        logger.debug(f"digest: {e}")


@event_bus.on(Event.ORDER_REFUNDED)
async def _on_refunded(order) -> None:
    try:
        record("order_refunded", _oid(order), {"rub": _amount(order)})
    except Exception as e:
        logger.debug(f"digest: {e}")


# ─── Сбор цифр ──────────────────────────────────────────────────────────────

def _events(kind: str, since: float, until: float) -> List[Tuple[str, dict]]:
    rows = _db().query("SELECT order_id, data FROM events WHERE kind=? AND ts>=? AND ts<? ORDER BY ts",
                       (kind, since, until))
    out = []
    for oid, data in rows:
        try:
            out.append((oid, json.loads(data or "{}")))
        except ValueError:
            out.append((oid, {}))
    return out


def _decisions(since: float, until: float) -> List[dict]:
    rows = _db().query("SELECT ts, order_id, kind, mode, detail FROM decisions WHERE ts>=? AND ts<? ORDER BY ts",
                       (since, until))
    return [dict(zip(("ts", "order_id", "kind", "mode", "detail"), r)) for r in rows]


def _human_orders(decs: List[dict]) -> set:
    out = set()
    for d in decs:
        if d["order_id"] and any(d["kind"] == k or (k.endswith(":") and d["kind"].startswith(k)) for k in HUMAN_KINDS):
            out.add(str(d["order_id"]))
    try:   # заказ рекламы, который бот передал вам (проверка, «опубликую сам», автоповторы закончились)
        from modules import ad_fsm, ad_orders
        for oid, e in (ad_orders._load() or {}).items():
            if ad_fsm.owner(e) == ad_fsm.HUMAN:
                out.add(str(oid))
    except Exception:
        pass
    return out


def collect(since: float, until: float) -> Dict:
    new = _events("order_new", since, until)
    closed = _events("order_closed", since, until)
    refunded = _events("order_refunded", since, until)
    decs = _decisions(since, until)
    human = _human_orders(decs)
    try:   # заказы, оставленные вам при первом запуске (сверка), — тоже «с человеком»
        for (oid,) in _db().query("SELECT order_id FROM seen_orders WHERE mode='human' AND ts>=? AND ts<?",
                                  (since, until)):
            human.add(str(oid))
    except Exception:
        pass
    new_ids = {oid for oid, _ in new}
    with_human = len(new_ids & human)
    notes: Dict[str, List[str]] = {}
    for d in decs:
        k = d["kind"]
        if k.startswith("digest_"):
            notes.setdefault(k[len("digest_"):], []).append(
                (f"#{d['order_id']}: " if d["order_id"] else "") + (d["detail"] or ""))
    shadow = [d for d in decs if d["mode"] == "shadow"]
    alerts_sent = [d for d in decs if d["kind"].startswith("alert:")]
    rejected = [d for d in decs if d["kind"] in ("post_reject", "moderation_reject", "edit_reject")
                or d["kind"].startswith("moderation:reject")]
    return {
        "since": since, "until": until,
        "orders": len(new), "revenue": round(sum(x.get("rub", 0) or 0 for _, x in new), 2),
        "closed": len(closed), "closed_rub": round(sum(x.get("rub", 0) or 0 for _, x in closed), 2),
        "refunds": len(refunded), "refunds_rub": round(sum(x.get("rub", 0) or 0 for _, x in refunded), 2),
        "with_human": with_human,
        "no_human_share": (1 - with_human / len(new_ids)) if new_ids else None,
        "notes": notes, "shadow": shadow, "alerts": alerts_sent, "rejected": rejected,
    }


def system_state() -> List[str]:
    lines = []
    try:
        from utils.health import memory_line
        lines.append(f"Память: {memory_line()}")
    except Exception:
        pass
    try:
        from core.funpay_client import accounts_manager
        cls = accounts_manager.enabled_clients()
        if cls:
            ok = len(accounts_manager.connected_clients())
            lines.append(f"FunPay: подключено {ok} из {len(cls)}")
    except Exception:
        pass
    try:
        from core import actions
        waiting = _db().query("SELECT COUNT(*) FROM actions WHERE status IN (?,?)", (actions.PENDING, actions.UNKNOWN))
        n = waiting[0][0] if waiting else 0
        lines.append("Очередь действий: пусто" if not n else f"Очередь действий: ждут {n}")
    except Exception:
        pass
    try:
        from config.settings import config_manager
        if config_manager.settings.ai.api_key:
            from modules.ai_assistant import ai_calls_today
            n, limit = ai_calls_today()
            lines.append(f"ИИ: запросов сегодня {n}" + (f" из {limit}" if limit else "")
                         + (" — предел исчерпан" if limit and n >= limit else ""))
    except Exception:
        pass
    try:
        from core import breaker
        opened = [n for n, s in breaker.states().items() if s["opened_total"]]
        if opened:
            names = {"funpay": "FunPay", "telegram": "Telegram", "ai": "ИИ"}
            lines.append("Были паузы из-за ошибок: " + ", ".join(
                f"{names.get(n, n)} ×{breaker.get(n).opened_total}" for n in opened))
    except Exception:
        pass
    try:
        from core import alerts
        act = alerts.active()
        if act:
            lines.append("❗ Ждут вашего решения: " + "; ".join(alerts.CASES.get(a["case"], a["case"]) for a in act.values()))
        paused = alerts.paused_lots()
        if paused:
            lines.append(f"Лоты на паузе (включу сам после решения): {sum(len(v) for v in paused.values())}")
    except Exception:
        pass
    try:
        b = _db().kv_get("backup_uploaded") or {}
        if b:
            ago = (time.time() - float(b.get("ts", 0))) / 3600
            lines.append(f"Резервная копия: {ago:.0f} ч назад, " + ("зашифрована" if b.get("encrypted")
                                                                   else "⚠️ без секретов — задайте BACKUP_KEY"))
        else:
            import os
            if not (os.environ.get("BACKUP_KEY") or "").strip():
                lines.append("Резервная копия: ⚠️ BACKUP_KEY не задан — копия без секретов")
    except Exception:
        pass
    try:
        st = _db().kv_get("selfcheck_last") or {}
        if st:
            from core import selfcheck
            broken = selfcheck.layout_state()       # ⚠️ — только подтверждённая поломка (час подряд), не разовый сбой
            lines.append("Самопроверка FunPay: " + (f"⚠️ не читается: {', '.join(broken.get('areas', []))}"
                                                     if broken else "всё читается"))
    except Exception:
        pass
    return lines


# ─── Текст ──────────────────────────────────────────────────────────────────

NOTE_TITLES = {
    "question": "❓ Вопросы без ответа",
    "publish_failed": "📢 Посты не вышли с первой попытки",
    "cleanup_failed": "🧹 Не удалось удалить/открепить",
    "edit_unavailable": "✏️ Правки поста",
    "edit_wait": "✏️ Правки поста",
    "backup": "💾 Резервная копия",
    "update": "🔄 Обновления",
    "alert_resolved": "✅ Решено само",
    "ad": "📢 Реклама",
    "info": "ℹ️ Прочее",
}
MAX_LINES = 6


def _money(x: float) -> str:
    return f"{x:,.0f}".replace(",", " ") + " ₽"


def render(d: Dict) -> str:
    """Сводка: цифры сверху, списки — сворачиваемыми цитатами (в Telegram раскрываются по нажатию)."""
    from utils import rich
    since = datetime.fromtimestamp(d["since"], MSK)
    until = datetime.fromtimestamp(d["until"], MSK)
    period = (f"{since:%d.%m %H:%M} — {until:%d.%m %H:%M} МСК" if d["until"] - d["since"] > 26 * 3600
              else f"за сутки до {until:%d.%m %H:%M} МСК")
    out = [f"📰 <b>Сводка</b> · {period}", ""]
    out.append(f"🛒 Заказов: <b>{d['orders']}</b> на <b>{_money(d['revenue'])}</b>")
    if d["closed"]:
        out.append(f"✅ Закрыто покупателями: {d['closed']} на {_money(d['closed_rub'])}")
    out.append(f"↩️ Возвратов: {d['refunds']}" + (f" на {_money(d['refunds_rub'])}" if d["refunds"] else ""))
    if d["no_human_share"] is not None:
        share = round(d["no_human_share"] * 100)
        out.append(f"🤖 Без вашего участия: <b>{share}%</b> {rich.bar(d['no_human_share'])}"
                   + (f" (с вами — {d['with_human']})" if d["with_human"] else ""))
    if d["rejected"]:
        out.append(f"🚫 Отклонённых постов: {len(d['rejected'])}")
    if d["alerts"]:
        out.append(f"🔔 Вызовов вас: {len(d['alerts'])}")
    if d["shadow"]:
        out.append(f"👁 Теневой режим: решений записано {len(d['shadow'])} (без исполнения)")

    def section(title: str, items: List[str]) -> None:
        body = rich.lines([html.escape(x[:200]) for x in items], limit=MAX_LINES)
        out.extend(["", f"<b>{title}</b> · {len(items)}", rich.quote_html(body, expandable=len(items) > 2)])

    shown = set()
    for key, title in NOTE_TITLES.items():
        items = d["notes"].get(key)
        if not items or title in shown:
            continue
        shown.add(title)
        items = items + [x for k2, t2 in NOTE_TITLES.items() if t2 == title and k2 != key for x in d["notes"].get(k2, [])]
        section(title, items)
    rest = [k for k in d["notes"] if k not in NOTE_TITLES]
    if rest:
        section("ℹ️ Прочее", [x for k in rest for x in d["notes"][k]])
    sys_lines = system_state()
    if sys_lines:
        warn = any(("⚠️" in x or "❗" in x) for x in sys_lines)
        out += ["", "<b>⚙️ Система</b>" + (" · ⚠️ есть замечания" if warn else " · всё в порядке"),
                rich.quote_html(rich.lines([html.escape(x) for x in sys_lines]), expandable=not warn)]
    try:
        from core import shadow
        sl = shadow.status_line(d["until"])
        if sl:
            out += ["", rich.i(sl)]
    except Exception:
        pass
    return rich.fit("\n".join(out), 4000)


# ─── Расписание ─────────────────────────────────────────────────────────────

def _at() -> Tuple[int, int]:
    from config.settings import config_manager
    raw = (config_manager.settings.autonomy.digest_at or "10:00").strip()
    try:
        h, m = raw.split(":")
        h, m = int(h), int(m)
        if 0 <= h < 24 and 0 <= m < 60:
            return h, m
    except ValueError:
        pass
    return 10, 0


def last_due(now: Optional[float] = None) -> float:
    """Время последнего «срока сводки» (сегодня в DIGEST_AT или вчера), unix."""
    now = time.time() if now is None else now
    h, m = _at()
    t = datetime.fromtimestamp(now, MSK).replace(hour=h, minute=m, second=0, microsecond=0)
    if t.timestamp() > now:
        t -= timedelta(days=1)
    return t.timestamp()


async def send(since: Optional[float] = None, until: Optional[float] = None) -> bool:
    until = time.time() if until is None else until
    since = until - 86400 if since is None else since
    text = render(collect(since, until))
    from modules.notifications import _send_to_all
    from core import alerts
    return bool(await _send_to_all(text, alerts.with_stop_button(None)))


async def tick(now: Optional[float] = None) -> bool:
    """Пора — отправить сводку. → отправлена ли."""
    now = time.time() if now is None else now
    db = _db()
    due = last_due(now)
    last = float(db.kv_get("digest_last", 0) or 0)
    if last >= due:
        return False
    if not last:                        # первый запуск: начинаем отсчёт, сводку пришлём в следующий срок
        db.kv_set("digest_last", due)
        return False
    since = max(last, due - MAX_PERIOD_SEC)
    if await send(since, due if now - due < 3600 else now):
        db.kv_set("digest_last", due)
        logger.info("📰 Ежедневная сводка отправлена")
        return True
    return False


_task: Optional[asyncio.Task] = None


async def _loop() -> None:
    while True:
        try:
            await tick()
        except Exception as e:
            logger.warning(f"digest: {e}")
        await asyncio.sleep(CHECK_EVERY_SEC)


def start() -> None:
    global _task
    if _task is None or _task.done():
        _task = asyncio.get_running_loop().create_task(_loop())
