# -*- coding: utf-8 -*-
"""Дефект 4: испорченное хранилище не должно стирать заказы и вызывать повторную выдачу."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def _corrupt(folder: Path, *names: str) -> None:
    """Портим файлы хранилища (имитация обрыва записи / сбоя диска)."""
    for name in names:
        p = folder / name
        if p.exists():
            raw = bytearray(p.read_bytes())
            raw[:64] = b"\x00GARBAGE" * 8
            p.write_bytes(bytes(raw))


def _restart():
    from core import state_db
    state_db.close_all()


@pytest.fixture
def store(tmp_path, monkeypatch):
    import modules.ad_orders as ad
    import modules.auto_delivery as dl
    import modules.order_reactions as orx
    from core import state_db
    state_db.close_all()
    state_db.problems.clear()
    monkeypatch.setattr(ad, "STATE_PATH", tmp_path / "ad_orders.json")
    monkeypatch.setattr(orx, "_PAID_DONE_PATH", tmp_path / "paid_replied.json")
    monkeypatch.setattr(dl, "DELIVERED_ORDERS_PATH", tmp_path / "delivered_orders.json")
    yield tmp_path
    state_db.close_all()


def test_corrupt_storage_does_not_wipe_orders(store):
    import modules.ad_orders as ad
    ad._save({"A1": {"order_id": "A1", "ts": 9e9, "status": "waiting"},
              "A2": {"order_id": "A2", "ts": 9e9, "status": "waiting"}})
    _restart()
    _corrupt(store, "ad_orders.json", "state.db")
    _restart()
    ad.update("A1", buyer="Vasya")            # раньше: {} → сохранение стёрло бы все заказы
    _restart()
    assert ad.get("A2") is not None
    assert ad.get("A1") is not None


def test_corrupt_storage_never_delivers_twice(store):
    import modules.auto_delivery as dl
    dl._mark_delivered("ORDER1")
    _restart()
    _corrupt(store, "delivered_orders.json", "state.db")
    _restart()
    assert dl._is_delivered("ORDER1")


def test_corrupt_paid_reply_marks_survive(store):
    import asyncio
    import modules.order_reactions as orx
    assert asyncio.run(orx._first_time("paid", "P1"))
    _restart()
    _corrupt(store, "paid_replied.json", "state.db")
    _restart()
    assert not asyncio.run(orx._first_time("paid", "P1"))


def test_migration_from_real_legacy_json(store):
    """Перенос с настоящей структуры старых файлов; исходники остаются как *.migrated."""
    import asyncio
    import modules.ad_orders as ad
    import modules.auto_delivery as dl
    import modules.order_reactions as orx
    (store / "ad_orders.json").write_text(json.dumps({
        "X1": {"order_id": "X1", "chat_id": 777, "buyer": "Vasya", "lot": "Пост 24ч", "status": "waiting",
               "ts": 9e9, "acc": 0, "post": {"stage": "queued", "publish_at": 1, "images": [], "texts": ["t"]}}},
        ensure_ascii=False), encoding="utf-8")
    (store / "paid_replied.json").write_text(json.dumps({"P9": 1.0, "confirmed:P9": 2.0}), encoding="utf-8")
    (store / "delivered_orders.json").write_text(json.dumps(["D1", "D2"]), encoding="utf-8")
    assert ad.get("X1")["post"]["stage"] == "queued"
    assert not asyncio.run(orx._first_time("paid", "P9"))
    assert not asyncio.run(orx._first_time("confirmed", "P9"))
    assert dl._is_delivered("D2") and not dl._is_delivered("D3")
    for name in ("ad_orders.json", "paid_replied.json", "delivered_orders.json"):
        assert (store / f"{name}.migrated").exists() and not (store / name).exists()


def test_corrupt_legacy_json_is_kept_aside(store):
    import modules.ad_orders as ad
    from core import state_db
    (store / "ad_orders.json").write_text('{"X1": {"order_id": "X1", "ts": 9e9', encoding="utf-8")
    assert ad.get("X1") is None
    assert list(store.glob("ad_orders.json.corrupt-*"))           # не затёрли — отложили
    assert any("ad_orders.json" in p for p in state_db.problems)   # владелец узнает


def test_unreadable_db_raises_instead_of_empty(store, monkeypatch):
    """База не читается → ошибка, а не «заказов нет» (иначе следующее сохранение всё сотрёт)."""
    import modules.ad_orders as ad
    from core import state_db
    ad._save({"A1": {"order_id": "A1", "ts": 9e9}})

    def broken(*a, **k):
        raise state_db.StorageError("диск отвалился")
    db = state_db.db_at(store)
    monkeypatch.setattr(db, "get_doc", broken)
    with pytest.raises(state_db.StorageError):
        ad.update("A1", buyer="x")
    monkeypatch.undo()
