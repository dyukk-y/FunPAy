"""
🟢 Простой режим: бот только держит аккаунт онлайн, поднимает лоты и пересылает чаты — отвечаете вы.

Что работает:
  • онлайн 24/7 (modules/online_keeper) и автоподнятие лотов (modules/auto_lift);
  • сообщения покупателей приходят в Telegram с кнопками «📨 Ответить», «📝 Шаблоны», «💬 FunPay ↗» —
    ответ уходит покупателю на FunPay; карточки продаж, отзывов, подтверждений и возвратов — как обычно
    (их можно выключить в /menu → ⚙️ Все настройки → 🔧 Система → Уведомления);
  • сверка с FunPay (пропущенные за время перезапуска сообщения и заказы), резервная копия настроек
    (тихо, без уведомлений) и очередь отправки.

Что выключено — без исключений, какими бы ни были настройки модулей:
  • автоответы, приветствия, ответы на отзывы, благодарности и просьбы об отзыве, автовыдача,
    реклама (сбор постов, публикация, удаление), ИИ, возвраты, автовосстановление и автодеактивация
    лотов, автовывод, антидемпинг, тексты и цены лотов, обучение на переписке, плагины;
  • системные сообщения: память, место, «FunPay изменил страницу», две копии бота, сбои и перезапуски,
    ежедневная сводка, теневой режим, обновления, ошибки. Остаётся одно — «FunPay не принимает golden_key»:
    без него бот не может ни держать онлайн, ни пересылать сообщения.

Как устроено: одна проверка на шине событий (core/event_bus.py) — события FunPay получают только
обработчики из ALLOWED ниже, поэтому никакой модуль (и новый тоже) не сработает «сам». Фоновые задачи
выключенных функций в простом режиме не запускаются (core/app.py). Включается /simple, кнопкой
в «Режим работы» или переменной SIMPLE_MODE=1; применяется перезапуском бота (около 5 секунд).
Настройки модулей не меняются: выход из простого режима возвращает всё как было.
"""
from __future__ import annotations

import os
from typing import Callable

# Кто получает события FunPay в простом режиме: «модуль.функция» или «модуль.*» (пассивный учёт).
ALLOWED = {
    "modules.notifications.notify_message",          # сообщение покупателя → Telegram с «Ответить»
    "modules.notifications.notify_new_order",        # карточка продажи
    "modules.notifications.notify_order_paid",
    "modules.notifications.notify_order_confirmed",
    "modules.notifications.notify_order_refunded",
    "modules.notifications.notify_review",
    "modules.notifications.notify_lift",             # отчёт о поднятии (по умолчанию выключен в уведомлениях)
    "modules.analytics.*",                           # статистика — только запись, ничего не отправляет
    "core.sales_ledger.*",
    "core.digest.*",                                 # учёт для сводки (сама сводка не отправляется)
}
# События инфраструктуры: их обработчики ничего не пишут покупателям (снятие вызова golden_key и т.п.)
OPEN_EVENTS = {"funpay_connected"}


def env_on() -> bool:
    return (os.environ.get("SIMPLE_MODE", "") or "").strip().lower() in ("1", "true", "yes", "on", "да")


def on() -> bool:
    """Простой режим включён (настройкой или переменной SIMPLE_MODE)."""
    if env_on():
        return True
    try:
        from config.settings import config_manager
        return bool(config_manager.settings.simple_mode.enabled)
    except Exception:
        return False


def handler_name(fn: Callable) -> str:
    return f"{getattr(fn, '__module__', '?')}.{getattr(fn, '__name__', '?')}"


def allowed(event_name: str, fn: Callable) -> bool:
    """Получит ли обработчик событие в простом режиме."""
    if event_name in OPEN_EVENTS:
        return True
    name = handler_name(fn)
    if name in ALLOWED:
        return True
    mod = getattr(fn, "__module__", "") or ""
    return f"{mod}.*" in ALLOWED
