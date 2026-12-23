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
"""
from __future__ import annotations

import asyncio
import hashlib
import html
import re
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

from config.settings import config_manager
from core.event_bus import Event, event_bus
from modules import ad_orders as ad
from utils import ad_duration
from utils.logger import logger

MSK = timezone(timedelta(hours=3))

# Этапы поста
from modules import ad_fsm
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

_DONE = {"готово", "готов", "готова", "все", "всё", "это все", "это всё", "done", "конец", "отправил",
         "отправила", "всё отправил", "все отправил", "всё отправила", "все отправила", "го", "finish"}
_YES = {"да", "верно", "все верно", "всё верно", "ок", "ok", "окей", "подтверждаю", "публикуйте", "публикуй",
        "+", "давай", "да публикуйте", "да все верно", "да всё верно", "отлично", "супер", "yes", "y", "ага", "угу",
        "да верно", "все ок", "всё ок", "да ок", "хорошо", "ладно", "конечно", "можно", "размещайте",
        "выкладывайте", "публикуем", "да публикуй", "да давай", "все отлично", "всё отлично", "идеально"}
_RESET = {"заново", "сначала", "нет", "сброс", "исправить", "не то", "по новой", "нет заново",
          "начать заново", "переделать", "no"}

# ── Слова-команды покупателя (работают только по оплаченному заказу) ─────────
_CMD_HELP = {"помощь", "команды", "help", "что можно", "что умеешь", "меню", "инструкция", "что делать",
             "как это работает", "команда", "список команд"}
_CMD_STATUS = {"статус", "где пост", "когда пост", "когда опубликуете", "когда выйдет", "что с постом",
               "где мой пост", "опубликовали", "есть новости", "когда будет", "когда выложите", "ну что",
               "статус заказа", "что по посту"}
_CMD_SHOW = {"пост", "показать", "покажи", "предпросмотр", "как выглядит", "покажи пост", "показать пост",
             "мой пост", "посмотреть"}
_CMD_NOPHOTO = {"без фото", "удалить фото", "убрать фото", "удали фото", "убери фото", "без картинки",
                "без фотографии", "фото не надо", "фото не нужно", "без фотки"}
_CMD_NOW = {"опубликуйте сейчас", "как можно скорее", "побыстрее", "поскорее", "прямо сейчас", "без времени",
            "в любое время", "сразу", "можно сразу", "сейчас опубликуйте", "асап", "asap"}
_CMD_LINK = {"ссылка", "ссылку", "дайте ссылку", "где ссылка", "скинь ссылку", "пришлите ссылку", "скиньте ссылку",
             "ссылку на пост", "ссылка на пост"}
_CMD_CANCEL = {"отмена", "отменить", "отменить заказ", "отмена заказа", "отмените заказ", "отмените",
               "верните деньги", "возврат", "возврат денег", "хочу вернуть деньги", "хочу отменить"}

BUYER_HELP = (
    "🤖 Я помогу с вашей рекламой — просто напишите слово:\n"
    "• «готово» — показать, как будет выглядеть пост\n"
    "• «да» — опубликовать пост\n"
    "• «заново» — собрать пост заново\n"
    "• «без фото» — убрать фото из поста\n"
    "• «завтра в 18:00» — выбрать время («как можно скорее» — сразу)\n"
    "• «пост» — показать пост ещё раз\n"
    "• «статус» — где сейчас ваш пост\n"
    "• «ссылка» — ссылка на опубликованный пост\n"
    "• «отменить заказ» — передать продавцу просьбу об отмене\n"
    "Любой вопрос просто напишите — продавец ответит здесь же 🙂"
)

# «Хорошо, сейчас пришлю», «Спасибо», «Ок» — вежливые ответы, не текст поста
_ACK_WORDS = {"хорошо", "ок", "окей", "ok", "ладно", "понял", "поняла", "понятно", "спасибо", "благодарю", "сейчас",
              "щас", "ща", "секунду", "сек", "минуту", "мин", "скоро", "пришлю", "скину", "отправлю", "напишу",
              "подождите", "чуть", "позже", "ага", "угу", "давайте", "отлично", "супер", "да", "конечно", "сделаю",
              "спс", "пасиб", "окей", "оке", "здравствуйте", "привет", "добрый", "день", "вечер", "минутку", "момент",
              "секундочку", "уже", "готовлю", "пишу", "сейчасс", "хор", "хорош", "пж", "пожалуйста", "и", "вам", "тоже"}

_ABOVE = re.compile(r"(выше|уже отправ|я же отправ|отправлял|отправляла|скинул|скинула|прислал выше|присылал|"
                    r"в чате выше|сообщением выше|above)", re.I)

# Ссылка на конкретный пост публичного канала: t.me/channel/123 (а также t.me/s/channel/123)
_POST_LINK = re.compile(r"(?:https?://)?(?:t\.me|telegram\.me)/(?:s/)?(?P<name>[A-Za-z][A-Za-z0-9_]{3,})/(?P<id>\d+)"
                        r"(?:\?\S*)?", re.I)
_PRIVATE_LINK = re.compile(r"(?:https?://)?t\.me/c/\d+/\d+", re.I)
_NOT_CHANNELS = {"joinchat", "addstickers", "share", "proxy", "socks", "addlist", "iv", "boost"}
_REPOST_WORDS = re.compile(r"репост|перешл|пересл|переслать|перекин|forward|repost", re.I)
# «Кнопка: Подписаться — https://t.me/…» — кнопка-ссылка под постом
_BUTTON_LINE = re.compile(r"^\s*(?:кнопк[аиу]?|button)\s*[:\-—–]\s*(?P<text>.+?)\s*[-—–|:]\s*"
                          r"(?P<url>(?:https?://|t\.me/)\S+)\s*$", re.I)
# «завтра в 18:00», «опубликуйте в 15.30», «сегодня в 20», «через 2 часа»
_TIME_HINT = re.compile(r"опубл|выл|выкла|постав|размест|разме|время|сегодня|завтра|послезавтра|можно|пожалуйста|перен|"
                        r"через|утром|вечером|\bв\s*\d", re.I)
_TIME_AT = re.compile(r"(?:(?P<day1>сегодня|завтра|послезавтра)\s*)?(?:в|к|на|около)?\s*(?P<h>\d{1,2})"
                      r"(?:[:.](?P<m>\d{2})|\s*(?:час\w*|ч)\b)?(?:\s*(?P<day2>сегодня|завтра|послезавтра))?(?!\d)", re.I)
_TIME_IN = re.compile(r"через\s*(?:(?P<n>\d{1,2})\s*)?(?P<u>час\w*|ч\b|мин\w*)", re.I)

_locks: Dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
_tasks: set = set()
_channel_cache = {"ts": 0.0, "ok": False, "msg": "", "bot_id": None}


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


def _now_msk() -> datetime:
    return datetime.fromtimestamp(time.time(), MSK)   # одни часы на всё (расписание и тексты)


def _fmt_ts(ts: float) -> str:
    d = datetime.fromtimestamp(ts, MSK)
    today = _now_msk().date()
    if d.date() == today:
        return f"сегодня в {d:%H:%M}"
    if d.date() == today + timedelta(days=1):
        return f"завтра в {d:%H:%M}"
    return d.strftime("%d.%m в %H:%M")


def _cmd(text: str) -> str:
    """Короткая команда покупателя: «Готово!» → «готово». Длинные сообщения — не команды."""
    t = re.sub(r"[^\w\s+]", " ", (text or "").lower().replace("ё", "е")).strip()
    t = re.sub(r"\s+", " ", t)
    return t if 0 < len(t.split()) <= 3 else ""


def _is(word_set: set, text: str) -> bool:
    c = _cmd(text)
    return bool(c) and (c in {w.replace("ё", "е") for w in word_set})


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


_Q_START = re.compile(r"^\s*(а\s+)?(как|когда|где|что|сколько|можно|почему|зачем|какой|какая|какие|будет|получится|"
                      r"подскажите|скажите|вы|а если|если)\b", re.I)
SILENT_STAGES = ("pending", "collect", "confirm", "ready", "approval", "queued", "publishing", "failed", "paused")


def looks_like_question(text: str) -> bool:
    t = (text or "").strip()
    if not t or len(t) > 160 or t.count("\n") > 1:
        return False
    return t.endswith("?") or bool(_Q_START.search(t))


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
# Канал
# ──────────────────────────────────────────────────────────────────────────────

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


def _abs_url(url: Optional[str]) -> Optional[str]:
    """Ссылка на фото из чата FunPay → полный адрес."""
    if not url:
        return None
    url = url.strip()
    if url.startswith("//"):
        return "https:" + url
    if url.startswith("/"):
        return "https://funpay.com" + url
    return url


def _is_ack(text: str) -> bool:
    """«Хорошо, сейчас пришлю» — не часть поста."""
    t = (text or "").strip()
    if not t or len(t) > 50 or "@" in t or "http" in t.lower() or "t.me" in t.lower():
        return False
    words = re.findall(r"[a-zа-яё]+", t.lower().replace("ё", "е"))
    return bool(words) and all(w in _ACK_WORDS for w in words)


def repost_request(text: str, repost_lot: bool = False) -> Optional[dict]:
    """Покупатель просит репост: прислал ссылку на пост (одну, или со словами «репост/перешлите»)."""
    m = _POST_LINK.search(text or "")
    if not m or m.group("name").lower() in _NOT_CHANNELS:
        return None
    rest = (text or "").replace(m.group(0), " ")
    if repost_lot or _REPOST_WORDS.search(text) or not re.search(r"[A-Za-zА-Яа-яЁё0-9]{3,}", rest):
        name, mid = m.group("name"), int(m.group("id"))
        return {"chat": "@" + name, "id": mid, "link": f"https://t.me/{name}/{mid}"}
    return None


def is_private_post_link(text: str) -> bool:
    t = (text or "").strip()
    return bool(_PRIVATE_LINK.search(t)) and len(t) <= 120


def time_request(text: str, now: Optional[float] = None) -> Optional[float]:
    """«Опубликуйте завтра в 18:00» → время (МСК). Только короткие сообщения-просьбы, не текст поста."""
    t = (text or "").strip().lower().replace("ё", "е")
    if not t or len(t) > 70 or "\n" in t or not _TIME_HINT.search(t):
        return None
    now = now or time.time()
    m = _TIME_IN.search(t)
    if m:
        n = int(m.group("n") or 1)                       # «через час» = через 1 час
        return now + n * (60 if m.group("u").startswith("мин") else 3600)
    m = _TIME_AT.search(t)
    if not m:
        return None
    # Это просьба, а не текст поста: есть «опубликуйте/поставьте/можно…» или кроме времени почти ничего нет
    verbs = re.search(r"опубл|выл|выкла|постав|размест|время|можно|пожалуйста|хочу|нужно|надо|давайте|сможете|перен", t)
    rest = re.sub(r"сегодня|завтра|послезавтра|утром|вечером|днем|около|примерно", " ", t.replace(m.group(0), " "))
    if not verbs and re.findall(r"[a-zа-я]{2,}|\d+%", rest):
        return None
    h, mi = int(m.group("h")), int(m.group("m") or 0)
    if h < 12 and re.search(r"вечер|дня\b|после обеда|pm", t):
        h += 12                          # «в 9 вечера» → 21:00
    if h > 23 or mi > 59 or (not m.group("m") and "час" not in m.group(0) and not m.group("day1")
                             and not m.group("day2") and not re.search(r"\bв\s*\d", t)):
        return None
    day = (m.group("day1") or m.group("day2") or "").lower()
    base = datetime.fromtimestamp(now, MSK)
    dt = base.replace(hour=h, minute=mi, second=0, microsecond=0)
    if day == "завтра":
        dt += timedelta(days=1)
    elif day == "послезавтра":
        dt += timedelta(days=2)
    elif not day and dt.timestamp() <= now:
        dt += timedelta(days=1)          # «в 10:00», а уже 15:00 — значит завтра
    if dt.timestamp() <= now:
        return None
    return dt.timestamp()


def split_buttons(text: str) -> Tuple[str, List[Tuple[str, str]]]:
    """Строки «Кнопка: Текст — ссылка» → кнопки под постом (и убираются из текста)."""
    buttons, lines = [], []
    for line in (text or "").split("\n"):
        m = _BUTTON_LINE.match(line)
        if m and len(buttons) < 5:
            url = m.group("url")
            buttons.append((m.group("text").strip()[:60], url if url.lower().startswith("http") else "https://" + url))
        else:
            lines.append(line)
    return "\n".join(lines).strip(), buttons


def _is_story(e: dict) -> bool:
    if (e.get("post") or {}).get("story_offer"):
        return False                         # покупатель согласился на обычный пост
    return (e.get("where") or "") == "в истории"


def _is_repost_lot(e: dict) -> bool:
    return bool(re.search(r"репост|repost|пересыл", e.get("lot") or "", re.I))


_YES_START = re.compile(r"^\s*(да|ага|угу|ок|окей|ok|okay|верно|все верно|всё верно|публикуй|публикуйте|опубликуйте|"
                        r"выкладывайте|размещайте|отлично|супер|идеально|хорошо|давай|давайте|подтверждаю|все ок|всё ок|"
                        r"годится|подходит|норм|нормально|класс)\b", re.I)
_EMOJI_YES = {"👍", "👌", "✅", "🔥", "💯", "🤝", "+", "++", "+1", "👍🏻", "👍🏼", "👍🏽", "👍🏾", "👍🏿"}
_CHANGE = re.compile(r"^\s*(нет\b|не так|не то|неправильно|исправ|поменя|измени|замени|переделай|переделайте|"
                     r"уберите|убери|удалите|удали|ошибк)", re.I)
_CHANGE_ANY = re.compile(r"\b(поменяй|поменяйте|измените|измени|исправьте|исправь|замените|замени|уберите|убери|"
                         r"переделайте|переделай|опечатк|ошибк)", re.I)


# «Вот текст:», «Текст поста:», «а для второго заказа вот пост —» — вступление, не часть поста
_INTRO = re.compile(r"^\s*(?:(?:[^\n]{0,30}?\s)?(?:вот|держите|ловите|лови)\s+(?:мой\s+|наш\s+)?(?:текст|пост)\w*"
                    r"(?:\s+(?:поста|рекламы|для\s+\S+(?:\s+заказа)?))?"
                    r"|(?:мой\s+)?(?:текст|пост)(?:\s+(?:поста|рекламы|для\s+\S+(?:\s+заказа)?))?)\s*[:\-—–]\s*", re.I)
_INTRO_ONLY = re.compile(r"^\s*(?:вот|держите|ловите|лови)(?:\s+(?:мой|наш))?(?:\s+(?:текст|пост)\w*)?"
                         r"(?:\s+(?:поста|рекламы))?\s*[:.!👇⬇️]*\s*$", re.I)
# «всё, отправляйте», «можно публиковать», «выкладывайте» — пост собран
_GO = re.compile(r"^\s*(?:(?:все|всё|это все|это всё|ну|ок|да)[\s,!.]*)*(?:отправля\w*|публику\w*|опубликуй\w*|"
                 r"выкладыва\w*|размеща\w*|запуска\w*|можно\s+(?:публиковать|выкладывать|размещать|отправлять))"
                 r"[\s!.)]*(?:пожалуйста|плиз|пж)?[\s!.)]*$", re.I)


def strip_intro(text: str) -> str:
    """Убирает вступление («Вот текст:») в начале сообщения. Целиком вступление → ''."""
    t = text or ""
    if _INTRO_ONLY.match(t):
        return ""
    m = _INTRO.match(t)
    if m and t[m.end():].strip():
        return t[m.end():].lstrip()
    if m and not t[m.end():].strip():
        return ""
    return t


def go_phrase(text: str) -> bool:
    t = (text or "").strip()
    return 0 < len(t) <= 50 and "\n" not in t and bool(_GO.match(t))


def soft_yes(text: str) -> bool:
    """«Да, всё верно, публикуйте!», «👍», «ок, спасибо» — согласие с предпросмотром."""
    t = (text or "").strip()
    if t in _EMOJI_YES or (t and len(t) <= 4 and not re.search(r"\w", t) and any(ch in t for ch in "👍👌✅🔥")):
        return True
    if not t or len(t) > 60 or "\n" in t or re.search(r"\bне\b|\bнет\b|но\s|только|исправ|поменя|измени|замени", t, re.I):
        return False
    return bool(_YES_START.search(t)) and len(re.findall(r"\w+", t)) <= 7


def change_request(text: str) -> bool:
    """«Нет, поменяйте ссылку», «исправьте опечатку» — просьба изменить, а не текст поста."""
    t = (text or "").strip()
    if not t or "\n" in t:
        return False
    return (len(t) <= 200 and bool(_CHANGE.search(t))) or (len(t) <= 120 and bool(_CHANGE_ANY.search(t)))


def _words(t: str) -> set:
    return {w for w in re.findall(r"[a-zа-яё0-9]{3,}", (t or "").lower())}


def is_revision(new: str, old: str) -> bool:
    """Новый текст — исправленная версия старого (а не дополнение к нему)."""
    a, b = _words(new), _words(old)
    if not a or not b:
        return False
    return len(a & b) / len(a | b) >= 0.45 or (len(new) >= 0.7 * len(old) and len(a & b) / len(a) >= 0.5)


def _is_question(text: str) -> bool:
    """Короткий вопрос («а когда выйдет пост?») — не часть рекламного текста."""
    t = (text or "").strip()
    return len(t) <= 80 and t.endswith("?") and "\n" not in t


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
_TYPO = re.compile(r"опечатк|ошибк\w* в (посте|тексте)|исправ\w*\s+(пост|текст|ошибк|опечат)|"
                   r"поправ\w*\s+(пост|текст)|измени\w*\s+(пост|текст)", re.I)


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
        if p is not None and st in IN_FLIGHT + (MANUAL,):
            res = await refunds.refund(oid, e.get("acc", 0), e.get("price"), "покупатель попросил отменить заказ "
                                       "до публикации", "cancel")
            if res in (refunds.DONE, refunds.QUEUED, refunds.ALREADY):
                await ad._send_to_buyer(e, "Хорошо, отменил заказ и " + ("вернул деньги" if res != refunds.QUEUED
                                        else "оформил возврат — деньги вернутся, как только FunPay его проведёт")
                                        + " 🙏 Если реклама снова понадобится — будем рады!", key=f"{oid}:cancel-msg")
                if res == refunds.QUEUED:          # возврат проведётся позже — публиковать нельзя (мы уже под _locks[oid])
                    cur = ad.get(oid)
                    pc = _post(cur) if cur else None
                    if pc is not None and pc.get("stage") in IN_FLIGHT + (MANUAL,):
                        pc.update(prev_stage=pc.get("stage"), stage=PAUSED, stage_ts=time.time())
                        _save_post(oid, pc)
                return True
        elif p is not None and st == PUBLISHED and not p.get("deleted") and ad_fsm._autonomy():
            from core import decisions
            decisions.log(oid, "cancel_after_publish", "покупатель просит отмену после публикации — объяснили")
            await ad._send_to_buyer(e, "Пост уже опубликован, услуга оказана 🙏 Если в посте что-то не так — "
                                       "напишите, что поправить. Возврат после публикации не предусмотрен.")
            return True
        if p is not None and st in IN_FLIGHT + (MANUAL,):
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
            _spawn(request_publish(oid))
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
        _spawn(request_publish(order_id, approved=prev != APPROVAL))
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
            ok, err = await delete_post(order_id)
            if ok:
                cur = ad.get(order_id)
                pc = _post(cur) if cur else p
                pc.update(stage=CANCELLED, stage_ts=time.time())
                _save_post(order_id, pc)
                return
            await _cleanup_retry(order_id, "delete", err)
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
                _spawn(request_publish(oid, approved=True))   # встанет в очередь на новое время и сообщит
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
            _spawn(request_publish(oid))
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
            _spawn(request_publish(oid))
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
            _spawn(request_publish(oid))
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


_ADD = re.compile(r"^\s*(?:и\s+)?(?:добав\w*|допиш\w*|ещ[её]\s+добав\w*)(?:\s+(?:в\s+пост|в\s+конец|ещ[её]|пожалуйста))*"
                  r"\s*[:\-—–]?\s*", re.I)


def unclear_in_confirm(text: str, current: str = "", p: Optional[dict] = None) -> bool:
    """Короткая фраза на предпросмотре, которая не «да», не правка и не новый текст поста:
    дописывать её в пост опасно — пусть уточнит (а продавец увидит сообщение)."""
    t = (text or "").strip()
    if not t or "\n" in t or len(t) > 40 or re.search(r"https?://|t\.me/|@\w", t):
        return False
    if p and (p.get("prefilled") or p.get("kind") == "repost" or p.get("replace_next")):
        return False                      # ждём новый текст поста — короткий тоже годится
    if _ADD.match(t) and t[_ADD.match(t).end():].strip():
        return False                      # «Добавьте: скидка 10%»
    return not (current and is_revision(t, current))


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
# Публикация
# ──────────────────────────────────────────────────────────────────────────────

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
        p.update(stage=PAUSED, prev_stage=p.get("stage"), stage_ts=now_ts, handoff="content")
        _save_post(order_id, p)
        res = await refunds.refund(order_id, e.get("acc", 0), e.get("price"),
                                   f"пост не прошёл проверку {n} раза: {v.reason}", "content")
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
    ok, ch_msg = await channel_status(force=True)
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
        pc["publish_intent"] = {"ts": time.time(), "last_mid": _channel_last_mid(), "text": text[:1000],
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
    link = link_for(ids[0])
    _remember_channel_mid(max(ids))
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
    from config.settings import config_manager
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


# ──────────────────────────────────────────────────────────────────────────────
# Управление опубликованным постом
# ──────────────────────────────────────────────────────────────────────────────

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


# ──────────────────────────────────────────────────────────────────────────────
# Планировщик: очередь, открепление, удаление, напоминания, повторы
# ──────────────────────────────────────────────────────────────────────────────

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
    _spawn(request_publish(e["order_id"]))


async def _t_publish_approved(e: dict, now: float) -> None:
    _spawn(request_publish(e["order_id"], approved=True))      # под замком заказа — без двойной публикации


async def _t_start_if_free(e: dict, now: float) -> None:
    """Заказ ждёт предыдущий в этом чате: тот уже не в работе — начинаем этот, иначе ждём дальше."""
    oid, chat = e["order_id"], e.get("chat_id")
    busy = [o for o in _orders_in_chat(chat) if o["order_id"] != oid and o.get("ts", 0) <= e.get("ts", 0)
            and _post(o).get("stage") in IN_FLIGHT + (PUBLISHING,) and _post(o).get("stage") != PENDING]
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
    await _do_publish(oid)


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
        ok, err = await delete_post(oid)
        if not ok:
            await _cleanup_retry(oid, "delete", err)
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
    await recover_publishing(e["order_id"], now)


async def _t_cleanup(e: dict, now: float) -> None:
    """Срок закрепа/поста вышел: открепляем/удаляем. Сбой — повтор с паузой до 72 ч (срок не стираем)."""
    oid, p = e["order_id"], _post(e)
    if (p.get("unpin_at") and p["unpin_at"] <= now and p.get("pinned")
            and p.get("unpin_retry_at", 0) <= now and not p.get("deleted")):
        ok, err = await set_pin(oid, False)
        if not ok:
            await _cleanup_retry(oid, "unpin", err)
        p = _post(ad.get(oid) or e)
    if (p.get("delete_at") and p["delete_at"] <= now and not p.get("deleted")
            and p.get("delete_retry_at", 0) <= now):
        ok, err = await delete_post(oid)
        if not ok:   # удалилось — видно в карточке; не удалилось — повторим сами
            await _cleanup_retry(oid, "delete", err)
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
