"""
Middleware aiogram — журналирование действий и 2FA-проверка.

audit_middleware:
  Логирует каждое сообщение и каждый callback в data/logs/audit.log.

twofa_middleware:
  Если для юзера включена 2FA и сессия не подтверждена — блокирует все
  действия, кроме /start и /login.
"""
from __future__ import annotations

import time
from typing import Any, Awaitable, Callable, Dict

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Message, TelegramObject

from utils.audit_log import HIDDEN, audit
from utils.logger import logger


# ──────────────────────────────────────────────────────────────────────────────
# Поток сообщений от посторонних
# ──────────────────────────────────────────────────────────────────────────────

STRANGER_PER_MIN = 10        # посторонний (не владелец и не менеджер): столько сообщений/нажатий в минуту
STRANGER_TRACK_MAX = 1000    # столько посторонних помним, дальше старые забываются


class StrangerThrottle(BaseMiddleware):
    """Бот отвечает каждому сообщению постороннего («введите пароль»). Спамер мог упереть бота в лимит
    Telegram, и тогда задерживались бы уведомления владельцу. Сверх STRANGER_PER_MIN в минуту сообщения
    постороннего молча пропускаются; владелец и менеджеры не ограничены."""

    def __init__(self) -> None:
        self._seen: Dict[int, list] = {}

    def allow(self, uid: int, now: float) -> bool:
        from bot.handlers.auth import is_authorized
        if is_authorized(uid):
            return True
        hits = [t for t in self._seen.get(uid, ()) if now - t < 60]
        if len(hits) >= STRANGER_PER_MIN:
            if len(hits) == STRANGER_PER_MIN:
                hits.append(now)             # отметка «уже записали в журнал», чтобы не писать на каждое
                audit(uid, "FLOOD_IGNORED", data=f"больше {STRANGER_PER_MIN} в минуту")
            self._seen[uid] = hits
            return False
        hits.append(now)
        self._seen.pop(uid, None)
        self._seen[uid] = hits               # в конец: самые давние посторонние — в начале словаря
        while len(self._seen) > STRANGER_TRACK_MAX:
            self._seen.pop(next(iter(self._seen)))
        return True

    async def __call__(
        self,
        handler: Callable[[TelegramObject, Dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: Dict[str, Any],
    ) -> Any:
        user = getattr(event, "from_user", None)
        if user is not None and not self._private(event):
            # Группа или канал (бот — админ в обсуждениях канала и т.п.): посторонним не отвечаем вовсе. Раньше
            # каждое сообщение участника получало «⛔ Доступ запрещён, введите пароль» прямо в группе.
            from bot.handlers.auth import is_authorized
            if not is_authorized(user.id):
                return None
        if user is not None and not self.allow(user.id, time.time()):
            return None
        return await handler(event, data)

    @staticmethod
    def _private(event) -> bool:
        chat = getattr(event, "chat", None)
        if chat is None:
            msg = getattr(event, "message", None)          # нажатие кнопки — чат сообщения с кнопкой
            chat = getattr(msg, "chat", None)
        return chat is None or getattr(chat, "type", "private") == "private"


# ──────────────────────────────────────────────────────────────────────────────
# Audit middleware
# ──────────────────────────────────────────────────────────────────────────────

class AuditMiddleware(BaseMiddleware):
    """Логирует все события от пользователей."""

    async def __call__(
        self,
        handler: Callable[[TelegramObject, Dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: Dict[str, Any],
    ) -> Any:
        try:
            if isinstance(event, Message):
                user_id = event.from_user.id if event.from_user else 0
                # Команда?
                text = event.text or event.caption or ""
                if text and not text.startswith("/") and await _secret_input(user_id, data):
                    audit(user_id, "TEXT", text=f"{HIDDEN} ({len(text)} симв.)")
                    return await handler(event, data)
                if text.startswith("/"):
                    cmd = text.split()[0]
                    audit(user_id, "COMMAND", data=cmd, text=text)
                elif event.photo:
                    audit(user_id, "PHOTO", text=event.caption or "")
                elif text:
                    audit(user_id, "TEXT", text=text)
            elif isinstance(event, CallbackQuery):
                user_id = event.from_user.id if event.from_user else 0
                audit(user_id, "BUTTON_CLICK", data=event.data or "")
        except Exception as e:
            logger.debug(f"audit middleware error: {e}")

        return await handler(event, data)


# Шаги, где человек вводит секрет: пароль, golden_key, ключ ИИ, код 2FA, прокси, реквизиты.
# Их текст в журнал не пишется вообще (раньше audit.log хранил его открытым текстом).
_SECRET_STATES = {"AuthStates:waiting_password", "SetupStates:waiting_golden_key",
                  "AccountStates:waiting_golden_key", "GoldenKeyStates:waiting_key",
                  "EditStates:editing_ai_key", "TwoFAStates:waiting_code"}
_SECRET_TARGETS = {"__golden_key__", "__proxy__", "auto_withdraw.payment_details"}


async def _secret_input(user_id: int, data: Dict[str, Any]) -> bool:
    raw = data.get("raw_state")
    if not raw:
        return False
    if raw in _SECRET_STATES:
        return True
    if raw == "EditStates:editing_text":
        try:
            st = data.get("state")
            target = (await st.get_data()).get("target") if st else None
        except Exception:
            return True                      # не смогли понять, что за поле, — не пишем
        return target in _SECRET_TARGETS
    try:
        from bot.handlers.auth import is_authorized
        return not is_authorized(user_id)    # посторонний в любом шаге ввода — не пишем
    except Exception:
        return True


# ──────────────────────────────────────────────────────────────────────────────
# Доступ к кнопкам
# ──────────────────────────────────────────────────────────────────────────────

# Кнопки, которые может нажать посторонний (приветствие для неавторизованного).
PUBLIC_CALLBACKS = {"info:about"}
# Деньги, секреты, возвраты и доступ — только владельцу (админу), не менеджеру с одноразовым ключом.
ADMIN_ONLY_PREFIXES = ("wd:", "prx:", "gk:", "usr:", "rf:", "acc:", "sys:gk", "sys:ua", "ai:key",
                       "ai:provider", "sh:", "wm:set:", "wm:stop", "wm:man:", "al:", "plg:", "qr:side:")


def callback_allowed(user_id: int, data: str) -> bool:
    from bot.handlers.auth import is_admin, is_authorized
    if data in PUBLIC_CALLBACKS:
        return True
    if is_admin(user_id):
        return True
    if not is_authorized(user_id):
        return False
    return not data.startswith(ADMIN_ONLY_PREFIXES)


class AccessMiddleware(BaseMiddleware):
    """Каждое нажатие кнопки проверяется здесь, а не только в обработчике: в старом меню около сотни
    кнопок (вывод денег, прокси, ключ ИИ) проверки не имели вовсе."""

    async def __call__(
        self,
        handler: Callable[[TelegramObject, Dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: Dict[str, Any],
    ) -> Any:
        if isinstance(event, CallbackQuery):
            uid = event.from_user.id if event.from_user else 0
            if not callback_allowed(uid, event.data or ""):
                audit(uid, "ACCESS_DENIED", data=(event.data or "")[:64])
                try:
                    await event.answer("⛔ Только для владельца бота", show_alert=True)
                except Exception:
                    pass
                return None
        return await handler(event, data)


# ──────────────────────────────────────────────────────────────────────────────
# 2FA middleware
# ──────────────────────────────────────────────────────────────────────────────

# Состояния 2FA — какие юзеры успешно подтвердили 2FA в текущей сессии бота.
# Сбрасывается при перезапуске бота.
_2fa_confirmed_until: Dict[int, float] = {}

# Длительность сессии 2FA — час после подтверждения
_2FA_SESSION_SEC = 60 * 60


def is_2fa_passed(user_id: int) -> bool:
    """Прошёл ли юзер 2FA в текущей сессии."""
    until = _2fa_confirmed_until.get(user_id, 0)
    return time.time() < until


def mark_2fa_passed(user_id: int) -> None:
    """Помечает что юзер прошёл 2FA — сессия будет валидной _2FA_SESSION_SEC секунд."""
    _2fa_confirmed_until[user_id] = time.time() + _2FA_SESSION_SEC


def reset_2fa(user_id: int) -> None:
    _2fa_confirmed_until.pop(user_id, None)


class TwoFAMiddleware(BaseMiddleware):
    """Если включена 2FA — блокирует всё кроме /start, /login и ввода кода."""

    # Команды которые разрешены ДО прохождения 2FA
    ALLOWED_COMMANDS = {"/start", "/login"}

    async def __call__(
        self,
        handler: Callable[[TelegramObject, Dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: Dict[str, Any],
    ) -> Any:
        from config.settings import config_manager
        from bot.handlers.auth import is_authorized

        cfg = config_manager.settings.telegram

        # 2FA включена?
        if not getattr(cfg, "twofa_enabled", False):
            return await handler(event, data)

        # Получаем user_id
        user_id = 0
        if isinstance(event, (Message, CallbackQuery)):
            user_id = event.from_user.id if event.from_user else 0

        # Если юзер не авторизован — обычный поток (auth.py его поймает)
        if not is_authorized(user_id):
            return await handler(event, data)

        # Уже прошёл 2FA в этой сессии?
        if is_2fa_passed(user_id):
            return await handler(event, data)

        # Не прошёл — блокируем всё кроме /start, /login и ввода кода
        if isinstance(event, Message):
            text = event.text or ""
            cmd = text.split()[0] if text else ""
            # Если ждём ввода кода (FSM состояние) — пропускаем
            from aiogram.fsm.context import FSMContext
            state: FSMContext = data.get("state")
            if state:
                cur = await state.get_state()
                if cur and "TwoFA" in str(cur):
                    return await handler(event, data)
            if cmd in self.ALLOWED_COMMANDS:
                return await handler(event, data)
            await event.answer(
                "🔐 Требуется подтверждение 2FA.\n"
                "Введите команду /login и затем код, который придёт на вашу почту."
            )
            return None
        elif isinstance(event, CallbackQuery):
            await event.answer("🔐 Требуется 2FA. Введите /login", show_alert=True)
            return None

        return await handler(event, data)


# ──────────────────────────────────────────────────────────────────────────────
# Error middleware — ловит ошибки в обработчиках и шлёт красивый отчёт в TG
# ──────────────────────────────────────────────────────────────────────────────

class ErrorMiddleware(BaseMiddleware):
    """Перехватывает все ошибки в обработчиках aiogram."""

    async def __call__(
        self,
        handler: Callable[[TelegramObject, Dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: Dict[str, Any],
    ) -> Any:
        try:
            return await handler(event, data)
        except Exception as e:
            # Где случилось
            ctx = "TG"
            if isinstance(event, Message):
                if event.text and event.text.startswith("/"):
                    ctx = f"command:{event.text.split()[0]}"
                else:
                    ctx = "TG:message"
            elif isinstance(event, CallbackQuery):
                ctx = f"callback:{(event.data or '')[:30]}"

            # Шлём красивый отчёт
            try:
                from utils.error_reporter import report_error
                await report_error(e, context=ctx, show_traceback=True)
            except Exception:
                logger.exception(f"[{ctx}] {e}")

            # Юзеру — короткая реакция, чтобы UI не висел
            try:
                if isinstance(event, CallbackQuery):
                    await event.answer("❌ Ошибка. Подробности отправлены админу.", show_alert=True)
                elif isinstance(event, Message):
                    await event.answer("❌ Произошла ошибка. Подробности отправлены админу.")
            except Exception:
                pass


# ──────────────────────────────────────────────────────────────────────────────
# Команда сбрасывает «ожидание ввода»
# ──────────────────────────────────────────────────────────────────────────────

class CommandResetsStateMiddleware(BaseMiddleware):
    """Если бот ждал от вас ввод (ключ, текст, число…), а вы прислали команду
    (/menu, /ads…) — ожидание отменяется и команда выполняется как обычно,
    а не принимается за введённое значение. Пароль и код 2FA не трогаем."""

    KEEP_PREFIXES = ("AuthStates:", "TwoFAStates:")

    async def __call__(self, handler, event: TelegramObject, data: Dict[str, Any]) -> Any:
        try:
            text = getattr(event, "text", None) or ""
            state = data.get("state")
            if text.startswith("/") and state is not None:
                cur = await state.get_state()
                if cur and not cur.startswith(self.KEEP_PREFIXES):
                    await state.clear()
                    data["raw_state"] = None      # фильтры состояний читают именно его
        except Exception as e:
            logger.debug(f"state reset middleware: {e}")
        return await handler(event, data)
