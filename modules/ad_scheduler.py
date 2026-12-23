"""
📣 Реклама: планировщик (раздел 4.9 — вынесено из modules/ad_autopost.py).

Раз в 30 секунд берёт ближайшие таймеры заказов из автомата (modules/ad_fsm.py) и выполняет
их: публикация из очереди, напоминания молчащему покупателю, проверка, что пост жив,
открепление и удаление по сроку.
"""
from __future__ import annotations

import asyncio
import time
from typing import Optional

from utils import ad_duration
from utils.logger import logger
from modules import ad_orders as ad
from modules import ad_fsm
from modules.ad_fsm import (COLLECT, CONFIRM, PENDING, PUBLISHED, PUBLISHING)
from modules.ad_parse import split_buttons
from modules.ad_autopost import (_bot, _locks, _orders_in_chat, _post, _save_post, _spawn,
                                 _start_next_in_chat, cfg, post_text)
from modules import ad_publish


_sched_task: Optional[asyncio.Task] = None


async def start() -> None:
    global _sched_task
    try:   # таблица orders (состояния и таймеры) — по записям заказов: после переноса данных / восстановления
        with ad._lock:
            entries = [dict(e) for e in ad._load().values() if e.get("post")]
        ad_fsm.rebuild(entries)
        for oid in ad_fsm.stuck(entries):
            logger.error(f"ad_fsm: заказ #{oid} ведёт бот, но у него нет следующего шага — проверьте карточку")
    except Exception as ex:
        logger.warning(f"ad_fsm: таблица заказов: {ex}")
    if _sched_task is None or _sched_task.done():
        _sched_task = asyncio.create_task(_loop(), name="ad-autopost")
        logger.info("📣 Автопубликация рекламы: планировщик запущен")


async def _loop() -> None:
    await asyncio.sleep(20)
    while True:
        try:
            await _tick()
        except Exception as ex:
            logger.exception(f"ad_autopost tick: {ex}")
        await asyncio.sleep(20)


async def _tick() -> None:
    """Таймеры автомата (modules/ad_fsm.py): у каждого заказа, который ведёт бот, есть ближайшее действие."""
    now = time.time()
    with ad._lock:
        entries = [dict(e) for e in ad._load().values() if e.get("post")]
    for e in entries:
        oid = e["order_id"]
        t = ad_fsm.timer(e, now)
        if t is None or t.at > now:
            continue
        try:
            await _TIMER_ACTIONS[t.action](e, now)
        except Exception as ex:
            logger.warning(f"ad_autopost tick #{oid} ({t.action}): {ex}")


async def _t_publish(e: dict, now: float) -> None:
    _spawn(ad_publish.request_publish(e["order_id"]))


async def _t_publish_approved(e: dict, now: float) -> None:
    _spawn(ad_publish.request_publish(e["order_id"], approved=True))      # под замком заказа — без двойной публикации


async def _t_start_if_free(e: dict, now: float) -> None:
    """Заказ ждёт предыдущий в этом чате: тот уже не в работе — начинаем этот, иначе ждём дальше."""
    oid, chat = e["order_id"], e.get("chat_id")
    busy = [o for o in _orders_in_chat(chat) if o["order_id"] != oid and o.get("ts", 0) <= e.get("ts", 0)
            and _post(o).get("stage") in ad_publish.IN_FLIGHT + (PUBLISHING,) and _post(o).get("stage") != PENDING]
    if busy:
        async with _locks[oid]:
            cur = ad.get(oid)
            if cur and _post(cur).get("stage") == PENDING:
                pc = _post(cur)
                pc["stage_ts"] = now
                _save_post(oid, pc)
        return
    await _start_next_in_chat(chat)


async def _t_remind(e: dict, now: float) -> None:
    oid, p = e["order_id"], _post(e)
    st = p.get("stage")
    n = ad_fsm.reminders_sent(p, ad_fsm.quiet_since(e))
    if p.get("story_offer"):
        text = ("Напоминаю 🙂 Истории бот публиковать не может: напишите «да» — опубликую ваш пост обычным постом "
                "в канале на тот же срок, или «отменить заказ» — верну деньги.")
    elif st == COLLECT and (post_text(p) or p["images"]):
        text = "Вы прислали часть поста 🙂 Если это всё — напишите «готово», и я покажу предпросмотр."
    elif st == COLLECT:
        text = "Напоминаю: пришлите, пожалуйста, текст рекламного поста (и фото, если нужно) — " \
               "затем напишите «готово» 🙌"
    else:
        text = "Пост готов к публикации 🙂 Если всё верно — напишите «да», если нужно исправить — «заново»."
    if n >= 1 and not p.get("story_offer"):
        text += " Если реклама уже не нужна — напишите «отменить заказ»."
    p["reminded"] = True
    p["remind_log"] = (list(p.get("remind_log") or []) + [now])[-10:]
    _save_post(oid, p)
    await ad._send_to_buyer(e, text)


