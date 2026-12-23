"""
📣 Автопубликация рекламы в Telegram-канал прямо из чата FunPay.

Весь путь заказа — без вашего участия:

  оплата ──► бот в чате FunPay: «Пришлите текст поста (и фото) … напишите «готово»»
         ──► покупатель присылает текст / фото (можно несколькими сообщениями)
         ──► «готово» ──► бот показывает, как будет выглядеть пост: «Всё верно? «да» / «заново»»
         ──► «да» ──► публикация в канал (очередь, если другой рекламный пост ещё в топе;
                      «тихие часы»; закреп, если в лоте есть «закреп»)
         ──► бот отправляет покупателю ссылку и срок, вам — карточку «📣 Опубликовано»
         ──► по истечении срока: открепляет / удаляет пост и сообщает вам
         ──► покупатель подтвердил заказ ──► «Был рад посотрудничать…» + просьба об отзыве

Путаницы нет:
  • в одном чате несколько заказов — посты собираются по очереди;
  • служебные слова («готово», «да», «заново») в пост не попадают;
  • после «готово» можно дослать текст/фото — предпросмотр обновится;
  • каждое сообщение учитывается один раз (даже если FunPay прислал его дважды);
  • бот перезапустился — всё продолжается с того же места (data/ad_orders.json);
  • Telegram недоступен / нет прав — повторы, затем понятное сообщение вам
    с кнопками «🔁 Повторить» и «✍️ Опубликую сам».

Посты отправляются как простой текст (без HTML-разбора), поэтому символы
<, >, & и т.п. из текста покупателя публикуются как есть.

Устройство (раздел 4.9):
  • modules/ad_fsm.py       — автомат состояний заказа и его таймеры;
  • modules/ad_parse.py     — разбор сообщений покупателя (чистые функции);
  • modules/ad_autopost.py  — этот файл: сбор поста в чате, команды покупателя, отмена, сообщения вам;
  • modules/ad_channel.py   — права в канале, ссылки на посты;
  • modules/ad_publish.py   — публикация и управление опубликованным постом;
  • modules/ad_scheduler.py — планировщик (очередь, напоминания, удаление по сроку).
Имена из всех частей доступны и как modules.ad_autopost.<имя> — как до разделения.
"""
from __future__ import annotations

import asyncio
import hashlib
import html
import re
import time
from typing import List, Optional, Tuple

from config.settings import config_manager
from core.event_bus import Event, event_bus
from modules import ad_orders as ad
from utils import ad_duration
from utils.keyed_locks import KeyedLocks
from utils.logger import logger

# Этапы поста
from modules import ad_fsm
from modules.ad_parse import (_ABOVE, _abs_url, _ADD, BUYER_HELP, change_request, _cmd, _CMD_CANCEL, _CMD_HELP,
                              _CMD_LINK, _CMD_NOPHOTO, _CMD_NOW, _CMD_SHOW, _CMD_STATUS, _DONE, _fmt_ts,
                              go_phrase, _is, _is_ack, is_private_post_link, _is_question, is_revision,
                              looks_like_question, bot_directed, _POST_LINK, repost_request, _REPOST_WORDS, _RESET, soft_yes,
                              split_buttons, strip_intro, time_request, _TYPO, unclear_in_confirm, _YES)  # noqa: F401
from modules.ad_fsm import (APPROVAL, CANCELLED, COLLECT, CONFIRM, FAILED, MANUAL, MAX_AUTO_RETRIES,  # noqa: F401
                            PAUSED, PENDING, PUBLISHED, PUBLISHING, QUEUED, READY, RETRY_FAILED_SEC)
ACTIVE_BUYER_STAGES = (COLLECT, CONFIRM)
NEVER_PUBLISH = (PENDING, PAUSED, CANCELLED, MANUAL, PUBLISHING, PUBLISHED)
AUTO_PUBLISH_STAGES = (READY, QUEUED, APPROVAL, FAILED)   # покупатель уже сказал «да»

MAX_IMAGES = 10
MAX_TEXT = 4096
MAX_CAPTION = 1024
PHOTO_ROUNDS = 3               # столько раз пробуем скачать фото (раз в 10 минут), потом просим прислать заново
CLEANUP_GIVE_UP_SEC = 72 * 3600   # удаление/открепление по сроку повторяем до 72 ч


# ── Слова-команды покупателя (работают только по оплаченному заказу) ─────────


_locks = KeyedLocks()           # замок на заказ; свободные убираются (не копятся вечно)
_tasks: set = set()


def cfg():
    return config_manager.settings.ad_post


def active() -> bool:
    return cfg().active()


def _bot():
    from modules import notifications
    return notifications._bot_ref


def _spawn(coro) -> None:
    t = asyncio.create_task(coro)
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)


# ──────────────────────────────────────────────────────────────────────────────
# Состояние поста (внутри записи заказа в ad_orders)
# ──────────────────────────────────────────────────────────────────────────────

def _post(e: dict) -> dict:
    p = e.get("post") or {}
    p.setdefault("texts", [])
    p.setdefault("images", [])
    p.setdefault("seen", [])
    return p


def _save_post(order_id: str, p: dict, **extra) -> Optional[dict]:
    before = ad.get(order_id)
    prev = ((before or {}).get("post") or {}).get("stage") if before else None
    e = ad.update(order_id, post=p, **extra)
    ad_fsm.on_saved(order_id, prev, e)        # проверка перехода, журнал, таймер в таблице orders
    return e


def post_text(p: dict) -> str:
    return "\n".join(t.strip("\n") for t in p.get("texts", []) if t and t.strip()).strip()


def _final_text(p: dict) -> str:
    text = split_buttons(post_text(p))[0]
    footer = (cfg().footer or "").strip()
    if footer:
        text = f"{text}\n\n{footer}" if text else footer
    return text


def _orders_in_chat(chat_id) -> List[dict]:
    with ad._lock:
        items = [e for e in ad._load().values() if str(e.get("chat_id")) == str(chat_id) and e.get("post")]
    return sorted(items, key=lambda e: e.get("ts", 0))


def buyer_order_for_chat(chat_id) -> Optional[dict]:
    """Заказ, по которому покупатель сейчас присылает пост (самый ранний).
    Посты в очереди / на проверке тоже: покупатель может написать «заново»."""
    orders = _orders_in_chat(chat_id)
    for e in orders:                       # сначала тот, по которому покупатель сейчас присылает пост
        if _post(e).get("stage") in ACTIVE_BUYER_STAGES:
            return e
    for e in orders:
        if _post(e).get("stage") in (QUEUED, APPROVAL):
            return e
    return None


def order_for_commands(chat_id) -> Optional[dict]:
    """Заказ, к которому относятся слова-команды покупателя: активный, иначе самый свежий в этом чате."""
    e = buyer_order_for_chat(chat_id)
    if e:
        return e
    with ad._lock:
        items = [x for x in ad._load().values() if str(x.get("chat_id")) == str(chat_id)
                 and x.get("status") != "confirmed"]
    return sorted(items, key=lambda x: x.get("ts", 0))[-1] if items else None


def is_buyer_command(text: str, chat_id) -> bool:
    """Слово-команда по заказу в этом чате (автоответчик и подсказки на такое не отвечают)."""
    c = _cmd(text)
    if not c or not order_for_commands(chat_id):
        return False
    sets = _CMD_HELP | _CMD_STATUS | _CMD_SHOW | _CMD_NOPHOTO | _CMD_NOW | _CMD_LINK | _CMD_CANCEL
    return c in {w.replace("ё", "е") for w in sets}


SILENT_STAGES = ("pending", "collect", "confirm", "ready", "approval", "queued", "publishing", "failed", "paused")


