"""
⛑ Предохранитель на ошибки (раздел 4.8 задания): FunPay, Telegram и ИИ.

Сервис отвечает ошибками подряд (упал, режет по 429, сеть легла) — бот не долбит его запросами,
а делает паузу: 30 с, затем 1, 2, 4 … до 10 минут. Первый же успешный ответ закрывает
предохранитель. Действия при этом не теряются: очередь (core/actions.py) повторит их, когда пауза
кончится; ИИ при открытом предохранителе считается недоступным (пост ждёт проверки, вопрос — в сводку).
"""
from __future__ import annotations

import time
from typing import Dict, Optional

from utils.logger import logger

THRESHOLD = 5            # столько ошибок подряд — открыть
BASE_PAUSE = 30
MAX_PAUSE = 600


class Breaker:
    def __init__(self, name: str, threshold: Optional[int] = None, base: float = BASE_PAUSE, cap: float = MAX_PAUSE):
        self.name, self._threshold, self.base, self.cap = name, threshold, base, cap
        self.fails = 0
        self.trips = 0
        self.open_until = 0.0
        self.last_error = ""
        self.opened_total = 0

    @property
    def threshold(self) -> int:
        return self._threshold if self._threshold is not None else THRESHOLD

    def allow(self) -> bool:
        return time.time() >= self.open_until

    def remaining(self) -> float:
        return max(0.0, self.open_until - time.time())

    def ok(self) -> None:
        if self.trips:
            logger.info(f"⛑ {self.name}: снова отвечает — предохранитель закрыт")
        self.fails = 0
        self.trips = 0

    def fail(self, err: str = "") -> None:
        self.fails += 1
        self.last_error = (err or "")[:200]
        if self.fails < self.threshold:
            return
        pause = min(self.base * (2 ** self.trips), self.cap)
        self.open_until = time.time() + pause
        self.trips += 1
        self.opened_total += 1
        self.fails = 0
        logger.warning(f"⛑ {self.name}: {self.threshold} ошибок подряд ({self.last_error}) — пауза {int(pause)} с")

    def state(self) -> dict:
        return {"open": not self.allow(), "remaining": int(self.remaining()), "fails": self.fails,
                "trips": self.trips, "opened_total": self.opened_total, "last_error": self.last_error}


FUNPAY, TELEGRAM, AI = "funpay", "telegram", "ai"
_breakers: Dict[str, Breaker] = {n: Breaker(n) for n in (FUNPAY, TELEGRAM, AI)}


def get(name: str) -> Breaker:
    if name not in _breakers:
        _breakers[name] = Breaker(name)
    return _breakers[name]


def allow(name: str) -> bool:
    return get(name).allow()


def ok(name: str) -> None:
    get(name).ok()


def fail(name: str, err: str = "") -> None:
    get(name).fail(err)


def states() -> Dict[str, dict]:
    return {n: b.state() for n, b in _breakers.items()}


def reset() -> None:
    for n in list(_breakers):
        _breakers[n] = Breaker(n)


def domain_of(kind: str) -> str:
    """Чей сервис у действия очереди: fp_* — FunPay, tg_* — Telegram."""
    if kind.startswith("fp_"):
        return FUNPAY
    if kind.startswith("tg_"):
        return TELEGRAM
    return ""
