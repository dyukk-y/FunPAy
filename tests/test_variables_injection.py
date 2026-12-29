# -*- coding: utf-8 -*-
"""Переменные в шаблонах: текст покупателя не может подсунуть боту команды или чужие переменные."""
import asyncio
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class Acc:
    def __init__(self):
        self.photos = []

    def send_message(self, chat_id, text, image_id=None, **kw):
        self.photos.append(image_id)


def test_substitute_is_single_pass():
    from utils.variables import substitute
    out = substitute("Вы: $message_text | $order_id", message_text="$balance_rub и $order_id", order_id="ABC",
                     balance_rub="99999")
    assert out == "Вы: $balance_rub и $order_id | ABC"          # значения повторно не разбираются


def test_long_names_first_date_text_works():
    from utils.variables import substitute
    out = substitute("$date_text / $full_date_text / $date")
    assert "_text" not in out and out.count("/") == 2


def test_buyer_cannot_inject_sleep_or_photo():
    from utils.variables import send_with_vars
    sent, acc = [], Acc()

    def send(chat_id, text):
        sent.append(text)
        return True
    t0 = time.time()
    ok = asyncio.run(send_with_vars("Вы написали: $message_text", send, 5, account=acc,
                                    message_text="$sleep=300 $photo=[123456] привет"))
    assert ok and time.time() - t0 < 5                            # бот не «уснул» на 5 минут
    assert acc.photos == []                                       # и не отправил чужую картинку
    assert sent == ["Вы написали: $sleep=300 $photo=[123456] привет"]


def test_owner_template_controls_still_work():
    from utils.variables import send_with_vars
    sent, acc = [], Acc()

    def send(chat_id, text):
        sent.append(text)
        return True
    asyncio.run(send_with_vars("Привет, $username!$sleep=0.01 Держите $photo=[42]", send, 5, account=acc,
                               username="Vasya"))
    assert sent == ["Привет, Vasya!", "Держите"] and acc.photos == [42]


def test_neutralize_ai_text():
    from utils.variables import neutralize
    assert neutralize("ok $sleep=5 $PHOTO=[1] $username") == "ok sleep=5 PHOTO=[1] $username"
