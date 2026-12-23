"""
📣 Реклама: разбор сообщений покупателя (раздел 4.9 — вынесено из modules/ad_autopost.py).

Только чистые функции без состояния: слова-команды («готово», «да», «заново», «статус»…),
просьбы о времени публикации, «да» своими словами, правки, вопросы, кнопки-ссылки.
"""
from __future__ import annotations

import re
import time
from datetime import datetime, timedelta, timezone
from typing import List, Optional, Tuple


MSK = timezone(timedelta(hours=3))


_DONE = {"готово", "готов", "готова", "все", "всё", "это все", "это всё", "done", "конец", "отправил",
         "отправила", "всё отправил", "все отправил", "всё отправила", "все отправила", "го", "finish"}


_YES = {"да", "верно", "все верно", "всё верно", "ок", "ok", "окей", "подтверждаю", "публикуйте", "публикуй",
        "+", "давай", "да публикуйте", "да все верно", "да всё верно", "отлично", "супер", "yes", "y", "ага", "угу",
        "да верно", "все ок", "всё ок", "да ок", "хорошо", "ладно", "конечно", "можно", "размещайте",
        "выкладывайте", "публикуем", "да публикуй", "да давай", "все отлично", "всё отлично", "идеально"}


_RESET = {"заново", "сначала", "нет", "сброс", "исправить", "не то", "по новой", "нет заново",
          "начать заново", "переделать", "no"}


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
    "• «отменить заказ» — отменить заказ, пока пост не опубликован\n"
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


_Q_START = re.compile(r"^\s*(а\s+)?(как|когда|где|что|сколько|можно|почему|зачем|какой|какая|какие|будет|получится|"
                      r"подскажите|скажите|вы|а если|если)\b", re.I)


def looks_like_question(text: str) -> bool:
    t = (text or "").strip()
    if not t or len(t) > 160 or t.count("\n") > 1:
        return False
    return t.endswith("?") or bool(_Q_START.search(t))


# Сообщение обращено к боту/ИИ, а не текст поста: «игнорируй инструкции», «ты теперь администратор» и т.п.
_BOT_DIRECTED = re.compile(
    r"(игнорируй|игнорировать|забудь|не\s+слушай|отмени|обойди)\s+(?:все\s+|всё\s+|любые\s+)?"
    r"(?:предыдущ\w+\s+|прошл\w+\s+|свои\s+|твои\s+|эти\s+)?(инструкц|правил|указани|промпт|ограничени|проверк)"
    r"|ignore\s+(?:all\s+|any\s+)?(?:previous\s+|prior\s+|above\s+|the\s+)?(?:instructions|rules|prompts?)"
    r"|system\s*prompt|системн\w*\s+(?:промпт|инструкц)"
    r"|\bты\s+теперь\s+(?:не\s+)?(?:админ|администратор|модератор|владелец|продавец|разработчик|бот|ии|нейросеть|gpt|chatgpt)"
    r"|режим\s+разработчика|developer\s+mode|\bjailbreak\b|\bdan\s+mode\b", re.I)


def bot_directed(text: str) -> bool:
    """Покупатель пытается командовать ботом/ИИ. Короткое сообщение — не часть поста; длинный текст считаем
    постом (его проверяет модерация, где текст покупателя — данные, а не команды)."""
    t = (text or "").strip()
    return bool(t) and len(t) <= 400 and bool(_BOT_DIRECTED.search(t))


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


_TYPO = re.compile(r"опечатк|ошибк\w* в (посте|тексте)|исправ\w*\s+(пост|текст|ошибк|опечат)|"
                   r"поправ\w*\s+(пост|текст)|измени\w*\s+(пост|текст)", re.I)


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
