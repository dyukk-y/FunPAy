# -*- coding: utf-8 -*-
"""Telegram-бот целиком: настоящий диспетчер (тот же порядок роутеров, что в main.py),
команды и кнопки доходят до своих обработчиков и не падают."""
import asyncio
import sys
import time
from pathlib import Path
from typing import Any, List

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from aiogram import Bot, Dispatcher  # noqa: E402
from aiogram.client.session.base import BaseSession  # noqa: E402
from aiogram.fsm.storage.memory import MemoryStorage  # noqa: E402
from aiogram.types import Message, Update  # noqa: E402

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


@pytest.fixture(scope="module")
def tg():
    from bot.dispatcher import setup_dispatcher
    from config.settings import config_manager

    s = config_manager.settings.telegram
    saved = (list(s.admin_ids), config_manager.save)
    s.admin_ids[:] = [ADMIN]
    config_manager.save = lambda: None

    errors = []
    import utils.error_reporter as er
    orig_report = er.report_error

    async def fake_report(e, context="", show_traceback=True):
        errors.append(f"{context}: {e!r}")
    er.report_error = fake_report

    session = RecSession()
    bot = Bot("123:ABC", session=session)
    dp = setup_dispatcher(Dispatcher(storage=MemoryStorage()))
    loop = asyncio.new_event_loop()
    n = [0]

    def send(update: dict):
        n[0] += 1
        session.calls.clear()
        loop.run_until_complete(dp.feed_update(bot, Update.model_validate({"update_id": n[0], **update},
                                                                            context={"bot": bot})))
        return session

    def text(t: str, uid: int = ADMIN):
        msg = {"message_id": 100 + n[0], "date": int(time.time()), "text": t,
               "chat": {"id": uid, "type": "private"}, "from": {"id": uid, "is_bot": False, "first_name": "U"}}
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
    yield t
    er.report_error = orig_report
    s.admin_ids[:] = saved[0]
    config_manager.save = saved[1]
    loop.close()


def test_start_reaches_handler(tg):
    assert any("Help Funpay by yasha" in x for x in tg.text("/start").texts())
    assert any("Help Funpay by yasha" in x for x in tg.text("/menu").texts())


def test_stranger_gets_password_prompt(tg):
    assert any("Доступ запрещён" in x for x in tg.text("/start", uid=STRANGER).texts())


def test_command_cancels_waiting_input(tg):
    from aiogram.fsm.storage.base import StorageKey
    from bot.states import SetupStates
    key = StorageKey(bot_id=tg.bot.id, chat_id=ADMIN, user_id=ADMIN)
    tg.loop.run_until_complete(tg.dp.storage.set_state(key, SetupStates.waiting_golden_key))
    out = tg.text("/menu").texts()
    assert any("Help Funpay by yasha" in x for x in out)
    assert not any("Некорректный формат" in x for x in out)
    assert tg.loop.run_until_complete(tg.dp.storage.get_state(key)) is None


@pytest.mark.parametrize("cmd", ["/ads", "/sales", "/lots", "/auto", "/manual", "/auto", "/balance", "/profile"])
def test_commands_answer(tg, cmd):
    tg.errors.clear()
    s = tg.text(cmd)
    assert s.calls and not tg.errors, tg.errors


@pytest.mark.parametrize("data", ["menu:main", "menu:more", "wm:menu", "ad:menu", "ad:texts", "sb:main",
                                  "sb:kb:0", "sb:autoall", "lt:main", "gk:ask", "gk:cancel"])
def test_buttons_answer(tg, data):
    tg.errors.clear()
    s = tg.click(data)
    assert s.calls and not tg.errors, tg.errors
