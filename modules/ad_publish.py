"""
📣 Реклама: публикация и управление опубликованным постом (раздел 4.9 — вынесено из
modules/ad_autopost.py): очередь «топа», тихие часы, проверка содержания, отправка в канал,
ссылка покупателю, сверка после сбоя, удаление/открепление по сроку.
"""
from __future__ import annotations

import asyncio
import html
import time
from datetime import datetime, timedelta
from typing import List, Optional, Tuple

from config.settings import config_manager
from utils.logger import logger
from modules import ad_orders as ad
from modules import ad_fsm
from modules.ad_fsm import (APPROVAL, CANCELLED, COLLECT, CONFIRM, FAILED, MANUAL, MAX_AUTO_RETRIES,
                            PAUSED, PENDING, PUBLISHED, PUBLISHING, QUEUED, READY)
from modules.ad_parse import (MSK, _fmt_ts, split_buttons)
from modules.ad_autopost import (AUTO_PUBLISH_STAGES, CLEANUP_GIVE_UP_SEC, MAX_CAPTION, MAX_IMAGES,
                                 NEVER_PUBLISH, PHOTO_ROUNDS, _approval_card, _bot, _duration, _final_text,
                                 _is_story, _kb_approval, _kb_failed, _kb_post, _locks, _notify_admin, _post,
                                 _save_post, _spawn, _start_next_in_chat, cancel_order, cfg, post_text)
from modules import ad_channel


def _in_quiet(dt: datetime) -> bool:
    a, b = cfg().quiet_from, cfg().quiet_to
    if a < 0 or b < 0 or a == b:
        return False
    h = dt.hour
    return (a <= h < b) if a < b else (h >= a or h < b)


def _after_quiet(dt: datetime) -> datetime:
    b = cfg().quiet_to
    target = dt.replace(hour=b, minute=0, second=0, microsecond=0)
    if target <= dt:
        target += timedelta(days=1)
    return target


def planned_time(order_id: str) -> Tuple[float, str]:
    """
    Когда можно публиковать: (время, причина ожидания или '').
    Рекламный пост с «топом» (1/24) занимает канал на время топа — следующий
    рекламный пост встаёт сразу после. Плюс «тихие часы».
    """
    now = time.time()
    with ad._lock:
        others = [x for x in ad._load().values() if x.get("order_id") != order_id and x.get("post")]
    windows = []
    for x in others:
        px = _post(x)
        if px.get("stage") == PUBLISHED and not px.get("deleted") and px.get("top_until", 0) > now:
            windows.append((px.get("published_ts", now), px["top_until"], "сейчас в топе канала другой рекламный пост"))
        elif px.get("stage") == QUEUED and px.get("publish_at"):
            top = int(x.get("top_hours") or 0) * 3600
            windows.append((px["publish_at"], px["publish_at"] + max(top, 60), "перед вами в очереди другой рекламный пост"))
    when, reason = now, ""
    e = ad.get(order_id) or {}
    want = _post(e).get("want_at") if e else None
    if want and want > now:
        when, reason = want, "по вашей просьбе"
    for _ in range(50):
        moved = False
        for a, b, why in windows:
            if a <= when < b:
                when, reason, moved = b, why, True
        dt = datetime.fromtimestamp(when, MSK)
        if _in_quiet(dt):
            when, reason, moved = _after_quiet(dt).timestamp(), "ночью посты не публикуются", True
        if not moved:
            break
    return when, reason


async def request_publish(order_id: str, approved: bool = False, now: bool = False) -> None:
    """
    Покупатель сказал «да» → публикуем (или ставим в очередь / на вашу проверку).
    approved — вы одобрили (если включена проверка); now — «📣 Опубликовать сейчас» (без очереди).
    """
    from utils import shutdown
    if shutdown.stopping():
        # Бот останавливается: новую публикацию не начинаем — после запуска её продолжит планировщик
        logger.info(f"ad_autopost: #{order_id} — остановка бота, публикация после перезапуска")
        return
    try:
        async with shutdown.critical(f"публикация #{order_id}"):
            await _request_publish_locked(order_id, approved, now)
    except Exception as ex:
        logger.exception(f"ad_autopost.request_publish: {ex}")


