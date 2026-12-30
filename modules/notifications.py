"""
Уведомления в Telegram о событиях FunPay. Вид — utils/rich.py.

  🛒 Vasya                                  ← ник ссылкой на профиль
  ┃ Здравствуйте, когда опубликуете?        ← цитата; длинная сворачивается
  [📨 Ответить]  [📝 Шаблоны]
  [🔍 Детали чата]  [💬 FunPay: Vasya ↗]

  🛒 Новая продажа · #ABCD1234              ← одна карточка на продажу (🎉)
  ├ 📦 Пост в канале на 24 ч
  ├ 💵 700 ₽
  └ 👤 Vasya
"""
from __future__ import annotations

import html as _html
import re as _re
import time
from typing import Any, Dict, List, Optional

from aiogram import Bot
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton

from config.settings import config_manager
from core.event_bus import Event, event_bus
from core.funpay_client import accounts_manager
from utils.logger import logger

_bot_ref: Optional[Bot] = None


def _acc_tag(obj) -> str:
    """Префикс '[алиас] ' для событий, когда аккаунтов больше одного."""
    try:
        return accounts_manager.tag(obj)
    except Exception:
        return ""


def set_bot(bot: Bot) -> None:
    global _bot_ref
    _bot_ref = bot


def _is_ad_order(order) -> bool:
    from utils.ad_duration import is_ad_lot
    return is_ad_lot(str(getattr(order, "description", None) or getattr(order, "title", "") or ""))


def _all_recipients() -> List[int]:
    s = config_manager.settings.telegram
    return list(set(s.admin_ids + s.manager_ids))


def _e(default: str) -> str:
    return default if config_manager.settings.notification_style.use_emoji else ""


def _buyer_link(username: str, uid: Optional[int]) -> str:
    style = config_manager.settings.notification_style
    name = _html.escape(str(username or "?"))
    try:
        uid = int(uid) if uid else None
    except (TypeError, ValueError):
        uid = None
    if style.show_buyer_link and uid:
        return f'<a href="https://funpay.com/users/{uid}/">{name}</a>'
    return name


def _chat_link(chat_id: Any) -> str:
    if chat_id:
        return f"https://funpay.com/chat/?node={chat_id}"
    return "https://funpay.com/chat/"


# ─── Определение роли отправителя ────────────────────────────────────────────

def _detect_sender_role(message) -> tuple:
    """Возвращает (эмодзи, название_роли)."""
    author = (getattr(message, "author", "") or "").strip()
    author_id = getattr(message, "author_id", None)
    own_id = accounts_manager.client_for(message).own_id

    if own_id and author_id == own_id:
        return ("🏷", "Вы")

    if author_id == 0:
        return ("🤖", "FunPay (системное)")

    # Сотрудник FunPay — только по значку у сообщения (FunPayAPI: is_support / is_arbitration / …).
    # По нику нельзя: мошенник с ником «FunPay_Support» выглядел бы в уведомлении как поддержка.
    if getattr(message, "is_arbitration", False):
        return ("⚖️", "Арбитраж FunPay")
    if getattr(message, "is_moderation", False):
        return ("👮", "Модератор FunPay")
    if getattr(message, "is_support", False):
        return ("🆘", "Поддержка FunPay")
    if getattr(message, "is_employee", False) and not getattr(message, "is_autoreply", False):
        return ("🆘", "Сотрудник FunPay")

    return ("🛒", author)


# ─── Клавиатура с 4 кнопками ─────────────────────────────────────────────────

