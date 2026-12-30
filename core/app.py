"""
Запуск бота: Telegram, FunPay, фоновые модули. Вынесено из вложенных функций main._main_safe
(раздел 4.9 задания) без изменения порядка запуска. main.py — только обёртка ошибок и сторож.

selftest() — «пробный запуск» новой версии при обновлении (utils/update_guard.py): всё, что делает
обычный старт, кроме сети — импорт всех модулей, настройки, база, Telegram-обработчики.
"""
from __future__ import annotations

import asyncio
import os
import sys
import time

from utils.logger import logger


def bot_commands():
    """Слэш-команды в меню Telegram — только главное (остальные тоже работают: /about, /logs, /sys, …)."""
    from aiogram.types import BotCommand
    return [
        BotCommand(command="menu", description="главное меню"),
        BotCommand(command="manual", description="✋ ручной режим (мгновенно, автономия выкл.)"),
        BotCommand(command="auto", description="🤖 автоматический режим"),
        BotCommand(command="autonomy", description="🚀 автономный режим"),
        BotCommand(command="simple", description="🟢 простой режим: онлайн, лоты, ответы"),
        BotCommand(command="shadow", description="🕶 отчёт теневого режима"),
        BotCommand(command="ads", description="реклама: заказы и канал"),
        BotCommand(command="digest", description="📰 сводка за сутки"),
        BotCommand(command="health", description="🩺 самопроверка"),
        BotCommand(command="sales", description="автоответы и обучение"),
        BotCommand(command="lots", description="тексты и цены лотов"),
        BotCommand(command="golden_key", description="обновить golden_key"),
        BotCommand(command="balance", description="баланс FunPay"),
        BotCommand(command="profile", description="статистика аккаунта"),
        BotCommand(command="restart", description="перезапустить бота"),
        BotCommand(command="logs", description="скачать лог"),
    ]


def import_event_modules() -> None:
    """Модули, которые подписываются на события FunPay при импорте."""
    import modules.analytics           # noqa: F401
    import modules.auto_delivery       # noqa: F401
    import modules.auto_greeting       # noqa: F401
    import modules.auto_response       # noqa: F401
    import modules.auto_review_reply   # noqa: F401
    import modules.notifications       # noqa: F401
    import modules.order_reactions     # noqa: F401
    import modules.sales_brain         # noqa: F401  — анализ переписки и автопродажи
    from core import refunds           # noqa: F401  — исполнитель возвратов в очереди
    from core import sales_ledger      # noqa: F401  — учёт закрытых заказов для счётчика
    from core import digest            # noqa: F401  — учёт продаж для ежедневной сводки
    from core import alerts
    alerts.install()                   # раздел 6: вызов «golden_key» снимается, когда FunPay подключился


async def start_background_modules() -> None:
    from modules.ai_assistant import ai_assistant
    from modules.anti_dumping import anti_dumping
    from modules.auto_deactivation import auto_restore
    from modules.auto_lift import auto_lift
    from modules.auto_withdraw import auto_withdraw
    from modules.online_keeper import online_keeper

    import_event_modules()

    from core import simple
    if simple.on():
        # 🟢 Простой режим: только онлайн и поднятие лотов. Остальное не запускаем вовсе (core/simple.py)
        await online_keeper.start()
        await auto_lift.start()
        logger.info("🟢 Простой режим: онлайн, автоподнятие лотов и пересылка чатов. Остальные функции выключены.")
        return

    from modules.lot_texts import lot_texts_scheduler
    await lot_texts_scheduler.start()
    from modules.sales_brain import start_learning
    await start_learning()
    from modules import ad_autopost
    await ad_autopost.start()
    await online_keeper.start()
    await auto_lift.start()
    await ai_assistant.start()
    await auto_restore.start()
    await auto_withdraw.start()
    await anti_dumping.start()
    logger.info("Фоновые модули запущены.")