async def _request_publish_locked(order_id: str, approved: bool, now: bool) -> None:
    async with _locks[order_id]:
        e = ad.get(order_id)
        if not e:
            return
        p = _post(e)
        st = p.get("stage")
        # 🔐 Публикуем только то, что покупатель подтвердил (или вы нажали «Опубликовать сейчас»):
        # отмена, возврат, ручной режим, уже опубликованный пост — никогда.
        if st in NEVER_PUBLISH or (not now and st not in AUTO_PUBLISH_STAGES):
            logger.info(f"ad_autopost: заказ #{order_id} — публикация не запущена (этап {st})")
            return
        if not (post_text(p) or p["images"] or p.get("kind") == "repost"):
            return
        if cfg().require_approval and not approved:
            p.update(stage=APPROVAL, stage_ts=time.time())
            _save_post(order_id, p)
            await ad._send_to_buyer(e, "Спасибо! Пост передан на проверку — опубликую в ближайшее время 🙌")
            await _notify_admin(_approval_card(e, p), _kb_approval(order_id), force=True)
            return
        if not now and not await _moderate(order_id, e, p):   # 🛡 проверка содержания (раздел 5)
            return
        if not now and not _is_story(e):      # история не занимает ленту — очередь «топа» не нужна
            when, reason = planned_time(order_id)
            if when - time.time() > 30:
                already = p.get("stage") == QUEUED and abs(p.get("publish_at", 0) - when) < 60
                p.update(stage=QUEUED, publish_at=when, stage_ts=time.time())
                _save_post(order_id, p)
                if not already:
                    head = "Хорошо, перенёс 🙂 Опубликую" if p.pop("rescheduled", False) else \
                        "Спасибо! Ваш пост будет опубликован"
                    _save_post(order_id, p)
                    await ad._send_to_buyer(e, f"{head} {_fmt_ts(when)} по МСК — "
                                               f"{reason}. Я пришлю ссылку сразу после публикации.")
                    pass   # карточка заказа покажет «🕒 В очереди»
                return
        if not now:
            from core import selfcheck
            why = selfcheck.irreversible_blocked()
            if why:
                # Раздел 4.8: FunPay изменил страницу — новые публикации ждут (по таймеру очереди)
                p.update(stage=QUEUED, publish_at=time.time() + 600, stage_ts=time.time())
                tell = not p.get("delay_told")
                p["delay_told"] = True
                _save_post(order_id, p)
                logger.warning(f"ad_autopost: #{order_id} — публикация ждёт: {why}")
                if tell:
                    await ad._send_to_buyer(e, "Публикация немного задерживается по технической причине — "
                                               "опубликую, как только всё восстановится, и сразу пришлю ссылку 🙏")
                return
        p.update(stage=PUBLISHING, stage_ts=time.time())
        _save_post(order_id, p)
    await _do_publish(order_id)


MOD_WAIT_SEC = 600            # ИИ-проверка недоступна — повтор через 10 минут (пост ждёт, не публикуется)


MOD_FIX_ATTEMPTS = 2          # отклонённый пост можно исправить 2 раза, дальше — возврат


MOD_CACHE_SEC = 6 * 3600      # одобренный пост повторно не проверяем 6 часов


LINKS_CHECK_SEC = 6 * 3600    # ссылки опубликованного поста — раз в 6 часов


def owner_approved_content(order_id: str) -> None:
    """Вы нажали «✅ Опубликовать» на карточке проверки: этот пост (именно этот текст) проверку прошёл."""
    from core import moderation as mod
    e = ad.get(order_id)
    if not e:
        return
    p = _post(e)
    text, buttons = split_buttons(post_text(p))
    p["mod_owner_ok"] = mod.content_hash(text, p["images"], buttons)
    _save_post(order_id, p)


async def _moderate(order_id: str, e: dict, p: dict) -> bool:
    """Проверка содержания перед публикацией (вызывается под _locks[order_id]). True — можно публиковать.
    allow → дальше; fix/reject → причина покупателю, 2 попытки исправить, потом возврат;
    ИИ недоступен → пост ждёт. Теневой режим: решение записывается, отклонённый пост — на вашу проверку."""
    from core import decisions
    from core import moderation as mod
    if p.get("kind") == "repost":
        return True        # текст чужого поста до пересылки не виден боту (см. DECISIONS.md)
    text, buttons = split_buttons(post_text(p))
    h = mod.content_hash(text, p["images"], buttons)
    if p.get("mod_owner_ok") == h:
        return True
    cache = p.get("moderation") or {}
    if cache.get("h") == h and cache.get("action") == mod.ALLOW and time.time() - cache.get("ts", 0) < MOD_CACHE_SEC:
        return True
    v = await mod.check_post(text, p["images"], buttons)
    now_ts = time.time()
    p["moderation"] = {"h": h, "action": v.action, "reason": v.reason, "source": v.source, "ts": now_ts}
    auto = ad_fsm._autonomy()
    if v.action == mod.ALLOW:
        p["links"] = v.links
        p["links_ts"] = now_ts
        p.pop("mod_wait_since", None)
        _save_post(order_id, p)
        return True
    decisions.log(order_id, f"moderation:{v.action}", f"{v.source}: {v.reason}",
                  decisions.AUTO if auto else decisions.SHADOW)
    if v.action == mod.WAIT:
        if not auto:
            _save_post(order_id, p)
            return True    # теневой режим: как раньше — публикуем, а «пост бы ждал» записано в журнал
        since = p.setdefault("mod_wait_since", now_ts)
        if now_ts - since > 6 * 3600 and not p.get("mod_wait_told"):
            p["mod_wait_told"] = True
            decisions.log(order_id, "digest_ai_down", f"пост ждёт ИИ-проверки больше 6 ч ({v.reason})")
        p.update(stage=QUEUED, publish_at=now_ts + MOD_WAIT_SEC, stage_ts=now_ts)
        _save_post(order_id, p)
        logger.warning(f"ad_autopost: #{order_id} — {v.reason}, пост ждёт и не публикуется")
        return False
    if not auto:
        p.update(stage=APPROVAL, stage_ts=now_ts)
        _save_post(order_id, p)
        await _notify_admin(_approval_card(e, p) + f"\n\n🛡 <b>Проверка не пропустила:</b> {html.escape(v.reason)}",
                            _kb_approval(order_id))
        return False
    n = int(p.get("mod_rejects", 0)) + 1
    p["mod_rejects"] = n
    if n > MOD_FIX_ATTEMPTS:
        from core import refunds
        p.update(stage=PAUSED, prev_stage=p.get("stage"), stage_ts=now_ts)
        _save_post(order_id, p)
        res = await refunds.refund(order_id, e.get("acc", 0), e.get("price"),
                                   f"пост не прошёл проверку {n} раза: {v.reason}", "content")
        if res == refunds.OWNER:            # выше лимита / спор — решаете вы; иначе бот довёл заказ сам
            cur = ad.get(order_id)
            if cur:
                pc = _post(cur)
                pc["handoff"] = "content"
                _save_post(order_id, pc)
        if res in (refunds.DONE, refunds.QUEUED, refunds.ALREADY):
            await ad._send_to_buyer(e, f"К сожалению, пост снова не прошёл проверку: {v.reason}. Опубликовать его "
                                       "мы не можем, поэтому отменил заказ и "
                                       + ("вернул деньги 🙏" if res != refunds.QUEUED else "оформил возврат денег 🙏"),
                                    key=f"{order_id}:content-refund")
        return False
    left = MOD_FIX_ATTEMPTS - n + 1
    p.update(stage=COLLECT, stage_ts=now_ts, texts=[], images=[], reminded=False, remind_log=[])
    p.pop("kind", None)
    p.pop("publish_at", None)
    _save_post(order_id, p)
    verb = "нужно поправить" if v.action == mod.FIX else "не прошёл проверку"
    await ad._send_to_buyer(e, f"Извините, пост {verb}: {v.reason}. Пришлите, пожалуйста, исправленный пост целиком "
                               f"(текст и фото) и напишите «готово». Попыток исправить: {left}.",
                            key=f"{order_id}:mod:{h}")
    return False