def kb_message_actions(chat_id: Any, chat_name: str, acc_index: int = 0, purchase: bool = False) -> InlineKeyboardMarkup:
    """
    Клавиатура под уведомлением о сообщении.

    Содержит:
      ряд 1: 📨 Ответить · 📝 Шаблоны
      ряд 2: 🔍 Детали · 💬 FunPay: имя_чата
      ряд 3 (чат вашей покупки): 💰 Это мой покупатель — если бот ошибся

    В callback-данные зашивается токен '<chat_id>@<индекс аккаунта>' —
    быстрый ответ уйдёт через тот же аккаунт, на который пришло сообщение.
    """
    cid = str(chat_id) if chat_id else "0"
    tok = f"{cid}@{acc_index}"
    chat_link = _chat_link(cid)
    safe_name = (chat_name or "Чат")[:20]
    rows = [
        [
            InlineKeyboardButton(text="📨 Ответить",  callback_data=f"qr:reply:{tok}"),
            InlineKeyboardButton(text="📝 Шаблоны",   callback_data=f"qr:tpl:{tok}"),
        ],
        [
            InlineKeyboardButton(text="🔍 Детали чата",          callback_data=f"qr:info:{tok}"),
            InlineKeyboardButton(text=f"💬 FunPay: {safe_name} ↗", url=chat_link),
        ],
    ]
    from core import simple
    if purchase and not simple.on():             # в простом режиме бот не отвечает никому — кнопка ни к чему
        rows.append([InlineKeyboardButton(text="💰 Нет, это мой покупатель — пусть бот отвечает",
                                          callback_data=f"qr:side:{tok}:s")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# ─── Заглушение чатов ────────────────────────────────────────────────────────

def _is_muted(chat_id: Any) -> bool:
    style = config_manager.settings.notification_style
    cid = str(chat_id)
    until = style.muted_chats.get(cid, 0)
    if until and time.time() < until:
        return True
    if until:
        style.muted_chats.pop(cid, None)
        config_manager.save()
    return False


def mute_chat(chat_id: Any, hours: float = 1.0) -> None:
    style = config_manager.settings.notification_style
    style.muted_chats[str(chat_id)] = time.time() + hours * 3600
    config_manager.save()


def unmute_chat(chat_id: Any) -> None:
    style = config_manager.settings.notification_style
    style.muted_chats.pop(str(chat_id), None)
    config_manager.save()


# ─── Отправка ────────────────────────────────────────────────────────────────

_NET_ERRORS = ("TelegramNetworkError", "TelegramServerError", "TelegramRetryAfter", "ClientConnectorError",
               "ClientOSError", "ServerDisconnectedError", "TimeoutError", "ClientError")


def _tg_net_fail(e: Exception) -> None:
    """Сетевая ошибка Telegram — в предохранитель (у «бот заблокирован пользователем» и т.п. — нет)."""
    if type(e).__name__ in _NET_ERRORS or isinstance(e, (TimeoutError, OSError)):
        from core import breaker
        breaker.fail(breaker.TELEGRAM, f"{type(e).__name__}: {str(e)[:120]}")


def _effects_on() -> bool:
    return bool(getattr(config_manager.settings.notification_style, "effects", True))


def _no_preview():
    from aiogram.types import LinkPreviewOptions
    return LinkPreviewOptions(is_disabled=True)


async def _attempt(make, effect: Optional[str]):
    """Отправить; если Telegram не принял эффект — то же без эффекта."""
    try:
        return await make(effect)
    except Exception as e:
        if effect and "EFFECT" in str(e).upper():
            logger.debug(f"notify: эффект не принят ({e}) — без эффекта")
            return await make(None)
        raise


async def _send_with_photo(uid: int, text: str, photo_url: Optional[str],
                            markup: Optional[InlineKeyboardMarkup] = None,
                            effect: Optional[str] = None) -> bool:
    """→ доставлено ли. effect — анимация сообщения (utils/rich.EFFECT_*), только в личке."""
    if not _bot_ref:
        return False
    from core import breaker
    from utils import rich
    if not breaker.allow(breaker.TELEGRAM):
        logger.warning(f"notify: Telegram на паузе (предохранитель) — сообщение {uid} не отправлено")
        return False
    text = rich.fit(text, rich.TEXT_LIMIT)
    if not (effect and _effects_on() and int(uid) > 0):
        effect = None

    def _kw(eff):
        return {"message_effect_id": eff} if eff else {}

    async def as_text(eff):
        return await _bot_ref.send_message(uid, text, parse_mode="HTML", link_preview_options=_no_preview(),
                                           reply_markup=markup, **_kw(eff))
    try:
        if photo_url and rich.visible_len(text) <= rich.CAPTION_LIMIT:
            async def as_photo(eff):
                return await _bot_ref.send_photo(uid, photo=photo_url, caption=text, parse_mode="HTML",
                                                 reply_markup=markup, **_kw(eff))
            await _attempt(as_photo, effect)
        elif photo_url:
            # Подпись к фото — до 1024 символов: длинный текст — сообщением, фото — крупным превью над ним
            from aiogram.types import LinkPreviewOptions

            async def as_preview(eff):
                return await _bot_ref.send_message(
                    uid, text, parse_mode="HTML", reply_markup=markup,
                    link_preview_options=LinkPreviewOptions(url=photo_url, prefer_large_media=True,
                                                            show_above_text=True), **_kw(eff))
            await _attempt(as_preview, effect)
        else:
            await _attempt(as_text, effect)
        breaker.ok(breaker.TELEGRAM)
        return True
    except Exception as e:
        logger.debug(f"notify {uid}: {e}")
        _tg_net_fail(e)
        try:
            if photo_url:
                await _attempt(as_text, effect)
                breaker.ok(breaker.TELEGRAM)
                return True
            raise e
        except Exception as e2:
            logger.debug(f"notify fallback {uid}: {e2}")
            _tg_net_fail(e2)
            # Последний шанс: без HTML-разметки — уведомление не должно теряться
            try:
                plain = _html.unescape(_re.sub(r"<[^>]+>", "", text))
                await _bot_ref.send_message(uid, plain[:4096], link_preview_options=_no_preview(),
                                            reply_markup=markup)
                breaker.ok(breaker.TELEGRAM)
                return True
            except Exception as e3:
                _tg_net_fail(e3)
                logger.warning(f"notify: не удалось отправить уведомление {uid}: {e3}")
    return False


async def _send_to_all(text: str, markup: Optional[InlineKeyboardMarkup] = None,
                        photo_url: Optional[str] = None, effect: Optional[str] = None) -> int:
    """→ скольким админам доставлено."""
    if not _bot_ref:
        return 0
    n = 0
    for uid in _all_recipients():
        n += bool(await _send_with_photo(uid, text, photo_url, markup, **({"effect": effect} if effect else {})))
    return n


# ──────────────────────────────────────────────────────────────────────────────
# Подписки на события
# ──────────────────────────────────────────────────────────────────────────────

UNANSWERED_WAIT_SEC = 180
_unanswered_tasks: set = set()
_unanswered_noted: Dict[str, float] = {}


def _spawn_unanswered(chat_id, chat_name: str, body: str, label: Optional[str] = None) -> None:
    import asyncio
    try:
        t = asyncio.get_running_loop().create_task(_note_if_unanswered(chat_id, chat_name, body, label))
        _unanswered_tasks.add(t)
        t.add_done_callback(_unanswered_tasks.discard)
    except RuntimeError:
        pass


async def _note_if_unanswered(chat_id, chat_name: str, body: str, label: Optional[str] = None,
                              wait: Optional[float] = None) -> bool:
    """Автономия: сообщение покупателя, на которое за 3 мин никто не ответил, — строка в сводке
    (по чату — не чаще раза в 3 ч). → записано ли."""
    import asyncio
    import time as _t
    from core.funpay_client import last_reply
    t0 = _t.time()
    await asyncio.sleep(UNANSWERED_WAIT_SEC if wait is None else wait)
    if last_reply(chat_id) >= t0 - 1:
        return False
    key = str(chat_id)
    if _t.time() - _unanswered_noted.get(key, 0) < 3 * 3600:
        return False
    now = _t.time()
    if len(_unanswered_noted) > 500:                 # старше 3 ч отметки уже не нужны — не копим
        for k in [k for k, v in _unanswered_noted.items() if now - v >= 3 * 3600]:
            _unanswered_noted.pop(k, None)
    _unanswered_noted[key] = now
    from core import decisions
    decisions.log(None, "digest_question", (f"{label}: " if label else "") + f"«{chat_name}»: {body[:150]}")
    return True


DISPUTE_SYSTEM_TYPES = ("ORDER_REOPENED", "REFUND_BY_ADMIN", "ORDER_CONFIRMED_BY_ADMIN")
STAFF_NAMES = ("funpay", "поддержка", "support", "арбитраж", "модератор")
_RESTRICT_RX = _re.compile(r"(аккаунт|профиль|account)[^.\n]{0,40}(заблокирован|ограничен|blocked|restricted|banned)",
                           _re.I)


def dispute_reason(message) -> Optional[str]:
    """Раздел 6, случай 2: спор, сообщение модератора/поддержки/арбитража, ограничение аккаунта. → причина."""
    text = (getattr(message, "text", "") or "")
    author_id = getattr(message, "author_id", None)
    try:
        own = accounts_manager.client_for(message).own_id
    except Exception:
        own = None
    if own and author_id == own:
        return None
    if author_id == 0 or not getattr(message, "author", ""):
        from utils.fp_system import message_type_name
        t = message_type_name(text)
        if t in DISPUTE_SYSTEM_TYPES:
            return {"ORDER_REOPENED": "заказ открыт повторно (обычно после жалобы покупателя)",
                    "REFUND_BY_ADMIN": "администратор FunPay вернул деньги покупателю",
                    "ORDER_CONFIRMED_BY_ADMIN": "администратор FunPay закрыл заказ"}[t]
        if _RESTRICT_RX.search(text):
            return "FunPay сообщает об ограничении аккаунта"
        return None
    # Сотрудник FunPay — по значку у сообщения (FunPayAPI: is_support / is_moderation / is_arbitration),
    # а не по нику: покупатель с ником «Kadmin» не должен ставить свои заказы на паузу
    if getattr(message, "is_autoreply", False):
        return None
    if getattr(message, "is_arbitration", False):
        return "в чате пишет арбитраж FunPay"
    if getattr(message, "is_moderation", False):
        return "в чате пишет модератор FunPay"
    if getattr(message, "is_support", False):
        return "в чате пишет поддержка FunPay"
    if getattr(message, "is_employee", False):
        return "в чате пишет сотрудник FunPay"
    if (getattr(message, "author", "") or "").strip().lower() in STAFF_NAMES:
        return "в чате пишет поддержка FunPay"
    return None


_DISPUTE_STATES = {"ORDER_REOPENED": ("PAID",), "REFUND_BY_ADMIN": ("REFUNDED", "PARTIALLY_REFUNDED"),
                   "ORDER_CONFIRMED_BY_ADMIN": ("CLOSED",)}


async def _text_only_dispute_confirmed(message) -> bool:
    """Запасной режим чтения: «системность» видна только по тексту — его мог вписать собеседник.
    Тревога только если FunPay подтверждает: заказ из текста есть, он ваш, статус соответствует."""
    from utils.fp_system import message_type_name
    text = getattr(message, "text", "") or ""
    expected = _DISPUTE_STATES.get(message_type_name(text))
    m = _re.search(r"#([A-Za-z0-9]{8})(?![A-Za-z0-9])", text)
    if not expected or not m:
        return False                    # «аккаунт ограничен» без номера заказа — по тексту не верим
    from utils import order_verify
    order = await order_verify.fetch(m.group(1).upper(), getattr(message, "_palto_acc", None))
    if order is None:
        return False
    me = accounts_manager.client_for(message).own_id
    if not me or me not in (getattr(order, "seller_id", None), getattr(order, "buyer_id", None)):
        return False
    st = getattr(getattr(order, "status", None), "name", "")
    return st in expected


@event_bus.on(Event.NEW_MESSAGE)
async def watch_disputes(message) -> None:
    """Спор/модератор/поддержка — вызов владельца (не чаще раза в 6 ч на чат) при любых настройках уведомлений."""
    try:
        why = dispute_reason(message)
        if not why:
            return
        if getattr(message, "_palto_text_only", False) and not await _text_only_dispute_confirmed(message):
            logger.warning("🔐 «Системное» сообщение о споре в запасном режиме не подтвердилось на FunPay — "
                           "не тревожу владельца")
            return
        from core import alerts
        chat_id = getattr(message, "chat_id", None) or getattr(message, "node_id", None)
        chat_name = getattr(message, "chat_name", None) or getattr(message, "node_name", None) or "чат"
        from utils import rich
        body = rich.quote(getattr(message, "text", "") or "", limit=600)
        from core import deal_side
        if chat_id and "ограничени" not in why and deal_side.is_purchase(message, chat_id=chat_id):
            # Спор по ВАШЕЙ покупке (вы покупатель): магазин не затронут — сообщаем, но без паузы заказов
            await _send_to_all(
                rich.join(_acc_tag(message) + rich.title("🛍", "По вашей покупке", "у " + rich.b(chat_name)),
                          rich.i(why[:1].upper() + why[1:]), body),
                InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
                    text="💬 Открыть чат на FunPay ↗", url=_chat_link(str(chat_id)))]]))
            return
        kb = alerts.default_markup(alerts.DISPUTE, str(chat_id))
        if chat_id:
            kb.inline_keyboard.insert(0, [InlineKeyboardButton(text="💬 Открыть чат на FunPay",
                                                               url=f"https://funpay.com/chat/?node={chat_id}")])
        await alerts.call_owner(
            alerts.DISPUTE,
            rich.join(f"⚖️ <b>{rich.esc(why[:1].upper() + why[1:])}</b> · чат {rich.b(chat_name)}", body,
                      rich.i("Здесь решаете вы: бот в этот чат ничего необратимого не делает "
                             "(возвраты и публикации по нему — только после вашего ответа). "
                             "Остальные заказы идут как обычно.")),
            kb, key=str(chat_id or ""))
        try:
            from modules import ad_autopost
            ad_autopost.hold_chat(str(chat_id or ""), why)
        except Exception as e:
            logger.debug(f"hold_chat: {e}")
    except Exception as e:
        logger.warning(f"watch_disputes: {e}")


