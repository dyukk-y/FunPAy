"""Замки «по ключу» (заказ, чат, лот), которые не копятся вечно.

Раньше это был ``defaultdict(asyncio.Lock)``: по замку на каждый заказ и чат за всё время работы.
Здесь свободные замки (никто не держит и не ждёт) убираются, когда их становится больше ``limit``.

Безопасно для шаблона ``async with locks[key]:``: между выдачей замка и его захватом нет точки
переключения задач (захват свободного замка без очереди не уступает управление), поэтому убрать
замок, который вот-вот захватят, невозможно. Держать ссылку на замок и захватывать его позже, после
другого ``await``, нельзя — так в коде и не делается.
"""
from __future__ import annotations

import asyncio
from typing import Dict, Hashable


class KeyedLocks:
    def __init__(self, limit: int = 256):
        self.limit = limit
        self._d: Dict[Hashable, asyncio.Lock] = {}

    def __getitem__(self, key: Hashable) -> asyncio.Lock:
        lk = self._d.get(key)
        if lk is None:
            if len(self._d) >= self.limit:
                self.prune()
            lk = self._d[key] = asyncio.Lock()
        return lk

    def prune(self) -> int:
        """Убрать свободные замки. → сколько убрано."""
        free = [k for k, lk in self._d.items() if not lk.locked() and not getattr(lk, "_waiters", None)]
        for k in free:
            del self._d[k]
        return len(free)

    def __len__(self) -> int:
        return len(self._d)

    def __contains__(self, key: Hashable) -> bool:
        return key in self._d

    def clear(self) -> None:
        self._d.clear()