def _client_for_acc(acc=None):
    """Клиент аккаунта заказа (мультиаккаунт): фото и сообщения — через тот аккаунт, где был заказ."""
    from core.funpay_client import accounts_manager
    if acc is not None:
        cl = accounts_manager.get(acc)
        if cl is not None and getattr(cl, "account", None) is not None:
            return cl
    return accounts_manager.active()


def _retry_pause(attempt: int) -> float:
    """Пауза перед повтором скачивания (тесты подменяют на 0)."""
    return (1, 3, 6)[min(attempt, 2)]


async def _download_once(url: str, acc=None) -> Tuple[Optional[bytes], bool]:
    """→ (данные, ошибка_окончательная). Окончательная — фото больше нет на FunPay (404/410) или оно огромное."""
    client = _client_for_acc(acc)

    def get() -> Tuple[Optional[bytes], bool]:
        import requests
        sess = getattr(client.account, "session", None) or requests
        proxies = getattr(client.account, "proxy", None) or None
        r = sess.get(url, timeout=25, proxies=proxies)
        if r.status_code in (404, 410):
            return None, True
        if r.status_code != 200 or len(r.content) < 100:
            return None, False
        if len(r.content) > 10 * 1024 * 1024:
            return None, True
        return r.content, False

    try:
        return await asyncio.get_running_loop().run_in_executor(None, get)
    except Exception as ex:
        logger.warning(f"ad_autopost: не скачал фото {url}: {type(ex).__name__}: {str(ex)[:120]}")
        return None, False


async def _download(url: str, acc=None, attempts: int = 3) -> Tuple[Optional[bytes], bool]:
    """Скачивает фото из чата FunPay с повторами. → (данные, ошибка_окончательная)."""
    permanent = False
    for attempt in range(attempts):
        if attempt:
            await asyncio.sleep(_retry_pause(attempt - 1))
        data, permanent = await _download_once(url, acc)
        if data or permanent:
            return data, permanent
    return None, permanent


async def _send_post(text: str, images: List[Tuple[str, bytes]], buttons=None) -> List[int]:
    """Публикует пост в канал. → id сообщений (первое — ссылка на пост)."""
    from aiogram.types import (BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto,
                               LinkPreviewOptions)
    bot, ch = _bot(), cfg().channel_id
    plain = {"parse_mode": None}
    if buttons:
        plain["reply_markup"] = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text=t, url=u)] for t, u in buttons])
    if not images:
        m = await bot.send_message(ch, text, **plain)
        return [m.message_id]
    files = [BufferedInputFile(data, filename=f"photo{i}.jpg") for i, (_, data) in enumerate(images)]
    if len(images) == 1:
        if len(text) <= MAX_CAPTION:
            m = await bot.send_photo(ch, files[0], caption=text or None, **plain)
            return [m.message_id]
        # Длинный текст + одно фото: одним постом — картинка над текстом (превью ссылки на фото)
        try:
            m = await bot.send_message(ch, text, link_preview_options=LinkPreviewOptions(
                url=images[0][0], prefer_large_media=True, show_above_text=True), **plain)
            return [m.message_id]
        except Exception as ex:
            logger.info(f"ad_autopost: превью-фото не сработало ({ex}) — фото и текст отдельно")
            m1 = await bot.send_photo(ch, files[0], **plain)
            m2 = await bot.send_message(ch, text, **plain)
            return [m1.message_id, m2.message_id]
    markup = plain.pop("reply_markup", None)    # у альбома в Telegram кнопок быть не может —
    caption_fits = len(text) <= MAX_CAPTION and markup is None   # текст с кнопками идёт следом за альбомом
    media = [InputMediaPhoto(media=f, caption=(text or None) if (i == 0 and caption_fits) else None, parse_mode=None)
             for i, f in enumerate(files)]
    msgs = await bot.send_media_group(ch, media)
    ids = [m.message_id for m in msgs]
    if text and not caption_fits:
        m = await bot.send_message(ch, text, reply_markup=markup, **plain)
        ids.append(m.message_id)
    elif markup is not None:
        m = await bot.send_message(ch, "👇", reply_markup=markup, **plain)
        ids.append(m.message_id)
    return ids