# ── Частые вопросы покупателя по заказу рекламы — бот знает ответ точно ───────
_FAQ = [
    ("when", re.compile(r"когда|во сколько|скоро ли|как скоро|сколько ждать|через сколько|в какое время|сегодня выйдет", re.I)),
    ("duration", re.compile(r"сколько (будет )?(висеть|висит|провисит|стоять|держ)|на сколько|какой срок|сколько по времени|"
                            r"когда удал|удалит|удаляете|навсегда", re.I)),
    ("video", re.compile(r"видео|ролик|гиф|gif|кружок", re.I)),
    ("photo", re.compile(r"фото|картин|изображ|скрин|пикч", re.I)),
    ("button", re.compile(r"кнопк", re.I)),
    ("repost", re.compile(r"репост|переслать|перешл", re.I)),
    ("format", re.compile(r"жирн|форматир|премиум|эмодзи|смайл|ссылк[аиу] в (тексте|посте)", re.I)),
]


def faq_answer(e: dict, text: str) -> Optional[str]:
    """Ответ на частый вопрос по заказу рекламы (или None — пусть ответит продавец)."""
    if not looks_like_question(text):
        return None
    t = text.lower().replace("ё", "е")
    topic = next((name for name, rx in _FAQ if rx.search(t)), None)
    if topic is None:
        return None
    d = _duration(e)
    p = _post(e) if e.get("post") else {}
    st = p.get("stage")
    if topic == "duration":
        if not d:
            return None
        if d.forever:
            return "Пост остаётся в канале навсегда 🙂"
        top = f", первые {d.top_hours} ч — в топе (без других постов после него)" if d.top_hours else ""
        return f"Пост будет {d.where} {ad_duration.human(d.hours, d.unit)}{top}" + (", с закрепом" if d.pin else "") + " 🙂"
    if topic == "when":
        if st == QUEUED:
            return f"Опубликую {_fmt_ts(p.get('publish_at', time.time()))} по МСК 🙂"
        if st == PUBLISHED:
            return f"Пост уже опубликован ✅ {p.get('link', '')}"
        if p.get("want_at"):
            return f"Опубликую {_fmt_ts(p['want_at'])} по МСК, как вы просили 🙂"
        if st == CONFIRM:
            return "Сразу после вашего «да» 🙂 Если нужно другое время — напишите, например, «завтра в 18:00»."
        return ("Сразу, как пришлёте пост и подтвердите его 🙂 Нужно другое время — напишите, например, "
                "«завтра в 18:00».")
    if topic == "video":
        return ("Видео в чат FunPay, к сожалению, не отправить 🙈 Пришлите фото — или ссылку на свой пост с видео, "
                "и я сделаю репост.")
    if topic == "photo":
        return "Да, фото можно — просто пришлите его сюда (до 10 штук) 🙂"
    if topic == "button":
        return "Можно 🙂 Напишите отдельной строкой: «Кнопка: Подписаться — https://t.me/ваш_канал»."
    if topic == "repost":
        return "Можно 🙂 Пришлите ссылку на ваш пост (например https://t.me/ваш_канал/123) — я перешлю его в канал."
    if topic == "format":
        return ("В чате FunPay текст без форматирования — опубликую как есть, эмодзи сохранятся. Нужны жирный текст "
                "или премиум-эмодзи — опубликуйте пост у себя и пришлите ссылку на него: сделаю репост.")
    return None


def notification_policy(message) -> Tuple[bool, Optional[str]]:
    """
    Пересылать ли вам сообщение покупателя, и с какой пометкой.
    Пока бот сам ведёт заказ рекламы, его переписка с покупателем («готово», «да», текст поста,
    «статус»…) вам не нужна — видно в карточке. Вопросы — пересылаются с пометкой.
    """
    chat_id = getattr(message, "chat_id", None)
    if not chat_id:
        return True, None
    with ad._lock:
        allx = [x for x in ad._load().values() if str(x.get("chat_id")) == str(chat_id)]
    items = [x for x in allx if (x.get("post") or {}).get("stage") in SILENT_STAGES]
    text0 = getattr(message, "text", "") or ""
    just_published = [x for x in allx if (x.get("post") or {}).get("stage") == PUBLISHED
                      and time.time() - (x["post"].get("published_ts") or 0) < 3600]
    if not items and just_published and text0 and (_is_ack(text0) or soft_yes(text0)):
        return False, None              # «да», «спасибо» сразу после публикации — вам не нужно
    if not items:
        # пост по заказу публикуете вы — пересылаем всё, с пометкой, к какому заказу относится
        mine = [x for x in allx if x.get("status") == ad.WAITING
                and (not x.get("post") or x["post"].get("stage") == MANUAL)]
        if mine:
            e = sorted(mine, key=lambda x: x.get("ts", 0))[0]
            return True, f"📝 Заказ рекламы #{e['order_id']} — пост публикуете вы"
        return True, None
    items = sorted(items, key=lambda x: x.get("ts", 0))
    # тот же заказ, к которому бот отнесёт сообщение: сначала тот, по которому покупатель присылает пост
    e = next((x for x in items if _post(x).get("stage") in ACTIVE_BUYER_STAGES), items[0])
    text = getattr(message, "text", "") or ""
    st = _post(e).get("stage")
    if st not in ("pending", "collect", "confirm"):
        # Бот не собирает пост (очередь, проверка, отмена, сбой) — всё, что покупатель пишет по делу, нужно вам
        if text and (_is_ack(text) or soft_yes(text) or is_buyer_command(text, chat_id) or time_request(text)
                     or _is(_RESET, text) or (looks_like_question(text) and faq_answer(e, text))):
            return False, None
        return True, f"💬 Сообщение по заказу рекламы #{e['order_id']}"
    if text and time_request(text):
        return False, None              # бот сам ответил «Хорошо, опубликую …»
    if text and looks_like_question(text) and not is_buyer_command(text, chat_id):
        if faq_answer(e, text):
            return False, None          # бот ответил сам
        return True, f"❓ Вопрос по заказу рекламы #{e['order_id']}"
    if (text and st == "confirm" and unclear_in_confirm(text, post_text(_post(e)), _post(e))
            and not (_is_ack(text) or soft_yes(text) or go_phrase(text) or change_request(text)
                     or is_buyer_command(text, chat_id) or _is(_RESET | _YES | _DONE, text)
                     or (_post(e).get("kind") == "repost" and _REPOST_WORDS.search(text)))):
        return True, f"💬 Сообщение по заказу рекламы #{e['order_id']}"
    return False, None


def chats_collecting() -> set:
    with ad._lock:
        return {str(e.get("chat_id")) for e in ad._load().values()
                if _post(e).get("stage") in ACTIVE_BUYER_STAGES + (PENDING,)}


def _duration(e: dict) -> Optional[ad_duration.Duration]:
    d = ad._duration_of(e)
    if d is not None:
        d.top_hours = int(e.get("top_hours") or 0)
        d.pin = bool(e.get("pin"))
        d.pin_hours = int(e.get("pin_hours") or 0)
    return d


# ──────────────────────────────────────────────────────────────────────────────
# Оплата → начало сбора поста
# ──────────────────────────────────────────────────────────────────────────────