async def start_funpay_if_configured() -> None:
    from config.settings import config_manager
    from core.event_bus import event_bus
    from core.funpay_client import FUNPAY_AVAILABLE

    fp = config_manager.settings.funpay
    if not fp.accounts and not fp.golden_key:
        logger.info("FunPay не настроен — введите golden_key в Telegram-боте.")
        try:
            from bot.handlers.golden_key import notify_funpay_down
            await notify_funpay_down("golden_key ещё не задан.")
        except Exception as e:
            logger.debug(f"notify_funpay_down: {e}")
        return
    if not FUNPAY_AVAILABLE:
        logger.warning("FunPayAPI не установлена. pip install FunPayAPI")
        return

    # Мультиаккаунт: подключаем и поллим ВСЕ включённые аккаунты
    from core.funpay_client import accounts_manager
    accounts_manager.load_from_config()
    results = await accounts_manager.start_all()
    ok_count = sum(1 for _, ok, _ in results if ok)
    total = len(results)
    if total > 1:
        logger.info(f"Мультиаккаунт: подключено {ok_count} из {total} аккаунтов.")
    if not ok_count:
        # Бот не стоит без FunPay: аккаунты переподключаются в фоне (10 с → 10 мин, без
        # ограничения попыток) — core/funpay_client.FunPayAccountsManager._reconnect_forever
        logger.error("Ни один FunPay-аккаунт не подключился — переподключаюсь в фоне.")
        try:
            from bot.handlers.golden_key import notify_funpay_down
            await notify_funpay_down(results[0][2] if results else "")
        except Exception as e:
            logger.debug(f"notify_funpay_down: {e}")

        async def _late_connect(_cl) -> None:
            event_bus.unsubscribe("funpay_connected", _late_connect)
            await after_funpay_connected()
        event_bus.subscribe("funpay_connected", _late_connect)
        return
    await after_funpay_connected()


async def after_funpay_connected() -> None:
    loop = asyncio.get_event_loop()
    try:
        from core import alerts
        await alerts.resolve(alerts.GOLDEN_KEY, why="FunPay подключился")
    except Exception as e:
        logger.debug(f"alerts: {e}")

    # Дозаполняем названия лотов для сопоставления автовыдачи
    # (старые конфиги без match_text). В фоне, чтобы не тормозить старт. В простом режиме автовыдачи нет.
    try:
        from core import simple
        if simple.on():
            raise RuntimeError("простой режим")
        from modules.auto_delivery import backfill_match_texts
        asyncio.create_task(loop.run_in_executor(None, backfill_match_texts))
    except Exception as e:
        logger.debug(f"backfill_match_texts не запущен: {e}")

    # Keep-alive чтобы прокси не закрывал idle-соединение
    try:
        from utils.proxy_keepalive import proxy_keepalive
        await proxy_keepalive.start()
    except Exception as e:
        logger.debug(f"ProxyKeepAlive не запустился: {e}")


def ensure_configured() -> bool:
    """Нет токена/пароля: на хостинге — выход с кодом 2 (сторож не перезапускает), в консоли — визард."""
    from config.settings import config_manager
    cfg = config_manager.settings.telegram
    fcfg = config_manager.settings.funpay
    ua_broken = (not fcfg.user_agent) or "python-requests" in fcfg.user_agent
    if cfg.token and (cfg.admin_password or cfg.admin_ids) and not ua_broken:
        return True
    interactive = sys.stdin is not None and sys.stdin.isatty()
    if not interactive:
        missing = []
        if not cfg.token:
            missing.append("BOT_TOKEN")
        if not (cfg.admin_password or cfg.admin_ids):
            missing.append("ADMIN_PASSWORD (или ADMIN_IDS)")
        print("\n" + "=" * 64)
        print(" ❌ Бот не настроен, а консоли для ввода нет (хостинг).")
        print(" Задайте переменные окружения в панели хостинга:")
        for m in missing:
            print(f"   • {m}")
        print(" Подробно — в файле HOSTING.md")
        print("=" * 64 + "\n")
        sys.exit(2)
    from utils.cli_setup import initial_setup
    initial_setup()
    return True


