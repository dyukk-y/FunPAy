"""
Уведомления в Telegram о событиях FunPay.

Формат — как в FunPayBot.com:
  🆘 FunPay (поддержка): текст...
  [📨 Ответить]  [📝 Шаблоны]
  [🔍 Детали чата]  [💬 FunPay: Closedoorpls ↗]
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
    if purchase:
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


async def _send_with_photo(uid: int, text: str, photo_url: Optional[str],
                            markup: Optional[InlineKeyboardMarkup] = None) -> bool:
    """→ доставлено ли."""
    if not _bot_ref:
        return False
    from core import breaker
    if not breaker.allow(breaker.TELEGRAM):
        logger.warning(f"notify: Telegram на паузе (предохранитель) — сообщение {uid} не отправлено")
        return False
    try:
        if photo_url:
            await _bot_ref.send_photo(uid, photo=photo_url, caption=text,
                                       parse_mode="HTML", reply_markup=markup)
        else:
            await _bot_ref.send_message(uid, text, parse_mode="HTML",
                                         disable_web_page_preview=True, reply_markup=markup)
        breaker.ok(breaker.TELEGRAM)
        return True
    except Exception as e:
        logger.debug(f"notify photo {uid}: {e}")
        _tg_net_fail(e)
        try:
            await _bot_ref.send_message(uid, text, parse_mode="HTML",
                                         disable_web_page_preview=True, reply_markup=markup)
            breaker.ok(breaker.TELEGRAM)
            return True
        except Exception as e2:
            logger.debug(f"notify fallback {uid}: {e2}")
            _tg_net_fail(e2)
            # Последний шанс: без HTML-разметки — уведомление не должно теряться
            try:
                plain = _html.unescape(_re.sub(r"<[^>]+>", "", text))
                await _bot_ref.send_message(uid, plain[:4096], disable_web_page_preview=True,
                                             reply_markup=markup)
                breaker.ok(breaker.TELEGRAM)
                return True
            except Exception as e3:
                _tg_net_fail(e3)
                logger.warning(f"notify: не удалось отправить уведомление {uid}: {e3}")
    return False


async def _send_to_all(text: str, markup: Optional[InlineKeyboardMarkup] = None,
                        photo_url: Optional[str] = None) -> int:
    """→ скольким админам доставлено."""
    if not _bot_ref:
        return 0
    n = 0
    for uid in _all_recipients():
        n += bool(await _send_with_photo(uid, text, photo_url, markup))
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
        body = _html.escape((getattr(message, "text", "") or "")[:600])
        from core import deal_side
        if chat_id and "ограничени" not in why and deal_side.is_purchase(message, chat_id=chat_id):
            # Спор по ВАШЕЙ покупке (вы покупатель): магазин не затронут — сообщаем, но без паузы заказов
            await _send_to_all(
                f"{_acc_tag(message)}🛍 <b>По вашей покупке у «{_html.escape(str(chat_name))}»:</b> "
                f"{_html.escape(why)}\n\n<i>{body}</i>\n\n"
                f"<a href=\"{_html.escape(_chat_link(str(chat_id)), quote=True)}\">Открыть чат на FunPay ↗</a>")
            return
        from aiogram.types import InlineKeyboardButton
        kb = alerts.default_markup(alerts.DISPUTE, str(chat_id))
        if chat_id:
            kb.inline_keyboard.insert(0, [InlineKeyboardButton(text="💬 Открыть чат на FunPay",
                                                               url=f"https://funpay.com/chat/?node={chat_id}")])
        await alerts.call_owner(
            alerts.DISPUTE,
            f"⚖️ <b>{_html.escape(why[:1].upper() + why[1:])}</b> — чат «{_html.escape(str(chat_name))}»\n\n"
            f"<i>{body}</i>\n\nЗдесь решаете вы: бот в этот чат ничего необратимого не делает "
            "(возвраты и публикации по нему — только после вашего ответа). Остальные заказы идут как обычно.",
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
        if not is_own and not by_bot and author_id != 0:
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

        tag = _acc_tag(message)
        # Текст покупателя экранируем: «<3» или «<b>» в сообщении ломали HTML,
        # и Telegram отклонял уведомление целиком
        role_name = _html.escape(str(role_name))
        safe_body = _html.escape(body)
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
                        header = (f"{tag}🛍 <b>Вы купили:</b> {_html.escape(paid[0] or 'лот')}\n"
                                  f"Заказ #{_html.escape(paid[1])} у «{_html.escape(str(chat_name))}» — "
                                  "это ваша покупка, бот в этом чате за вас не отвечает")
                        markup = kb_message_actions(chat_id, chat_name, acc_index=client.index, purchase=True)
                        for uid in recipients:
                            await _send_with_photo(uid, header, None, markup)
                        return
                if paid and config_manager.settings.ad_flow.enabled and is_ad_lot(paid[0]):
                    # Вместо «Куплено: лот» приходит карточка заказа рекламы (modules/ad_orders.py)
                    logger.info(f"📨 оплата {paid[1]}: уведомление — карточкой заказа рекламы")
                    return
                if not paid:
                    # Остальные системные сообщения FunPay (подтверждение, отзыв,
                    # возврат…) не пересылаем — по ним приходят отдельные уведомления
                    logger.info(f"📨 системное сообщение FunPay не пересылаю: {msg_text[:60]!r}")
                    return
        if paid:
            # Системное «Покупатель … оплатил заказ … не забудьте…» → только лот
            header = f"{tag}🛒 <b>Куплено:</b> {_html.escape(paid[0] or 'лот')}"
        elif style.compact_mode:
            header = f"{tag}{role_emoji} <b>{role_name}:</b> {safe_body[:120]}"
        else:
            header = f"{tag}{role_emoji} <b>{role_name}:</b> {safe_body or '(без текста)'}"
        if ad_label:
            header = f"<b>{_html.escape(ad_label)}</b>\n{header}"
        if purchase_label and not paid:
            header = f"<b>{_html.escape(purchase_label)}</b>\n{header}"

        # Имена картинок ссылками (как Example.png на референсе)
        if images:
            links = []
            for i, img_url in enumerate(images[:5]):
                fname = img_url.split("/")[-1].split("?")[0] or f"image_{i+1}.png"
                links.append(f'<a href="{_html.escape(img_url, quote=True)}">{_html.escape(fname)}</a>')
            header += "\n" + " ".join(links)

        markup = kb_message_actions(chat_id, chat_name, acc_index=client.index, purchase=bool(purchase_label))
        first_photo = images[0] if images else None

        for uid in recipients:
            await _send_with_photo(uid, header, first_photo, markup)
            for extra_url in images[1:5]:
                try:
                    await _bot_ref.send_photo(uid, photo=extra_url)
                except Exception as e:
                    logger.debug(f"extra photo {uid}: {e}")

        logger.debug(f"notify_message: отправлено {len(recipients)} получателям")

    except Exception as e:
        logger.exception(f"notify_message FAILED: {e}")


@event_bus.on(Event.NEW_ORDER)
async def notify_new_order(order) -> None:
    if not config_manager.settings.notifications.new_orders or _quiet():
        return
    if config_manager.settings.ad_flow.enabled and _is_ad_order(order):
        return  # всё о заказе — в одной карточке «📢 Куплена реклама» (modules/ad_orders.py)
    style = config_manager.settings.notification_style
    title    = _html.escape(str(getattr(order, "description", None) or getattr(order, "title", "?")))
    price    = getattr(order, "price", "?")
    buyer    = getattr(order, "buyer_username", None) or getattr(order, "buyer", "?")
    buyer_id = getattr(order, "buyer_id", None)
    order_id = getattr(order, "id", "?")

    tag = _acc_tag(order)
    if style.compact_mode:
        text = f"{tag}{_e('🆕 ')}Новый заказ #{order_id}: {title} — {price}"
    else:
        text = (
            f"{tag}{_e('🆕 ')}<b>Новый заказ</b>\n"
            f"#{order_id}\n"
            f"📦 {title}\n"
            f"💰 {price}\n"
            f"👤 {_buyer_link(buyer, buyer_id)}"
        )
    await _send_to_all(text)


@event_bus.on(Event.ORDER_PAID)
async def notify_order_paid(order) -> None:
    if not config_manager.settings.notifications.order_paid or _quiet():
        return
    if config_manager.settings.ad_flow.enabled and _is_ad_order(order):
        return  # всё о заказе — в одной карточке «📢 Куплена реклама» (modules/ad_orders.py)
    style    = config_manager.settings.notification_style
    client   = accounts_manager.client_for(order)
    order_id = getattr(order, "id", "?")
    price    = getattr(order, "price", "?")
    text     = f"{_acc_tag(order)}{_e('💵 ')}<b>Заказ оплачен</b>\n#{order_id}\nСумма: {price}"
    if style.show_balance_after_order and client.account:
        bal   = await client.aget_balance()
        text += f"\n\n💰 Баланс: {bal['rub']:.2f}₽"
    await _send_to_all(text)


@event_bus.on(Event.ORDER_CONFIRMED)
async def notify_order_confirmed(order) -> None:
    if not config_manager.settings.notifications.order_confirmed or _quiet():
        return
    text = f"{_acc_tag(order)}{_e('👍 ')}<b>Заказ подтверждён</b>\n#{getattr(order, 'id', '?')}"
    await _send_to_all(text)


@event_bus.on(Event.ORDER_REFUNDED)
async def notify_order_refunded(order) -> None:
    if not config_manager.settings.notifications.order_refunded or _quiet():
        return
    text = f"{_acc_tag(order)}{_e('↩️ ')}<b>Возврат средств</b>\n#{getattr(order, 'id', '?')}"
    await _send_to_all(text)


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
    head = "Отзыв изменён" if info.kind == "changed" else "Новый отзыв"
    stars = "⭐" * info.stars if 1 <= info.stars <= 5 else ""
    lines = [f"{_acc_tag(review)}{_e('⭐ ')}<b>{head}</b> от {_html.escape(info.buyer)}"]
    if stars:
        lines.append(stars)
    lines.append(f"Заказ #{_html.escape(info.order_id)}")
    if info.text:
        lines.append(f"\n<i>{_html.escape(info.text[:600])}</i>")
    if not info.verified:
        lines.append("\n(оценку не удалось получить с FunPay — проверьте на сайте)")
    await _send_to_all("\n".join(lines))


@event_bus.on("delivery_sent")
async def notify_delivery(order, content: str) -> None:
    if not config_manager.settings.notifications.delivery_sent or _quiet():
        return
    snippet = _html.escape(content[:80]) + ("..." if len(content) > 80 else "")
    text = (
        f"{_acc_tag(order)}{_e('📦 ')}<b>Товар выдан</b>\n"
        f"Заказ #{getattr(order, 'id', '?')}\n"
        f"Содержимое: <code>{snippet}</code>"
    )
    await _send_to_all(text)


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
    """
    При запуске шлёт два сообщения:
      1) 🚀 Бот включился
      2) Вы используете аккаунт <name>  (только если FunPay подключён)
    """
    if not config_manager.settings.notifications.bot_started_stopped or _quiet():
        return

    # Сообщение #1 — факт включения (+ режим и теневой режим, чтобы было видно, что бот делает сам)
    extra = ""
    try:
        from core import shadow
        from modules import work_mode
        extra = f"\nРежим: {work_mode.label()} (/manual · /auto · /autonomy)"
        sl = shadow.status_line()
        if sl:
            extra += f"\n{_html.escape(sl)}"
    except Exception:
        pass
    await _send_to_all(f"{_e('🚀 ')}<b>Help Funpay by yasha запущен</b>{extra}")

    # Сообщение #2 — перечисляем подключённые аккаунты FunPay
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

    if len(names) == 1:
        await _send_to_all(f"Вы используете аккаунт <b>{names[0]}</b>")
    elif names:
        listing = ", ".join(f"<b>{n}</b>" for n in names)
        await _send_to_all(f"Подключены аккаунты: {listing}")


@event_bus.on(Event.BOT_STOPPED)
async def notify_stopped() -> None:
    if not config_manager.settings.notifications.bot_started_stopped or _quiet():
        return
    await _send_to_all(f"{_e('🛑 ')}<b>Help Funpay by yasha остановлен</b>")
