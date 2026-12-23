"""
📤 Очередь исходящих действий (раздел 4.3 задания).

Каждое сообщение покупателю (и другие действия наружу) — запись в state.db с уникальным ключом
«заказ : действие : версия». Отсюда три гарантии:
  • одно действие не выполняется дважды — повторный вызов с тем же ключом вернёт сохранённый результат;
  • не вышло (FunPay недоступен, бот перезапустился) — повтор с нарастающей паузой, в том числе
    после перезапуска: запись в базе, а не в памяти;
  • сообщения одного чата уходят строго по порядку: пока не ушло предыдущее, следующее ждёт.

Статусы:
  pending — ждёт выполнения (или повтора в next_at);
  unknown — выполнялось, когда бот упал / пришёл таймаут: перед повтором проверяем, не выполнено ли уже;
  sent    — выполнено;
  failed  — сдались (GIVE_UP_SEC без успеха) — строка в журнале решений и в сводке.
"""
from __future__ import annotations

import asyncio
import json
import time
import uuid
from typing import Any, Awaitable, Callable, Dict, Optional, Set, Tuple

from utils.logger import logger
from utils.keyed_locks import KeyedLocks

PENDING, UNKNOWN, SENT, FAILED = "pending", "unknown", "sent", "failed"
GIVE_UP_SEC = 72 * 3600          # столько пробуем, потом сдаёмся (и пишем в журнал)
WORKER_SEC = 20                  # фоновые повторы
BLOCKING_ATTEMPTS = 3            # после стольких неудач сообщение перестаёт держать очередь чата
MAX_PAUSE_SEC = 3600


class Retry(Exception):
    """Не вышло сейчас — повторить позже."""


class Unknown(Exception):
    """Неизвестно, выполнилось ли (таймаут после отправки) — перед повтором проверить."""


Executor = Callable[[dict], Awaitable[Any]]
Verifier = Callable[[dict], Awaitable[Optional[bool]]]
BLOCKED_RETRY_SEC = 600         # необратимое действие запрещено самопроверкой — повтор через 10 минут
_executors: Dict[str, Executor] = {}
_verifiers: Dict[str, Verifier] = {}
_chat_locks = KeyedLocks()      # замок на чат; свободные убираются (не копятся вечно)
_inflight: Set[str] = set()
_task: Optional[asyncio.Task] = None


def register(kind: str, execute: Executor, verify: Optional[Verifier] = None) -> None:
    _executors[kind] = execute
    if verify is not None:
        _verifiers[kind] = verify


def _db():
    # Та же база, где заказы рекламы (data/state.db): действие и состояние заказа — в одном файле
    from modules import ad_orders
    return ad_orders._store().db()


def now() -> float:
    return time.time()


def pause_for(attempts: int) -> float:
    return float(min(30 * 2 ** max(attempts - 1, 0), MAX_PAUSE_SEC))


def new_key(prefix: str) -> str:
    return f"{prefix}:{uuid.uuid4().hex[:12]}"


_COLS = "key, seq, order_id, chat, kind, payload, status, attempts, next_at, result, error, created, updated"


def _row(r) -> dict:
    d = dict(zip([c.strip() for c in _COLS.split(",")], r))
    d["payload"] = json.loads(d["payload"] or "{}")
    d["result"] = json.loads(d["result"]) if d["result"] else None
    return d


def get(key: str) -> Optional[dict]:
    rows = _db().query(f"SELECT {_COLS} FROM actions WHERE key=?", (key,))
    return _row(rows[0]) if rows else None


def _add(key: str, kind: str, payload: dict, order_id: Optional[str], chat: Optional[str], at: float = 0) -> None:
    t = now()
    _db().write([(
        "INSERT OR IGNORE INTO actions (key, seq, order_id, chat, kind, payload, status, attempts, next_at, created, updated) "
        "VALUES (?, (SELECT COALESCE(MAX(seq), 0) + 1 FROM actions), ?, ?, ?, ?, ?, 0, ?, ?, ?)",
        (key, order_id, chat, kind, json.dumps(payload, ensure_ascii=False), PENDING, at, t, t))])


def _set(key: str, **f) -> None:
    f["updated"] = now()
    if "result" in f:
        f["result"] = json.dumps(f["result"], ensure_ascii=False) if f["result"] is not None else None
    cols = ", ".join(f"{k}=?" for k in f)
    _db().write([(f"UPDATE actions SET {cols} WHERE key=?", tuple(f.values()) + (key,))])


def _journal(order_id: Optional[str], kind: str, detail: str) -> None:
    try:
        _db().write([("INSERT INTO decisions (ts, order_id, kind, mode, detail) VALUES (?,?,?,?,?)",
                      (now(), order_id, kind, "auto", detail[:500]))])
    except Exception:
        pass