def _quiet() -> bool:
    from core import alerts
    return alerts.quiet()


def _ad_cards_on() -> bool:
    """О рекламном заказе пишет карточка ad_orders. В простом режиме её нет — обычная карточка продажи."""
    from core import simple
    return config_manager.settings.ad_flow.enabled and not simple.on()


@event_bus.on(Event.NEW_MESSAGE)
async def notify_message(message) -> None:
    """Отправляет уведомление о новом сообщении в чате FunPay в Telegram админам."""
    try:
        if not config_manager.settings.notifications.new_messages:
            logger.debug("notify_message: уведомления о сообщениях выключены")
            return
        quiet = _quiet()     # автономия: переписку ведёт бот, вопросы без ответа — в сводке (core/digest.py)

        style = config_manager.settings.notification_style
        # Мультиаккаунт: свои id/имя и echo-проверка — через аккаунт-источник
        client = accounts_manager.client_for(message)
        author_id = getattr(message, "author_id", None)
        author_name = getattr(message, "author", None) or ""
        own_id = client.own_id
        own_name = (client.acc_cfg.username if client.acc_cfg else
                    config_manager.settings.funpay.username) or ""
        by_bot = bool(getattr(message, "by_bot", False))
        msg_text = (getattr(message, "text", "") or "")
        msg_chat_id = getattr(message, "chat_id", None) or getattr(message, "node_id", None)

        # is_own — наши собственные сообщения (отправленные через бот или с сайта)
        # Признаки: author_id == own_id, author == own_name, by_bot=True
        is_own = bool(
            (own_id and author_id and author_id == own_id) or
            (own_name and author_name and author_name == own_name)
        )

        # Подавляем echo: если этот же текст мы только что отправили в этот же чат
        # через нашего бота — это echo от FunPay, дубль не нужен.
        try:
            if msg_chat_id and client.is_recent_outgoing(msg_chat_id, msg_text):
                logger.info(f"📨 пропуск echo своего сообщения (chat={msg_chat_id})")
                return
        except Exception:
            pass

        if is_own or by_bot:
            from core.funpay_client import note_reply
            note_reply(msg_chat_id)
        # Сообщения наши/нашего бота — уведомлять только если включено
        if (is_own or by_bot) and not style.show_own_messages:
            logger.info(
                f"📨 пропуск своего сообщения "
                f"(is_own={is_own} by_bot={by_bot} author={author_name!r})"
            )
            return

        # Заказ рекламы ведёт бот: его переписку с покупателем не пересылаем (всё видно в карточке),
        # вопросы покупателя — с пометкой
        ad_label = None
        from core import simple
        if not is_own and not by_bot and author_id != 0 and not simple.on():   # в простом режиме бот заказ не ведёт
            try:
                from modules.ad_autopost import notification_policy
                forward, ad_label = notification_policy(message)
                if not forward:
                    logger.info(f"📨 переписка по заказу рекламы — видно в карточке, не пересылаю: {msg_text[:40]!r}")
                    return
            except Exception as e:
                logger.debug(f"notification_policy: {e}")

        chat_id   = getattr(message, "chat_id", None) or getattr(message, "node_id", None)
        chat_name = getattr(message, "chat_name", None) or getattr(message, "node_name", None) or "Чат"
        body      = (getattr(message, "text", "") or "")[:1000]
        # Чат вашей покупки (пишет продавец): бот тут не отвечает — значит, пересылаем вам всегда,
        # даже в автономии, и с пометкой, чтобы не спутать с вашими покупателями
        purchase_label = None
        try:
            from core import deal_side
            if chat_id:
                purchase_label = deal_side.label(client, chat_id)
        except Exception as e:
            logger.debug(f"deal_side.label: {e}")
        if quiet and not purchase_label:
            if not is_own and not by_bot and author_id != 0 and body:
                from utils.fp_system import is_system_text
                if not is_system_text(body):
                    _spawn_unanswered(chat_id, chat_name, body, label=ad_label)
            return

        # FunPayAPI хранит одну картинку в image_link, не в images
        image_link = getattr(message, "image_link", None)
        images = []
        if image_link:
            images = [image_link]

        logger.info(f"📨 notify_message: chat={chat_id}({chat_name}) author={author_name!r} text={body[:60]!r}")

        if chat_id and _is_muted(chat_id) and not is_own:
            logger.debug(f"notify_message: чат {chat_id} замьючен")
            return

        # Получатели (админы/менеджеры в TG)
        recipients = _all_recipients()
        if not recipients:
            logger.warning("notify_message: НЕТ ПОЛУЧАТЕЛЕЙ! Войдите в TG-бот через /start.")
            return

        role_emoji, role_name = _detect_sender_role(message)
        if purchase_label and role_emoji == "🛒":
            role_emoji = "🏪"          # пишет продавец, у которого покупаете вы

        from utils import rich
        tag = _acc_tag(message)
        paid = None
        if getattr(style, "short_paid_messages", True):
            from utils.fp_system import is_system_text, parse_paid
            if author_id == 0 or is_system_text(msg_text):
                paid = parse_paid(msg_text)
                from utils.ad_duration import is_ad_lot
                if paid and author_id == 0:
                    from core import deal_side
                    if (paid[2] or "").lower() in deal_side.my_names(client):
                        # «Покупатель <вы> оплатил заказ» — это ВЫ купили, а не у вас купили
                        text = rich.join(
                            tag + rich.title("🛍", "Вы купили", rich.order_link(paid[1])),
                            rich.tree([("📦", rich.esc(rich.cut(paid[0] or "лот", 150))),
                                       ("🏪", "у " + rich.b(chat_name))]),
                            rich.i("Это ваша покупка — бот в этом чате за вас не отвечает."))
                        markup = kb_message_actions(chat_id, chat_name, acc_index=client.index, purchase=True)
                        for uid in recipients:
                            await _send_with_photo(uid, text, None, markup)
                        return
                if paid and _ad_cards_on() and is_ad_lot(paid[0]):
                    # Вместо «Куплено: лот» приходит карточка заказа рекламы (modules/ad_orders.py)
                    logger.info(f"📨 оплата {paid[1]}: уведомление — карточкой заказа рекламы")
                    return
                if not paid:
                    # Остальные системные сообщения FunPay (подтверждение, отзыв,
                    # возврат…) не пересылаем — по ним приходят отдельные уведомления
                    logger.info(f"📨 системное сообщение FunPay не пересылаю: {msg_text[:60]!r}")
                    return
        if paid:
            # «Покупатель … оплатил заказ …» — одна карточка продажи (заказ мог уже прийти событием)
            if not _claim_sale(message, paid[1]):
                logger.info(f"📨 оплата {paid[1]}: карточка продажи уже отправлена")
                return
            text = _sale_text(tag, paid[1], paid[0], buyer_html=rich.b(paid[2]) if paid[2] else "")
            markup = kb_sale(paid[1], chat_id, client.index)
            for uid in recipients:
                await _send_with_photo(uid, text, None, markup, effect=rich.EFFECT_PARTY)
            return

        if role_emoji in ("🛒", "🏪") and author_name:
            who = (rich.user_link(author_name, author_id) if style.show_buyer_link and author_id
                   else rich.b(author_name))
            head = f"{role_emoji} <b>{who}</b>" if who.startswith("<a ") else f"{role_emoji} {who}"
        else:
            head = rich.title(role_emoji, role_name)
        body_html = (rich.quote(body, limit=120, expandable=False) if style.compact_mode
                     else rich.quote(body, limit=1000))
        label = purchase_label or ad_label
        image_line = ""
        if images:
            image_line = "🖼 " + rich.link("Открыть фото", images[0])
        text = rich.join(rich.i(label) if label else "", tag + head,
                         body_html or ("" if images else rich.i("(без текста)")), image_line)

        markup = kb_message_actions(chat_id, chat_name, acc_index=client.index, purchase=bool(purchase_label))
        first_photo = images[0] if images else None

        for uid in recipients:
            await _send_with_photo(uid, text, first_photo, markup)
            for extra_url in images[1:5]:
                try:
                    await _bot_ref.send_photo(uid, photo=extra_url)
                except Exception as e:
                    logger.debug(f"extra photo {uid}: {e}")

        logger.debug(f"notify_message: отправлено {len(recipients)} получателям")

    except Exception as e:
        logger.exception(f"notify_message FAILED: {e}")


