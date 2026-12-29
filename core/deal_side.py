"""
🧭 Чья это сделка: вы продаёте или вы покупаете.

Один аккаунт FunPay — это и магазин, и покупатель: вы покупаете у других продавцов,
переписываетесь с ними и пишете им отзывы. Бот обязан это различать:

* ПРОДАЖА — покупатель пишет вам, платит вам, оставляет отзыв вам. Здесь бот работает:
  приветствие, автоответы, ИИ, выдача, реклама, ответы на отзывы.
* ПОКУПКА — вы пишете продавцу, платите ему, оставляете отзыв ему. Здесь бот молчит:
  не приветствует продавца, не отвечает ему шаблонами и ИИ, не учится на этой переписке
  (там могут быть ваши личные данные), не «отвечает» на ваш же отзыв (это перезаписало бы
  ваш отзыв продавцу), не присылает «Новый отзыв» и «Куплено» так, будто купили у вас.

Как узнаём — по фактам, а не по словам собеседника:

1. Системные сообщения FunPay в чате (их пишет только FunPay: author_id == 0):
   «Покупатель <ник> оплатил заказ #…», «… подтвердил…», «… написал отзыв…»,
   «Продавец <ник> вернул деньги покупателю <ник>…». Ник покупателя ваш → это ваша покупка,
   чужой → ваша продажа. Номера сообщений FunPay сквозные — последнее такое сообщение решает.
   В «запасном режиме» чтения (текст из списка чатов) системность видна только по тексту —
   его мог написать кто угодно, поэтому такой признак сначала сверяется с FunPay (заказ: кто продавец).
2. Заказов в чате нет — кто начал переписку: вы сами (руками, не бот) → это вы спрашиваете
   продавца; собеседник → это покупатель. История последних 100 сообщений читается один раз на чат.
3. Ваше решение кнопкой в уведомлении («Это мой покупатель» / «Это моя покупка»).

Не уверены → считаем продажей (как было до этого модуля): покупатели не останутся без ответа.
Заказы, которые бот уже ведёт (реклама, выдача), проверены через FunPay отдельно и от этого
модуля не зависят.
"""
from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from utils.logger import logger

SALE, PURCHASE, UNKNOWN = "sale", "purchase", "unknown"
# Откуда известно: системное сообщение о заказе / кто начал чат / ваше решение / по умолчанию
BY_ORDER, BY_START, BY_OWNER, BY_DEFAULT = "order", "started", "owner", "default"
_STRONG = (BY_ORDER, BY_OWNER)

HISTORY_PAGE = 100          # FunPay отдаёт до 100 последних сообщений чата
HIST_CACHE_SEC = 60         # свежая история чата нужна сразу нескольким модулям — читаем один раз
HIST_CACHE_MAX = 16
VERIFY_CACHE_MAX = 512

_N = r"[^\s,.:;!?#«»\"'()]+"
_ROLE_RX = re.compile(
    r"(?P<role>Покупатель|Покупець|The buyer|Продавец|Продавець|The seller|"
    r"Администратор|Адміністратор|The administrator)\s+(?P<name>" + _N + r")(?P<rest>[^\n]{0,240})", re.I)
_ORDER_RX = re.compile(r"#([A-Za-z0-9]{8})(?![A-Za-z0-9])")
_TO_BUYER_RX = re.compile(r"(?:покупателю|покупцю|the buyer)\s+(?P<name>" + _N + ")", re.I)
_TO_SELLER_RX = re.compile(r"(?:продавцу|продавцю|the seller)\s+(?P<name>" + _N + ")", re.I)
_BUYER_ROLES = ("покупатель", "покупець", "the buyer")
_SELLER_ROLES = ("продавец", "продавець", "the seller")

_FEEDBACK_RX = re.compile(
    r"(?:Покупатель|Покупець|The buyer)\s+(?P<buyer>" + _N + r")\s+"
    r"(?P<act>написал отзыв к заказу|изменил отзыв к заказу|написав відгук до замовлення|"
    r"змінив відгук до замовлення|has given feedback to the order|has edited their feedback to the order)"
    r"\s+#(?P<order>[A-Za-z0-9]{8})", re.I)


# ──────────────────────────────────────────────────────────────────────────────
# Кто я
# ──────────────────────────────────────────────────────────────────────────────

