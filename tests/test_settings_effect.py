"""Дефект 16: у каждой настройки в меню есть эффект; канал рекламы — из AD_CHANNEL_ID, не из кода."""
import asyncio
import json
import sqlite3
from types import SimpleNamespace as NS

import pytest


def run(coro):
    return asyncio.run(coro)


# ─── Миграции и канал ────────────────────────────────────────────────────────

def test_old_config_keeps_previous_channel(tmp_path):
    """Старая установка с пустым каналом работала на зашитом канале — после обновления он записан явно."""
    from config.settings import LEGACY_AD_CHANNEL_ID, ConfigManager
    p = tmp_path / "config.json"
    p.write_text(json.dumps({"ad_post": {"enabled": True}, "_migrations_applied": {"fork_auto_v2": True}}),
                 encoding="utf-8")
    s = ConfigManager(p).settings
    assert s.ad_post.channel_id == LEGACY_AD_CHANNEL_ID and s.ad_post.active()


def test_explicit_channel_untouched_and_new_install_has_none(tmp_path):
    from config.settings import ConfigManager
    p = tmp_path / "a.json"
    p.write_text(json.dumps({"ad_post": {"channel_id": -100555}}), encoding="utf-8")
    assert ConfigManager(p).settings.ad_post.channel_id == -100555
    fresh = tmp_path / "new.json"
    s = ConfigManager(fresh).settings
    assert s.ad_post.channel_id == 0 and not s.ad_post.active()     # нет канала — автопубликация не включается
    assert ConfigManager(fresh).settings.ad_post.channel_id == 0    # и не появляется после перезапуска


def test_removed_dead_settings_do_not_break_old_config(tmp_path):
    """auto_refund, competitor_parser, ai.shop_audit_enabled удалены — старый файл с ними читается без сброса."""
    from config.settings import ConfigManager
    p = tmp_path / "config.json"
    p.write_text(json.dumps({"auto_refund": {"enabled": True, "bad_review_threshold": 2},
                             "competitor_parser": {"enabled": True, "interval_minutes": 5},
                             "ai": {"shop_audit_enabled": True, "provider": "openai"},
                             "order_confirm_reply": {"text": "мой"}}), encoding="utf-8")
    cm = ConfigManager(p)
    assert cm.settings.ai.provider == "openai"
    assert not (tmp_path / "config.broken.json").exists()
    assert not hasattr(cm.settings, "auto_refund") and not hasattr(cm.settings, "competitor_parser")


def test_save_keeps_migrations_so_owner_choices_survive_restart(tmp_path):
    """Раньше save() терял _migrations_applied: после перезапуска одноразовые миграции снова
    сбрасывали текст «после подтверждения» и включали выключенное автоподнятие."""
    from config.settings import ConfigManager
    p = tmp_path / "config.json"
    ConfigManager(p)
    cm = ConfigManager(p)                       # первый перезапуск — миграции применились один раз
    cm.settings.order_confirm_reply.text = "Мой текст"
    cm.settings.auto_lift.enabled = False
    cm.settings.sales_brain.mode = "suggest"
    cm.save()
    s = ConfigManager(p).settings               # ещё перезапуск
    assert s.order_confirm_reply.text == "Мой текст"
    assert s.auto_lift.enabled is False and s.sales_brain.mode == "suggest"
    assert "fork_auto_v2" in json.loads(p.read_text(encoding="utf-8"))["_migrations_applied"]


def test_restore_from_backup_keeps_migrations(tmp_path):
    from config.settings import ConfigManager
    p = tmp_path / "config.json"
    cm = ConfigManager(p)
    data = {"order_confirm_reply": {"text": "из копии"},
            "_migrations_applied": {"fork_confirm_texts_v1": True, "fork_auto_v2": True}}
    cm.replace_from_dict(data)
    assert ConfigManager(p).settings.order_confirm_reply.text == "из копии"


@pytest.mark.parametrize("raw,expected", [("-1001234567890", -1001234567890), ("1234567890", -1001234567890)])
def test_ad_channel_id_env(monkeypatch, raw, expected):
    from config.settings import Settings, config_manager
    from utils.env_config import apply_env_overrides
    saved = config_manager.settings
    config_manager.settings = Settings()
    monkeypatch.setattr(config_manager, "save", lambda: None)
    try:
        monkeypatch.setenv("AD_CHANNEL_ID", raw)
        apply_env_overrides()
        assert config_manager.settings.ad_post.channel_id == expected
        config_manager.settings.ad_post.channel_id = -100777      # поменяли в меню — перезапуск не затирает
        apply_env_overrides()
        assert config_manager.settings.ad_post.channel_id == -100777
    finally:
        config_manager.settings = saved