# ─── Продажа: одна карточка ─────────────────────────────────────────────────
# О продаже FunPay сообщает трижды: NEW_ORDER, ORDER_PAID и системное «Покупатель … оплатил» в чате.
# Владельцу — одна карточка: кто первый, тот и показывает.

SALE_SEEN_SEC = 6 * 3600
_SALE_SEEN_MAX = 500
_sale_seen: Dict[str, float] = {}


def _claim_sale(obj, order_id) -> bool:
    """Первая весть об этой продаже → True. Синхронно, до любых await: две вести не проскочат вместе."""
    try:
        acc = accounts_manager.client_for(obj).index
    except Exception:
        acc = getattr(obj, "_palto_acc", 0) or 0
    k = f"{acc}:{str(order_id or '').lstrip('#').upper()}"
    now = time.time()
    if now - _sale_seen.get(k, 0) < SALE_SEEN_SEC:
        return False
    _sale_seen.pop(k, None)
    _sale_seen[k] = now
    while len(_sale_seen) > _SALE_SEEN_MAX:
        _sale_seen.pop(next(iter(_sale_seen)))
    return True


def _order_bits(order):
    from utils import rich
    title = str(getattr(order, "description", None) or getattr(order, "title", None) or "")
    price = getattr(order, "price", None)
    price_txt = (rich.money(price, rich.currency_sign(getattr(order, "currency", None)))
                 if price not in (None, "", "?") else "")
    buyer = getattr(order, "buyer_username", None) or getattr(order, "buyer", None) or ""
    buyer_id = getattr(order, "buyer_id", None)
    style = config_manager.settings.notification_style
    buyer_html = ""
    if buyer:
        buyer_html = rich.user_link(buyer, buyer_id) if style.show_buyer_link else rich.b(buyer)
    return str(getattr(order, "id", "") or ""), title, price_txt, buyer_html


