"""
Ответ на подтверждение заказа и просьба об отзыве.

Контекстные переменные: $order_id, $order_price, $order_desc (доп. к базовым)
"""
from __future__ import annotations

import asyncio

from config.settings import config_manager
from core.event_bus import Event, event_bus
from core.funpay_client import accounts_manager
from utils.logger import logger
from core import actions

_bg_tasks: set = set()


@event_bus.on(Event.ORDER_CONFIRMED)
async def handle_order_confirmed(order) -> None:
    try:
        await _handle_order_confirmed(order)
    except Exception as e:
        logger.exception(f"order_confirm_reply: {e}")


async def _handle_order_confirmed(order) -> None:
    cfg_confirm = config_manager.settings.order_confirm_reply
    cfg_review  = config_manager.settings.ask_review
    if not ((cfg_confirm.enabled and cfg_confirm.text) or (cfg_review.enabled and cfg_review.text)):
        logger.info(f"order_confirm_reply: заказ #{getattr(order, 'id', '?')} подтверждён, "
                    f"но ответ на подтверждение и просьба об отзыве выключены")
        return
    # Один раз на заказ: подтверждение ловим двумя путями (смена статуса заказа
    # и системное сообщение в чате) — ответить нужно только один раз
    # chat_id у заказа — «users-<id>-<id>»; находим настоящий ID чата (до отметки «ответил»:
    # не нашли чат сейчас — запасной путь через системное сообщение ещё сможет ответить)
    chat_id = await accounts_manager.client_for(order).order_chat_id_async(order)
    if not chat_id:
        logger.warning(f"order_confirm_reply: нет чата для заказа #{getattr(order, 'id', '?')}")
        return
    if not await _first_time("confirmed", str(getattr(order, "id", "") or "")):
        return

    buyer      = getattr(order, "buyer_username", "") or ""
    order_id   = str(getattr(order, "id", "") or "")
    order_price = str(getattr(order, "price", "") or "")
    order_desc  = str(getattr(order, "description", "") or "")
    chat_name   = buyer

    # Отвечаем через аккаунт, на который пришёл заказ (мультиаккаунт)
    client = accounts_manager.client_for(order)

    sub_kw = dict(
        username=buyer,
        chat_name=chat_name,
        order_id=order_id,
        order_price=order_price,
        order_desc=order_desc,
    )
    acc = getattr(client, "index", 0)

    # 1) Сразу отвечаем (через очередь действий: FunPay не принял — повторит сама, ровно один раз)
    if cfg_confirm.enabled and cfg_confirm.text:
        st = await actions.send_fp(acc, chat_id, cfg_confirm.text, key=f"{order_id}:thanks", order_id=order_id,
                                   vars=sub_kw, client=client)
        logger.info(f"order_confirm_reply → заказ {order_id}, покупатель {buyer}: "
                    f"{'ok' if st == 'sent' else 'в очереди — отправлю, когда FunPay примет'}")

    # Заказ рекламы закрыт — больше не ждём ссылку на пост
    try:
        from modules.ad_orders import mark_confirmed
        mark_confirmed(order_id)
    except Exception:
        pass

    # 2) Просим отзыв: сразу следующим сообщением (пауза 0) или через N минут.
    # Отложенная просьба — запись в очереди действий, а не задача в памяти: переживает перезапуск.
    if cfg_review.enabled and cfg_review.text:
        delay = max(0, cfg_review.delay_minutes) * 60
        st = await actions.send_fp(acc, chat_id, cfg_review.text, key=f"{order_id}:review", order_id=order_id,
                                   vars=sub_kw, delay=delay, client=client)
        logger.info(f"ask_review → заказ {order_id} (delay {delay}s): {st}")


# ──────────────────────────────────────────────────────────────────────────────
# Автоответ сразу после оплаты (форк): «Присылайте текст рекламы на …»
# ──────────────────────────────────────────────────────────────────────────────

import time as _time
from pathlib import Path as _Path

_PAID_DONE_PATH = _Path(__file__).resolve().parent.parent / "data" / "paid_replied.json"
_paid_lock = asyncio.Lock()


_PAID_DOC = None


def _paid_doc():
    global _PAID_DOC
    if _PAID_DOC is None:
        from core.state_db import JsonDoc
        _PAID_DOC = JsonDoc(lambda: _PAID_DONE_PATH)   # data/state.db, документ «paid_replied»
    return _PAID_DOC


def _load_paid_done() -> dict:
    """Отметки «уже ответил». База не читается → StorageError: лучше не ответить, чем ответить дважды."""
    return _paid_doc().load()


def _save_paid_done(d: dict) -> None:
    # храним последние 3000 заказов
    if len(d) > 3000:
        d = dict(sorted(d.items(), key=lambda kv: kv[1])[-3000:])
    _paid_doc().save(d)


async def _first_time(kind: str, order_id: str) -> bool:
    """True, если по этому заказу действие kind ещё не выполнялось (и отмечает его)."""
    if not order_id:
        return True
    key = order_id if kind == "paid" else f"{kind}:{order_id}"
    async with _paid_lock:
        done = _load_paid_done()
        if key in done:
            return False
        done[key] = _time.time()
        _save_paid_done(done)
        return True


async def _unmark(kind: str, order_id: str) -> None:
    key = order_id if kind == "paid" else f"{kind}:{order_id}"
    async with _paid_lock:
        done = _load_paid_done()
        if done.pop(key, None) is not None:
            _save_paid_done(done)