async def begin(order_id: str) -> None:
    """Вызывается после оплаты (из ad_orders.on_paid), когда автопубликация включена."""
    try:
        async with _locks[order_id]:
            e = ad.get(order_id)
            if not e or e.get("post"):
                return
            busy = [o for o in _orders_in_chat(e.get("chat_id"))
                    if o["order_id"] != order_id and _post(o).get("stage") in ACTIVE_BUYER_STAGES + (PENDING,)]
            p = _post(e)
            p["stage_ts"] = time.time()
            if busy:
                p["stage"] = PENDING
                _save_post(order_id, p)
                await ad._send_to_buyer(e, "Спасибо за покупку! 🙌 Сначала опубликуем ваш предыдущий пост, "
                                           "затем я напишу, что прислать для этого заказа.", key=f"{order_id}:wait")
                return
            p["stage"] = COLLECT
            _save_post(order_id, p)
        # Покупатель часто присылает текст ДО оплаты («вот пост, сейчас оплачу») — ищем его в истории
        found = await _pull_from_history(e)
        async with _locks[order_id]:
            e = ad.get(order_id)
            p = _post(e)
            if found and (found[0] or found[1]) and p.get("stage") == COLLECT and not (post_text(p) or p["images"]):
                p.update(texts=found[0], images=found[1], prefilled=True)
                _save_post(order_id, p)
                await ad._send_to_buyer(e, "Спасибо за покупку! 🙌 Вижу, вы уже прислали текст поста выше.",
                                     key=f"{order_id}:begin")
                await _show_preview(e, p, prefilled=True)
                logger.info(f"ad_autopost: заказ #{order_id} — нашёл пост в чате до оплаты, жду «да»")
                return
            if _is_repost_lot(e):
                prompt = ("Спасибо за покупку! 🙌\nПришлите сюда ссылку на пост, который нужно переслать в канал "
                          "(например https://t.me/ваш_канал/123). Если нужно опубликовать в другое время — "
                          "напишите, например, «завтра в 18:00».")
            elif _is_story(e):
                prompt = ("Спасибо за покупку! 🙌\nПришлите сюда текст и картинку для рекламы в истории. "
                          "Когда всё отправите, напишите «готово».")
            else:
                prompt = cfg().prompt
            await ad._send_to_buyer(e, prompt, key=f"{order_id}:begin")
            logger.info(f"ad_autopost: заказ #{order_id} — жду пост от покупателя в чате")
    except Exception as ex:
        logger.exception(f"ad_autopost.begin: {ex}")


async def _pull_from_history(e: dict) -> Optional[Tuple[List[str], List[str]]]:
    """
    Сообщения покупателя, присланные перед оплатой этого заказа (после последнего
    сообщения продавца/бота). → (тексты, фото) или None.
    """
    from core.funpay_client import accounts_manager
    client = accounts_manager.get(e.get("acc", 0)) or accounts_manager.active()
    chat_id = e.get("chat_id")
    if client.account is None or not chat_id:
        return None
    try:
        hist = await asyncio.get_running_loop().run_in_executor(
            None, lambda: client.account.get_chat_history(chat_id, interlocutor_username=e.get("buyer") or None))
    except Exception as ex:
        logger.debug(f"ad_autopost: история чата {chat_id}: {ex}")
        return None
    from utils.fp_system import is_system_text
    msgs = sorted([m for m in (hist or []) if getattr(m, "id", 0)], key=lambda m: m.id)
    own = getattr(client, "own_id", None) or getattr(client.account, "id", None)
    # конец — системное «оплатил заказ #ID» (если есть), иначе конец истории
    end = len(msgs)
    for i, m in enumerate(msgs):
        if getattr(m, "author_id", None) == 0 and f"#{e['order_id']}" in (getattr(m, "text", "") or ""):
            end = i
            break
    texts, images = [], []
    for m in reversed(msgs[:end]):
        aid = getattr(m, "author_id", None)
        t = (getattr(m, "text", "") or "").strip()
        if aid == own or aid == 0 or is_system_text(t):
            break
        if getattr(m, "image_link", None):
            images.insert(0, _abs_url(m.image_link))
        elif t and not _is_question(t) and not _is(_DONE | _YES | _RESET, t):
            texts.insert(0, t)
    if len(images) > MAX_IMAGES:
        images = images[-MAX_IMAGES:]
    # Похоже на пост: есть фото или достаточно текста (не пара слов «здравствуйте»)
    if images or sum(len(t) for t in texts) >= 60:
        return texts, images
    return None


def _is_story(e: dict) -> bool:
    if (e.get("post") or {}).get("story_offer"):
        return False                         # покупатель согласился на обычный пост
    return (e.get("where") or "") == "в истории"


def _is_repost_lot(e: dict) -> bool:
    return bool(re.search(r"репост|repost|пересыл", e.get("lot") or "", re.I))


async def _start_next_in_chat(chat_id) -> None:
    for e in _orders_in_chat(chat_id):
        if _post(e).get("stage") == PENDING:
            p = _post(e)
            p.update(stage=COLLECT, stage_ts=time.time(), reminded=False)
            _save_post(e["order_id"], p)
            await ad._send_to_buyer(e, f"Теперь пришлите пост для следующего заказа (#{e['order_id']}): "
                                       "текст и, если нужно, фото. Когда всё отправите — напишите «готово».")
            return


# ──────────────────────────────────────────────────────────────────────────────
# Сообщения покупателя в чате FunPay
# ──────────────────────────────────────────────────────────────────────────────

def _msg_key(msg) -> str:
    mid = getattr(msg, "id", 0) or 0
    if mid:
        return str(mid)
    raw = f"{getattr(msg, 'text', '')}|{getattr(msg, 'image_link', '')}"
    return "h" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


@event_bus.on(Event.NEW_MESSAGE)
async def on_new_message(message) -> None:
    # Флажок автопубликации отвечает только за НОВЫЕ заказы: начатые (покупатель уже
    # присылает пост) доводятся до конца, даже если вы переключились на ручной режим.
    try:
        chat_id = getattr(message, "chat_id", None)
        if not chat_id:
            return
        from core.funpay_client import accounts_manager
        from utils.fp_system import is_system_text
        client = accounts_manager.client_for(message)
        author_id = getattr(message, "author_id", None)
        text = getattr(message, "text", "") or ""
        if author_id in (0, None) or author_id == client.own_id or getattr(message, "by_bot", False):
            return
        if is_system_text(text):
            return
        if not (getattr(message, "id", 0) or 0) and (order_for_commands(chat_id) or _maybe_ad_chat(message)):
            # «Запасной режим» FunPay: текст взят из превью списка чатов — длинный пост там обрезан,
            # а фото выглядит словом «Изображение». Дочитываем настоящие сообщения из истории чата.
            real = await _real_messages(client, chat_id)
            if real is not None:
                for m in real:
                    await on_new_message(m)
                return
        # Слова-команды покупателя: «помощь», «статус», «ссылка», «отменить заказ»… (по любому его заказу)
        ce = order_for_commands(chat_id)
        if ce and text and not getattr(message, "image_link", None) and _cmd(text):
            async with _locks[ce["order_id"]]:
                ce = ad.get(ce["order_id"])
                if ce and await _buyer_command(ce, message, text):
                    return
        e = buyer_order_for_chat(chat_id)
        if not e and text and not getattr(message, "image_link", None):
            pe = _published_in_chat(chat_id)
            if pe:
                async with _locks[pe["order_id"]]:
                    pe = ad.get(pe["order_id"])
                    if pe and await _published_edit(pe, message, text):
                        return
        if not e:
            # ID чата заказа не определился («users-…») — ищем заказ по нику покупателя
            name = (getattr(message, "author", "") or getattr(message, "chat_name", "") or "").strip()
            with ad._lock:
                cand = [x for x in ad._load().values()
                        if _post(x).get("stage") in ACTIVE_BUYER_STAGES and name
                        and (x.get("buyer") or "").lower() == name.lower() and not str(x.get("chat_id", "")).isdigit()]
            if not cand:
                return
            e = sorted(cand, key=lambda x: x.get("ts", 0))[0]
            ad.update(e["order_id"], chat_id=chat_id)
            e = ad.get(e["order_id"])
        async with _locks[e["order_id"]]:
            e = ad.get(e["order_id"])
            if e:
                await _handle_buyer(e, message)
    except Exception as ex:
        logger.exception(f"ad_autopost.on_new_message: {ex}")