async def _execute(row: dict) -> bool:
    """Выполнить одно действие. True — выполнено (или уже было выполнено)."""
    key, kind = row["key"], row["kind"]
    if key in _inflight:
        return False
    fn = _executors.get(kind)
    if fn is None:
        logger.warning(f"actions: нет исполнителя для «{kind}» ({key})")
        return False
    from core import breaker
    if kind == "fp_refund" or key.endswith(":deliver"):
        from core import selfcheck
        why = selfcheck.irreversible_blocked()
        if why:
            # Раздел 4.8: FunPay изменил страницу — необратимое (возврат, выдача ключей) ждёт
            _set(key, next_at=now() + BLOCKED_RETRY_SEC, error=why[:200])
            return False
    dom = breaker.domain_of(kind)
    if dom and not breaker.allow(dom):
        # Предохранитель: сервис сейчас отвечает ошибками подряд — не долбим, повторим после паузы
        _set(key, next_at=max(row["next_at"], now() + breaker.get(dom).remaining()))
        return False
    _inflight.add(key)
    try:
        if row["status"] == UNKNOWN and kind in _verifiers:
            # Прошлый раз не узнали, выполнилось ли (таймаут / бот упал во время отправки) — сначала проверка
            try:
                done = await _verifiers[kind](row["payload"])
            except Exception as e:
                logger.debug(f"actions: проверка {key}: {e}")
                done = None
            if done:
                _set(key, status=SENT, error=None)
                logger.info(f"actions: {key} уже было выполнено — не повторяю")
                return True
        attempts = row["attempts"] + 1
        _set(key, status=UNKNOWN, attempts=attempts)       # «выполняется»: упадём сейчас — после запуска проверим
        try:
            res = await fn(row["payload"])
            if res is False:
                raise Retry("исполнитель вернул отказ")
        except Exception as e:
            status = UNKNOWN if isinstance(e, Unknown) else PENDING
            err = f"{type(e).__name__}: {str(e)[:200]}"
            if dom:
                breaker.fail(dom, err)
            if now() - row["created"] > GIVE_UP_SEC:
                _set(key, status=FAILED, error=err)
                logger.error(f"actions: {key} — не выполнено за {GIVE_UP_SEC // 3600} ч, сдаюсь: {err}")
                _journal(row.get("order_id"), "action_failed", f"{kind} {key}: {err}")
            else:
                _set(key, status=status, error=err, next_at=now() + pause_for(attempts))
                logger.warning(f"actions: {key} не выполнено (попытка {attempts}): {err} — повторю")
            return False
        if dom:
            breaker.ok(dom)
        _set(key, status=SENT, result=res if isinstance(res, (dict, list, str, int, float, bool)) else None,
             error=None)
        return True
    finally:
        _inflight.discard(key)


async def _drain_chat(chat: str, upto_seq: Optional[int] = None, force_key: Optional[str] = None) -> None:
    """Выполнить ждущие действия чата по порядку. Предыдущее не ушло — следующие ждут
    (кроме «застрявших»: после BLOCKING_ATTEMPTS неудач сообщение очередь больше не держит)."""
    async with _chat_locks[chat]:
        rows = [_row(r) for r in _db().query(
            f"SELECT {_COLS} FROM actions WHERE chat=? AND status IN (?, ?) ORDER BY seq", (chat, PENDING, UNKNOWN))]
        for row in rows:
            if upto_seq is not None and row["seq"] > upto_seq:
                break
            if row["next_at"] > now() and row["key"] != force_key:
                if row["attempts"] == 0 or row["attempts"] >= BLOCKING_ATTEMPTS:
                    continue      # отложенное на потом (просьба об отзыве через N минут) или застрявшее — не держит
                break
            ok = await _execute(row)
            if not ok and row["attempts"] + 1 < BLOCKING_ATTEMPTS:
                break


async def run(kind: str, key: str, payload: dict, *, order_id: Optional[str] = None,
              chat: Optional[str] = None, delay: float = 0) -> Tuple[str, Any]:
    """
    Выполнить действие ровно один раз. → (статус, результат).
    Повторный вызов с тем же ключом не выполняет действие снова.
    Не вышло сейчас → статус pending: повторит фоновая очередь (и после перезапуска).
    delay — выполнить не раньше чем через столько секунд (переживает перезапуск).
    """
    _add(key, kind, payload, order_id, chat, at=now() + delay if delay > 0 else 0)
    row = get(key)
    if row is None:
        return FAILED, None
    if row["status"] == PENDING and row["attempts"] == 0 and row["next_at"] > now():
        return PENDING, None
    if row["status"] in (SENT, FAILED):
        if row["status"] == SENT and row["attempts"]:
            logger.debug(f"actions: {key} уже выполнено — пропускаю повтор")
        return row["status"], row["result"]
    if chat:
        await _drain_chat(chat, upto_seq=row["seq"])
    elif row["next_at"] <= now():
        await _execute(row)
    row = get(key) or row
    return row["status"], row["result"]


