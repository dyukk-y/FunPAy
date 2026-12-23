# -*- coding: utf-8 -*-
"""Резервная копия заказов рекламы в Telegram: хостинг стёр data/ — бот восстанавливает всё."""
import asyncio
import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class Bot:
    def __init__(self):
        self.pinned = None
        self.files = {}
        self.calls = []

    async def get_chat(self, chat_id):
        return NS(pinned_message=self.pinned)

    async def send_document(self, chat_id, file, caption=None, **kw):
        self.calls.append("send")
        self.files["f1"] = file.data
        self.last_name = file.filename
        return NS(message_id=77, document=NS(file_id="f1", file_name=file.filename))

    async def pin_chat_message(self, chat_id, mid, **kw):
        self.calls.append("pin")
        self.pinned = NS(message_id=mid, document=NS(file_name=self.last_name, file_id="f1"))

    async def edit_message_media(self, chat_id, message_id, media):
        self.calls.append("edit")
        self.files["f1"] = media.media.data
        if self.pinned is not None and self.pinned.message_id == message_id:
            self.pinned.document.file_name = media.media.filename

    async def delete_message(self, chat_id, message_id):
        self.calls.append("delete")
        if self.pinned is not None and self.pinned.message_id == message_id:
            self.pinned = None

    async def get_file(self, file_id):
        return NS(file_path=file_id)

    async def download_file(self, path):
        return io.BytesIO(self.files[path])


def test_backup_and_restore(tmp_path, monkeypatch):
    import modules.ad_orders as ad
    import modules.notifications as notif
    import utils.tg_backup as b
    from config.settings import config_manager

    monkeypatch.setattr(ad, "STATE_PATH", tmp_path / "ad.json")
    monkeypatch.setattr(config_manager.settings.telegram, "admin_ids", [111])
    bot = Bot()
    monkeypatch.setattr(notif, "_bot_ref", bot)
    monkeypatch.setattr(b, "_msg_id", None)

    ad._save({"A1": {"order_id": "A1", "ts": 9e9, "status": "waiting", "post": {"stage": "queued", "publish_at": 1}}})
    assert b._dirty
    assert asyncio.run(b.upload()) and bot.calls == ["send", "pin"]
    ad.update("A1", buyer="Vasya")
    assert asyncio.run(b.upload()) and bot.calls[-1] == "edit"          # правится то же сообщение

    from core import state_db                                            # хостинг стёр data/
    state_db.close_all()
    for f in tmp_path.glob("state.db*"):
        f.unlink()
    monkeypatch.setattr(b, "_msg_id", None)
    assert asyncio.run(b.restore_if_needed()) == 1
    e = ad.get("A1")
    assert e["buyer"] == "Vasya" and e["post"]["stage"] == "queued"
    assert asyncio.run(b.restore_if_needed()) == 0                       # уже есть — повторно не трогаем

    ad.update("A1", buyer="Petya")                                       # локальные данные свежее копии
    assert asyncio.run(b.restore_if_needed()) == 0 and ad.get("A1")["buyer"] == "Petya"


def test_restore_config_and_answers(tmp_path, monkeypatch):
    import modules.ad_orders as ad
    import modules.notifications as notif
    import modules.sales_brain as sb
    import utils.tg_backup as b
    from config.settings import config_manager

    monkeypatch.setattr(ad, "STATE_PATH", tmp_path / "ad.json")
    monkeypatch.setattr(sb, "DB_PATH", tmp_path / "sb.db")
    sb.reset_connection()
    monkeypatch.setattr(config_manager.settings.telegram, "admin_ids", [111])
    bot = Bot()
    monkeypatch.setattr(notif, "_bot_ref", bot)
    monkeypatch.setattr(b, "_msg_id", None)

    sb.add_answer(["есть в наличии?"], "Да, есть!")
    monkeypatch.setattr(config_manager.settings.order_paid_reply, "text", "МОЙ ТЕКСТ ПОСЛЕ ОПЛАТЫ")
    assert asyncio.run(b.upload())
    payload = b.decode_backup(bot.files["f1"])
    assert "token" not in payload["config"]["telegram"]                  # токен бота в копию не попадает
    assert payload["answers"][0]["answer"] == "Да, есть!"

    # «хостинг стёр data/»: пустая база ответов, конфиг создан с нуля
    sb.reset_connection()
    monkeypatch.setattr(sb, "DB_PATH", tmp_path / "sb2.db")
    captured = {}
    monkeypatch.setattr(config_manager, "created_fresh", True)
    monkeypatch.setattr(config_manager, "replace_from_dict", lambda d: captured.setdefault("cfg", d))
    res = asyncio.run(b.restore_all())
    assert res["answers"] == 1 and sb.list_answers()[0].answer == "Да, есть!"
    assert res["config"] and res["restart"]
    assert captured["cfg"]["order_paid_reply"]["text"] == "МОЙ ТЕКСТ ПОСЛЕ ОПЛАТЫ"
    assert captured["cfg"]["telegram"]["token"] == config_manager.settings.telegram.token
    sb.reset_connection()


