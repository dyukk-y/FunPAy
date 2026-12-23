# -*- coding: utf-8 -*-
"""Дефект 8: таймаут ответа FunPay при отправке — «неизвестно», а не «доставлено»."""
import sys
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

ME = 1


class TimeoutAccount:
    """FunPay принимает запрос, но ответ не доходит (ReadTimeout). delivered — дошло ли сообщение на самом деле."""
    id = ME

    def __init__(self, delivered_first: bool, history_works: bool = True):
        self.delivered_first = delivered_first
        self.history_works = history_works
        self.calls = 0
        self.chat = [NS(id=1, author_id=555, text="Здравствуйте")]

    def send_message(self, cid, text, update_last_saved_message=False):
        self.calls += 1
        if self.calls == 1:
            if self.delivered_first:
                self.chat.append(NS(id=2, author_id=ME, text=text))
            raise requests.exceptions.ReadTimeout("Read timed out. (read timeout=10)")
        self.chat.append(NS(id=10 + self.calls, author_id=ME, text=text))

    def get_chats_histories(self, chats_data, include_runner_context=False):
        if not self.history_works:
            raise requests.exceptions.ConnectionError("нет связи")
        return {next(iter(chats_data)): list(self.chat)}

    def get_chat_history(self, chat_id, *a, **k):
        return self.get_chats_histories({chat_id: None})[chat_id]


@pytest.fixture
def client(monkeypatch):
    import time
    from core.funpay_client import FunPayClient
    monkeypatch.setattr(time, "sleep", lambda s: None)
    cl = FunPayClient()
    cl.acc_cfg = NS(account_id=ME, display_name=lambda: "me", enabled=True)
    return cl


def _own(acc, text):
    return [m for m in acc.chat if m.author_id == ME and m.text == text]


def test_timeout_and_not_delivered_is_resent(client):
    acc = TimeoutAccount(delivered_first=False)
    client.account = acc
    assert client._send_chunk(777, "https://t.me/c/1/10 — реклама в канале.") is True
    assert acc.calls == 2 and len(_own(acc, "https://t.me/c/1/10 — реклама в канале.")) == 1


def test_timeout_but_delivered_is_not_duplicated(client):
    acc = TimeoutAccount(delivered_first=True)
    client.account = acc
    assert client._send_chunk(777, "Ваш ключ: AAAA-BBBB") is True
    assert acc.calls == 1 and len(_own(acc, "Ваш ключ: AAAA-BBBB")) == 1


def test_timeout_history_unavailable_resends(client):
    """Проверить не смогли — лучше повторить (покупатель обязан получить ссылку/ключ)."""
    acc = TimeoutAccount(delivered_first=False, history_works=False)
    client.account = acc
    assert client._send_chunk(777, "Ссылка на пост") is True
    assert acc.calls == 2


def test_string_chat_id_history_lookup(client):
    acc = TimeoutAccount(delivered_first=True)
    client.account = acc
    assert client._send_chunk("users-1-555", "Текст") is True and acc.calls == 1