def make_session():
    """Сессия Telegram: через прокси FunPay (если задан) и/или свой сервер Bot API (TELEGRAM_API_URL).
    → (session | None, ok). ok=False — прокси задан, но нет aiohttp-socks: запуск бессмыслен."""
    from aiogram.client.session.aiohttp import AiohttpSession

    from config.settings import config_manager
    session = None
    proxy_str = config_manager.settings.funpay.proxy
    if proxy_str:
        # Нормализация: login:pass:ip:port → login:pass@ip:port
        if "@" not in proxy_str and proxy_str.count(":") == 3:
            login, password, ip, port = proxy_str.split(":")
            proxy_str = f"{login}:{password}@{ip}:{port}"
        proxy_url = f"http://{proxy_str}"
        # Проверяем доступна ли aiohttp-socks (нужна aiogram для прокси с авторизацией)
        try:
            import aiohttp_socks  # noqa: F401
        except ImportError:
            logger.error(
                "❌ Прокси задан, но не установлена aiohttp-socks.\n"
                "Установите её для поддержки прокси в Telegram-боте:\n"
                "    pip install aiohttp-socks"
            )
            print("\n" + "=" * 64)
            print(" ⚠️ ВНИМАНИЕ — нужна доп. библиотека для прокси")
            print("=" * 64)
            print(" Запустите команду:")
            print("    pip install aiohttp-socks")
            print(" И снова запустите бота.")
            print("=" * 64 + "\n")
            return None, False
        try:
            session = AiohttpSession(proxy=proxy_url)
            logger.info(f"Telegram через прокси: {proxy_str.split('@')[-1]}")
        except Exception as e:
            logger.warning(f"Не удалось настроить прокси для Telegram: {e}")

    # TELEGRAM_API_URL — свой сервер Bot API (локальный telegram-bot-api или тестовый стенд)
    api_url = (os.environ.get("TELEGRAM_API_URL") or "").strip()
    if api_url:
        from aiogram.client.telegram import TelegramAPIServer
        server = TelegramAPIServer.from_base(api_url.rstrip("/"))
        if session is not None:
            session.api = server
        else:
            session = AiohttpSession(api=server)
        logger.info(f"Telegram Bot API: {api_url}")
    return session, True


def build_bot_and_dispatcher(session=None):
    from aiogram import Bot, Dispatcher
    from aiogram.client.default import DefaultBotProperties
    from aiogram.enums import ParseMode
    from aiogram.fsm.storage.memory import MemoryStorage

    from bot.dispatcher import setup_dispatcher
    from config.settings import config_manager
    bot = Bot(token=config_manager.settings.telegram.token,
              default=DefaultBotProperties(parse_mode=ParseMode.HTML), session=session)
    try:
        from core.conflict import ConflictWatch, RetryAfterWait, SafeText
        bot.session.middleware(ConflictWatch())     # две копии бота с одним токеном → вызов владельца
        bot.session.middleware(RetryAfterWait())    # 429 «подождите N с» → подождать и повторить
        bot.session.middleware(SafeText())          # разметка/длина не приняты → простым текстом
    except Exception as e:
        logger.debug(f"conflict watch: {e}")
    dp = Dispatcher(storage=MemoryStorage())
    setup_dispatcher(dp)
    return bot, dp


async def wait_telegram(bot):
    """Telegram может быть недоступен при старте (сбой сети у хостинга) — ждём связь, а не падаем:
    FunPay-часть уже работает."""
    for attempt, pause in enumerate((5, 10, 20, 30, 60, 60, 60, 60), 1):
        try:
            return await bot.get_me()
        except Exception as e:
            logger.warning(f"Telegram недоступен ({type(e).__name__}) — повтор через {pause} с (попытка {attempt})")
            await asyncio.sleep(pause)
    return await bot.get_me()   # последняя попытка: не вышло — сторож перезапустит бота


def scrub_audit_once() -> int:
    """Старый audit.log мог хранить пароль, golden_key и ключ ИИ открытым текстом — один раз чистим."""
    from core.state_db import default_db
    from utils import audit_log
    db = default_db()
    if db.kv_get("audit_scrubbed_v1"):
        return 0
    n = audit_log.scrub_existing()
    db.kv_set("audit_scrubbed_v1", {"ts": time.time(), "lines": n})
    if n:
        logger.info(f"🧹 Из журнала действий убраны секреты: строк {n}")
    return n