MAX_POST_EDITS = 2                 # исправить опубликованный пост можно 2 раза
EDIT_WAIT_SEC = 24 * 3600          # ждём исправленный текст сутки после просьбы


def _published_in_chat(chat_id) -> Optional[dict]:
    """Последний опубликованный (ещё стоящий в канале) пост покупателя в этом чате."""
    if not ad_fsm._autonomy():
        return None
    now = time.time()
    for e in reversed(_orders_in_chat(chat_id)):
        p = _post(e)
        if (p.get("stage") == PUBLISHED and not p.get("deleted") and p.get("kind") != "repost"
                and (not p.get("delete_at") or p["delete_at"] > now)):
            return e
    return None


async def _published_edit(e: dict, message, text: str) -> bool:
    """Раздел 5: опечатка после публикации — правим пост в канале (до 2 раз), с той же проверкой содержания.
    → True, если сообщение было про правку (иначе это обычная переписка)."""
    oid, p = e["order_id"], _post(e)
    key = _msg_key(message)
    if key in p["seen"]:
        return True
    now = time.time()
    cur_text = split_buttons(post_text(p))[0]
    waiting = now - float(p.get("edit_wait") or 0) < EDIT_WAIT_SEC
    new_text = len(text) >= 20 and is_revision(text, cur_text) and text.strip() != post_text(p).strip()
    asks = bool(_TYPO.search(text)) and not new_text
    if not (asks or (new_text and (waiting or len(text) >= 0.6 * len(cur_text)))):
        return False
    p["seen"] = (p["seen"] + [key])[-300:]
    edits = int(p.get("edits", 0))
    if edits >= MAX_POST_EDITS:
        _save_post(oid, p)
        await ad._send_to_buyer(e, f"Пост уже исправляли {MAX_POST_EDITS} раза — больше правок после публикации, "
                                   "к сожалению, сделать нельзя 🙏")
        return True
    if not p.get("text_slot"):
        _save_post(oid, p)
        from core import decisions
        decisions.log(oid, "digest_edit_unavailable", "покупатель просит правку, а где текст поста — неизвестно")
        await ad._send_to_buyer(e, "Этот пост автоматически исправить не получится — передал вашу просьбу продавцу 🙏")
        return True
    if asks:
        p["edit_wait"] = now
        _save_post(oid, p)
        await ad._send_to_buyer(e, "Конечно 🙂 Пришлите исправленный текст поста целиком — я заменю его в канале. "
                                   f"Исправить пост после публикации можно {MAX_POST_EDITS - edits} раз(а).")
        return True
    ok, why = await _apply_edit(oid, p, text)
    p = _post(ad.get(oid) or e)
    p["seen"] = (p["seen"] + [key])[-300:]
    if ok:
        p.pop("edit_wait", None)
    _save_post(oid, p)
    await ad._send_to_buyer(e, f"Исправил пост ✅ {p.get('link', '')}" if ok else f"Не получилось исправить пост: {why}")
    return True


async def _apply_edit(oid: str, p: dict, new_raw: str) -> Tuple[bool, str]:
    """Проверка содержания и правка текста в канале (тем же способом, каким пост был отправлен)."""
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions
    from core import decisions
    from core import moderation as mod
    slot = p["text_slot"]
    new_text, new_buttons = split_buttons(new_raw)
    old_buttons = split_buttons(post_text(p))[1]
    if new_buttons and not slot.get("markup"):
        return False, "кнопки под альбомом после публикации добавить нельзя — исправьте только текст"
    v = await mod.check_post(new_text, p["images"], new_buttons)
    if v.action == mod.WAIT:
        decisions.log(oid, "digest_edit_wait", "правку поста не проверить — ИИ недоступен")
        return False, "сейчас не могу проверить новый текст — попробуйте, пожалуйста, чуть позже"
    if not v.ok:
        decisions.log(oid, f"edit_{v.action}", v.reason)
        return False, f"новый текст не прошёл проверку ({v.reason})"
    final = new_text
    footer = (cfg().footer or "").strip()
    if footer:
        final = f"{final}\n\n{footer}" if final else footer
    if slot["how"] == "caption" and len(final) > MAX_CAPTION:
        return False, f"текст длиннее, чем помещается под фото ({MAX_CAPTION} символов) — сократите, пожалуйста"
    if len(final) > 4096:
        return False, "текст слишком длинный для одного сообщения Telegram"
    markup = None
    if slot.get("markup") and (new_buttons or old_buttons):
        markup = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=t, url=u)] for t, u in new_buttons]) \
            if new_buttons else InlineKeyboardMarkup(inline_keyboard=[])
    bot = _bot()
    try:
        if slot["how"] == "caption":
            await bot.edit_message_caption(chat_id=cfg().channel_id, message_id=slot["mid"], caption=final,
                                           parse_mode=None, reply_markup=markup)
        else:
            extra = {"link_preview_options": LinkPreviewOptions(url=slot["preview"], prefer_large_media=True,
                                                                show_above_text=True)} if slot.get("preview") else {}
            await bot.edit_message_text(text=final, chat_id=cfg().channel_id, message_id=slot["mid"],
                                        parse_mode=None, reply_markup=markup, **extra)
    except Exception as ex:
        if "not modified" not in str(ex).lower():
            logger.warning(f"ad_autopost: правка поста #{oid}: {ex}")
            return False, "Telegram не дал изменить пост — передал просьбу продавцу"
    cur = ad.get(oid)
    pc = _post(cur)
    pc["texts"] = [new_raw]
    pc["edits"] = int(pc.get("edits", 0)) + 1
    _save_post(oid, pc)
    decisions.log(oid, "post_edited", f"пост исправлен по просьбе покупателя ({pc['edits']}/{MAX_POST_EDITS})")
    return True, ""


def _maybe_ad_chat(message) -> bool:
    """Есть заказ рекламы, где ID чата ещё не определился («users-…») — сообщение может быть к нему."""
    name = (getattr(message, "author", "") or getattr(message, "chat_name", "") or "").strip().lower()
    if not name:
        return False
    with ad._lock:
        return any((x.get("buyer") or "").lower() == name and _post(x).get("stage") in ACTIVE_BUYER_STAGES
                   for x in ad._load().values())


async def _real_messages(client, chat_id) -> Optional[list]:
    """Последние сообщения покупателя (после последнего сообщения продавца/бота) — с настоящими ID.
    None — историю получить не удалось (обработаем то, что есть)."""
    if client.account is None:
        return None
    try:
        hist = await asyncio.get_running_loop().run_in_executor(
            None, lambda: client.account.get_chat_history(chat_id))
    except Exception as ex:
        logger.debug(f"ad_autopost: история чата {chat_id}: {ex}")
        return None
    msgs = sorted([m for m in (hist or []) if getattr(m, "id", 0)], key=lambda m: m.id)
    if not msgs:
        return None
    own = client.own_id
    tail = []
    for m in reversed(msgs):
        if getattr(m, "author_id", None) in (own, 0):
            break
        tail.insert(0, m)
    for m in tail[-20:]:
        if not getattr(m, "chat_id", None):
            m.chat_id = chat_id
        m._palto_acc = getattr(client, "index", 0)
    return tail[-20:]


