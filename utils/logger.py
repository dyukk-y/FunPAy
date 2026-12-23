"""
Логгер на базе loguru. Формат — как у FunPayCardinal:
    [29-04-2026 17:07:00]> I: Сообщение

I = INFO, W = WARNING, E = ERROR, D = DEBUG, C = CRITICAL
"""
from __future__ import annotations

import logging
import os
import re
import sys
from pathlib import Path

from loguru import logger

LOG_DIR = Path(__file__).resolve().parent.parent / "data" / "logs"
LOG_DIR.mkdir(parents=True, exist_ok=True)


# Сокращения уровней — Cardinal-стиль
_LEVEL_SHORT = {
    "DEBUG":    "D",
    "INFO":     "I",
    "WARNING":  "W",
    "ERROR":    "E",
    "CRITICAL": "C",
    "TRACE":    "T",
    "SUCCESS":  "I",
}


# Шум который подавляется в консоли (в файл всё пишется)
_NOISE_PHRASES = (
    # FunPayAPI
    "Не удалось получить истории чатов",
    "не удалось получить истории чатов",
    "превышено кол-во попыток",
    "SEND_MESSAGE RESPONSE",

    # Прокси / сеть — это нормальные обрывы при простое
    "Удаленный хост принудительно разорвал",
    "Подключение к сети было разорвано",
    "недоступного хоста",
    "Cannot connect to proxy",
    "ProxyError",
    "ConnectionResetError",
    "ConnectionAbortedError",
    "WinError 1236",
    "WinError 10053",
    "WinError 10054",
    "WinError 10065",
    "Failed to establish a new connection",
    "Failed to fetch updates",
    "Sleep for ",
    "Connection established",
    "tryings = ",
    "ClientOSError",
    "TelegramNetworkError",
    "Retrying (Retry",
)


def _filter_console_noise(record):
    """Скрывает шумные сообщения из консоли (в файл пишется всё)."""
    msg = str(record["message"])
    if any(p in msg for p in _NOISE_PHRASES):
        return False
    return True


def _cardinal_format(record):
    """
    Формат: [29-04-2026 17:07:00]> I: Сообщение
    """
    level_short = _LEVEL_SHORT.get(record["level"].name, record["level"].name[0])
    record["extra"]["level_short"] = level_short
    return (
        "<green>[{time:DD-MM-YYYY HH:mm:ss}]></green> "
        "<level>{extra[level_short]}: {message}</level>\n"
    )


class _StdlibToLoguru(logging.Handler):
    """Перенаправляет stdlib-логи (FunPayAPI, urllib3, asyncio) в loguru."""
    def emit(self, record: logging.LogRecord) -> None:
        try:
            level = logger.level(record.levelname).name
        except Exception:
            level = record.levelno
        msg = record.getMessage()

        # Понижаем уровень шумных сообщений до DEBUG (видны только в файле)
        if any(p in msg for p in _NOISE_PHRASES):
            level = "DEBUG"

        depth = 2
        frame = logging.currentframe()
        while frame and frame.f_code.co_filename == logging.__file__:
            frame = frame.f_back
            depth += 1
        logger.opt(depth=depth, exception=record.exc_info).log(level, msg)


HIDDEN = "‹скрыто›"
_CRED_IN_URL = re.compile(r"(://)[^/\s:@]+:[^/\s@]+@")          # http://логин:пароль@хост


def _secret_values() -> list:
    """Точные значения секретов из настроек и окружения — их не должно быть ни в одной строке лога."""
    vals = [os.environ.get(k, "") for k in ("BOT_TOKEN", "BACKUP_KEY", "GOLDEN_KEY", "ADMIN_PASSWORD", "FUNPAY_PROXY")]
    try:
        from config.settings import config_manager
        st = config_manager.settings
        fp = st.funpay
        for acc in [fp] + list(fp.accounts or []):
            vals += [acc.golden_key, acc.proxy]
            if "@" in (acc.proxy or ""):
                vals.append(acc.proxy.split("@", 1)[0])           # логин:пароль отдельно
        vals += [st.ai.api_key, st.auto_withdraw.payment_details, st.telegram.twofa_secret, st.telegram.token]
    except Exception:
        pass
    return sorted({v.strip() for v in vals if v and len(v.strip()) >= 6}, key=len, reverse=True)


_cache = {"t": -1e9, "v": []}


def _secrets_cached() -> list:
    import time
    now = time.monotonic()
    if now - _cache["t"] > 5:                               # настройки меняются редко — пересобираем раз в 5 с
        _cache["v"], _cache["t"] = _secret_values(), now
    return _cache["v"]


def redact(text: str) -> str:
    out = _CRED_IN_URL.sub(r"\1" + HIDDEN + "@", text)
    for v in _secrets_cached():
        if v in out:
            out = out.replace(v, HIDDEN)
    return out


def _redact_record(record) -> None:
    try:
        record["message"] = redact(record["message"])
    except Exception:
        pass


def setup_logger(level: str = "INFO", log_dir: Path = None) -> None:
    """Настраивает loguru: в консоль INFO+ Cardinal-стиль, в файл DEBUG+ с ротацией.

    Секреты: diagnose/backtrace выключены (иначе loguru печатает в трейсе значения переменных — golden_key,
    токены), а точные значения секретов из настроек заменяются на «‹скрыто›» в каждой строке."""
    logger.remove()
    logger.configure(patcher=_redact_record)
    logger.add(
        sys.stderr,
        level=level,
        format=_cardinal_format,
        colorize=True,
        filter=_filter_console_noise,
        backtrace=False,
        diagnose=False,
    )
    logger.add(
        (log_dir or LOG_DIR) / "bot.log",
        backtrace=False,
        diagnose=False,
        level="DEBUG",
        rotation="10 MB",
        retention=5,   # форк: не больше 5 старых файлов (было 14 дней — на маленьком диске хостинга это сотни МБ)
        compression="zip",
        encoding="utf-8",
        format="{time:YYYY-MM-DD HH:mm:ss} | {level: <8} | {name}:{function}:{line} - {message}",
    )

    # Перенаправляем stdlib logging (FunPayAPI, urllib3, requests) в loguru
    handler = _StdlibToLoguru()
    logging.basicConfig(handlers=[handler], level=0, force=True)
    for noisy in ("urllib3", "requests", "asyncio", "aiohttp"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


__all__ = ["logger", "setup_logger"]
