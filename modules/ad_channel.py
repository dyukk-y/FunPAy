"""
📣 Реклама: канал — права бота, ссылки на посты, последний пост в канале
(раздел 4.9 — вынесено из modules/ad_autopost.py; раздел 6, случай 4 — потеря прав).
"""
from __future__ import annotations

import asyncio
import html
import time
from typing import Optional, Tuple

from config.settings import config_manager
from utils.logger import logger
from modules import ad_orders as ad
from modules import ad_fsm
from modules.ad_fsm import (APPROVAL, FAILED, QUEUED, READY)
from modules.ad_autopost import (_bot, _notify_admin, _save_post, _tasks, active, cfg)


_channel_cache = {"ts": 0.0, "ok": False, "msg": "", "bot_id": None}


def link_for(msg_id: int) -> str:
    c = cfg()
    if c.channel_username:
        return f"https://t.me/{c.channel_username}/{msg_id}"
    cid = str(abs(int(c.channel_id)))
    if cid.startswith("100") and len(cid) > 10:
        cid = cid[3:]
    return f"https://t.me/c/{cid}/{msg_id}"


async def channel_status(force: bool = False) -> Tuple[bool, str]:
    """Может ли бот публиковать в канал. Результат кешируется на 10 минут."""
    if not force and time.time() - _channel_cache["ts"] < 600 and _channel_cache["msg"]:
        return _channel_cache["ok"], _channel_cache["msg"]
    bot = _bot()
    c = cfg()
    ok, msg, definite = False, "", False
    if bot is None:
        return False, "Telegram-бот ещё не запущен"
    try:
        me = await bot.get_me()
        member = await bot.get_chat_member(c.channel_id, me.id)
        try:
            chat = await bot.get_chat(c.channel_id)
            uname = getattr(chat, "username", None) or ""
            title = getattr(chat, "title", None) or ""
        except Exception as e:      # название/username — не критично: права уже проверены выше
            if type(e).__name__ != "ClientDecodeError":
                raise
            uname, title = c.channel_username, c.channel_title
        if (uname, title) != (c.channel_username, c.channel_title):
            c.channel_username, c.channel_title = uname, title
            config_manager.save()
        status = getattr(member, "status", "")
        status = getattr(status, "value", status)
        if status == "creator":
            ok, msg = True, f"✅ Канал «{title or c.channel_id}»: бот — владелец"
        elif status == "administrator":
            missing = [name for attr, name in (("can_post_messages", "публикация сообщений"),
                                               ("can_edit_messages", "редактирование (нужно для закрепа)"),
                                               ("can_delete_messages", "удаление сообщений"))
                       if not getattr(member, attr, False)]
            if "публикация сообщений" in missing:
                ok, msg = False, f"⚠️ Канал «{title or c.channel_id}»: у бота нет права «публикация сообщений»"
            else:
                ok = True
                msg = f"✅ Канал «{title or c.channel_id}» подключён" + (f" (нет прав: {', '.join(missing)})" if missing else "")
        else:
            msg = f"⚠️ Бот не админ канала «{title or c.channel_id}» — добавьте его администратором"
        if ok and not uname:
            msg += (" · канал без публичной ссылки: ссылки на посты (t.me/c/…) откроются только у подписчиков — "
                    "лучше задать каналу @username")
        definite = True
    except Exception as e:
        msg = (f"⚠️ Нет доступа к каналу {c.channel_id}: добавьте бота в канал администратором "
               f"с правом публикации ({type(e).__name__})")
        # Ответ Telegram «нет доступа / не найден» — точно права; сеть/таймаут — нет (не тревожим владельца)
        definite = type(e).__name__ in ("TelegramForbiddenError", "TelegramBadRequest", "TelegramNotFound",
                                        "TelegramUnauthorizedError")
    _channel_cache.update(ts=time.time(), ok=ok, msg=msg, definite=definite)
    _spawn_watch(ok, definite, msg)
    return ok, msg


def _spawn_watch(ok: bool, definite: bool, msg: str) -> None:
    try:
        t = asyncio.get_running_loop().create_task(_channel_watch(ok, definite, msg))
        _tasks.add(t)
        t.add_done_callback(_tasks.discard)
    except RuntimeError:
        pass


CHANNEL_DELAY_TEXT = ("Публикация задерживается по технической причине на стороне канала — опубликую, как только "
                      "канал снова станет доступен, и сразу пришлю ссылку. Если ждать не хотите — напишите «отмена» 🙏")


async def _channel_watch(ok: bool, definite: bool, msg: str) -> None:
    """Раздел 6, случай 4: права в канале потеряны — вызов владельца, рекламные лоты на паузу,
    покупателям в работе — предупреждение. Права вернулись — лоты обратно, вызов снят."""
    try:
        from core import alerts
        if ok:
            if alerts.is_active(alerts.CHANNEL):
                await alerts.resolve(alerts.CHANNEL, why="права в канале восстановлены")
            return
        if not (definite and active() and ad_fsm._autonomy()):
            return
        first = not alerts.is_active(alerts.CHANNEL)
        await alerts.call_owner(
            alerts.CHANNEL,
            f"{html.escape(msg)}\n\nБот не может публиковать рекламу. Пока прав нет:\n"
            "• рекламные лоты выключены, чтобы новые покупатели не оплачивали то, что нельзя выполнить;\n"
            "• покупателям, чьи посты ждут публикации, я написал, что она задерживается;\n"
            "• остальное работает как обычно.\n\n"
            "Верните боту права администратора («Публикация», «Редактирование», «Удаление») и нажмите кнопку — "
            "лоты включу обратно сам.")
        if first:
            await alerts.pause_lots(alerts.CHANNEL)
        for oid, e in list((ad._load() or {}).items()):
            p = (e or {}).get("post") or {}
            if p.get("stage") in (READY, QUEUED, APPROVAL, FAILED) and not p.get("channel_delay_told"):
                p["channel_delay_told"] = True
                _save_post(oid, p)
                await ad._send_to_buyer(e, CHANNEL_DELAY_TEXT)
    except Exception as ex:
        logger.warning(f"ad_autopost: проверка прав в канале: {ex}")


def _channel_last_mid() -> Optional[int]:
    try:
        v = ad._store().db().kv_get(f"channel_last_mid:{cfg().channel_id}")
        return int(v) if v else None
    except Exception:
        return None


def _remember_channel_mid(mid: int) -> None:
    try:
        cur = _channel_last_mid() or 0
        if mid > cur:
            ad._store().db().kv_set(f"channel_last_mid:{cfg().channel_id}", int(mid))
    except Exception as ex:
        logger.debug(f"ad_autopost: номер сообщения канала: {ex}")


async def check_channel_on_start() -> None:
    if not active():
        return
    await asyncio.sleep(5)
    ok, msg = await channel_status(force=True)
    logger.info(f"📣 {msg}")
    if not ok and not ad_fsm._autonomy():      # в автономии о правах сообщает _channel_watch (раздел 6)
        await _notify_admin(
            f"{html.escape(msg)}\n\nЧтобы бот сам публиковал рекламу:\n"
            "1. Откройте канал → Администраторы → Добавить администратора.\n"
            "2. Найдите этого бота и включите права: «Публикация сообщений», «Редактирование» и «Удаление».\n"
            "3. Нажмите /ads → «🔄 Проверить канал».\n\n"
            "Пока доступа нет, бот будет присылать вам карточку заказа, а ссылку на пост вы пришлёте сами.",
            None)
