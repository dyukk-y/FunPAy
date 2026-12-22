"""
🛑 Штатная остановка без потерь (SIGTERM от хостинга при пересборке/остановке).

Раньше SIGTERM мгновенно завершал процесс (os._exit) — даже посреди публикации поста
или выдачи товара. Теперь:
  1. Новые необратимые действия (публикация, удаление, выдача) не начинаются.
  2. Текущие — дожидаемся (до SHUTDOWN_GRACE_SEC, по умолчанию 20 с).
  3. Останавливаем опрос FunPay, делаем копию базы, отмечаем штатную остановку, выходим.
Через grace + 5 с выходим в любом случае (страховочный таймер).

Использование в коде:
    async with shutdown.critical("публикация #ID"):
        ...                      # это действие SIGTERM дождётся
    if shutdown.stopping(): ...  # не начинать новое
"""
from __future__ import annotations

import asyncio
import os
import threading
import time
from contextlib import asynccontextmanager
from typing import Dict

from utils.logger import logger

_stopping = False
_active: Dict[int, str] = {}
_seq = 0
_lock = threading.Lock()


def grace_sec() -> float:
    try:
        return max(1.0, float(os.environ.get("SHUTDOWN_GRACE_SEC") or 20))
    except ValueError:
        return 20.0


def stopping() -> bool:
    return _stopping


def active() -> list:
    with _lock:
        return list(_active.values())


@asynccontextmanager
async def critical(name: str):
    """Действие, которое нельзя обрывать на середине (SIGTERM подождёт его окончания)."""
    global _seq
    with _lock:
        _seq += 1
        key = _seq
        _active[key] = name
    try:
        yield
    finally:
        with _lock:
            _active.pop(key, None)


def _hard_exit(code: int) -> None:
    try:
        import logging
        logging.shutdown()
    except Exception:
        pass
    os._exit(code)


def _mark_clean() -> None:
    from utils.health import mark_clean_shutdown
    mark_clean_shutdown()


async def graceful_exit(code: int = 0, timeout: float = None) -> None:
    """Дождаться текущих действий, сохранить состояние и выйти."""
    global _stopping
    if _stopping and timeout is None:
        return
    _stopping = True
    timeout = grace_sec() if timeout is None else timeout
    guard = threading.Timer(timeout + 5, _hard_exit, args=(code,))
    guard.daemon = True
    guard.start()
    names = active()
    if names:
        logger.info(f"🛑 Остановка: дожидаюсь текущих действий ({', '.join(names)}), до {int(timeout)} с")
    t0 = time.monotonic()
    while active() and time.monotonic() - t0 < timeout:
        await asyncio.sleep(0.1)
    left = active()
    if left:
        logger.warning(f"🛑 Не дождался за {int(timeout)} с: {', '.join(left)} — выхожу (после запуска продолжу)")
    try:
        from core.funpay_client import accounts_manager
        accounts_manager.stop_all()
    except Exception as e:
        logger.debug(f"shutdown: stop_all: {e}")
    try:
        from core import state_db
        for db in list(state_db._dbs.values()):        # только открытые базы — новых файлов не создаём
            if db._conn is not None:
                db.maybe_backup(force=True)
        state_db.close_all()
    except Exception as e:
        logger.debug(f"shutdown: state_db: {e}")
    try:
        _mark_clean()
    except Exception as e:
        logger.debug(f"shutdown: mark_clean: {e}")
    logger.info("🛑 Бот остановлен штатно.")
    guard.cancel()
    _hard_exit(code)


def install(loop: asyncio.AbstractEventLoop) -> None:
    """SIGTERM → штатная остановка в главном цикле (вызвать внутри запущенного цикла)."""
    import signal

    def on_term(*_a) -> None:
        loop.call_soon_threadsafe(lambda: loop.create_task(graceful_exit()))
    try:
        loop.add_signal_handler(signal.SIGTERM, on_term)
    except (NotImplementedError, RuntimeError, ValueError):
        try:
            signal.signal(signal.SIGTERM, lambda s, f: on_term())
        except Exception as e:
            logger.debug(f"shutdown.install: {e}")


def _reset_for_tests() -> None:
    global _stopping
    _stopping = False
    with _lock:
        _active.clear()