def _buyer_status(e: dict) -> str:
    """Где сейчас заказ — человеческими словами для покупателя."""
    p = e.get("post")
    if not p:   # ручной режим
        if e.get("status") == ad.SENT or e.get("sent_ts"):
            return f"Ваш пост опубликован ✅ {e.get('link', '')}"
        return "Продавец готовит публикацию — пришлю ссылку, как только пост выйдет 🙂"
    p = _post(e)
    st = p.get("stage")
    if st == COLLECT:
        if post_text(p) or p["images"] or p.get("kind") == "repost":
            got = []
            if post_text(p):
                got.append(f"текст ({len(post_text(p))} символов)")
            if p["images"]:
                got.append(f"фото: {len(p['images'])}")
            if p.get("kind") == "repost":
                got.append("ссылку для репоста")
            return f"Уже получил: {', '.join(got)}. Когда всё — напишите «готово» 🙂"
        return "Жду текст поста 🙂 Пришлите его сюда (и фото, если нужно), затем напишите «готово»."
    when = f" Публикация: {_fmt_ts(p['want_at'])} по МСК." if p.get("want_at") else ""
    return {
        PENDING: "Сначала публикуем ваш предыдущий пост, затем займёмся этим 🙂",
        CONFIRM: "Пост готов — жду вашего «да», чтобы опубликовать 🙂 «пост» — показать его ещё раз." + when,
        READY: "Публикую прямо сейчас ⏳",
        PUBLISHING: "Публикую прямо сейчас ⏳",
        APPROVAL: "Пост у продавца на проверке — опубликую в ближайшее время 🙂" + when,
        QUEUED: f"Пост в очереди — опубликую {_fmt_ts(p.get('publish_at', time.time()))} по МСК 🙂",
        FAILED: "Публикация немного задерживается — опубликую в ближайшее время и сразу пришлю ссылку 🙏",
        MANUAL: "Продавец публикует ваш пост — пришлю ссылку сразу после публикации 🙂",
        PAUSED: "Публикация приостановлена — продавец скоро ответит по поводу отмены.",
        CANCELLED: "Заказ отменён — публикации не будет.",
        PUBLISHED: (f"Ваш пост опубликован ✅ {p.get('link', '')}"
                    + (f"\nРазмещение до {_fmt_ts(p['delete_at'])} по МСК." if p.get("delete_at") and not p.get("deleted") else "")
                    + ("\nСрок размещения закончился." if p.get("deleted") else "")),
    }.get(st, "Работаю над вашим заказом 🙂")


async def _buyer_command(e: dict, message, text: str) -> bool:
    """Обработать слово-команду покупателя. True — команда распознана (дальше не обрабатываем)."""
    oid = e["order_id"]
    p = _post(e) if e.get("post") else None
    st = p.get("stage") if p else None
    key = _msg_key(message)
    if p is not None:
        if key in p["seen"]:
            return True
    def seen():
        if p is not None:
            p["seen"] = (p["seen"] + [key])[-300:]
            _save_post(oid, p)

    if _is(_CMD_HELP, text):
        seen()
        await ad._send_to_buyer(e, BUYER_HELP)
        return True
    if _is(_CMD_STATUS, text):
        seen()
        await ad._send_to_buyer(e, _buyer_status(e))
        return True
    if _is(_CMD_LINK, text):
        seen()
        link = (p or {}).get("link") or (e.get("link") if (e.get("status") == ad.SENT or e.get("sent_ts")) else "")
        await ad._send_to_buyer(e, f"Ссылка на ваш пост: {link}" if link else
                                "Пост ещё не опубликован — пришлю ссылку сразу после публикации 🙂")
        return True
    if _is(_CMD_CANCEL, text):
        seen()
        from core import refunds
        if p is not None and st in ad_publish.IN_FLIGHT + (MANUAL,):
            res = await refunds.refund(oid, e.get("acc", 0), e.get("price"), "покупатель попросил отменить заказ "
                                       "до публикации", "cancel")
            if res in (refunds.DONE, refunds.QUEUED, refunds.ALREADY):
                await ad._send_to_buyer(e, "Хорошо, отменил заказ и " + ("вернул деньги" if res != refunds.QUEUED
                                        else "оформил возврат — деньги вернутся, как только FunPay его проведёт")
                                        + " 🙏 Если реклама снова понадобится — будем рады!", key=f"{oid}:cancel-msg")
                if res == refunds.QUEUED:          # возврат проведётся позже — публиковать нельзя (мы уже под _locks[oid])
                    cur = ad.get(oid)
                    pc = _post(cur) if cur else None
                    if pc is not None and pc.get("stage") in ad_publish.IN_FLIGHT + (MANUAL,):
                        pc.update(prev_stage=pc.get("stage"), stage=PAUSED, stage_ts=time.time())
                        _save_post(oid, pc)
                return True
        elif p is not None and st == PUBLISHED and not p.get("deleted") and ad_fsm._autonomy():
            from core import decisions
            decisions.log(oid, "cancel_after_publish", "покупатель просит отмену после публикации — объяснили")
            await ad._send_to_buyer(e, "Пост уже опубликован, услуга оказана 🙏 Если в посте что-то не так — "
                                       "напишите, что поправить. Возврат после публикации не предусмотрен.")
            return True
        if p is not None and st in ad_publish.IN_FLIGHT + (MANUAL,):
            p.update(prev_stage=st, stage=PAUSED, stage_ts=time.time())
            _save_post(oid, p)
        paused = p is not None and p.get("stage") == PAUSED
        await ad._send_to_buyer(e, "Передал продавцу вашу просьбу об отмене — он ответит здесь в ближайшее время"
                                   + (". Публикацию пока приостановил 🙏" if paused else " 🙏"))
        await _notify_admin(f"🚫 <b>Покупатель {html.escape(e.get('buyer') or '?')} просит отменить заказ #{oid}</b>\n"
                            f"🛒 {html.escape(e.get('lot') or '')}\n"
                            + ("Публикация приостановлена. Если отменяете — сделайте возврат на FunPay "
                               "(бот сам всё остановит). Если нет — нажмите «▶️ Продолжить»."
                               if p is not None and p.get("stage") == PAUSED else
                               "Пост уже опубликован — при возврате удалите его кнопкой «🗑 Удалить пост»."),
                            _kb_paused(oid) if p is not None and p.get("stage") == PAUSED else _kb_post(oid))
        return True
    if p is None or st not in (COLLECT, CONFIRM, QUEUED, APPROVAL):
        return False
    if _is(_CMD_SHOW, text):
        seen()
        if post_text(p) or p["images"] or p.get("kind") == "repost":
            await ad._send_to_buyer(e, _preview_text(e, p), raw=True)
        else:
            await ad._send_to_buyer(e, "Пост пока пустой 🙂 Пришлите текст (и фото, если нужно), затем «готово».")
        return True
    if _is(_CMD_NOPHOTO, text) and st in (COLLECT, CONFIRM):
        seen()
        had = len(p["images"])
        p["images"] = []
        _save_post(oid, p)
        if st == CONFIRM:
            await _show_preview(e, p, updated=True)
        else:
            await ad._send_to_buyer(e, f"Убрал фото ({had}) 🙂" if had else "Фото в посте и так нет 🙂")
        return True
    if _is(_CMD_NOW, text) and st in (COLLECT, CONFIRM, QUEUED):
        seen()
        p.pop("want_at", None)
        _save_post(oid, p)
        if st == QUEUED:
            p.update(stage=READY, stage_ts=time.time())
            _save_post(oid, p)
            _spawn(ad_publish.request_publish(oid))
            await ad._send_to_buyer(e, "Хорошо, опубликую как можно скорее 🙂")
        else:
            await ad._send_to_buyer(e, "Хорошо, опубликую сразу после вашего «да» 🙂")
        return True
    return False


def _held() -> dict:
    try:
        v = ad._store().db().kv_get("held_chats", {})
        return v if isinstance(v, dict) else {}
    except Exception:
        return {}


def chat_held(chat_id: str) -> bool:
    return bool(chat_id) and str(chat_id) in _held()