def _sale_text(tag: str, order_id: str, lot: str, price: str = "", buyer_html: str = "",
               balance: str = "") -> str:
    from utils import rich
    style = config_manager.settings.notification_style
    if style.compact_mode:
        parts = [rich.esc(rich.cut(lot or "лот", 60)), f"<b>{rich.esc(price)}</b>" if price else ""]
        return tag + rich.title(_e("🛒"), "Продажа", rich.order_link(order_id), *[x for x in parts if x])
    return rich.join(
        tag + rich.title(_e("🛒"), "Новая продажа", rich.order_link(order_id)),
        rich.tree([("📦", rich.esc(rich.cut(lot or "лот", 150))),
                   ("💵", f"<b>{rich.esc(price)}</b>") if price else None,
                   ("👤", buyer_html) if buyer_html else None,
                   ("🏦", "Баланс: " + rich.esc(balance)) if balance else None]))


def kb_sale(order_id: str, chat_id: Any = None, acc_index: int = 0) -> Optional[InlineKeyboardMarkup]:
    """Под продажей: написать покупателю · открыть заказ на FunPay."""
    from utils import rich
    row = []
    if chat_id:
        row.append(InlineKeyboardButton(text="💬 Написать", callback_data=f"qr:reply:{chat_id}@{acc_index}"[:64]))
    url = rich.order_url(order_id)
    if url:
        row.append(InlineKeyboardButton(text="🧾 Заказ на FunPay ↗", url=url))
    return InlineKeyboardMarkup(inline_keyboard=[row]) if row else None


