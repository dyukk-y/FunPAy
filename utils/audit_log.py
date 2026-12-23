"""
Журнал действий — кто что нажимал, писал, отвечал.

Все действия пишутся в data/logs/audit.log (отдельный файл, чтобы не мешался
с основными логами). Формат:

    2026-04-26 17:45:33 | user=12345 | role=admin | action=BUTTON_CLICK | data=core:t:auto_lift
    2026-04-26 17:45:40 | user=12345 | role=admin | action=COMMAND | data=/menu
    2026-04-26 17:46:15 | user=12345 | role=admin | action=QUICK_REPLY | chat_id=987 | text="Спасибо за заказ!"
    2026-04-26 17:50:00 | user=12345 | role=admin | action=LOGIN | ip=1.2.3.4
"""
from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Any, Optional

from utils.logger import logger

AUDIT_PATH = Path(__file__).resolve().parent.parent / "data" / "logs" / "audit.log"
AUDIT_PATH.parent.mkdir(parents=True, exist_ok=True)
MAX_BYTES = 2 * 1024 * 1024          # больше — переименовываем в audit.log.1 (одна старая копия)
HIDDEN = "‹скрыто›"

# Похожее на секрет не пишем даже в журнал на диске: golden_key, токены, ключи ИИ,
# логин:пароль@хост, номера карт. Ввод в «секретных» шагах (пароль, ключи, реквизиты)
# middleware скрывает целиком ещё до этой функции.
_SECRET_RX = [
    re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{30,}\b"),                     # токен бота
    re.compile(r"\bsk-[A-Za-z0-9_-]{10,}"),                              # ключи ИИ (sk-…, sk-ant-…)
    re.compile(r"\b\S+:\S+@\S+"),                                       # логин:пароль@хост (прокси)
    re.compile(r"\b(?=[A-Za-z0-9_-]*\d)(?=[A-Za-z0-9_-]*[A-Za-z])[A-Za-z0-9_-]{20,}\b"),  # длинные токены, golden_key
    re.compile(r"\b(?:\d[ -]?){13,19}\b"),                               # номера карт
]


def redact(text: str) -> str:
    """Текст для журнала: всё, что похоже на секрет, заменено на «‹скрыто›»."""
    out = text or ""
    for rx in _SECRET_RX:
        out = rx.sub(HIDDEN, out)
    return out


def _user_role(user_id: int) -> str:
    """Возвращает роль юзера: admin / manager / unknown."""
    from config.settings import config_manager
    s = config_manager.settings.telegram
    if user_id in s.admin_ids:
        return "admin"
    if user_id in s.manager_ids:
        return "manager"
    return "unknown"


def audit(
    user_id: int,
    action: str,
    *,
    data: str = "",
    chat_id: Any = "",
    text: str = "",
    extra: Optional[str] = None,
) -> None:
    """
    Записывает действие в журнал.

    Args:
        user_id: TG user id
        action: COMMAND / BUTTON_CLICK / TEXT / QUICK_REPLY / LOGIN / LOGOUT /
                CONFIG_CHANGE / PLUGIN_TOGGLE / PHOTO_UPLOAD и т.д.
        data: основные данные действия (callback_data, имя команды, ключ настройки)
        chat_id: id чата FunPay (для отправок в FunPay)
        text: текст сообщения (обрежется до 200 символов)
        extra: любая доп. информация
    """
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    role = _user_role(user_id)
    parts = [
        ts,
        f"user={user_id}",
        f"role={role}",
        f"action={action}",
    ]
    if data:
        parts.append(f"data={data}")
    if chat_id:
        parts.append(f"chat_id={chat_id}")
    if text:
        # Усекаем длинный текст, экранируем переводы строк
        text = redact(text)
        snippet = (text[:200] + "...") if len(text) > 200 else text
        snippet = snippet.replace("\n", "\\n").replace("\r", "")
        parts.append(f'text="{snippet}"')
    if extra:
        parts.append(extra)

    line = " | ".join(parts) + "\n"
    try:
        _rotate_if_big()
        with AUDIT_PATH.open("a", encoding="utf-8") as f:
            f.write(line)
    except Exception as e:
        # Не падаем если не смогли записать
        logger.debug(f"audit log write failed: {e}")


def _rotate_if_big() -> None:
    try:
        if AUDIT_PATH.stat().st_size > MAX_BYTES:
            os.replace(AUDIT_PATH, AUDIT_PATH.with_name(AUDIT_PATH.name + ".1"))
    except FileNotFoundError:
        pass
    except OSError as e:
        logger.debug(f"audit: ротация: {e}")


def read_recent(lines: int = 50) -> str:
    """Последние N строк журнала (для /audit). Читаем только хвост файла, а не весь."""
    if not AUDIT_PATH.exists():
        return "Журнал пуст."
    try:
        with AUDIT_PATH.open("rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 64 * 1024))
            data = f.read().decode("utf-8", "replace")
        tail = data.splitlines()[-lines:]
        return "\n".join(tail) + ("\n" if tail else "") if tail else "Журнал пуст."
    except Exception as e:
        return f"Не удалось прочитать журнал: {e}"


_TEXT_RX = re.compile(r'text="(.*)"$')


def _scrub_line(line: str) -> str:
    body = line.rstrip("\n")
    if "action=LOGIN_FAIL" in body:
        body = re.sub(r"attempted=\S+", f"attempted={HIDDEN}", body)
    m = _TEXT_RX.search(body)
    if m:
        # Ввод неавторизованного (это и есть пароль при входе) скрываем целиком, остальное — по шаблонам
        repl = HIDDEN if ("role=unknown" in body and "action=TEXT" in body) else redact(m.group(1))
        body = body[:m.start(1)] + repl + body[m.end(1):]
    return body + "\n"


def scrub_existing() -> int:
    """Один раз после обновления: убрать из старого журнала пароли и ключи, которые туда успели
    попасть до маскировки. → сколько строк изменено."""
    changed = 0
    for path in (AUDIT_PATH, AUDIT_PATH.with_name(AUDIT_PATH.name + ".1")):
        if not path.exists():
            continue
        tmp = path.with_name(path.name + ".tmp")
        try:
            with path.open("r", encoding="utf-8", errors="replace") as src, tmp.open("w", encoding="utf-8") as dst:
                for line in src:
                    new = _scrub_line(line)
                    changed += new != line
                    dst.write(new)
            os.replace(tmp, path)
        except OSError as e:
            logger.warning(f"audit: очистка старого журнала не удалась: {e}")
            try:
                tmp.unlink()
            except OSError:
                pass
    return changed