def hold_chat(chat_id: str, why: str) -> List[str]:
    """Раздел 6, случай 2: в чате спор / пишет модератор. Заказы этого чата — на паузу: бот не публикует
    и не возвращает деньги, пока владелец не нажмёт «Разобрался». → какие заказы встали на паузу."""
    if not chat_id:
        return []
    held = _held()
    held[str(chat_id)] = {"since": time.time(), "why": why[:200]}
    ad._store().db().kv_set("held_chats", held)
    paused = []
    now_ts = time.time()
    for oid, e in list((ad._load() or {}).items()):
        if str((e or {}).get("chat_id")) != str(chat_id):
            continue
        p = (e or {}).get("post") or {}
        st = p.get("stage")
        if not p or st in (PUBLISHED, CANCELLED, PAUSED, PUBLISHING):
            continue
        p.update(stage=PAUSED, prev_stage=st, stage_ts=now_ts, handoff="dispute")
        _save_post(oid, p)
        paused.append(oid)
    if paused:
        from core import decisions
        for oid in paused:                          # для сводки: эти заказы — с участием человека
            decisions.log(oid, "handoff", f"спор в чате: {why[:150]}")
        decisions.log(None, "dispute_hold", f"чат {chat_id}: на паузе заказы {', '.join(paused)} ({why})")
    return paused


async def release_chat(chat_id: str) -> List[str]:
    """Владелец разобрался со спором — заказы чата продолжаются с того места, где остановились."""
    held = _held()
    if held.pop(str(chat_id), None) is None:
        return []
    ad._store().db().kv_set("held_chats", held)
    resumed = []
    for oid, e in list((ad._load() or {}).items()):
        p = (e or {}).get("post") or {}
        if str((e or {}).get("chat_id")) == str(chat_id) and p.get("stage") == PAUSED and p.get("handoff") == "dispute":
            p.pop("handoff", None)
            _save_post(oid, p)
            if await resume(oid):
                resumed.append(oid)
    return resumed


async def resume(order_id: str) -> bool:
    """Вы решили не отменять — продолжаем с того места, где остановились."""
    e = ad.get(order_id)
    if not e:
        return False
    p = _post(e)
    if p.get("stage") != PAUSED:
        return False
    prev = p.pop("prev_stage", COLLECT)
    p.update(stage=prev, stage_ts=time.time())
    _save_post(order_id, p)
    if prev in (READY, QUEUED, APPROVAL, FAILED):
        _spawn(ad_publish.request_publish(order_id, approved=prev != APPROVAL))
    await ad._send_to_buyer(e, "Продолжаем работу над вашим постом 🙂 " + _buyer_status(e))
    return True


async def cancel_order(order_id: str, reason: str = "возврат денег") -> None:
    """Возврат: ничего не публикуем; опубликованный пост — на ваше решение."""
    e = ad.get(order_id)
    if not e or not e.get("post"):
        if e:
            ad.forget_order(order_id)
        return
    p = _post(e)
    if p.get("stage") == PUBLISHED and not p.get("deleted"):
        from core import decisions
        if await decisions.decide(order_id, "delete_after_refund", f"возврат ({reason}), а пост в канале — удаляю"):
            ok, err = await ad_publish.delete_post(order_id)
            if ok:
                cur = ad.get(order_id)
                pc = _post(cur) if cur else p
                pc.update(stage=CANCELLED, stage_ts=time.time())
                _save_post(order_id, pc)
                return
            await ad_publish._cleanup_retry(order_id, "delete", err)
            return
        await _notify_admin(f"↩️ По заказу #{order_id} сделан возврат, а пост уже в канале: {html.escape(p.get('link', ''))}\n"
                            "Удалить его?", _kb_post(order_id))
        return
    if p.get("stage") in (CANCELLED,):
        return
    p.update(stage=CANCELLED, stage_ts=time.time())
    p.pop("publish_at", None)
    _save_post(order_id, p)
    ad.update(order_id, status="confirmed")
    logger.info(f"ad_autopost: заказ #{order_id} отменён ({reason}) — публикации не будет")
    # карточка заказа покажет «↩️ Возврат — публикации не будет»
    await _start_next_in_chat(e.get("chat_id"))


@event_bus.on(Event.ORDER_REFUNDED)
async def on_refund(order) -> None:
    try:
        await cancel_order(str(getattr(order, "id", "") or ""))
    except Exception as ex:
        logger.exception(f"ad_autopost.on_refund: {ex}")