def _client(obj: Any = None, acc: Any = None):
    from core.funpay_client import accounts_manager
    if acc is not None:
        cl = accounts_manager.get(acc)
        if cl is not None:
            return cl
    if obj is not None:
        return accounts_manager.client_for(obj)
    return accounts_manager.active()


def my_names(client) -> Set[str]:
    """Ники этого аккаунта FunPay (в нижнем регистре)."""
    names: Set[str] = set()
    try:
        acc = getattr(client, "account", None)
        if acc is not None and getattr(acc, "username", None):
            names.add(str(acc.username))
        cfg = client._cfg() if hasattr(client, "_cfg") else getattr(client, "acc_cfg", None)
        if cfg is not None and getattr(cfg, "username", None):
            names.add(str(cfg.username))
    except Exception:
        pass
    return {n.strip().lower() for n in names if n and n.strip()}


def my_id(client) -> Optional[int]:
    try:
        acc = getattr(client, "account", None)
        return getattr(acc, "id", None) or client.own_id
    except Exception:
        return None


# ──────────────────────────────────────────────────────────────────────────────
# Разбор системных сообщений
# ──────────────────────────────────────────────────────────────────────────────

def parse_side(text: str, names: Iterable[str]) -> Optional[Tuple[str, str]]:
    """Системное сообщение FunPay о заказе → (SALE | PURCHASE, номер заказа) или None."""
    t = (text or "").replace("\xa0", " ")
    m = _ROLE_RX.search(t)
    om = _ORDER_RX.search(t)
    if not m or not om:
        return None
    me = {n.lower() for n in names if n}
    role, name, rest = m.group("role").lower(), m.group("name").lower(), m.group("rest")
    if role in _BUYER_ROLES:
        side = PURCHASE if name in me else SALE
    elif role in _SELLER_ROLES:
        side = SALE if name in me else PURCHASE
    else:                                          # администратор: смотрим, кому он вернул / отправил деньги
        b = _TO_BUYER_RX.search(rest)
        s = _TO_SELLER_RX.search(rest)
        if b:
            side = PURCHASE if b.group("name").lower() in me else SALE
        elif s:
            side = SALE if s.group("name").lower() in me else PURCHASE
        else:
            return None
    return side, om.group(1).upper()


def parse_feedback(text: str) -> Optional[Tuple[str, str, str]]:
    """«Покупатель X написал/изменил отзыв к заказу #ID» → (покупатель, номер, "new" | "changed")."""
    m = _FEEDBACK_RX.search((text or "").replace("\xa0", " "))
    if not m:
        return None
    act = m.group("act").lower()
    kind = "changed" if ("изменил" in act or "змінив" in act or "edited" in act) else "new"
    return m.group("buyer"), m.group("order").upper(), kind


# ──────────────────────────────────────────────────────────────────────────────
# Хранилище: data/state.db, таблица chat_sides (одна строка на чат)
# ──────────────────────────────────────────────────────────────────────────────

def _db():
    from core.state_db import default_db
    return default_db()


@dataclass
class ChatSide:
    side: str
    how: str
    order_id: str = ""
    msg_id: int = 0
    who: str = ""
    ts: float = 0.0


def _key(client) -> int:
    """Ключ аккаунта — ID на FunPay (номер в списке аккаунтов может поменяться)."""
    from core.reconcile import acc_key
    return acc_key(client)


def get(client, chat_id: Any) -> Optional[ChatSide]:
    try:
        rows = _db().query("SELECT side, how, order_id, msg_id, who, ts FROM chat_sides WHERE acc=? AND chat_id=?",
                           (_key(client), str(chat_id)))
    except Exception as e:
        logger.debug(f"deal_side.get: {e}")
        return None
    if not rows:
        return None
    r = rows[0]
    return ChatSide(r[0], r[1], r[2] or "", int(r[3] or 0), r[4] or "", float(r[5] or 0))