def test_no_restore_when_data_kept(tmp_path, monkeypatch):
    import utils.tg_backup as b
    from config.settings import config_manager
    monkeypatch.setattr(config_manager, "created_fresh", False)
    assert b.restore_config({"order_paid_reply": {"text": "x"}}) is False



# ─── Дефект 12: секреты в копии — только в зашифрованном виде ───────────────

SECRET = "GOLDENKEY0123456789abcdefSECRET1"


@pytest.fixture
def secrets_env(tmp_path, monkeypatch):
    import modules.auto_delivery as dl
    import modules.notifications as notif
    import modules.sales_brain as sb
    import utils.tg_backup as b
    from config.settings import config_manager
    s = config_manager.settings
    monkeypatch.setattr(config_manager, "save", lambda: None)     # тестовые «секреты» не пишем в data/config.json
    monkeypatch.setattr(config_manager, "created_fresh", False)
    monkeypatch.setattr(s.funpay, "golden_key", SECRET)
    monkeypatch.setattr(s.funpay, "proxy", "user:PROXYPASS@1.2.3.4:8080")
    monkeypatch.setattr(s.ai, "api_key", "sk-AIKEY-SECRET")
    monkeypatch.setattr(s.auto_withdraw, "payment_details", "4276 0000 1111 2222")
    monkeypatch.setattr(s.telegram, "twofa_secret", "TOTPSECRETBASE32")
    monkeypatch.setattr(s.telegram, "admin_ids", [111])
    monkeypatch.setattr(sb, "DB_PATH", tmp_path / "sb.db")
    sb.reset_connection()
    files = tmp_path / "delivery_files"
    files.mkdir()
    (files / "lot_42.txt").write_text("KEY-AAAA-1111\nKEY-BBBB-2222", encoding="utf-8")
    monkeypatch.setattr(dl, "DELIVERY_FILES_DIR", files)
    monkeypatch.setattr(b, "_msg_id", None)
    monkeypatch.setattr(b, "_warned", set())
    bot = Bot()
    monkeypatch.setattr(notif, "_bot_ref", bot)
    told = []

    async def fake_all(text, markup=None, photo_url=None):
        told.append(text)
    monkeypatch.setattr(notif, "_send_to_all", fake_all)
    yield NS(b=b, bot=bot, told=told, files=files, sb=sb)
    sb.reset_connection()


def _seed_orders():
    import modules.ad_orders as ad
    import modules.auto_delivery as dl
    ad._save({"ORDSECRET1": {"order_id": "ORDSECRET1", "ts": 9e9, "status": "waiting",
                             "post": {"stage": "queued", "publish_at": 1, "texts": ["Пост"], "images": []}}})
    dl._mark_delivered("DELIV0001")


def test_backup_without_key_has_no_secrets(secrets_env, monkeypatch):
    monkeypatch.delenv("BACKUP_KEY", raising=False)
    _seed_orders()
    assert asyncio.run(secrets_env.b.upload())
    raw = secrets_env.bot.files["f1"]
    for secret in (SECRET, "PROXYPASS", "sk-AIKEY-SECRET", "4276 0000 1111 2222", "TOTPSECRETBASE32", "KEY-AAAA"):
        assert secret.encode() not in raw
    data = secrets_env.b.decode_backup(raw)
    assert "ORDSECRET1" in json.dumps(data["orders"])                 # заказы в копии есть
    assert any("BACKUP_KEY" in t for t in secrets_env.told)           # и предупреждение владельцу
    n = len(secrets_env.told)
    asyncio.run(secrets_env.b.upload())
    assert len(secrets_env.told) == n                                 # предупреждение — один раз


def test_backup_with_key_is_encrypted(secrets_env, monkeypatch):
    monkeypatch.setenv("BACKUP_KEY", "my long backup passphrase")
    _seed_orders()
    assert asyncio.run(secrets_env.b.upload())
    raw = secrets_env.bot.files["f1"]
    for plain in (SECRET, "ORDSECRET1", "KEY-AAAA", "sk-AIKEY-SECRET"):
        assert plain.encode() not in raw                              # ничего открытым текстом
    data = secrets_env.b.decode_backup(raw)
    assert data["config"]["funpay"]["golden_key"] == SECRET           # с ключом — полная копия
    assert data["delivery_files"]["lot_42.txt"].startswith("KEY-AAAA")
    monkeypatch.setenv("BACKUP_KEY", "wrong")
    with pytest.raises(secrets_env.b.BackupKeyError):
        secrets_env.b.decode_backup(raw)