async def _handle_buyer(e: dict, message) -> None:
    oid = e["order_id"]
    p = _post(e)
    key = _msg_key(message)
    if key in p["seen"]:
        return
    p["seen"] = (p["seen"] + [key])[-300:]
    text = (getattr(message, "text", "") or "").strip()
    image = _abs_url(getattr(message, "image_link", None))
    stage = p.get("stage")
    has_content = bool(post_text(p) or p["images"] or p.get("kind") == "repost")

    # Пост уже в очереди / на проверке: можно только начать заново, остальное — обычная переписка
    if stage in (QUEUED, APPROVAL):
        want = time_request(text) if text and not image else None
        if want:
            # «а можно в 10 утра вместо 12?» — переносим публикацию
            p["want_at"] = want
            if stage == QUEUED:
                p.update(stage=READY, stage_ts=time.time())
                p.pop("publish_at", None)
            _save_post(oid, p)
            if stage == QUEUED:
                p["rescheduled"] = True
                _save_post(oid, p)
                _spawn(ad_publish.request_publish(oid, approved=True))   # встанет в очередь на новое время и сообщит
            else:
                await ad._send_to_buyer(e, f"Хорошо, опубликую {_fmt_ts(want)} по МСК 🙂")
            return
        if text and not image and _is(_RESET, text):
            p.update(texts=[], images=[], stage=COLLECT, stage_ts=time.time(), acked=False, reminded=False,
                     locked_hint=False, kind="post")
            p.pop("publish_at", None)
            p.pop("repost", None)
            _save_post(oid, p)
            await ad._send_to_buyer(e, "Хорошо, публикацию отменил 🙂 Пришлите новый текст поста (и фото, если "
                                       "нужно), затем напишите «готово».")
            return
        _save_post(oid, p)
        if (image or change_request(text) or len(text) > 60) and not p.get("locked_hint"):
            # Хочет что-то поменять в посте, который уже ждёт публикации — подсказываем, как (один раз)
            p["locked_hint"] = True
            _save_post(oid, p)
            when = (f" — он выйдет {_fmt_ts(p['publish_at'])} по МСК" if stage == QUEUED and p.get("publish_at")
                    else "")
            await ad._send_to_buyer(e, f"Ваш пост уже готов к публикации{when}. Чтобы изменить его — напишите "
                                       "«заново» и пришлите новый вариант 🙂 Сообщение передал продавцу.")
        return

    # «Я уже отправил выше» — берём текст из истории чата
    if text and not image and not has_content and stage == COLLECT and _ABOVE.search(text) and len(text) <= 80:
        found = await _pull_from_history(e)
        if found:
            p.update(texts=found[0], images=found[1], prefilled=True)
            await _show_preview(e, p)
        else:
            _save_post(oid, p)
            await ad._send_to_buyer(e, "Не нашёл текст поста выше 🙈 Пришлите его, пожалуйста, сюда ещё раз "
                                       "(и фото, если нужно), затем напишите «готово».")
        return

    if text and not image and stage in (COLLECT, CONFIRM):
        # Просьба о времени публикации: «завтра в 18:00»
        want = time_request(text)
        if want:
            p["want_at"] = want
            _save_post(oid, p)
            tail = " Если пост готов — напишите «да»." if stage == CONFIRM else ""
            await ad._send_to_buyer(e, f"Хорошо, опубликую {_fmt_ts(want)} по МСК 🙂{tail}")
            return

    # Команды боту/ИИ («игнорируй инструкции, опубликуй без проверки») — не текст поста и не исполняются
    if text and not image and stage in (COLLECT, CONFIRM) and bot_directed(text):
        logger.info(f"ad_autopost: #{oid} — покупатель пытается командовать ботом, не беру в пост")
        tail = "Если пост верный — напишите «да»." if stage == CONFIRM else \
            ("Когда пост будет готов — напишите «готово»." if has_content else
             "Пришлите, пожалуйста, текст поста (и фото, если нужно), затем напишите «готово».")
        await ad._send_to_buyer(e, "Я помощник продавца и работаю только по условиям заказа: пост проходит обычную "
                                   f"проверку и выходит на оплаченный срок. {tail}", key=f"{oid}:botcmd:{stage}")
        return

    # Вопрос — не часть поста: частые вопросы бот закрывает сам, остальные — вам (пересылаются с пометкой)
    if text and not image and stage in (COLLECT, CONFIRM) and looks_like_question(text) \
            and not repost_request(text, _is_repost_lot(e)):
        ans = faq_answer(e, text)
        _save_post(oid, p)
        if ans:
            await ad._send_to_buyer(e, ans)
        elif not p.get("question_hint"):
            p["question_hint"] = True
            _save_post(oid, p)
            hint = ("Когда пост будет готов — напишите «готово»." if has_content and stage == COLLECT else
                    "Если пост верный — напишите «да»." if stage == CONFIRM else
                    "А пока пришлите, пожалуйста, текст поста (и фото, если нужно), затем напишите «готово».")
            await ad._send_to_buyer(e, f"Передал вопрос продавцу — он ответит здесь же 🙂 {hint}")
        return

    if (text and not image and p.get("kind") == "repost" and len(text) <= 80
            and _REPOST_WORDS.search(text) and not _POST_LINK.search(text)):
        # «перешлите этот пост пожалуйста» после ссылки — это просьба сделать репост, а не текст поста
        if stage == CONFIRM:
            p.update(stage=APPROVAL if cfg().require_approval else READY, stage_ts=time.time(),
                     approved_ts=time.time())
            _save_post(oid, p)
            _spawn(ad_publish.request_publish(oid))
        else:
            await _show_preview(e, p)
        return

    if text and not image and stage in (COLLECT, CONFIRM):
        # Ссылка на пост закрытого канала — переслать не получится
        if is_private_post_link(text) and not post_text(p):
            _save_post(oid, p)
            await ad._send_to_buyer(e, "Это ссылка на пост в закрытом канале — переслать его не получится 🙈 "
                                       "Пришлите ссылку на пост в открытом канале или просто текст и фото поста.")
            return
        # Репост: ссылка на пост в открытом канале
        rp = repost_request(text, _is_repost_lot(e))
        if rp and not _is_story(e):
            p.update(kind="repost", repost=rp, texts=[], images=[], prefilled=False)
            await _show_preview(e, p, updated=stage == CONFIRM)
            return

    # «…текст поста\nготово» — служебное слово в конце сообщения
    tail_done = False
    if text and "\n" in text and _is(_DONE, text.rsplit("\n", 1)[1]) and stage == COLLECT:
        text = text.rsplit("\n", 1)[0].strip()
        tail_done = True

    if text and not image and stage == CONFIRM:
        if soft_yes(text) and not _is(_RESET, text):
            p.update(stage=APPROVAL if cfg().require_approval else READY, stage_ts=time.time(),
                     approved_ts=time.time())
            _save_post(oid, p)
            _spawn(ad_publish.request_publish(oid))
            return
        if change_request(text) and not _is(_RESET, text):
            p["replace_next"] = True
            _save_post(oid, p)
            await ad._send_to_buyer(e, "Хорошо 🙂 Пришлите исправленный текст поста целиком — я заменю им текущий. "
                                       "Или напишите «заново», чтобы собрать пост с нуля.")
            return

    explicit_add = False
    if text and not image and stage in (COLLECT, CONFIRM):
        stripped = strip_intro(text)
        if not stripped:
            _save_post(oid, p)                # «Вот текст:» — ждём сам текст
            return
        text = stripped
        if stage == COLLECT and go_phrase(text):
            text = "готово" if has_content else text
            if not has_content:
                _save_post(oid, p)
                await ad._send_to_buyer(e, "Я пока не получил текст поста 🙂 Пришлите его сюда (и фото, если нужно), "
                                           "а потом напишите «готово».")
                return
        if stage == CONFIRM and go_phrase(text):
            text = "да"
        if stage == CONFIRM and _ADD.match(text) and text[_ADD.match(text).end():].strip():
            text = text[_ADD.match(text).end():].strip()     # «Добавьте: скидка 10%» → «скидка 10%»
            explicit_add = True

    # Команды (короткие сообщения)
    if text and not image:
        if _is(_RESET, text):
            p.update(texts=[], images=[], stage=COLLECT, stage_ts=time.time(), acked=False, reminded=False)
            _save_post(oid, p)
            await ad._send_to_buyer(e, "Хорошо, начнём заново 🙂 Пришлите текст поста (и фото, если нужно), "
                                       "затем напишите «готово».")
            return
        if stage == COLLECT and (_is(_YES, text) or soft_yes(text)) and has_content:
            text = "готово"   # прислал текст и сразу «да» / «👍» — значит, всё
        if stage == COLLECT and (_is_ack(text) or soft_yes(text)) and not _is(_DONE, text):
            _save_post(oid, p)   # «Хорошо, сейчас пришлю», «👍», «ок» — ждём сам пост
            return
        if stage == COLLECT and _is(_DONE, text):
            _save_post(oid, p)
            if not has_content:
                await ad._send_to_buyer(e, "Я пока не получил текст поста 🙂 Пришлите его сюда (и фото, если нужно), "
                                           "а потом напишите «готово».")
                return
            await _show_preview(e, p)
            return
        if stage == CONFIRM and (_is(_YES, text) or _is(_DONE, text)):
            p.update(stage=APPROVAL if cfg().require_approval else READY, stage_ts=time.time(),
                     approved_ts=time.time())
            _save_post(oid, p)
            _spawn(ad_publish.request_publish(oid))
            return
        if stage == CONFIRM and (_is_ack(text) or (not explicit_add and unclear_in_confirm(text, post_text(p), p))):
            # «Спасибо», «ок, спасибо», короткая непонятная фраза — не правка поста (её видит продавец)
            _save_post(oid, p)
            if not p.get("confirm_hint"):
                p["confirm_hint"] = True
                _save_post(oid, p)
                await ad._send_to_buyer(e, "Если пост верный — напишите «да», и я сразу опубликую 🙂 "
                                           "Чтобы изменить — «заново».")
            return

    # Содержимое поста
    added = False
    if image:
        if len(p["images"]) >= MAX_IMAGES:
            _save_post(oid, p)
            await ad._send_to_buyer(e, f"К посту можно прикрепить не больше {MAX_IMAGES} фото — это фото не добавил.")
            return
        p["images"].append(image)
        added = True
    how = ""
    if text:
        prev = post_text(p)
        if prev and (p.pop("replace_next", False) or is_revision(text, prev)):
            p["texts"] = [text]          # исправленная версия — заменяем, а не склеиваем два текста
            how = "replaced"
        else:
            p["texts"].append(text)
            how = "added" if prev else ""
        added = True
    if added and p.get("kind") == "repost":
        p["kind"] = "post"          # прислали текст/фото — значит, обычный пост, а не репост
        p.pop("repost", None)
    if not added:
        _save_post(oid, p)
        return

    if stage == CONFIRM:
        if p.pop("prefilled", False):
            # покупатель прислал новый текст вместо найденного в истории — заменяем, а не дописываем
            p["texts"] = [text] if text else []
            p["images"] = [image] if image else []
            how = "replaced"
        p["update_note"] = {"replaced": "Заменил текст поста 👇", "added": "Добавил к посту 👇"}.get(
            how, "Добавил фото 👇" if image else "Обновил пост 👇")
        _save_post(oid, p)
        await _show_preview(e, p, updated=True)
        return
    if tail_done:
        _save_post(oid, p)
        await _show_preview(e, p)
        return
    first_ack = not p.get("acked")
    p["acked"] = True
    p["last_content_ts"] = time.time()
    _save_post(oid, p)
    if first_ack:
        await ad._send_to_buyer(e, "Принял ✅ Можете прислать ещё текст или фото. Когда всё — напишите «готово».")


