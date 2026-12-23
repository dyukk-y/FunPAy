"""Сборка диспетчера: middleware и порядок роутеров (порядок важен!)."""
from __future__ import annotations

from aiogram import Dispatcher


def setup_dispatcher(dp: Dispatcher) -> Dispatcher:
    from bot.handlers.ad_autopost import router as ad_autopost_router
    from bot.handlers.ad_orders import router as ad_orders_router
    from bot.handlers.auth import router as auth_router
    from bot.handlers.commands import router as commands_router
    from bot.handlers.golden_key import router as golden_key_router
    from bot.handlers.lot_texts import router as lot_texts_router
    from bot.handlers.menu import router as menu_router
    from bot.handlers.plugins import router as plugins_router
    from bot.handlers.quick_reply import router as qr_router
    from bot.handlers.refunds import router as refunds_router
    from bot.handlers.alerts import router as alerts_router
    from bot.handlers.sales_brain import router as sales_brain_router
    from bot.handlers.setup import router as setup_router
    from bot.handlers.shadow import router as shadow_router
    from bot.handlers.twofa import router as twofa_router
    from bot.handlers.work_mode import router as work_mode_router
    from bot.middleware import (AccessMiddleware, AuditMiddleware, CommandResetsStateMiddleware,
                                ErrorMiddleware, StrangerThrottle, TwoFAMiddleware)

    # Посторонний пишет сотни сообщений — сверх 10 в минуту молча пропускаем (раньше всех остальных)
    throttle = StrangerThrottle()
    dp.message.outer_middleware(throttle)
    dp.callback_query.outer_middleware(throttle)
    # Команда (/menu…) отменяет «ожидание ввода» — до фильтров состояний
    dp.message.outer_middleware(CommandResetsStateMiddleware())
    # ErrorMiddleware первая — она ловит все исключения
    for obs in (dp.message, dp.callback_query):
        obs.middleware(ErrorMiddleware())
        obs.middleware(AuditMiddleware())
        obs.middleware(TwoFAMiddleware())
    dp.callback_query.middleware(AccessMiddleware())   # кнопки: посторонним — ничего, деньги/секреты — только владельцу

    dp.include_router(setup_router)
    dp.include_router(twofa_router)        # /login, /2fa_setup и т.д. — до auth
    dp.include_router(golden_key_router)   # 🔑 смена golden_key с телефона
    dp.include_router(work_mode_router)    # 🤖/✋/🚀 автоматический / ручной / автономный режим
    dp.include_router(shadow_router)       # 🕶 теневой режим: отчёт и «✅ Включить»
    dp.include_router(ad_autopost_router)  # 📣 кнопки автопубликации
    dp.include_router(ad_orders_router)    # 📢 заказы рекламы (ссылка на пост)
    dp.include_router(refunds_router)      # ↩️ возврат выше лимита — решение владельца
    dp.include_router(alerts_router)       # 🔔 вызов владельца (раздел 6): «понятно», «проверить снова»
    dp.include_router(lot_texts_router)    # 📝 тексты и цены лотов
    dp.include_router(sales_brain_router)  # 🧠 анализ переписки и автопродажи
    dp.include_router(commands_router)
    dp.include_router(qr_router)           # быстрый ответ из TG — до menu/auth
    dp.include_router(menu_router)
    dp.include_router(plugins_router)      # /plugins + диспатчер команд плагинов
    dp.include_router(auth_router)         # catch-all для неавторизованных — последним
    return dp