def _is_my_purchase(message, buyer: str, order_id: str, what: str) -> bool:
    """«Покупатель <ваш ник> …» — это ВЫ купили у другого продавца: бот тут ничего не делает."""
    try:
        from core import deal_side
        from core.funpay_client import accounts_manager
        if (buyer or "").lower() in deal_side.my_names(accounts_manager.client_for(message)):
            logger.info(f"🛍 Заказ #{order_id}: это ваша покупка (вы {what} у продавца) — бот ничего не делает")
            return True
    except Exception as e:
        logger.debug(f"_is_my_purchase: {e}")
    return False


@event_bus.on(Event.NEW_MESSAGE)
async def confirmed_from_system_message(message) -> None:
    """
    Запасной путь: системное «Покупатель X подтвердил успешное выполнение заказа #ID».
    Приходит сразу и уже с правильным ID чата — не зависит от разбора списка продаж.
    """
    try:
        if getattr(message, "author_id", None) != 0:
            return
        from utils.fp_system import parse_confirmed
        parsed = parse_confirmed(getattr(message, "text", "") or "")
        if not parsed:
            return
        order_id, buyer = parsed
        if _is_my_purchase(message, buyer, order_id, "подтвердили"):
            return
        # 🔐 Текст мог написать кто угодно — сверяем с FunPay, что заказ правда подтверждён
        from utils.order_verify import verify
        if await verify(order_id, buyer, states=("CLOSED",), acc=getattr(message, "_palto_acc", None)) is None:
            logger.warning(f"🔐 «Подтвердил заказ #{order_id}» не подтвердилось на FunPay — игнорирую")
            return
        from types import SimpleNamespace
        order = SimpleNamespace(id=order_id, buyer_username=buyer, chat_id=getattr(message, "chat_id", None),
                                price="", description="")
        acc = getattr(message, "_palto_acc", None)
        if acc is not None:
            order._palto_acc = acc
        await handle_order_confirmed(order)
    except Exception as e:
        logger.exception(f"confirmed_from_system_message: {e}")


@event_bus.on(Event.NEW_MESSAGE)
async def paid_from_system_message(message) -> None:
    """
    Запасной путь для ответа после оплаты: системное «Покупатель X оплатил
    заказ #ID. Лот…». Приходит сразу и уже с правильным ID чата.
    Ответ — один раз на заказ (общая отметка с основным путём через ORDER_PAID).
    """
    try:
        from utils.fp_system import parse_paid
        text = getattr(message, "text", "") or ""
        if getattr(message, "author_id", None) != 0:
            return            # только системные сообщения FunPay (а не текст, который написал покупатель)
        parsed = parse_paid(text)
        if not parsed:
            return
        lot, order_id, buyer = parsed
        if _is_my_purchase(message, buyer, order_id, "оплатили"):
            return
        # 🔐 «Без оплаты — ничего»: сверяем с FunPay, что заказ существует, мой и оплачен
        from utils.order_verify import verify
        full = await verify(order_id, buyer, acc=getattr(message, "_palto_acc", None))
        if full is None:
            logger.warning(f"🔐 «Оплатил заказ #{order_id}» не подтвердилось на FunPay — ничего не делаю")
            return
        from types import SimpleNamespace
        order = SimpleNamespace(id=order_id, buyer_username=buyer, chat_id=getattr(message, "chat_id", None),
                                price=getattr(full, "sum", "") or "",
                                description=getattr(full, "short_description", None) or lot)
        acc = getattr(message, "_palto_acc", None)
        if acc is not None:
            order._palto_acc = acc
        await handle_order_paid(order)
    except Exception as e:
        logger.exception(f"paid_from_system_message: {e}")


@event_bus.on(Event.ORDER_PAID)
async def handle_order_paid(order) -> None:
    # 📢 Заказ рекламы: карточка вам в Telegram + ожидание ссылки на пост
    try:
        from modules.ad_orders import on_paid
        t = asyncio.create_task(on_paid(order))
        _bg_tasks.add(t)
        t.add_done_callback(_bg_tasks.discard)
    except Exception as e:
        logger.debug(f"ad_orders: {e}")
    try:
        cfg = config_manager.settings.order_paid_reply
        from utils.ad_duration import is_ad_lot
        if (config_manager.settings.ad_post.active() and config_manager.settings.ad_flow.enabled
                and is_ad_lot(str(getattr(order, "description", "") or ""))):
            return  # инструкцию покупателю отправит автопубликация (modules/ad_autopost.py)
        if not cfg.enabled or not (cfg.text or "").strip():
            return
        order_id = str(getattr(order, "id", "") or "")
        if not order_id:
            return
        buyer = getattr(order, "buyer_username", "") or ""
        bl = config_manager.settings.blacklist
        if bl.enabled and buyer in bl.nicknames:
            return
        client = accounts_manager.client_for(order)
        if client.account is None:
            return
        chat_id = await client.order_chat_id_async(order)
        if not chat_id:
            return
        # Один ответ на заказ — даже если событие пришло дважды или бот перезапускался
        if not await _first_time("paid", order_id):
            return
        await asyncio.sleep(max(0, cfg.delay_sec))
        st = await actions.send_fp(getattr(client, "index", 0), chat_id, cfg.text, key=f"{order_id}:paid",
                                   order_id=order_id, client=client, vars=dict(
                                       username=buyer, chat_name=buyer, order_id=order_id,
                                       order_price=str(getattr(order, "price", "") or ""),
                                       order_desc=str(getattr(order, "description", "") or "")))
        logger.info(f"paid_reply → заказ {order_id}, {buyer}: {st}")
    except Exception as e:
        logger.exception(f"paid_reply: {e}")
