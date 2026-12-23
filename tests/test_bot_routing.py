# -*- coding: utf-8 -*-
"""Telegram-бот целиком: настоящий диспетчер (тот же порядок роутеров, что в main.py),
команды и кнопки доходят до своих обработчиков и не падают."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.tgkit import ADMIN, STRANGER, tg_env  # noqa: E402  (общий диспетчер — один на процесс)


@pytest.fixture(scope="module")
def tg():
    yield from tg_env()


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