async def _do_publish(order_id: str) -> None:
    e = ad.get(order_id)
    if not e:
        return
    p = _post(e)
    # 🔐 Перед публикацией: заказ не возвращён? (не смогли проверить — заказ уже проверен при оплате)
    try:
        from utils.order_verify import is_refunded
        if await is_refunded(order_id, e.get("acc")):
            await cancel_order(order_id, "заказ возвращён на FunPay")
            return
    except Exception as ex:
        logger.debug(f"ad_autopost: проверка возврата #{order_id}: {ex}")
    if _is_story(e):
        if ad_fsm._autonomy():
            await _story_offer(order_id)
        else:
            await _story_to_admin(order_id)
        return
    ok, ch_msg = await ad_channel.channel_status(force=True)
    if not ok:
        await _fail(order_id, ch_msg, rights=True)
        return
    if p.get("kind") == "repost":
        await _publish_repost(order_id)
        return
    images, failed, permanent = [], [], False
    for url in p["images"]:
        data, perm = await _download(url, e.get("acc"))
        if data:
            images.append((url, data))
        else:
            failed.append(url)
            permanent = permanent or perm
    if failed:
        # 🔐 Покупатель оплатил пост С ФОТО — без фото не публикуем
        await _photo_problem(order_id, failed, permanent)
        return
    text = _final_text(p)
    # 🔐 Намерение до отправки (дефект 9): упадём между «Telegram принял» и «записали» — после запуска
    # бот найдёт пост в канале по тексту и последнему известному номеру сообщения, а не опубликует второй раз
    async with _locks[order_id]:
        cur = ad.get(order_id)
        pc = _post(cur) if cur else None
        if pc is None or pc.get("stage") != PUBLISHING:
            return
        pc["publish_intent"] = {"ts": time.time(), "last_mid": ad_channel._channel_last_mid(), "text": text[:1000],
                                "layout": _layout(text, len(images), bool(split_buttons(post_text(p))[1]))}
        _save_post(order_id, pc)
    from aiogram.exceptions import TelegramRetryAfter
    ids, last_err = None, ""
    for attempt in range(3):
        try:
            ids = await _send_post(text, images, split_buttons(post_text(p))[1])
            break
        except TelegramRetryAfter as ex:
            await asyncio.sleep(min(int(getattr(ex, "retry_after", 5)) + 1, 60))
            last_err = "Telegram попросил подождать"
        except Exception as ex:
            last_err = f"{type(ex).__name__}: {str(ex)[:200]}"
            logger.warning(f"ad_autopost: публикация #{order_id}, попытка {attempt + 1}: {last_err}")
            await asyncio.sleep(3 * (attempt + 1))
    if not ids:
        await _fail(order_id, last_err or "Telegram не принял пост")
        return
    await _after_published(order_id, ids, slot=_text_slot(text, images, ids, bool(split_buttons(post_text(p))[1])))


async def _photo_problem(order_id: str, failed: List[str], permanent: bool) -> None:
    """Фото не скачалось: повторим через 10 минут; не вышло PHOTO_ROUNDS раз (или фото удалено) —
    просим покупателя прислать фото заново. Текст поста сохраняется."""
    async with _locks[order_id]:
        e = ad.get(order_id)
        if not e:
            return
        p = _post(e)
        if p.get("stage") in (CANCELLED, PAUSED, PUBLISHED, MANUAL):
            return
        now = time.time()
        rounds = int(p.get("photo_fail", 0)) + 1
        ask = permanent or rounds >= PHOTO_ROUNDS
        if ask:
            p["images"] = [u for u in p.get("images", []) if u not in failed]
            p.update(stage=COLLECT, stage_ts=now, last_content_ts=now, reminded=True, photo_fail=0)
            p.pop("approved_ts", None)
        else:
            p.update(stage=FAILED, stage_ts=now, photo_fail=rounds,
                     fail_reason=f"не скачалось фото из чата FunPay ({len(failed)} шт.) — повторю")
        tell_delay = not ask and not p.get("buyer_told_delay")
        if tell_delay:
            p["buyer_told_delay"] = True
        _save_post(order_id, p)
    logger.warning(f"ad_autopost: #{order_id} — не скачалось фото ({len(failed)} шт.), "
                   f"{'прошу прислать заново' if ask else f'повтор {rounds}/{PHOTO_ROUNDS} через 10 минут'}")
    if ask:
        await ad._send_to_buyer(e, "Не получилось загрузить фото из чата FunPay 😔 Пришлите, пожалуйста, фото ещё "
                                   "раз — без него пост не публикую. Текст я сохранил; когда всё отправите — "
                                   "напишите «готово».")
    elif tell_delay:
        await ad._send_to_buyer(e, "Публикация немного задерживается — опубликую в ближайшее время и сразу "
                                   "пришлю ссылку 🙏")


def _text_slot(text: str, images, ids: List[int], buttons: bool) -> Optional[dict]:
    """Где в канале лежит текст поста (для правки опечатки после публикации): сообщение, способ, кнопки."""
    n = len(images)
    if not text:
        return None
    if n == 0:
        return {"mid": ids[0], "how": "text", "markup": True}
    if n == 1:
        if len(ids) == 2:
            return {"mid": ids[1], "how": "text", "markup": True}
        if len(text) <= MAX_CAPTION:
            return {"mid": ids[0], "how": "caption", "markup": True}
        return {"mid": ids[0], "how": "text", "preview": images[0][0], "markup": True}
    if len(text) <= MAX_CAPTION and not buttons:
        return {"mid": ids[0], "how": "caption", "markup": False}
    return {"mid": ids[n], "how": "text", "markup": True} if len(ids) > n else None