async def _t_silent_buyer(e: dict, now: float) -> None:
    """Покупатель молчит SILENT_BUYER_REFUND_H часов (раздел 5): возврат. Теневой режим / выше лимита —
    решение записано, заказ остаётся вам (покупатель может вернуться и продолжить)."""
    from core import refunds
    oid = e["order_id"]
    hours = int(ad_fsm.silent_after_sec() // 3600)
    what = "не ответил на предпросмотр" if _post(e).get("stage") == CONFIRM else "не прислал пост"
    res = await refunds.refund(oid, e.get("acc", 0), e.get("price"), f"покупатель {what} за {hours} ч", "silent")
    if res in (refunds.DONE, refunds.QUEUED):
        await ad._send_to_buyer(e, f"Вы так и не прислали пост для рекламы, поэтому я отменил заказ и "
                                   f"{'вернул деньги' if res == refunds.DONE else 'оформил возврат денег'} 🙏 "
                                   "Если реклама снова понадобится — будем рады!", key=f"{oid}:refund-msg")
        return
    async with _locks[oid]:
        cur = ad.get(oid)
        if not cur:
            return
        pc = _post(cur)
        if pc.get("stage") in (COLLECT, CONFIRM) and not pc.get("handoff"):
            pc["handoff"] = "refund_owner" if res == refunds.OWNER else "silent"
            _save_post(oid, pc)


async def _t_check_alive(e: dict, now: float) -> None:
    """Раздел 5: пост удалён из канала раньше срока — публикуем заново на оставшийся срок, новая ссылка."""
    oid, p = e["order_id"], _post(e)
    gone = await _post_is_gone(p)
    async with _locks[oid]:
        cur = ad.get(oid)
        pc = _post(cur) if cur else None
        if pc is None or pc.get("stage") != PUBLISHED or pc.get("deleted"):
            return
        pc["alive_ts"] = now
        if not gone or now >= float(pc.get("delete_at") or 0) - 600:
            pc.pop("gone_suspect", None)
            _save_post(oid, pc)
            return
        if not pc.get("gone_suspect"):
            # Первый ответ «нет такого сообщения» — перепроверим через 5 минут, прежде чем публиковать снова
            pc["gone_suspect"] = now
            pc["alive_ts"] = now - ad_fsm.ALIVE_CHECK_SEC + 300
            _save_post(oid, pc)
            return
        pc.pop("gone_suspect", None)
        from core import decisions
        decisions.log(oid, "republish_deleted", f"пост {pc.get('link')} пропал из канала до срока — публикую снова")
        pc.update(stage=PUBLISHING, stage_ts=now, keep_deadline=True, republished=int(pc.get("republished", 0)) + 1)
        _save_post(oid, pc)
    logger.warning(f"ad_autopost: пост по заказу #{oid} пропал из канала до срока — публикую заново")
    await ad_publish._do_publish(oid)


async def _post_is_gone(p: dict) -> bool:
    """Есть ли пост в канале. Проверка без следов: правка кнопок на те же самые — «не изменено» значит пост на месте.
    True — только если Telegram прямо ответил «нет такого сообщения»."""
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
    ids = p.get("message_ids") or []
    if not ids:
        return False
    buttons = split_buttons(post_text(p))[1]
    markup = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=t, url=u)] for t, u in buttons]) \
        if buttons else None
    mid = ids[-1] if buttons else ids[0]
    try:
        await _bot().edit_message_reply_markup(chat_id=cfg().channel_id, message_id=mid, reply_markup=markup)
        return False
    except Exception as ex:
        return "message to edit not found" in str(ex).lower()   # только однозначный ответ «удалено»