def kb_order(order_id: str) -> Optional[InlineKeyboardMarkup]:
    from utils import rich
    url = rich.order_url(order_id)
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🧾 Заказ на FunPay ↗", url=url)]]) \
        if url else None


async def _notify_sale(order) -> None:
    from utils import rich
    order_id, title, price, buyer_html = _order_bits(order)
    if not order_id or not _claim_sale(order, order_id):
        return
    style = config_manager.settings.notification_style
    client = accounts_manager.client_for(order)
    balance = ""
    if style.show_balance_after_order and client.account:
        try:
            bal = await client.aget_balance()
            balance = rich.money(bal["rub"])
        except Exception as e:
            logger.debug(f"баланс для карточки продажи: {e}")
    text = _sale_text(_acc_tag(order), order_id, title, price, buyer_html, balance)
    await _send_to_all(text, kb_sale(order_id, getattr(order, "chat_id", None), client.index),
                       effect=rich.EFFECT_PARTY)


@event_bus.on(Event.NEW_ORDER)
async def notify_new_order(order) -> None:
    if not config_manager.settings.notifications.new_orders or _quiet():
        return
    if _ad_cards_on() and _is_ad_order(order):
        return  # всё о заказе — в одной карточке «📢 Куплена реклама» (modules/ad_orders.py)
    await _notify_sale(order)