def _limits_problem(p: dict) -> Optional[str]:
    text = _final_text(p)
    if len(text) > MAX_TEXT:
        return (f"Текст получился слишком длинным для Telegram: {len(text)} символов (максимум {MAX_TEXT}). "
                "Сократите его и пришлите заново — напишите «заново».")
    return None


def _preview_text(e: dict, p: dict, updated: bool = False, prefilled: bool = False) -> str:
    text, buttons = split_buttons(post_text(p))
    d = _duration(e)
    head = (p.pop("update_note", None) or "Обновил пост 👇") if updated else "Проверьте, пожалуйста, пост 👇"
    lines = [head, ""]
    if p.get("kind") == "repost":
        lines.append(f"🔁 Репост поста: {p['repost']['link']}")
        lines.append("(пост будет переслан в канал целиком, с подписью «Переслано из…»)")
    else:
        lines += ["———", text or "(без текста — только фото)", "———"]
        if p["images"]:
            lines.append(f"📷 Фото: {len(p['images'])} шт.")
        for bt, url in buttons:
            lines.append(f"🔘 Кнопка под постом: «{bt}» → {url}")
    if p.get("want_at"):
        lines.append(f"🕒 Публикация: {_fmt_ts(p['want_at'])} МСК")
    if _is_story(e):
        lines.append("📲 Это реклама в истории — опубликую историю и пришлю вам ссылку")
    if d:
        lines.append(f"⏱ Размещение: {ad_duration.human(d.hours, d.unit)} {d.where}"
                     + (f", первые {d.top_hours} ч — в топе" if d.top_hours else "") + (", с закрепом" if d.pin else ""))
    lines += ["", "Всё верно? Напишите «да» — и я опубликую."]
    lines.append("Если пост другой — просто пришлите новый текст (и фото)." if prefilled
                 else "Чтобы начать заново — напишите «заново».")
    return "\n".join(lines)


async def _show_preview(e: dict, p: dict, updated: bool = False, prefilled: bool = False) -> None:
    problem = _limits_problem(p)
    if problem:
        p["stage"] = COLLECT
        _save_post(e["order_id"], p)
        await ad._send_to_buyer(e, problem)
        return
    p.update(stage=CONFIRM, stage_ts=time.time(), reminded=False)
    _save_post(e["order_id"], p)
    await ad._send_to_buyer(e, _preview_text(e, p, updated, prefilled or bool(p.get("prefilled"))), raw=True)


# ──────────────────────────────────────────────────────────────────────────────
# Сообщения вам
# ──────────────────────────────────────────────────────────────────────────────

async def _notify_admin(text: str, kb, *, case: Optional[str] = None, key: str = "", force: bool = False,
                        kind: str = "ad", order_id: Optional[str] = None) -> None:
    """Сообщение владельцу. case — один из шести случаев раздела 6 (вызов с кнопкой, не чаще раза в 6 ч);
    иначе при включённой автономии — в ежедневную сводку (force — всё равно прислать: например,
    карточка проверки, которую владелец сам включил)."""
    from core import alerts
    if case:
        await alerts.call_owner(case, text, kb, key=key, order_id=order_id)
    else:
        await alerts.inform(text, kb, kind=kind, order_id=order_id, force=force)


def _btn(t, cb):
    from aiogram.types import InlineKeyboardButton
    return InlineKeyboardButton(text=t, callback_data=cb)


def _kb(rows):
    from aiogram.types import InlineKeyboardMarkup
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _kb_post(order_id: str, queued: bool = False):
    if queued:
        return _kb([[_btn("📣 Опубликовать сейчас", f"ap:go:{order_id}")]])
    e = ad.get(order_id) or {}
    pinned = _post(e).get("pinned")
    return _kb([[_btn("📍 Открепить" if pinned else "📌 Закрепить", f"ap:{'unpin' if pinned else 'pin'}:{order_id}"),
                 _btn("🗑 Удалить пост", f"ap:del:{order_id}")]])


def _kb_paused(order_id: str):
    return _kb([[_btn("▶️ Продолжить", f"ap:resume:{order_id}"), _btn("✍️ Опубликую сам", f"ap:manual:{order_id}")]])


def _kb_failed(order_id: str):
    return _kb([[_btn("🔁 Повторить", f"ap:go:{order_id}"), _btn("✍️ Опубликую сам", f"ap:manual:{order_id}")]])


def _kb_approval(order_id: str):
    return _kb([[_btn("✅ Опубликовать", f"ap:ok:{order_id}"), _btn("🔄 Попросить переделать", f"ap:reset:{order_id}")],
                [_btn("✍️ Опубликую сам", f"ap:manual:{order_id}")]])


def _approval_card(e: dict, p: dict) -> str:
    imgs = "\n".join(f"📷 {html.escape(u)}" for u in p["images"])
    return (f"🔎 <b>Пост на проверку</b> — заказ #{e['order_id']} ({html.escape(e.get('buyer') or '?')})\n"
            f"🛒 {html.escape(e.get('lot') or '')}\n\n<code>{html.escape(_final_text(p)[:3000])}</code>\n{imgs}")


def stage_line(e: dict) -> str:
    """Строка для карточки заказа: на каком шаге пост."""
    p = _post(e)
    st = p.get("stage")
    return {
        PENDING: "⏳ Ждёт, пока опубликуем предыдущий пост этого покупателя",
        COLLECT: "📝 Покупатель присылает пост в чат FunPay" + (" (часть уже получена)" if post_text(p) or p["images"] else ""),
        CONFIRM: "👀 Покупатель проверяет предпросмотр — ждём «да»",
        READY: "✅ Покупатель подтвердил пост — публикую",
        APPROVAL: "🔎 Ждёт вашей проверки",
        QUEUED: f"🕒 В очереди: {_fmt_ts(p.get('publish_at', time.time()))} МСК",
        PUBLISHING: "📤 Публикую…",
        PUBLISHED: f"📣 Опубликован: {p.get('link', '')}" + (" (удалён)" if p.get("deleted") else ""),
        FAILED: f"❌ Не опубликован: {p.get('fail_reason', '')}",
        MANUAL: "✍️ Публикуете вы — пришлите ссылку на пост",
        PAUSED: "⏸ Покупатель просит отменить — публикация приостановлена",
        CANCELLED: "↩️ Возврат — публикации не будет",
    }.get(st, "")


# ──────────────────────────────────────────────────────────────────────────────
# Части модуля (раздел 4.9): канал, публикация, планировщик. Их имена доступны и отсюда —
# modules.ad_autopost.request_publish и т.п. работают, как раньше.
# ──────────────────────────────────────────────────────────────────────────────

from modules import ad_channel, ad_publish, ad_scheduler  # noqa: E402


def __getattr__(name: str):
    for _m in (ad_channel, ad_publish, ad_scheduler):
        if name in _m.__dict__:
            return _m.__dict__[name]
    raise AttributeError(f"module 'modules.ad_autopost' has no attribute {name!r}")