async def start_after_telegram(bot) -> None:
    """Брендинг, проверка канала, резервная копия, очередь действий, наблюдение за обновлением —
    в фоне, не задерживают старт."""
    try:
        await asyncio.get_running_loop().run_in_executor(None, scrub_audit_once)
    except Exception as e:
        logger.warning(f"audit: очистка: {e}")
    from core import simple
    if simple.on():
        # 🟢 Простой режим: тихая резервная копия (переживает очистку data/ при пересборке — вместе с самим
        # простым режимом) и очередь отправки. Без канала, обновлений, сводки, самопроверки и теневого режима.
        try:
            from core import actions
            from utils import branding, tg_backup
            app_tasks.extend([asyncio.create_task(branding.apply(bot)), asyncio.create_task(tg_backup.start())])
            actions.start()
        except Exception as e:
            logger.debug(f"simple start: {e}")
        return
    try:
        from core import actions
        from modules import ad_autopost
        from utils import branding, tg_backup
        app_tasks.extend([asyncio.create_task(branding.apply(bot)),
                          asyncio.create_task(ad_autopost.check_channel_on_start()),
                          asyncio.create_task(tg_backup.start())])
        actions.start()   # очередь исходящих действий: повторы того, что не ушло (и после перезапуска)
    except Exception as e:
        logger.debug(f"branding/channel: {e}")
    try:
        from utils import updater
        updater.start()   # наблюдение 10 минут после обновления и автоустановка релизов
        app_tasks.append(asyncio.create_task(updater.check_installed()))   # обновили без пересборки?
    except Exception as e:
        logger.warning(f"updater: {e}")
    try:
        from core import digest, selfcheck, shadow
        digest.start()     # ежедневная сводка в DIGEST_AT (раздел 6)
        selfcheck.start()  # раз в час: разбор FunPay, место/память, права в канале (раздел 4.8)
        shadow.start()     # теневой режим: SHADOW_DAYS дней записи, затем отчёт с «✅ Включить» (этап 5)
    except Exception as e:
        logger.warning(f"digest/selfcheck: {e}")


app_tasks: list = []


async def report_last_crash() -> None:
    """Если прошлый запуск закончился сбоем — сообщаем админам причину."""
    from utils import health
    try:
        report = health.pop_crash_report()
        from core import simple
        if report and simple.on():
            logger.warning("🟢 простой режим — отчёт о сбое только в лог: " + report.replace("<b>", "").replace("</b>", ""))
            return
        if not report and health.last_host_restart:
            logger.info("Бота остановили снаружи (пересборка или перезапуск контейнера хостингом) — это не сбой")
        if report:
            logger.warning(report.replace("<b>", "").replace("</b>", ""))
            from core import alerts
            from core.state_db import default_db
            db = default_db()
            now = time.time()
            crashes = [t for t in (db.kv_get("crash_times") or []) if now - float(t) < 3600] + [now]
            db.kv_set("crash_times", crashes[-10:])
            if len(crashes) >= 3:
                # Раздел 6, случай 6: падает раз за разом. Причину не выдумываем — она в отчёте выше
                await alerts.call_owner(alerts.RESOURCES, report + f"\n\nЗа последний час — {len(crashes)} аварийных "
                                        "остановки подряд. Перезапустите бота в панели хостинга; если повторится — "
                                        "пришлите этот отчёт, по нему видно, где сбой.", key="crash")
            else:
                await alerts.inform(report, kind="crash")
    except Exception as e:
        logger.warning(f"Не удалось отправить отчёт о сбое: {e}")