def test_ad_channel_id_env_garbage_ignored(monkeypatch):
    from config.settings import Settings, config_manager
    from utils.env_config import apply_env_overrides
    saved = config_manager.settings
    config_manager.settings = Settings(ad_post={"channel_id": -100555})
    monkeypatch.setattr(config_manager, "save", lambda: None)
    try:
        monkeypatch.setenv("AD_CHANNEL_ID", "@mychannel")
        apply_env_overrides()
        assert config_manager.settings.ad_post.channel_id == -100555
    finally:
        config_manager.settings = saved


# ─── Настройки из меню «Основные модули» работают ───────────────────────────

class _Acc:
    def __init__(self):
        self.calls = []

    def send_message(self, cid, text, **kw):
        self.calls.append(kw)
        return NS(id=1, text=text)


def _client():
    from core.funpay_client import FunPayClient
    cl = FunPayClient()
    cl.account = _Acc()
    return cl


def test_read_receipt_leaves_chat_unread(monkeypatch):
    from config.settings import config_manager
    cl = _client()
    monkeypatch.setattr(config_manager.settings.read_receipt, "enabled", False)
    assert cl._send_chunk(5, "привет")
    assert "leave_as_unread" not in cl.account.calls[-1]
    monkeypatch.setattr(config_manager.settings.read_receipt, "enabled", True)
    assert cl._send_chunk(5, "привет ещё")
    assert cl.account.calls[-1].get("leave_as_unread") is True


def test_legacy_message_mode_reads_chat_list_at_once(monkeypatch):
    """Устаревший режим: сообщение из списка чатов обрабатывается сразу, без 5 минут ожидания."""
    import time as _t

    from config.settings import config_manager
    cl = _client()
    emitted = []

    async def fake_emit(chat):
        emitted.append(chat.id)
    monkeypatch.setattr(cl, "_emit_message_from_chat", fake_emit)
    cl._last_new_message_ts = _t.time()           # NEW_MESSAGE только что приходил
    chat = NS(id=9, last_message_text="есть вопрос", last_by_bot=False, unread=True)
    ev = NS(chat=chat)

    monkeypatch.setattr(config_manager.settings.legacy_message_mode, "enabled", False)
    run(cl._handle_last_chat_message_changed(ev))
    assert emitted == []                          # обычный режим: ждём NEW_MESSAGE

    monkeypatch.setattr(config_manager.settings.legacy_message_mode, "enabled", True)
    run(cl._handle_last_chat_message_changed(ev))
    run(cl._handle_last_chat_message_changed(ev))  # то же сообщение второй раз не обрабатывается
    assert emitted == [9]


def test_save_orders_history_off_writes_nothing(monkeypatch, tmp_path):
    import modules.analytics as an
    from config.settings import config_manager
    monkeypatch.setattr(an, "DB_PATH", tmp_path / "analytics.db")
    an._init_db()
    order = NS(id="ABC", price=100, currency="RUB", description="Реклама", buyer_id=1, buyer_username="b")

    def count():
        with sqlite3.connect(an.DB_PATH) as con:
            return con.execute("SELECT COUNT(*) FROM orders").fetchone()[0]

    monkeypatch.setattr(config_manager.settings.analytics, "save_orders_history", False)
    run(an._on_new_order(order))
    run(an._on_paid(order))
    assert count() == 0
    monkeypatch.setattr(config_manager.settings.analytics, "save_orders_history", True)
    run(an._on_paid(order))
    assert count() == 1


def test_core_menu_has_no_dead_buttons():
    """Каждая кнопка «core:t:…» переключает настройку, которая существует в модели."""
    from bot.keyboards import kb_core_modules
    from config.settings import Settings
    s = Settings()
    kb = kb_core_modules(s)
    fields = [b.callback_data.removeprefix("core:t:") for row in kb.inline_keyboard for b in row
              if (b.callback_data or "").startswith("core:t:")]
    assert fields and all(hasattr(getattr(s, f), "enabled") for f in fields)


def test_channel_from_message_forward_id_and_link():
    from bot.handlers.ad_orders import channel_from_message
    fwd = NS(forward_origin=NS(chat=NS(id=-1009876543210, type="channel")), text=None)
    assert channel_from_message(fwd) == -1009876543210
    assert channel_from_message(NS(forward_origin=None, text="-1001234567890")) == -1001234567890
    assert channel_from_message(NS(forward_origin=None, text="1234567890")) == -1001234567890
    assert channel_from_message(NS(forward_origin=None, text="https://t.me/c/1234567890/55")) == -1001234567890
    assert channel_from_message(NS(forward_origin=None, text="@mychannel")) is None
    user_fwd = NS(forward_origin=NS(chat=None, sender_user=NS(id=5)), text="привет")
    assert channel_from_message(user_fwd) is None