def test_restore_from_empty_data_with_encrypted_backup(secrets_env, monkeypatch, tmp_path):
    import modules.ad_orders as ad
    import modules.auto_delivery as dl
    from core import state_db
    monkeypatch.setenv("BACKUP_KEY", "my long backup passphrase")
    _seed_orders()
    assert asyncio.run(secrets_env.b.upload())
    state_db.close_all()                                              # хостинг стёр data/
    for f in ad.STATE_PATH.parent.glob("state.db*"):
        f.unlink()
    (secrets_env.files / "lot_42.txt").unlink()
    monkeypatch.setattr(secrets_env.b, "_msg_id", None)
    res = asyncio.run(secrets_env.b.restore_all())
    assert res["orders"] == 1 and ad.get("ORDSECRET1")["post"]["stage"] == "queued"
    assert dl._is_delivered("DELIV0001")                              # повторной выдачи не будет
    assert (secrets_env.files / "lot_42.txt").read_text(encoding="utf-8").startswith("KEY-AAAA")


def test_restore_with_wrong_key_tells_owner(secrets_env, monkeypatch):
    monkeypatch.setenv("BACKUP_KEY", "right key")
    _seed_orders()
    assert asyncio.run(secrets_env.b.upload())
    monkeypatch.setenv("BACKUP_KEY", "other key")
    monkeypatch.setattr(secrets_env.b, "_msg_id", None)
    res = asyncio.run(secrets_env.b.restore_all())
    assert res["orders"] == 0
    assert any("BACKUP_KEY" in t for t in secrets_env.told)


def test_old_plaintext_backup_is_replaced_and_owner_advised(secrets_env, monkeypatch):
    monkeypatch.setenv("BACKUP_KEY", "k")
    bot = secrets_env.bot
    bot.files["f1"] = json.dumps({"ts": 1, "orders": {}, "config": {"funpay": {"golden_key": SECRET}},
                                  "answers": []}).encode()
    bot.pinned = NS(message_id=55, document=NS(file_name="ad_orders_backup.json", file_id="f1"))
    _seed_orders()
    assert asyncio.run(secrets_env.b.upload())
    assert SECRET.encode() not in bot.files["f1"]                     # старый файл с ключом заменён
    assert bot.pinned.document.file_name != "ad_orders_backup.json"
    assert any("golden_key" in t and "смен" in t for t in secrets_env.told)


def test_legacy_backup_still_restores(secrets_env, monkeypatch):
    """Старая копия (до шифрования) по-прежнему восстанавливает заказы."""
    import modules.ad_orders as ad
    bot = secrets_env.bot
    bot.files["f1"] = json.dumps({"ts": 1, "orders": {"OLD1": {"order_id": "OLD1", "ts": 9e9, "status": "waiting"}},
                                  "config": {}, "answers": []}).encode()
    bot.pinned = NS(message_id=55, document=NS(file_name="ad_orders_backup.json", file_id="f1"))
    res = asyncio.run(secrets_env.b.restore_all())
    assert res["orders"] == 1 and ad.get("OLD1")


def test_weekly_check_opens_backup(secrets_env, monkeypatch):
    monkeypatch.setenv("BACKUP_KEY", "k")
    _seed_orders()
    assert asyncio.run(secrets_env.b.upload())
    monkeypatch.setattr(secrets_env.b, "_msg_id", None)
    assert asyncio.run(secrets_env.b.verify_backup()) is True
    secrets_env.bot.files["f1"] = b"broken" * 10
    assert asyncio.run(secrets_env.b.verify_backup()) is False
    assert any("копи" in t.lower() for t in secrets_env.told)



def test_weekly_check_uses_uploaded_file_even_if_pin_is_missing(secrets_env, monkeypatch):
    """Закреп пропал (или Telegram не вернул его) — проверка берёт файл последней загрузки, не шумит."""
    monkeypatch.setenv("BACKUP_KEY", "k")
    _seed_orders()
    assert asyncio.run(secrets_env.b.upload())
    secrets_env.bot.pinned = None
    n = len(secrets_env.told)
    assert asyncio.run(secrets_env.b.verify_backup()) is True and len(secrets_env.told) == n


def test_key_without_crypto_library_keeps_backing_up_without_secrets(secrets_env, monkeypatch):
    """Бота обновили старой командой /update без пересборки: cryptography нет, BACKUP_KEY задан.
    Копия не пропадает — идёт без секретов, владелец один раз узнаёт, что нужна пересборка."""
    monkeypatch.setenv("BACKUP_KEY", "my long backup passphrase")
    monkeypatch.setattr(secrets_env.b, "_crypto", False)
    _seed_orders()
    assert asyncio.run(secrets_env.b.upload())
    raw = secrets_env.bot.files["f1"]
    assert not raw.startswith(secrets_env.b.MAGIC)                    # не зашифрована, но и не пропала
    for secret in (SECRET, "PROXYPASS", "sk-AIKEY-SECRET", "KEY-AAAA"):
        assert secret.encode() not in raw                             # секретов в ней нет
    assert "ORDSECRET1" in json.dumps(secrets_env.b.decode_backup(raw)["orders"])
    assert sum("Пересоберите" in t for t in secrets_env.told) == 1
    asyncio.run(secrets_env.b.upload())
    assert sum("Пересоберите" in t for t in secrets_env.told) == 1    # предупреждение — один раз