def note(client, chat_id: Any, side: str, how: str, order_id: str = "", msg_id: int = 0, who: str = "",
         live: bool = False) -> bool:
    """Запомнить, чей это чат. Новое событие побеждает старое. → True, если что-то поменялось.
    live — только что пришедшее сообщение (а не дочитанная история)."""
    if side not in (SALE, PURCHASE) or not chat_id or str(chat_id).startswith("users-"):
        return False
    acc, chat_id, msg_id = _key(client), str(chat_id), int(msg_id or 0)
    cur = get(client, chat_id)
    if cur is not None:
        if how in (BY_START, BY_DEFAULT) and cur.how in _STRONG:
            return False                       # «кто начал» не перебивает заказы и ваше решение
        if how == BY_ORDER and cur.how == BY_OWNER and not live:
            return False                       # ваше решение перебивает только НОВЫЙ заказ, не старую историю
        if how == BY_ORDER and cur.how in _STRONG and msg_id and cur.msg_id and msg_id < cur.msg_id:
            return False                       # дочитали старое сообщение — более новое уже учтено
        if cur.side == side and cur.how == how and (cur.order_id == (order_id or cur.order_id)):
            if msg_id > cur.msg_id:
                _write(acc, chat_id, side, how, cur.order_id or order_id, msg_id, who or cur.who)
            return False
        if not msg_id:
            msg_id = cur.msg_id               # без номера (ваше решение, запасной режим) — «сейчас»
        who = who or cur.who
    _write(acc, chat_id, side, how, order_id, msg_id, who)
    where = f"«{who}»" if who else chat_id
    if side == PURCHASE:
        logger.info(f"🛍 Чат {where}: вы здесь покупатель"
                    + (f" (заказ #{order_id})" if order_id else "") + " — бот не отвечает продавцу за вас")
    else:
        logger.info(f"💰 Чат {where}: вы здесь продавец" + (f" (заказ #{order_id})" if order_id else ""))
    try:
        from modules import sales_brain
        sales_brain.set_chat_side(int(getattr(client, "index", 0) or 0), chat_id, side, how)
    except Exception as e:
        logger.debug(f"deal_side → sales_brain: {e}")
    return True


def _write(acc, chat_id, side, how, order_id, msg_id, who) -> None:
    try:
        _db().write([("""INSERT INTO chat_sides (acc, chat_id, side, how, order_id, msg_id, who, ts)
                         VALUES (?,?,?,?,?,?,?,?)
                         ON CONFLICT(acc, chat_id) DO UPDATE SET side=excluded.side, how=excluded.how,
                           order_id=excluded.order_id, msg_id=excluded.msg_id, who=excluded.who, ts=excluded.ts""",
                      (acc, chat_id, side, how, order_id or "", int(msg_id or 0), (who or "")[:64], time.time()))])
    except Exception as e:
        logger.warning(f"deal_side: не записал роль чата {chat_id}: {e}")


def side_of(client, chat_id: Any) -> str:
    cur = get(client, chat_id)
    return cur.side if cur else UNKNOWN


def is_purchase(obj: Any = None, client: Any = None, chat_id: Any = None) -> bool:
    """Чат — ваша покупка (по уже известным фактам, без запросов к FunPay)."""
    if obj is not None and chat_id is None:
        chat_id = getattr(obj, "chat_id", None)
    if not chat_id:
        return False
    return side_of(client or _client(obj), chat_id) == PURCHASE


def label(client, chat_id: Any) -> Optional[str]:
    """Пометка для уведомления вам: «🛍 Ваша покупка» — или None для продажи/неизвестного."""
    cur = get(client, chat_id)
    if not cur or cur.side != PURCHASE:
        return None
    if cur.how == BY_ORDER and cur.order_id:
        return f"🛍 Ваша покупка #{cur.order_id} — пишет продавец, бот ему не отвечает"
    if cur.how == BY_OWNER:
        return "🛍 Ваша покупка (вы отметили) — бот здесь не отвечает"
    return "🛍 Похоже, тут покупаете вы (переписку начали вы) — бот здесь не отвечает"


# ──────────────────────────────────────────────────────────────────────────────
# Живые сообщения и история чата
# ──────────────────────────────────────────────────────────────────────────────

_verified: Dict[str, Optional[str]] = {}


async def _side_from_funpay(client, order_id: str) -> Optional[str]:
    """Сверка с FunPay: кто в заказе продавец, кто покупатель. → SALE | PURCHASE | None (не удалось)."""
    if order_id in _verified:
        return _verified[order_id]
    from utils import order_verify
    order = await order_verify.fetch(order_id, getattr(client, "index", None))
    me = my_id(client)
    side = None
    if order is not None and me:
        if getattr(order, "seller_id", None) == me:
            side = SALE
        elif getattr(order, "buyer_id", None) == me:
            side = PURCHASE
    if order is not None:
        if len(_verified) >= VERIFY_CACHE_MAX:
            _verified.clear()
        _verified[order_id] = side
    return side