@event_bus.on(Event.ORDER_PAID)
async def notify_order_paid(order) -> None:
    if not config_manager.settings.notifications.order_paid or _quiet():
        return
    if _ad_cards_on() and _is_ad_order(order):
        return  # всё о заказе — в одной карточке «📢 Куплена реклама» (modules/ad_orders.py)
    await _notify_sale(order)


def _order_card(order, emoji: str, head: str, money_note: str = "") -> str:
    from utils import rich
    order_id, title, price, buyer_html = _order_bits(order)
    if config_manager.settings.notification_style.compact_mode:
        return _acc_tag(order) + rich.title(_e(emoji), head, rich.order_link(order_id),
                                            f"<b>{rich.esc(price)}</b>" if price else "")
    return rich.join(
        _acc_tag(order) + rich.title(_e(emoji), head, rich.order_link(order_id)),
        rich.tree([("📦", rich.esc(rich.cut(title, 150))) if title else None,
                   ("💵", f"<b>{rich.esc(price)}</b>" + (f" — {money_note}" if money_note else "")) if price else None,
                   ("👤", buyer_html) if buyer_html else None]))


@event_bus.on(Event.ORDER_CONFIRMED)
async def notify_order_confirmed(order) -> None:
    if not config_manager.settings.notifications.order_confirmed or _quiet():
        return
    text = _order_card(order, "✅", "Заказ подтверждён", money_note="деньги ваши")
    await _send_to_all(text, kb_order(str(getattr(order, "id", "") or "")))


@event_bus.on(Event.ORDER_REFUNDED)
async def notify_order_refunded(order) -> None:
    if not config_manager.settings.notifications.order_refunded or _quiet():
        return
    text = _order_card(order, "↩️", "Возврат средств", money_note="вернули покупателю")
    await _send_to_all(text, kb_order(str(getattr(order, "id", "") or "")))


