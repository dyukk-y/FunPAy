"""Атомарная запись файла: временный файл в той же папке → fsync → os.replace.

Сбой посреди записи (kill -9, перезапуск хостинга, кончилось место) оставляет либо старый файл целиком,
либо новый целиком, но никогда — обрезанный. Обрезанный JSON читался как «пусто», и бот забывал, какие лоты
выключил сам (они оставались выключенными навсегда), кого уже поприветствовал (приветствовал снова) и т.п.
"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any, Union


def write_text(path: Union[str, Path], text: str, encoding: str = "utf-8") -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding=encoding) as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_json(path: Union[str, Path], data: Any, **dumps_kwargs) -> None:
    write_text(path, json.dumps(data, **dumps_kwargs))