async def observe(client, msg) -> Optional[str]:
    """Каждое новое сообщение: системное сообщение о заказе → запоминаем, чей это чат."""
    try:
        if getattr(msg, "author_id", None) != 0:
            return None
        chat_id = getattr(msg, "chat_id", None)
        parsed = parse_side(getattr(msg, "text", "") or "", my_names(client))
        if not parsed or not chat_id:
            return None
        side, order_id = parsed
        msg_id = int(getattr(msg, "id", 0) or 0)
        if getattr(msg, "_palto_text_only", False) or not msg_id:
            # Запасной режим: «системность» видна только по тексту — его мог написать собеседник.
            side = await _side_from_funpay(client, order_id)
            if side is None:
                logger.info(f"deal_side: заказ #{order_id} не сверился с FunPay — роль чата {chat_id} не меняю")
                return None
        note(client, chat_id, side, BY_ORDER, order_id, msg_id, getattr(msg, "chat_name", "") or "", live=True)
        return side
    except Exception as e:
        logger.debug(f"deal_side.observe: {e}")
        return None


def learn_history(client, chat_id: Any, messages: List[Any], chat_name: str = "") -> Optional[str]:
    """История чата (до 100 последних сообщений) → роль чата. Только надёжные сообщения FunPay (с номерами)."""
    names = my_names(client)
    msgs = sorted([m for m in messages or [] if int(getattr(m, "id", 0) or 0) > 0],
                  key=lambda m: int(getattr(m, "id", 0) or 0))
    for m in msgs:
        if getattr(m, "author_id", None) != 0:
            continue
        parsed = parse_side(getattr(m, "text", "") or "", names)
        if parsed:
            note(client, chat_id, parsed[0], BY_ORDER, parsed[1], int(m.id), chat_name)
    if get(client, chat_id) is None and msgs:
        own = my_id(client)
        people = [m for m in msgs if getattr(m, "author_id", None) not in (0, None)]
        if len(messages) >= HISTORY_PAGE:
            note(client, chat_id, SALE, BY_DEFAULT, who=chat_name)   # начало переписки не видно
        elif people:
            first = people[0]
            mine = bool(own) and getattr(first, "author_id", None) == own and not getattr(first, "by_bot", False)
            note(client, chat_id, PURCHASE if mine else SALE, BY_START, msg_id=int(first.id), who=chat_name)
    cur = get(client, chat_id)
    return cur.side if cur else None


_hist_cache: Dict[Tuple[int, str], Tuple[float, list]] = {}
_inflight: Dict[Tuple[int, str], "asyncio.Future"] = {}
_sem: Dict[int, asyncio.Semaphore] = {}


def _semaphore() -> asyncio.Semaphore:
    loop_id = id(asyncio.get_running_loop())
    sem = _sem.get(loop_id)
    if sem is None:
        _sem.clear()
        sem = _sem[loop_id] = asyncio.Semaphore(1)
    return sem