async def run() -> None:
    """Главная корутина бота (раньше — main() внутри main._main_safe)."""
    from core.event_bus import Event, event_bus
    from core.funpay_client import FUNPAY_AVAILABLE, funpay_client

    # Переменные окружения (BOT_TOKEN, ADMIN_PASSWORD, GOLDEN_KEY, ...) — для хостингов без консоли.
    # См. utils/env_config.py и HOSTING.md
    from utils.env_config import apply_env_overrides
    apply_env_overrides(logger)
    ensure_configured()

    session, ok = make_session()
    if not ok:
        return
    bot, dp = build_bot_and_dispatcher(session)

    from modules.notifications import set_bot
    set_bot(bot)

    try:
        await bot.set_my_commands(bot_commands())
    except Exception as e:
        logger.warning(f"set_my_commands: {e}")

    from core import simple
    if not simple.on():               # 🟢 простой режим: плагины не загружаем
        from plugins.manager import plugin_manager
        plugin_manager.reload_all()

    # Сторож зависаний + отчёты о сбоях (utils/health.py)
    from utils import health
    health.start()

    # SIGTERM (хостинг пересобирает/останавливает) — дождаться текущей публикации/выдачи (до 20 с),
    # сохранить состояние и выйти (utils/shutdown.py)
    from utils import shutdown
    shutdown.install(asyncio.get_running_loop())

    await start_background_modules()
    await start_funpay_if_configured()

    me = await wait_telegram(bot)
    logger.info(f"Telegram-бот запущен: @{me.username}")
    logger.info(f"FunPayAPI: {'установлен' if FUNPAY_AVAILABLE else 'НЕ установлен'}")

    # BOT_STARTED — Telegram-бот точно подключился, можно уведомлять
    try:
        await event_bus.emit(Event.BOT_STARTED, funpay_client.account if funpay_client.account else None)
    except Exception as e:
        logger.warning(f"Не удалось отправить BOT_STARTED: {e}")
    await start_after_telegram(bot)
    await report_last_crash()

    try:
        await dp.start_polling(bot, handle_signals=False)
    finally:
        # Сначала шлём уведомление в TG, ПОКА сессия живая
        try:
            await event_bus.emit(Event.BOT_STOPPED)
        except Exception as e:
            logger.warning(f"Не удалось отправить BOT_STOPPED: {e}")
        # Потом закрываем всё (все аккаунты мультиаккаунта)
        from core.funpay_client import accounts_manager
        accounts_manager.stop_all()
        try:
            await bot.session.close()
        except Exception:
            pass
        health.mark_clean_shutdown()
        logger.info("Бот остановлен.")


# ─── Пробный запуск (обновление) ────────────────────────────────────────────

SELFTEST_MODULES = (
    "config.settings", "core.state_db", "core.actions", "core.decisions", "core.moderation", "core.refunds",
    "core.reconcile", "core.funpay_client", "modules.ad_orders", "modules.ad_autopost", "modules.ad_fsm",
    "modules.ad_parse", "modules.ad_channel", "modules.ad_publish", "modules.ad_scheduler",
    "modules.work_mode", "modules.lot_texts", "modules.ai_assistant", "modules.auto_lift",
    "modules.online_keeper", "modules.auto_deactivation", "modules.auto_withdraw", "modules.anti_dumping",
    "core.conflict", "core.deal_side", "core.simple", "utils.rich", "utils.keyed_locks", "utils.updater", "utils.update_guard", "utils.tg_backup", "utils.health", "utils.shutdown",
    "core.alerts", "core.breaker", "core.digest", "core.selfcheck", "bot.handlers.alerts",
    "core.shadow", "bot.handlers.shadow",
    "plugins.manager",
)


def selftest() -> int:
    """Всё, что делает старт, кроме сети. Запускается сторожем в папке новой версии (без секретов
    в окружении, с пустой data/) до переключения. 0 — можно переключаться."""
    import importlib
    import time as _t
    t0 = _t.time()
    try:
        for name in SELFTEST_MODULES:
            importlib.import_module(name)
        import_event_modules()
        from config.settings import config_manager
        config_manager.settings.telegram.token = "123456:SELFTEST"     # формат токена, сети нет
        bot, dp = build_bot_and_dispatcher(None)
        assert dp.sub_routers, "обработчики Telegram не подключились"
        cmds = bot_commands()
        assert cmds
        from modules import ad_orders
        db = ad_orders._store().db()
        tables = {r[0] for r in db.query("SELECT name FROM sqlite_master WHERE type='table'")}
        for t in ("orders", "actions", "decisions", "kv"):
            assert t in tables, f"нет таблицы {t}"
        from utils import update_guard
        assert update_guard.OBSERVE_SEC > 0
    except BaseException as e:   # noqa: BLE001 — любой сбой = версия не годится
        import traceback
        print("SELFTEST FAIL:", type(e).__name__, str(e)[:300])
        traceback.print_exc(limit=8)
        return 1
    print(f"SELFTEST OK ({_t.time() - t0:.1f} с)")
    return 0
