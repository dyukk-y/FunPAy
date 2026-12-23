# -*- coding: utf-8 -*-
"""Настоящий диспетчер Telegram-бота для тестов (тот же порядок роутеров, что в main.py).
Роутеры aiogram — по одному на процесс, поэтому диспетчер собирается один раз и переиспользуется
всеми модулями тестов; настройки (админ, сохранение) подменяются на время каждого модуля."""
import asyncio
import time
from typing import Any, List

from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import Message, Update

ADMIN, STRANGER = 111, 222


class RecSession(BaseSession):
    """Вместо Telegram: запоминает вызовы и отвечает правдоподобно."""

    def __init__(self):
        super().__init__()
        self.calls: List[Any] = []
        self._mid = 5000

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        name = type(method).__name__
        if name in ("SendMessage", "EditMessageText", "SendDocument", "SendPhoto"):
            self._mid += 1
            return Message.model_validate({
                "message_id": self._mid, "date": int(time.time()),
                "chat": {"id": int(getattr(method, "chat_id", ADMIN) or ADMIN), "type": "private"},
                "text": getattr(method, "text", None) or "x"}, context={"bot": bot})
        return True

    async def stream_content(self, *a, **k):  # pragma: no cover
        yield b""

    async def close(self):
        pass

    def texts(self) -> List[str]:
        out = []
        for m in self.calls:
            t = getattr(m, "text", None)
            if t:
                out.append(t)
        return out


_built: dict = {}


def _harness() -> dict:
    if not _built:
        from bot.dispatcher import setup_dispatcher
        session = RecSession()
        bot = Bot("123:ABC", session=session)
        _built.update(session=session, bot=bot, loop=asyncio.new_event_loop(), n=[0],
                      dp=setup_dispatcher(Dispatcher(storage=MemoryStorage())))
    return _built


def tg_env():
    """Тело фикстуры: настоящий диспетчер с админом ADMIN; ошибки обработчиков — в t.errors."""
    from config.settings import config_manager
    import utils.error_reporter as er

    h = _harness()
    session, bot, dp, loop, n = h["session"], h["bot"], h["dp"], h["loop"], h["n"]
    s = config_manager.settings.telegram
    saved = (list(s.admin_ids), config_manager.save)
    s.admin_ids[:] = [ADMIN]
    config_manager.save = lambda: None

    errors = []
    orig_report = er.report_error

    async def fake_report(e, context="", show_traceback=True):
        errors.append(f"{context}: {e!r}")
    er.report_error = fake_report

    from bot.middleware import StrangerThrottle
    throttle = next(m for m in dp.message.outer_middleware._middlewares if isinstance(m, StrangerThrottle))
    flags = {"throttle": False}              # по умолчанию тесты не упираются в «10 сообщений в минуту»

    def send(update: dict):
        n[0] += 1
        if not flags["throttle"]:
            throttle._seen.clear()
        session.calls.clear()
        loop.run_until_complete(dp.feed_update(bot, Update.model_validate({"update_id": n[0], **update},
                                                                            context={"bot": bot})))
        return session

    def text(t: str, uid: int = ADMIN, chat: dict = None, first_name: str = "U"):
        msg = {"message_id": 100 + n[0], "date": int(time.time()), "text": t,
               "chat": chat or {"id": uid, "type": "private"},
               "from": {"id": uid, "is_bot": False, "first_name": first_name}}
        if t.startswith("/"):
            msg["entities"] = [{"type": "bot_command", "offset": 0, "length": len(t.split()[0])}]
        return send({"message": msg})

    def click(data: str, uid: int = ADMIN):
        return send({"callback_query": {
            "id": str(n[0]), "chat_instance": "1", "data": data,
            "from": {"id": uid, "is_bot": False, "first_name": "U"},
            "message": {"message_id": 1, "date": int(time.time()), "text": "menu",
                        "chat": {"id": uid, "type": "private"}}}})

    class T:
        pass
    t = T()
    t.text, t.click, t.errors, t.dp, t.bot, t.loop = text, click, errors, dp, bot, loop
    t.throttle, t.flags = throttle, flags
    try:
        yield t
    finally:
        throttle._seen.clear()
        er.report_error = orig_report
        s.admin_ids[:] = saved[0]
        config_manager.save = saved[1]