async def _after_published(order_id: str, ids: List[int], lost: int = 0, notes: Optional[List[str]] = None,
                           slot: Optional[dict] = None) -> None:
    """Пост в канале: закреп, удаление по сроку, топ, ссылка покупателю, карточка вам."""
    e = ad.get(order_id)
    p = _post(e)
    if slot:
        p["text_slot"] = slot
    else:
        p.pop("text_slot", None)          # пост найден после сбоя / репост — где текст, точно не знаем
    was = p.get("stage")
    now = time.time()
    d = _duration(e)
    link = ad_channel.link_for(ids[0])
    ad_channel._remember_channel_mid(max(ids))
    p.pop("publish_intent", None)
    if p.pop("keep_deadline", False):
        # Пост пропал раньше срока и опубликован заново: срок прежний, покупателю — новая ссылка
        p.update(stage=PUBLISHED, message_ids=ids, link=link, stage_ts=now, alive_ts=now, retries=0)
        p.pop("pinned", None)
        if p.get("unpin_at") and p["unpin_at"] > now:
            try:
                await _bot().pin_chat_message(cfg().channel_id, ids[0], disable_notification=True)
                p["pinned"] = True
            except Exception as ex:
                logger.warning(f"ad_autopost: закреп после повторной публикации #{order_id}: {ex}")
        _save_post(order_id, p)
        until = f" Размещение — до {_fmt_ts(p['delete_at'])} МСК." if p.get("delete_at") else ""
        await ad._send_to_buyer(e, f"Ваш пост пропал из канала раньше срока — я опубликовал его заново: {link}.{until}",
                                key=f"{order_id}:relink:{link}")
        return
    p.update(stage=PUBLISHED, message_ids=ids, link=link, published_ts=now, stage_ts=now, retries=0, photo_fail=0,
             top_until=now + (d.top_hours * 3600 if d and d.top_hours else 0))
    if d and not d.forever and d.hours > 0 and cfg().delete_after_expiry:
        p["delete_at"] = now + d.hours * 3600
    pin_note = ""
    if d and d.pin:
        try:
            await _bot().pin_chat_message(cfg().channel_id, ids[0], disable_notification=True)
            p["pinned"] = True
            hours = d.pin_hours or (d.hours if not d.forever else 0)
            if hours > 0:
                p["unpin_at"] = now + hours * 3600
            pin_note = "\n📌 Закреплён" + (f" до {_fmt_ts(p['unpin_at'])}" if p.get("unpin_at") else "")
        except Exception as ex:
            pin_note = f"\n⚠️ Не смог закрепить ({type(ex).__name__}) — закрепите вручную"
    _save_post(order_id, p)
    logger.info(f"📣 Пост по заказу #{order_id} опубликован: {link}")
    if was in (CANCELLED, PAUSED):
        # Пока шла публикация, пришёл возврат / просьба об отмене — ссылку покупателю не шлём, решаете вы
        await _notify_admin(f"⚠️ Пост по заказу #{order_id} вышел, но покупатель "
                            f"{'получил возврат' if was == CANCELLED else 'просит отменить заказ'}: {html.escape(link)}\n"
                            "Удалить пост?", _kb_post(order_id))
        return

    status, info = await ad.attach_link(order_id, link)
    warn = list(notes or [])
    if lost:
        warn.append(f"⚠️ Не удалось скачать фото: {lost} шт. — пост вышел без них")
    if pin_note.startswith("\n⚠️"):
        warn.append(pin_note.strip())
    if status == "error":
        warn.append(f"⚠️ Ссылку покупателю отправить не удалось: {html.escape(info)} — отправьте вручную: {html.escape(link)}")
    if warn:   # всё хорошо — достаточно живой карточки; есть проблема — отдельное сообщение
        await _notify_admin(f"📣 Пост по заказу #{order_id} опубликован, но:\n" + "\n".join(warn), _kb_post(order_id))
    await _start_next_in_chat(e.get("chat_id"))


async def _publish_repost(order_id: str) -> None:
    """Репост: пересылаем пост покупателя в канал (с подписью «Переслано из…»)."""
    e = ad.get(order_id)
    p = _post(e)
    rp = p["repost"]
    from aiogram.exceptions import TelegramRetryAfter
    m, last = None, None
    for attempt in range(3):
        try:
            m = await _bot().forward_message(cfg().channel_id, from_chat_id=rp["chat"], message_id=int(rp["id"]))
            break
        except TelegramRetryAfter as ex:          # лимит Telegram — подождать и повторить
            last = ex
            await asyncio.sleep(min(int(getattr(ex, "retry_after", 5)) + 1, 60))
        except Exception as ex:
            last = ex
            break
    if m is None:
        if last is not None and permanent_tg_error(last):
            # Пересылка запрещена / канал закрытый / пост удалён — повторять бессмысленно:
            # просим текст и фото и публикуем обычным постом
            await _repost_to_regular(order_id, last)
            return
        # Сеть, лимиты, сбой Telegram — не окончательно: повторим через 10 минут
        await _fail(order_id, f"не получилось переслать {rp['link']}: сбой связи с Telegram "
                              f"({type(last).__name__ if last else '?'}) — повторю")
        return
    await _after_published(order_id, [m.message_id], lost=0)