async def process_due() -> int:
    """Фоновые повторы: всё, чему пришло время. → сколько действий выполнено."""
    rows = [_row(r) for r in _db().query(
        f"SELECT {_COLS} FROM actions WHERE status IN (?, ?) AND next_at<=? ORDER BY seq", (PENDING, UNKNOWN, now()))]
    done, chats = 0, []
    for row in rows:
        if row["key"] in _inflight:
            continue
        if row["chat"]:
            if row["chat"] not in chats:
                chats.append(row["chat"])
            continue
        done += bool(await _execute(row))
    for chat in chats:
        before = _count(SENT)
        await _drain_chat(chat)
        done += _count(SENT) - before
    return done


def _count(status: str) -> int:
    return _db().query("SELECT COUNT(*) FROM actions WHERE status=?", (status,))[0][0]


def stats() -> Dict[str, int]:
    return {st: n for st, n in _db().query("SELECT status, COUNT(*) FROM actions GROUP BY status")}


JOURNAL_KEEP_DAYS = 90            # журналы событий и решений: сводке нужны сутки, теневому отчёту — дни


def cleanup(keep_days: int = 30, journal_days: int = JOURNAL_KEEP_DAYS) -> None:
    """Старые выполненные записи не нужны (ключи живут дольше, чем любой повтор события).
    Журналы событий и решений тоже не копятся вечно: база целиком уходит в резервную копию и при этом
    читается в память — на тарифе 256 МБ она не должна расти с каждым заказом годами."""
    t = now()
    _db().write([("DELETE FROM actions WHERE status IN (?, ?) AND updated<?", (SENT, FAILED, t - keep_days * 86400)),
                 ("DELETE FROM events WHERE ts<?", (t - journal_days * 86400,)),
                 ("DELETE FROM decisions WHERE ts<?", (t - journal_days * 86400,))])


async def _loop() -> None:
    n = 0
    while True:
        await asyncio.sleep(WORKER_SEC)
        try:
            await process_due()
            n += 1
            if n % 1000 == 3:            # через минуту после старта и дальше раз в ~5,5 ч (раньше — только
                cleanup()                # через 5,5 ч работы без перезапуска, то есть могло не дойти никогда)
        except Exception as e:
            logger.warning(f"actions: фоновые повторы: {e}")


def start() -> None:
    global _task
    if _task is None or _task.done():
        _task = asyncio.create_task(_loop(), name="actions-queue")


# ──────────────────────────────────────────────────────────────────────────────
# Исполнитель: сообщение покупателю в FunPay
# ──────────────────────────────────────────────────────────────────────────────

_known_clients: Dict[int, Any] = {}      # клиент, через который пришёл заказ (если вызывающий его знает)


def _client(acc):
    from core.funpay_client import accounts_manager
    for c in (accounts_manager.get(acc or 0), _known_clients.get(acc or 0), accounts_manager.active()):
        if c is not None and getattr(c, "account", None) is not None:
            return c
    return None


async def _fp_message(pl: dict) -> bool:
    client = _client(pl.get("acc"))
    if client is None or client.account is None:
        raise Retry("FunPay не подключён")
    chat_id, text = pl["chat_id"], pl["text"]
    if pl.get("raw"):
        ok = await asyncio.get_running_loop().run_in_executor(None, client.send_message, chat_id, text)
    else:
        from utils.variables import send_with_vars
        ok = await send_with_vars(text, client.send_message, chat_id, account=client.account, **(pl.get("vars") or {}))
    if not ok:
        raise Retry("FunPay не принял сообщение")
    return True


async def _fp_message_delivered(pl: dict) -> Optional[bool]:
    client = _client(pl.get("acc"))
    if client is None or client.account is None or not hasattr(client, "_delivered_per_history"):
        return None
    return await asyncio.get_running_loop().run_in_executor(
        None, lambda: client._delivered_per_history(pl["chat_id"], pl["text"], pauses=(0,)))


register("fp_msg", _fp_message, _fp_message_delivered)


async def send_fp(acc, chat_id, text: str, *, key: Optional[str] = None, order_id: Optional[str] = None,
                  raw: bool = False, vars: Optional[dict] = None, delay: float = 0, client=None) -> str:
    """Сообщение в чат FunPay через очередь. → статус (sent — ушло, pending — уйдёт позже).
    vars — значения для переменных ($username, $order_id…); raw=True — текст как есть, без переменных."""
    if client is not None:
        _known_clients[acc or 0] = client
    key = key or new_key(f"{order_id or chat_id}:msg")
    payload = {"acc": acc or 0, "chat_id": chat_id, "text": text, "raw": raw, "vars": vars or {}}
    status, _ = await run("fp_msg", key, payload, order_id=order_id, chat=f"{acc or 0}:{chat_id}", delay=delay)
    return status