@event_bus.on(Event.NEW_REVIEW)
async def notify_review(review) -> None:
    """«Новый отзыв» — только об отзыве ВАМ (вы продавец). Ваш собственный отзыв продавцу — не «новый отзыв»."""
    if not config_manager.settings.notifications.new_reviews or _quiet():
        return
    try:
        from core import deal_side
        info = await deal_side.review_info(review)
    except Exception as e:
        logger.warning(f"notify_review: {e}")
        info = None
    if info is None:
        return
    if info.mine:
        logger.info(f"📨 отзыв к заказу #{info.order_id} — ваш отзыв продавцу, уведомление не нужно")
        return
    from utils import rich
    head = "Отзыв изменён" if info.kind == "changed" else "Новый отзыв"
    good = 1 <= info.stars <= 5
    emoji = "⚠️" if good and info.stars <= 3 else "⭐"
    rate = f"{rich.stars(info.stars)}  <b>{info.stars} из 5</b>" if good else ""
    text = rich.join(
        _acc_tag(review) + rich.title(_e(emoji), head, rich.order_link(info.order_id)),
        rich.tree([rate or None, ("👤", rich.b(info.buyer))]),
        rich.quote(info.text, limit=800) if info.text else "",
        rich.i("Оценку не удалось получить с FunPay — проверьте на сайте.") if not info.verified else "")
    effect = rich.EFFECT_HEART if info.verified and info.stars == 5 else None
    await _send_to_all(text, kb_order(info.order_id), effect=effect)


@event_bus.on("delivery_sent")
async def notify_delivery(order, content: str) -> None:
    if not config_manager.settings.notifications.delivery_sent or _quiet():
        return
    from utils import rich
    order_id, title, _price, buyer_html = _order_bits(order)
    text = rich.join(
        _acc_tag(order) + rich.title(_e("📦"), "Товар выдан", rich.order_link(order_id)),
        rich.tree([("🛒", rich.esc(rich.cut(title, 120))) if title else None,
                   ("👤", buyer_html) if buyer_html else None]),
        "🔐 " + rich.spoiler(rich.cut(content, 300)) if content else "")
    await _send_to_all(text, kb_order(order_id))


@event_bus.on(Event.LOT_LIFTED)
async def notify_lift(report: str) -> None:
    if not config_manager.settings.notifications.lot_lifted or _quiet():
        return
    # Если report уже содержит свой заголовок — отправляем как есть.
    # Если это просто короткая строка (без переносов) — добавляем префикс.
    if "\n" in report or report.startswith("📈"):
        await _send_to_all(report)
    else:
        await _send_to_all(f"{_e('📈 ')}Поднятие: {report}")


@event_bus.on(Event.BOT_STARTED)
async def notify_started(account=None) -> None:
    """При запуске — одна карточка: режим, аккаунт(ы) FunPay, теневой режим."""
    if not config_manager.settings.notifications.bot_started_stopped or _quiet():
        return

    from utils import rich
    mode = shadow_line = ""
    try:
        from core import shadow
        from modules import work_mode
        mode = work_mode.label()
        shadow_line = shadow.status_line()
    except Exception:
        pass

    names = []
    try:
        for cl in accounts_manager.all():
            n = None
            if cl.account is not None:
                n = getattr(cl.account, "username", None)
            if not n and cl.acc_cfg is not None:
                n = cl.acc_cfg.username
            if n:
                names.append(n)
    except Exception:
        pass
    if not names:
        if account is not None and getattr(account, "username", None):
            names = [account.username]
        elif config_manager.settings.funpay.username:
            names = [config_manager.settings.funpay.username]

    acc_line = None
    if len(names) == 1:
        acc_line = ("👤", "Вы используете аккаунт " + rich.b(names[0]))
    elif names:
        acc_line = ("👥", "Подключены аккаунты: " + ", ".join(rich.b(n) for n in names))
    text = rich.join(
        rich.title(_e("🚀"), "Help Funpay by yasha запущен"),
        rich.tree([("⚙️", "Режим: " + rich.b(mode)) if mode else None,
                   acc_line,
                   rich.esc(shadow_line) if shadow_line else None]),
        rich.i("/manual · /auto · /autonomy — сменить режим") if mode else "")
    await _send_to_all(text)


@event_bus.on(Event.BOT_STOPPED)
async def notify_stopped() -> None:
    if not config_manager.settings.notifications.bot_started_stopped or _quiet():
        return
    from utils import rich
    await _send_to_all(rich.join(rich.title(_e("🛑"), "Help Funpay by yasha остановлен"),
                                 rich.i("Покупатели пока без автоответов — запустите бота снова, когда будете готовы.")))