_PERMANENT_TG = ("bad request", "forbidden", "can't be forwarded", "not found", "forwards_restricted",
                 "protected", "chat not found", "message_id_invalid", "have no rights", "not enough rights")


def permanent_tg_error(ex: BaseException) -> bool:
    """Ошибка Telegram окончательная (повтор не поможет) — в отличие от сети, лимитов и сбоев сервера."""
    name = type(ex).__name__
    if name in ("TelegramNetworkError", "TelegramServerError", "TelegramRetryAfter", "TimeoutError",
                "ClientConnectorError", "ServerDisconnectedError", "ClientOSError"):
        return False
    if name in ("TelegramBadRequest", "TelegramForbiddenError", "TelegramNotFound", "TelegramUnauthorizedError"):
        return True
    text = str(ex).lower()
    return any(k in text for k in _PERMANENT_TG)


async def _repost_to_regular(order_id: str, why: BaseException) -> None:
    async with _locks[order_id]:
        e = ad.get(order_id)
        if not e:
            return
        p = _post(e)
        if p.get("stage") in (CANCELLED, PAUSED, PUBLISHED, MANUAL):
            return
        link = (p.get("repost") or {}).get("link", "")
        p.pop("kind", None)
        p.pop("repost", None)
        p.pop("approved_ts", None)
        now = time.time()
        p.update(stage=COLLECT, stage_ts=now, last_content_ts=now, reminded=True, repost_failed=link)
        _save_post(order_id, p)
    logger.info(f"ad_autopost: #{order_id} — репост {link} невозможен ({type(why).__name__}: {str(why)[:100]}), "
                "прошу текст и фото")
    await ad._send_to_buyer(e, "Не получается переслать этот пост в наш канал — пересылка запрещена или канал "
                               "закрытый 😔 Пришлите, пожалуйста, текст поста и фото сюда — опубликую обычным "
                               "постом. Когда всё отправите — напишите «готово».")


async def _story_offer(order_id: str) -> None:
    """Раздел 5: боты не могут публиковать истории в канал (Bot API: postStory — только для бизнес-аккаунтов).
    Предлагаем покупателю обычный пост на тот же срок или возврат."""
    from core import decisions
    async with _locks[order_id]:
        e = ad.get(order_id)
        p = _post(e) if e else None
        if p is None or p.get("stage") != PUBLISHING:
            return
        p.update(stage=CONFIRM, stage_ts=time.time(), story_offer=True, reminded=False)
        _save_post(order_id, p)
    decisions.log(order_id, "story_offer", "реклама в истории невозможна для бота — предложен пост или возврат")
    await ad._send_to_buyer(e, "Извините, Telegram не даёт ботам публиковать истории в канале 🙏 Могу опубликовать "
                               "ваш пост обычным постом в канале на тот же срок — напишите «да». Или напишите "
                               "«отменить заказ» — верну деньги.", key=f"{order_id}:story-offer")


async def _story_to_admin(order_id: str) -> None:
    """Реклама в истории: Telegram не даёт ботам публиковать истории — готовим всё для вас."""
    e = ad.get(order_id)
    p = _post(e)
    p.update(stage=MANUAL, stage_ts=time.time(), story=True)
    _save_post(order_id, p)
    await ad._send_to_buyer(e, "Спасибо! 🙌 Историю опубликую в ближайшее время и сразу пришлю ссылку.")
    text = _final_text(p)
    card = (f"📲 <b>Реклама в истории</b> — заказ #{order_id} ({html.escape(e.get('buyer') or '?')})\n"
            "Telegram не даёт ботам публиковать истории, поэтому её публикуете вы:\n"
            "1. Сохраните картинку (пришлю ниже) и текст.\n2. Опубликуйте историю в канале.\n"
            "3. Пришлите мне ссылку на историю (t.me/канал/s/…) — я отправлю её покупателю со сроком.\n\n"
            + (f"<code>{html.escape(text[:3000])}</code>" if text else "(текста нет)"))
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
    await _notify_admin(card, InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text="🔗 Прислать ссылку на историю", callback_data=f"ad:link:{order_id}")]]), force=True)
    await _send_images_to_admins(p["images"], e.get("acc"))


async def _send_images_to_admins(urls: List[str], acc=None) -> None:
    from aiogram.types import BufferedInputFile
    from config.settings import config_manager as cm
    bot = _bot()
    for url in urls[:MAX_IMAGES]:
        data, _ = await _download(url, acc)
        for uid in cm.settings.telegram.admin_ids:
            try:
                if data:
                    await bot.send_photo(uid, BufferedInputFile(data, filename="story.jpg"))
                else:
                    await bot.send_message(uid, f"Картинка: {url}", parse_mode=None)
            except Exception as ex:
                logger.debug(f"ad_autopost: картинка админу {uid}: {ex}")


def _layout(text: str, n_images: int, buttons: bool) -> Tuple[int, int]:
    """Как _send_post разложит пост: (сколько сообщений, в каком из них текст)."""
    if n_images == 0:
        return 1, 0
    if n_images == 1:
        return 1, 0                          # фото с подписью или превью-фото над текстом
    caption_fits = len(text) <= MAX_CAPTION and not buttons
    if caption_fits:
        return n_images + (1 if buttons else 0), 0
    return n_images + 1, n_images            # альбом, затем текст (с кнопками)


