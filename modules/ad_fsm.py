"""
🔁 Автомат состояний заказа рекламы (раздел 4.5 задания).

Состояние заказа — p["stage"] в записи заказа (как и раньше: модули не переписаны). Здесь собрано
в одном месте то, что раньше было разбросано по if-ам планировщика:

  • TRANSITIONS — разрешённые переходы. Запрещённый переход пишется в журнал как ошибка
    (а тесты падают — см. tests/conftest.py), заказ при этом не ломается;
  • OWNER — кто ведёт заказ в этом состоянии: бот, человек (вы выбрали ручной путь: «опубликую сам»,
    проверка постов, просьба покупателя об отмене) или никто (заказ завершён);
  • timer(e) — когда и что бот сделает сам, если ничего не произойдёт. У каждого состояния, которое
    ведёт бот, таймер есть всегда — иначе заказ мог бы «зависнуть» навсегда. Это проверяет тест;
  • таблица orders в state.db — текущее состояние и ближайший таймер каждого заказа (для сводки и
    проверки «нет зависших»), events — журнал переходов.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Dict, List, Optional, Set, Tuple

from utils.logger import logger

PENDING = "pending"        # в этом чате сначала публикуется предыдущий заказ
COLLECT = "collect"        # ждём текст/фото
CONFIRM = "confirm"        # показали предпросмотр, ждём «да»
READY = "ready"            # покупатель сказал «да» — ставим в очередь / публикуем
APPROVAL = "approval"      # ждём вашего «✅ Опубликовать» (если включена проверка)
QUEUED = "queued"          # ждёт своего времени (топ другого поста / тихие часы)
PUBLISHING = "publishing"
PUBLISHED = "published"
FAILED = "failed"
MANUAL = "manual"          # вы публикуете сами и присылаете ссылку
PAUSED = "paused"          # покупатель просит отменить заказ — ничего не публикуем, пока не решено
CANCELLED = "cancelled"    # возврат денег — публикации не будет

STATES = (PENDING, COLLECT, CONFIRM, READY, APPROVAL, QUEUED, PUBLISHING, PUBLISHED, FAILED, MANUAL, PAUSED,
          CANCELLED)

BOT, HUMAN, END = "bot", "human", "end"
OWNER: Dict[str, str] = {
    PENDING: BOT, COLLECT: BOT, CONFIRM: BOT, READY: BOT, QUEUED: BOT, PUBLISHING: BOT, PUBLISHED: BOT, FAILED: BOT,
    APPROVAL: HUMAN, MANUAL: HUMAN, PAUSED: HUMAN,
    CANCELLED: END,
}

_HANDOFF = {PAUSED, CANCELLED, MANUAL}        # из любого живого: просьба об отмене, возврат, «опубликую сам»
TRANSITIONS: Dict[Optional[str], Set[str]] = {
    None: {PENDING, COLLECT},
    PENDING: {COLLECT} | _HANDOFF,
    COLLECT: {CONFIRM, READY, APPROVAL} | _HANDOFF,
    CONFIRM: {COLLECT, READY, APPROVAL, PUBLISHING} | _HANDOFF,
    READY: {COLLECT, QUEUED, APPROVAL, PUBLISHING} | _HANDOFF,
    APPROVAL: {COLLECT, READY, QUEUED, PUBLISHING} | _HANDOFF,
    QUEUED: {COLLECT, READY, APPROVAL, PUBLISHING} | _HANDOFF,
    PUBLISHING: {PUBLISHED, FAILED, COLLECT, CONFIRM, MANUAL, CANCELLED, PAUSED},   # CONFIRM — история → «пост или возврат?»
    FAILED: {PUBLISHING, COLLECT, QUEUED, APPROVAL} | _HANDOFF,
    PUBLISHED: {CANCELLED, PUBLISHING},       # возврат (пост удалён) / пост пропал раньше срока → публикуем снова
    MANUAL: {COLLECT, PAUSED, CANCELLED},
    PAUSED: {PENDING, COLLECT, CONFIRM, READY, APPROVAL, QUEUED, FAILED, MANUAL, CANCELLED},
    CANCELLED: set(),
}

# Таймеры
READY_DELAY_SEC = 60
PUBLISHING_CHECK_SEC = 600           # публикация «висит» дольше — бот перезапускался: проверяем, вышел ли пост
PENDING_CHECK_SEC = 30 * 60          # заказ ждёт предыдущий в этом чате — раз в 30 мин проверяем, не освободился ли
RETRY_FAILED_SEC = 600               # первая повторная попытка публикации через 10 минут…
RETRY_FAILED_MAX_SEC = 3600          # …дальше паузы растут до часа
MAX_AUTO_RETRIES = 12                # ~10 часов попыток: переживаем долгий сбой Telegram (2 ч и больше)
REMIND_LATER_H = (12, 24, 48)        # напоминания молчащему покупателю: первое — через remind_after_min, затем эти
ALIVE_CHECK_SEC = 3600               # раз в час: пост на месте? (удалён раньше срока → публикуем снова)
CONFIRM_REMIND_SEC = 24 * 3600       # срок вышел, заказ не подтверждён — одно напоминание через 24 ч
LINKS_CHECK_SEC = 6 * 3600           # ссылки опубликованного поста — раз в 6 часов (куда ведут теперь)


@dataclass
class Timer:
    at: float
    action: str


bad_transitions: List[Tuple[str, Optional[str], str]] = []    # для тестов: должно оставаться пустым


def _cfg():
    from config.settings import config_manager
    return config_manager.settings


def failed_pause(retries: int) -> float:
    return float(min(RETRY_FAILED_SEC * 2 ** max(retries - 1, 0), RETRY_FAILED_MAX_SEC))


def silent_after_sec() -> float:
    return max(1, int(_cfg().autonomy.silent_buyer_refund_h or 72)) * 3600.0


def _has_content(p: dict) -> bool:
    return bool([t for t in p.get("texts") or [] if t and t.strip()] or p.get("images"))


def _autonomy() -> bool:
    return bool(_cfg().autonomy.enabled)


def reminders_sent(p: dict, since: float) -> int:
    n = len([t for t in p.get("remind_log") or [] if t >= since])
    return max(n, 1) if p.get("reminded") and n == 0 else n


def quiet_since(e: dict) -> float:
    p = e.get("post") or {}
    return max(float(e.get("ts") or 0), float(p.get("stage_ts") or 0), float(p.get("last_content_ts") or 0))


def _published_timers(e: dict) -> List[Timer]:
    p = e.get("post") or {}
    out = [Timer(at, "cleanup") for at in _cleanup_due(p)]
    if _autonomy() and p.get("delete_at") and not p.get("deleted") and p.get("message_ids"):
        out.append(Timer(float(p.get("alive_ts") or p.get("published_ts") or p.get("stage_ts") or 0) + ALIVE_CHECK_SEC,
                         "check_alive"))
    if (_autonomy() and p.get("links") and p.get("message_ids") and not p.get("deleted")
            and any("t.me/" not in u and "telegram.me/" not in u for u in p["links"])):
        out.append(Timer(float(p.get("links_ts") or p.get("published_ts") or 0) + LINKS_CHECK_SEC, "check_links"))
    if (_autonomy() and p.get("deleted") and p.get("deleted_ts") and not p.get("confirm_reminded")
            and e.get("status") != "confirmed"):
        out.append(Timer(float(p["deleted_ts"]) + CONFIRM_REMIND_SEC, "confirm_remind"))
    return out


def owner(e: dict) -> str:
    p = e.get("post") or {}
    st = p.get("stage")
    if p.get("handoff"):
        return HUMAN
    if st == FAILED and int(p.get("retries", 0)) >= MAX_AUTO_RETRIES:
        return HUMAN                          # автоповторы закончились — вы получили сообщение
    if st == PUBLISHED and not _published_timers(e):
        return END                            # пост стоит бессрочно или уже удалён — заказ выполнен
    return OWNER.get(st, END)


def _cleanup_due(p: dict) -> List[float]:
    due = []
    if p.get("unpin_at") and p.get("pinned") and not p.get("deleted"):
        due.append(max(p["unpin_at"], p.get("unpin_retry_at", 0)))
    if p.get("delete_at") and not p.get("deleted"):
        due.append(max(p["delete_at"], p.get("delete_retry_at", 0)))
    return due


def timer(e: dict, now: Optional[float] = None) -> Optional[Timer]:
    """Ближайшее действие бота по этому заказу, если ничего не произойдёт. None — бот заказ не ведёт."""
    p = e.get("post") or {}
    st = p.get("stage")
    now = time.time() if now is None else now
    ts = p.get("stage_ts", now)
    if owner(e) != BOT:
        return None
    if st == PENDING:
        return Timer(ts + PENDING_CHECK_SEC, "start_if_free")
    if st in (COLLECT, CONFIRM):
        # Покупатель молчит: напоминания (через remind_after_min, затем 12, 24, 48 ч), потом решение «возврат»
        quiet = quiet_since(e)
        silent_at = quiet + silent_after_sec()
        n = reminders_sent(p, quiet)
        offsets = [max(10, int(_cfg().ad_post.remind_after_min)) * 60] + [h * 3600 for h in REMIND_LATER_H]
        if n < len(offsets) and quiet + offsets[n] < silent_at:
            return Timer(quiet + offsets[n], "remind")
        return Timer(silent_at, "silent_buyer")
    if st == READY:
        return Timer(ts + READY_DELAY_SEC, "publish")
    if st == QUEUED:
        return Timer(p.get("publish_at", ts), "publish_approved")
    if st == FAILED:
        return Timer(ts + failed_pause(int(p.get("retries", 0))), "publish_approved")
    if st == PUBLISHING:
        return Timer(ts + PUBLISHING_CHECK_SEC, "check_published")
    if st == PUBLISHED:
        due = _published_timers(e)
        return min(due, key=lambda t: t.at) if due else None    # нечего делать — заказ выполнен
    return None


def allowed(prev: Optional[str], new: str) -> bool:
    return prev == new or new in TRANSITIONS.get(prev, set())


def _db():
    from modules import ad_orders
    return ad_orders._store().db()


def on_saved(order_id: str, prev: Optional[str], e: Optional[dict]) -> None:
    """После сохранения заказа: проверка перехода, журнал, строка в таблице orders."""
    if not e:
        return
    p = e.get("post") or {}
    new = p.get("stage")
    stmts = []
    if prev != new:
        if not allowed(prev, new):
            bad_transitions.append((order_id, prev, new))
            logger.error(f"ad_fsm: недопустимый переход заказа #{order_id}: {prev} → {new}")
            stmts.append(("INSERT INTO events (ts, order_id, kind, data) VALUES (?,?,?,?)",
                          (time.time(), order_id, "bad_transition", json.dumps({"from": prev, "to": new}))))
        stmts.append(("INSERT INTO events (ts, order_id, kind, data) VALUES (?,?,?,?)",
                      (time.time(), order_id, "transition", json.dumps({"from": prev, "to": new}))))
    t = timer(e)
    stmts.append((
        "INSERT INTO orders (order_id, acc, kind, state, state_ts, timer_at, timer_action, chat_id, buyer, updated) "
        "VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(order_id) DO UPDATE SET acc=excluded.acc, state=excluded.state, "
        "state_ts=excluded.state_ts, timer_at=excluded.timer_at, timer_action=excluded.timer_action, "
        "chat_id=excluded.chat_id, buyer=excluded.buyer, updated=excluded.updated",
        (order_id, int(e.get("acc") or 0), "ad", new or "", float(p.get("stage_ts") or time.time()),
         t.at if t else None, t.action if t else None, str(e.get("chat_id") or ""), e.get("buyer") or "",
         time.time())))
    try:
        _db().write(stmts)
    except Exception as ex:
        logger.debug(f"ad_fsm: журнал #{order_id}: {ex}")


def rebuild(entries: List[dict]) -> None:
    """Таблица orders из записей заказов (после переноса данных / восстановления из копии)."""
    for e in entries:
        if e.get("post"):
            on_saved(e["order_id"], (e.get("post") or {}).get("stage"), e)


def stuck(entries: List[dict]) -> List[str]:
    """Заказы, которые ведёт бот, но без таймера — так быть не должно (проверка для сводки и тестов)."""
    return [e["order_id"] for e in entries if e.get("post") and owner(e) == BOT and timer(e) is None]
