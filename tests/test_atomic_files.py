# -*- coding: utf-8 -*-
"""Файлы состояния пишутся атомарно: сбой посреди записи оставляет старый файл целиком, без обрезков
и без временных файлов. Раньше обрезанный JSON читался как «пусто»: бот забывал выключенные им лоты
(они оставались выключенными навсегда) и заново приветствовал всех покупателей."""
import json
import os

import pytest

from utils import atomic


def _crash_on_replace(monkeypatch):
    def boom(src, dst):
        raise OSError("kill -9 посреди записи")
    monkeypatch.setattr(atomic.os, "replace", boom)


def test_write_is_all_or_nothing(tmp_path, monkeypatch):
    tmp_path = tmp_path / "own"                                    # общая фикстура кладёт в tmp_path свои папки
    p = tmp_path / "state.json"
    atomic.write_json(p, {"a": 1})
    _crash_on_replace(monkeypatch)
    with pytest.raises(OSError):
        atomic.write_json(p, {"a": 2, "big": "x" * 100_000})
    assert json.loads(p.read_text(encoding="utf-8")) == {"a": 1}
    assert os.listdir(tmp_path) == ["state.json"]                 # временный файл убран


def test_write_creates_folder_and_replaces(tmp_path):
    p = tmp_path / "new" / "f.txt"
    atomic.write_text(p, "один")
    atomic.write_text(p, "два")
    assert p.read_text(encoding="utf-8") == "два"


@pytest.mark.parametrize("mod, path_attr, save, data", [
    ("modules.auto_deactivation", "DEACT_PATH", "_save", [{"lot_id": "1", "acc": 0}]),
    ("modules.auto_greeting", "GREETED_PATH", "_save_greeted", {"chat1": 1.0}),
    ("modules.auto_withdraw", "STATE_PATH", "_save_state", {"last": "2026-12-01"}),
])
def test_state_files_survive_crash_mid_write(tmp_path, monkeypatch, mod, path_attr, save, data):
    import importlib
    m = importlib.import_module(mod)
    tmp_path = tmp_path / "own"
    tmp_path.mkdir()
    p = tmp_path / "state.json"
    monkeypatch.setattr(m, path_attr, p)
    getattr(m, save)(data)
    before = p.read_text(encoding="utf-8")
    _crash_on_replace(monkeypatch)
    with pytest.raises(OSError):
        getattr(m, save)({"другое": True} if isinstance(data, dict) else [])
    assert p.read_text(encoding="utf-8") == before
    assert os.listdir(tmp_path) == ["state.json"]


def test_plugin_storage_survives_crash(tmp_path, monkeypatch):
    from plugins.api import PluginStorage
    st = PluginStorage.__new__(PluginStorage)
    st._plugin_id, st._path, st._cache = "p", tmp_path / "plugin.json", {"k": 1}
    st._save()
    _crash_on_replace(monkeypatch)
    st._cache = {"k": 2}
    st._save()                                                     # ошибка записи только в журнал
    assert json.loads(st._path.read_text(encoding="utf-8")) == {"k": 1}


def test_greeted_file_does_not_grow_forever(tmp_path, monkeypatch):
    import asyncio
    import time as _t
    from types import SimpleNamespace
    from config.settings import config_manager
    import modules.auto_greeting as g
    from core import deal_side
    st = config_manager.settings
    monkeypatch.setattr(st.auto_greeting, "enabled", True)
    monkeypatch.setattr(st.auto_greeting, "cooldown_days", 2)
    monkeypatch.setattr(st.auto_greeting, "ignore_system_messages", False)
    monkeypatch.setattr(g, "GREETED_PATH", tmp_path / "greeted.json")
    sent = []

    async def fake_send(text, send, chat_id, **kw):
        sent.append(chat_id)
        return True

    async def may_answer(message, client=None):
        return True
    monkeypatch.setattr(g, "send_with_vars", fake_send)
    monkeypatch.setattr(deal_side, "bot_may_answer", may_answer)
    monkeypatch.setattr(g.accounts_manager, "client_for",
                        lambda m: SimpleNamespace(send_message=None, account=None, own_id=1))
    now = _t.time()
    g._save_greeted({str(i): now - 30 * 86400 for i in range(5000)} | {"fresh": now - 3600})
    m = SimpleNamespace(id=5, chat_id=777, chat_name="Buyer", author="Buyer", author_id=2, text="Привет", by_bot=False)
    asyncio.run(g.greet_on_message(m))
    left = g._load_greeted()
    assert sent == [777] and set(left) == {"fresh", "777"}            # месячной давности отметки выброшены
    asyncio.run(g.greet_on_message(m))
    assert sent == [777]                                               # пауза 2 дня по-прежнему действует


def test_auto_restore_survives_one_bad_lot(tmp_path, monkeypatch):
    """Ошибка на одном лоте не останавливает возврат в продажу остальных и сам цикл."""
    import asyncio
    import modules.auto_deactivation as d
    import modules.auto_delivery as ad
    from config.settings import config_manager
    monkeypatch.setattr(config_manager.settings.auto_restore, "enabled", True)
    monkeypatch.setattr(d, "DEACT_PATH", tmp_path / "deact.json")
    d._save([{"lot_id": "1", "acc": 0}, {"lot_id": "2", "acc": 0}])
    monkeypatch.setattr(d.accounts_manager, "connected_clients", lambda: [object()])

    def keys(lot_id):
        if lot_id == "1":
            raise ValueError("битый файл ключей")
        return 5
    monkeypatch.setattr(ad, "get_remaining_keys", keys)
    activated = []

    async def activate(lot_id, client=None):
        activated.append(lot_id)
    monkeypatch.setattr(d, "activate_lot", activate)
    r = d.AutoRestore()
    r._running = True

    async def stop_after_first(sec):
        r._running = False
    monkeypatch.setattr(d.asyncio, "sleep", stop_after_first)
    asyncio.run(r._loop())
    assert activated == ["2"]