async def recover_publishing(order_id: str, now: Optional[float] = None) -> None:
    """Дефект 9: бот перезапустился посреди публикации. Вышел пост — продолжаем с его ссылкой;
    не вышел — публикуем; проверить нельзя — публикуем и пишем в журнал решений."""
    from core import channel_probe, decisions
    now = time.time() if now is None else now
    async with _locks[order_id]:
        e = ad.get(order_id)
        p = _post(e) if e else None
        if p is None or p.get("stage") != PUBLISHING or now - p.get("stage_ts", now) <= ad_fsm.PUBLISHING_CHECK_SEC:
            return
        intent = p.get("publish_intent") or {}
    text = intent.get("text") or (_final_text(p) if p.get("kind") != "repost" else "")
    admins = config_manager.settings.telegram.admin_ids
    admin = int(admins[0]) if admins else None      # служебный чат для проверки закрытого канала
    mid, checked = None, False
    if intent:
        try:
            mid, checked = await channel_probe.find_post(_bot(), cfg().channel_id, cfg().channel_username or "",
                                                         text, intent.get("last_mid"), intent.get("ts"), admin)
        except Exception as ex:
            logger.warning(f"ad_autopost: проверка канала #{order_id}: {ex}")
    if mid:
        n, at = tuple(intent.get("layout") or (1, 0))
        ids = [mid - at + i for i in range(n)]
        decisions.log(order_id, "publish_recovered", f"пост найден в канале после перезапуска: сообщение {mid}")
        logger.info(f"ad_autopost: #{order_id} — пост уже в канале ({mid}), продолжаю с этой ссылкой")
        await _after_published(order_id, ids)
        return
    why = "поста в канале нет" if checked else "проверить канал не удалось"
    decisions.log(order_id, "republish_after_crash" if checked else "republish_unverified",
                  f"публикация прервалась (перезапуск бота), {why} — публикую")
    async with _locks[order_id]:
        cur = ad.get(order_id)
        pc = _post(cur) if cur else None
        if pc is None or pc.get("stage") != PUBLISHING:
            return
        pc.pop("publish_intent", None)
        pc.update(stage=FAILED, stage_ts=now, fail_reason=f"публикация прервалась (перезапуск бота), {why}")
        _save_post(order_id, pc)
    logger.info(f"ad_autopost: #{order_id} — {why}, публикую")
    _spawn(request_publish(order_id, approved=True))