async def fetch_history(client, chat_id: Any, chat_name: Optional[str] = None) -> list:
    """История чата с FunPay — один запрос на чат, даже если она нужна нескольким модулям сразу."""
    key = (int(getattr(client, "index", 0) or 0), str(chat_id))
    now = time.time()
    hit = _hist_cache.get(key)
    if hit and now - hit[0] < HIST_CACHE_SEC:
        return list(hit[1])
    fut = _inflight.get(key)
    if fut is not None and not fut.done():
        return list(await asyncio.shield(fut))
    fut = asyncio.get_running_loop().create_future()
    _inflight[key] = fut
    try:
        async with _semaphore():
            hist = await asyncio.get_running_loop().run_in_executor(
                None, lambda: client.account.get_chat_history(chat_id, interlocutor_username=chat_name))
        hist = list(hist or [])
        if len(_hist_cache) >= HIST_CACHE_MAX:
            for k in sorted(_hist_cache, key=lambda k: _hist_cache[k][0])[:HIST_CACHE_MAX // 2]:
                _hist_cache.pop(k, None)
        _hist_cache[key] = (time.time(), hist)
        fut.set_result(hist)
        return list(hist)
    except BaseException as e:
        if not fut.done():
            fut.set_exception(e if isinstance(e, Exception) else RuntimeError("отменено"))
            fut.exception()                    # исключение «прочитано» — без предупреждений asyncio
        raise
    finally:
        _inflight.pop(key, None)


async def resolve(client, chat_id: Any, chat_name: str = "") -> str:
    """Роль чата; неизвестна — читаем историю один раз. FunPay не ответил → UNKNOWN (не запоминаем)."""
    cur = get(client, chat_id)
    if cur is not None:
        return cur.side
    if getattr(client, "account", None) is None or not chat_id or str(chat_id).startswith("users-"):
        return UNKNOWN
    try:
        hist = await fetch_history(client, chat_id, chat_name or None)
    except Exception as e:
        logger.debug(f"deal_side: история чата {chat_id} не прочитана: {type(e).__name__}: {str(e)[:80]}")
        return UNKNOWN
    return learn_history(client, chat_id, hist, chat_name) or UNKNOWN


async def bot_may_answer(message, client=None) -> bool:
    """Можно ли боту самому отвечать в этом чате (приветствие, шаблоны, ИИ)? В чате вашей покупки — нет."""
    client = client or _client(message)
    chat_id = getattr(message, "chat_id", None)
    name = getattr(message, "chat_name", "") or getattr(message, "author", "") or ""
    side = await resolve(client, chat_id, name)
    if side == PURCHASE:
        logger.info(f"🛍 Чат «{name or chat_id}» — ваша покупка: бот не отвечает продавцу за вас")
        return False
    return True


# ──────────────────────────────────────────────────────────────────────────────
# Отзывы: чей отзыв и о чём
# ──────────────────────────────────────────────────────────────────────────────

@dataclass
class ReviewInfo:
    order_id: str
    buyer: str
    kind: str                      # "new" | "changed"
    mine: bool                     # это ВАШ отзыв продавцу (вы покупатель) — бот его не трогает
    verified: bool = False         # FunPay подтвердил: продавец в заказе — вы, покупатель тот же
    stars: int = 0
    text: str = ""
    reply: str = ""
    reply_by_bot: bool = False


_reviews: Dict[Tuple[int, str, int], Tuple[float, "asyncio.Future"]] = {}


async def review_info(msg) -> Optional[ReviewInfo]:
    """Системное «Покупатель X написал отзыв к заказу #ID» → сведения об отзыве (один запрос на сообщение)."""
    if getattr(msg, "author_id", None) != 0:
        return None
    parsed = parse_feedback(getattr(msg, "text", "") or "")
    if not parsed:
        return None
    client = _client(msg)
    key = (int(getattr(client, "index", 0) or 0), parsed[1], int(getattr(msg, "id", 0) or 0))
    now = time.time()
    for k in [k for k, (ts, _) in _reviews.items() if now - ts > 120]:
        _reviews.pop(k, None)
    hit = _reviews.get(key)
    if hit is not None:
        return await asyncio.shield(hit[1])
    fut = asyncio.ensure_future(_review_info(client, msg, *parsed))
    _reviews[key] = (now, fut)
    return await asyncio.shield(fut)


async def _review_info(client, msg, buyer: str, order_id: str, kind: str) -> ReviewInfo:
    info = ReviewInfo(order_id, buyer, kind, mine=buyer.lower() in my_names(client))
    acc = getattr(client, "index", 0)
    if info.mine:
        note(client, getattr(msg, "chat_id", None), PURCHASE, BY_ORDER, order_id, int(getattr(msg, "id", 0) or 0),
             getattr(msg, "chat_name", "") or "", live=True)
        return info
    from utils import order_verify
    order = await order_verify.fetch(order_id, acc)
    me = my_id(client)
    if order is None or not me:
        return info
    if getattr(order, "buyer_id", None) == me:
        info.mine = True
        return info
    if getattr(order, "seller_id", None) != me:
        logger.warning(f"🔐 Отзыв к заказу #{order_id}: продавец в заказе не вы — не трогаю")
        return info
    if (getattr(order, "buyer_username", "") or "").lower() != buyer.lower():
        logger.warning(f"🔐 Отзыв к заказу #{order_id}: покупатель в заказе другой ({buyer}) — не трогаю")
        return info
    info.verified = True
    r = getattr(order, "review", None)
    if r is not None:
        try:
            info.stars = int(getattr(r, "stars", 0) or 0)
        except (TypeError, ValueError):
            info.stars = 0
        info.text = getattr(r, "text", "") or ""
        info.reply = getattr(r, "reply", "") or ""
        info.reply_by_bot = bool(getattr(r, "reply_by_bot", False))
    return info