async def _t_check_links(e: dict, now: float) -> None:
    """Раз в 6 ч: куда теперь ведут ссылки опубликованного поста. Стали вести на мошенничество / вредоносное —
    удаляем пост и объясняем покупателю; ссылка просто не открывается — строка в сводке."""
    from core import decisions
    from core import moderation as mod
    oid = e["order_id"]
    v, _notes = await mod.check_links(list(_post(e).get("links") or []))
    async with _locks[oid]:
        cur = ad.get(oid)
        pc = _post(cur) if cur else None
        if pc is None or pc.get("stage") != PUBLISHED or pc.get("deleted"):
            return
        pc["links_ts"] = now
        _save_post(oid, pc)
    if v is None:
        return
    if v.action == mod.REJECT:
        decisions.log(oid, "links_turned_bad", f"ссылка в посте {pc.get('link', '')} теперь ведёт не туда: {v.reason} — удаляю")
        ok, err = await ad_publish.delete_post(oid)
        if not ok:
            await ad_publish._cleanup_retry(oid, "delete", err)
        await ad._send_to_buyer(e, f"Ссылка в вашем посте теперь ведёт на запрещённый ресурс ({v.reason}), поэтому "
                                   "пост пришлось удалить из канала 🙏", key=f"{oid}:links-bad")
    elif not pc.get("links_warned"):
        decisions.log(oid, "digest_link_broken", f"ссылка в посте {pc.get('link', '')}: {v.reason}")
        async with _locks[oid]:
            cur = ad.get(oid)
            if cur:
                pc = _post(cur)
                pc["links_warned"] = True
                _save_post(oid, pc)


async def _t_confirm_remind(e: dict, now: float) -> None:
    """Срок вышел, заказ не подтверждён: одно вежливое напоминание; дальше — строка в сводке (журнал решений)."""
    from core import decisions
    oid = e["order_id"]
    async with _locks[oid]:
        cur = ad.get(oid)
        pc = _post(cur) if cur else None
        if pc is None or pc.get("confirm_reminded"):
            return
        pc["confirm_reminded"] = True
        _save_post(oid, pc)
    await ad._send_to_buyer(e, "Здравствуйте! Срок размещения вашей рекламы закончился 🙂 Если всё понравилось — "
                               "подтвердите, пожалуйста, заказ на FunPay. Спасибо!", key=f"{oid}:confirm-remind")
    decisions.log(oid, "digest_unconfirmed",
                  f"заказ не подтверждён после срока; текст для поддержки FunPay: «Заказ #{oid}: услуга оказана — "
                  f"пост {pc.get('link', '')} размещён в канале на оплаченный срок и удалён по его окончании. "
                  f"Покупатель не подтверждает заказ. Прошу подтвердить выполнение.»")


async def _t_check_published(e: dict, now: float) -> None:
    await ad_publish.recover_publishing(e["order_id"], now)


async def _t_cleanup(e: dict, now: float) -> None:
    """Срок закрепа/поста вышел: открепляем/удаляем. Сбой — повтор с паузой до 72 ч (срок не стираем)."""
    oid, p = e["order_id"], _post(e)
    if (p.get("unpin_at") and p["unpin_at"] <= now and p.get("pinned")
            and p.get("unpin_retry_at", 0) <= now and not p.get("deleted")):
        ok, err = await ad_publish.set_pin(oid, False)
        if not ok:
            await ad_publish._cleanup_retry(oid, "unpin", err)
        p = _post(ad.get(oid) or e)
    if (p.get("delete_at") and p["delete_at"] <= now and not p.get("deleted")
            and p.get("delete_retry_at", 0) <= now):
        ok, err = await ad_publish.delete_post(oid)
        if not ok:   # удалилось — видно в карточке; не удалилось — повторим сами
            await ad_publish._cleanup_retry(oid, "delete", err)
        elif ad_fsm._autonomy():
            await _expiry_report(oid, p)


async def _expiry_report(oid: str, p: dict) -> None:
    """Срок закончился, пост удалён: покупателю — сколько пост простоял и (открытый канал) сколько просмотров."""
    e = ad.get(oid)
    if not e:
        return
    stood = max(0.0, time.time() - float(p.get("published_ts") or time.time()))
    hours = int(round(stood / 3600))
    views = None
    if cfg().channel_username and p.get("message_ids"):
        try:
            from core import channel_probe
            views = await channel_probe.views(cfg().channel_username, p["message_ids"][0])
        except Exception:
            views = None
    text = (f"Срок размещения закончился: пост простоял в канале {ad_duration.human(hours, 'hour') if hours else 'меньше часа'}"
            + (f" и набрал {views} просмотров" if views else "") + ", теперь удалён. Спасибо, что выбрали нас! 🙌")
    await ad._send_to_buyer(e, text, key=f"{oid}:expiry-report")


_TIMER_ACTIONS = {
    "publish": _t_publish, "publish_approved": _t_publish_approved, "start_if_free": _t_start_if_free,
    "remind": _t_remind, "silent_buyer": _t_silent_buyer, "check_published": _t_check_published,
    "cleanup": _t_cleanup, "check_alive": _t_check_alive, "confirm_remind": _t_confirm_remind,
    "check_links": _t_check_links,
}