async def _fail(order_id: str, reason: str, rights: bool = False) -> None:
    """Публикация не удалась: повтор с растущей паузой (10 мин → 1 ч, ~10 ч). Вас беспокоим только
    если бот потерял права в канале (rights=True) или автоповторы закончились."""
    e = ad.get(order_id)
    if not e:
        return
    p = _post(e)
    if p.get("stage") in (CANCELLED, PAUSED):
        logger.info(f"ad_autopost: пост #{order_id} не опубликован ({reason}), заказ уже {p.get('stage')}")
        return
    p.update(stage=FAILED, fail_reason=reason, stage_ts=time.time(), retries=int(p.get("retries", 0)) + 1)
    _save_post(order_id, p)
    logger.error(f"ad_autopost: пост #{order_id} не опубликован: {reason}")
    if not p.get("buyer_told_delay"):
        p["buyer_told_delay"] = True
        _save_post(order_id, p)
        await ad._send_to_buyer(e, "Публикация немного задерживается — опубликую в ближайшее время и сразу "
                                   "пришлю ссылку 🙏")
    last = p["retries"] >= MAX_AUTO_RETRIES
    if rights and p.get("rights_told"):
        rights = False                       # про права уже сказали — повторно не беспокоим
    if rights or last:
        if rights:
            p["rights_told"] = True
            _save_post(order_id, p)
        nxt = int(ad_fsm.failed_pause(p["retries"]) // 60)
        from core import alerts
        await _notify_admin(f"❌ <b>Пост по заказу #{order_id} не опубликован</b>\n{html.escape(reason)}\n\n"
                            f"{'Автоповторы закончились.' if last else f'Попробую ещё раз через {nxt} мин.'}",
                            _kb_failed(order_id), case=alerts.CHANNEL if rights else None,
                            kind="publish_failed", order_id=order_id)


def on_duration_set(order_id: str) -> None:
    """Срок указали после публикации — досчитываем, когда удалить пост."""
    e = ad.get(order_id)
    if not e:
        return
    p = _post(e)
    d = _duration(e)
    if p.get("stage") != PUBLISHED or p.get("deleted") or not d:
        return
    if d.forever or d.hours <= 0:
        p.pop("delete_at", None)
    elif cfg().delete_after_expiry:
        p["delete_at"] = p.get("published_ts", time.time()) + d.hours * 3600
    _save_post(order_id, p)


async def delete_post(order_id: str) -> Tuple[bool, str]:
    from utils import shutdown
    async with shutdown.critical(f"удаление поста #{order_id}"):
        return await _delete_post(order_id)


async def _delete_post(order_id: str) -> Tuple[bool, str]:
    e = ad.get(order_id)
    if not e:
        return False, "заказ не найден"
    p = _post(e)
    ids = p.get("undeleted") or p.get("message_ids") or []
    if not ids:
        return False, "пост ещё не опубликован"
    bot = _bot()
    left, last_err = [], ""
    try:
        await bot.delete_messages(cfg().channel_id, ids)
    except Exception:
        for mid in ids:
            try:
                await bot.delete_message(cfg().channel_id, mid)
            except Exception as ex:
                if _already_gone(ex):
                    continue                     # уже удалено (вами или Telegram) — это и нужно
                left.append(mid)
                last_err = f"{type(ex).__name__}: {str(ex)[:150]}"
    p = _post(ad.get(order_id) or e)
    if left:
        p["undeleted"] = left                    # повтор удалит только оставшееся
        _save_post(order_id, p)
        return False, f"Telegram не дал удалить пост ({last_err}) — удалите вручную: {p.get('link', '')}"
    p.update(deleted=True, deleted_ts=time.time())
    for k in ("delete_at", "unpin_at", "undeleted", "delete_retry_at", "delete_tries", "unpin_retry_at", "unpin_tries"):
        p.pop(k, None)
    _save_post(order_id, p)
    return True, ""


def _already_gone(ex: BaseException) -> bool:
    t = str(ex).lower()
    return "message to delete not found" in t or "message not found" in t or "message_id_invalid" in t \
        or "message to unpin not found" in t or "not pinned" in t


def _rights_problem(err: str) -> bool:
    t = (err or "").lower()
    return any(k in t for k in ("not enough rights", "have no rights", "chat_admin_required", "need administrator",
                                "forbidden", "can't be deleted"))


async def _cleanup_retry(order_id: str, kind: str, err: str) -> None:
    """Удаление/открепление по сроку не удалось — повтор с нарастающей паузой (1 мин → 1 ч) до 72 ч."""
    e = ad.get(order_id)
    if not e:
        return
    p = _post(e)
    now = time.time()
    due_key = "delete_at" if kind == "delete" else "unpin_at"
    due = p.get(due_key) or now
    if now - due >= CLEANUP_GIVE_UP_SEC:
        for k in (due_key, f"{kind}_retry_at", f"{kind}_tries"):
            p.pop(k, None)
        _save_post(order_id, p)
        what = "удалить пост не вышло" if kind == "delete" else "открепить пост не вышло"
        from core import alerts
        await _notify_admin(f"⚠️ Срок по заказу #{order_id} закончился, но {what} за 72 ч попыток: "
                            f"{html.escape(err)}\nСделайте это вручную: {html.escape(p.get('link', ''))}", None,
                            case=alerts.CHANNEL if _rights_problem(err) else None, kind="cleanup_failed",
                            order_id=order_id)
        return
    tries = int(p.get(f"{kind}_tries", 0)) + 1
    p[f"{kind}_tries"] = tries
    p[f"{kind}_retry_at"] = now + min(60 * 2 ** (tries - 1), 3600)
    alert = _rights_problem(err) and not p.get("rights_alerted")
    if alert:
        p["rights_alerted"] = True
    _save_post(order_id, p)
    logger.warning(f"ad_autopost: #{order_id} — {kind} не удалось ({err}), повтор №{tries}")
    if alert:
        from core import alerts
        await _notify_admin(f"⚠️ У бота нет прав в канале, чтобы {'удалить' if kind == 'delete' else 'открепить'} "
                            f"пост по заказу #{order_id}: {html.escape(err)}\nВключите боту права администратора "
                            "(«Удаление» и «Закрепление»). Я продолжу пробовать сам.", None, case=alerts.CHANNEL)


async def set_pin(order_id: str, pin: bool) -> Tuple[bool, str]:
    e = ad.get(order_id)
    p = _post(e) if e else {}
    ids = p.get("message_ids") or []
    if not ids:
        return False, "пост ещё не опубликован"
    try:
        if pin:
            await _bot().pin_chat_message(cfg().channel_id, ids[0], disable_notification=True)
        else:
            await _bot().unpin_chat_message(cfg().channel_id, message_id=ids[0])
    except Exception as ex:
        if pin or not _already_gone(ex):          # «уже не закреплён» — откреплять больше нечего
            return False, f"{type(ex).__name__}: {str(ex)[:150]}"
    p = _post(ad.get(order_id) or e)
    p["pinned"] = pin
    if not pin:
        for k in ("unpin_at", "unpin_retry_at", "unpin_tries"):
            p.pop(k, None)
    _save_post(order_id, p)
    return True, ""


async def reset(order_id: str, tell_buyer: bool = True) -> None:
    e = ad.get(order_id)
    if not e:
        return
    p = _post(e)
    if p.get("stage") in (PUBLISHING, PUBLISHED, CANCELLED):
        logger.info(f"ad_autopost: заказ #{order_id} — «заново» не применяю (этап {p.get('stage')})")
        return
    p.update(texts=[], images=[], stage=COLLECT, stage_ts=time.time(), acked=False, reminded=False)
    _save_post(order_id, p)
    if tell_buyer:
        await ad._send_to_buyer(e, "Давайте соберём пост заново 🙂 Пришлите текст (и фото, если нужно), "
                                   "затем напишите «готово».")


IN_FLIGHT = (PENDING, COLLECT, CONFIRM, READY, APPROVAL, QUEUED, FAILED)


def in_flight_orders() -> List[dict]:
    """Заказы, которые сейчас ведёт автопубликация (ещё не опубликованы)."""
    with ad._lock:
        return sorted([e for e in ad._load().values() if _post(e).get("stage") in IN_FLIGHT],
                      key=lambda e: e.get("ts", 0))


def to_manual(order_id: str) -> None:
    e = ad.get(order_id)
    if not e:
        return
    p = _post(e)
    p.update(stage=MANUAL, stage_ts=time.time())
    _save_post(order_id, p)
