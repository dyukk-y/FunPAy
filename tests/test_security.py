# -*- coding: utf-8 -*-
"""Безопасность Telegram-части: кто может нажимать кнопки, перебор пароля и кода 2FA,
секреты в журнале действий (audit.log)."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.tgkit import ADMIN, STRANGER, tg_env  # noqa: E402  (общий диспетчер — один на процесс)

MANAGER = 333


@pytest.fixture(scope="module")
def tg():
    yield from tg_env()


@pytest.fixture
def audit_file(tmp_path, monkeypatch):
    from utils import audit_log
    p = tmp_path / "audit.log"
    monkeypatch.setattr(audit_log, "AUDIT_PATH", p)
    return p


@pytest.fixture
def manager(monkeypatch):
    from config.settings import config_manager
    s = config_manager.settings.telegram
    monkeypatch.setattr(s, "manager_ids", [MANAGER])
    return MANAGER


def _answers(session):
    return [getattr(m, "text", "") for m in session.calls if type(m).__name__ == "AnswerCallbackQuery"]


# ─── Кнопки ──────────────────────────────────────────────────────────────────

def test_stranger_cannot_press_any_menu_button(tg, monkeypatch):
    import modules.auto_withdraw as aw
    called = []

    async def fake_withdraw():
        called.append(1)
        return True, "ok"
    monkeypatch.setattr(aw, "withdraw_now", fake_withdraw)
    for data in ("wd:now", "prx:show", "ai:key", "dlv:toggle", "menu:main", "core:t:auto_lift", "rf:ok:1"):
        s = tg.click(data, uid=STRANGER)
        assert any("Только для владельца" in a for a in _answers(s)), data
        assert not any(type(m).__name__ in ("SendMessage", "EditMessageText") for m in s.calls), data
    assert not called                                             # вывод денег не запрошен


def test_stranger_may_open_about(tg):
    s = tg.click("info:about", uid=STRANGER)
    assert any(type(m).__name__ == "SendMessage" for m in s.calls)


def test_manager_has_menu_but_not_money_or_secrets(tg, manager):
    s = tg.click("menu:main", uid=MANAGER)
    assert any(type(m).__name__ in ("EditMessageText", "SendMessage") for m in s.calls)
    for data in ("wd:now", "prx:show", "ai:key", "gk:ask", "usr:list_adm", "rf:ok:1", "sh:on", "wm:stop"):
        s = tg.click(data, uid=MANAGER)
        assert any("Только для владельца" in a for a in _answers(s)), data


def test_chat_role_button_only_for_owner(tg, manager):
    """«Это мой покупатель / это моя покупка» решает, будет ли бот отвечать в чате, — только владелец."""
    from core import deal_side
    from core.funpay_client import accounts_manager
    for uid in (MANAGER, STRANGER):
        s = tg.click("qr:side:9002@0:s", uid=uid)
        assert any("Только для владельца" in a for a in _answers(s)), uid
    assert deal_side.get(accounts_manager.active(), 9002) is None
    s = tg.click("qr:side:9002@0:p")
    assert any("Запомнил" in a for a in _answers(s))
    assert deal_side.side_of(accounts_manager.active(), 9002) == "purchase"
    s = tg.click("qr:side:../x@0:s")                              # подделанная кнопка
    assert any("устарела" in a for a in _answers(s))


def test_style_toggle_accepts_only_known_switches(tg):
    """«Вид уведомлений»: кнопкой с подменённым именем поля нельзя перезаписать настройку (список заглушённых чатов)."""
    from config.settings import config_manager
    ns = config_manager.settings.notification_style
    ns.muted_chats["777"] = 9e12
    s = tg.click("nst:t:muted_chats")
    assert any("устарела" in a for a in _answers(s)) and ns.muted_chats.get("777") == 9e12
    ns.muted_chats.pop("777", None)
    was = ns.effects
    s = tg.click("nst:t:effects")
    assert ns.effects is (not was)
    assert any("Эффекты" in (getattr(m, "text", "") or "") or "Вид уведомлений" in (getattr(m, "text", "") or "")
               for m in s.calls)
    ns.effects = was


def test_admin_buttons_still_work(tg):
    tg.errors.clear()
    s = tg.click("prx:show")
    assert any("Полная строка" in (getattr(m, "text", "") or "") for m in s.calls)
    assert not tg.errors


def test_access_rule_table():
    from bot.middleware import callback_allowed
    from config.settings import config_manager
    s = config_manager.settings.telegram
    saved = (list(s.admin_ids), list(s.manager_ids))
    try:
        s.admin_ids[:], s.manager_ids[:] = [1], [2]
        assert callback_allowed(1, "wd:now") and callback_allowed(1, "anything")
        assert callback_allowed(2, "qr:reply:5") and callback_allowed(2, "ad:menu")
        assert not callback_allowed(2, "wd:now") and not callback_allowed(2, "prx:edit")
        assert not callback_allowed(3, "menu:main") and callback_allowed(3, "info:about")
    finally:
        s.admin_ids[:], s.manager_ids[:] = saved


# ─── Перебор пароля и кода 2FA ───────────────────────────────────────────────

@pytest.fixture
def login(monkeypatch):
    from bot.handlers import auth
    from config.settings import config_manager
    monkeypatch.setattr(config_manager.settings.telegram, "admin_password", "right-password-42")
    monkeypatch.setattr(auth, "_fails", {})
    monkeypatch.setattr(auth, "_last_warn", [0.0])
    warned = []

    async def fake_inform(text, markup=None, **kw):
        warned.append(text)
        return True
    import core.alerts as alerts
    monkeypatch.setattr(alerts, "inform", fake_inform)
    return warned


def test_password_brute_force_is_locked_and_owner_warned(tg, login, audit_file):
    from config.settings import config_manager
    uid = 4444
    tg.text("/start", uid=uid)
    for i in range(5):
        out = tg.text(f"guess-{i}", uid=uid).texts()
    assert any("Вход закрыт" in t for t in out)
    out = tg.text("right-password-42", uid=uid).texts()             # даже верный — пока закрыт
    assert any("Слишком много" in t for t in out)
    assert uid not in config_manager.settings.telegram.admin_ids
    assert len(login) == 1 and "подбирает пароль" in login[0]
    log = audit_file.read_text(encoding="utf-8")
    assert "guess-" not in log and "right-password" not in log        # попытки в журнал не попали


def test_lock_expires_and_success_resets(login):
    from bot.handlers import auth
    for _ in range(5):
        auth.register_fail(7, now=1000.0)
    assert auth.locked_for(7, now=1001.0) > 0
    assert auth.locked_for(7, now=1000.0 + auth.LOCK_SEC + 1) == 0
    auth.register_fail(8, now=1000.0)
    assert auth.locked_for(8, now=1001.0) == 0                       # одна ошибка — не блокирует


def test_fails_memory_is_bounded(login):
    from bot.handlers import auth
    for uid in range(1500):
        auth.register_fail(uid, now=1000.0)
    assert len(auth._fails) <= 1001


def test_twofa_code_brute_force_is_locked(tg, login, monkeypatch):
    from aiogram.fsm.storage.base import StorageKey
    from config.settings import config_manager
    s = config_manager.settings.telegram
    monkeypatch.setattr(s, "twofa_secret", "JBSWY3DPEHPK3PXP")
    key = StorageKey(bot_id=tg.bot.id, chat_id=ADMIN, user_id=ADMIN)
    from bot.handlers.twofa import TwoFAStates
    tg.loop.run_until_complete(tg.dp.storage.set_state(key, TwoFAStates.waiting_code))
    for i in range(5):
        out = tg.text(f"00000{i}", uid=ADMIN).texts()
    assert any("Вход закрыт" in t for t in out)
    from utils.totp import now_code
    out = tg.text(now_code(s.twofa_secret), uid=ADMIN).texts()
    assert any("Слишком много" in t for t in out)
    tg.loop.run_until_complete(tg.dp.storage.set_state(key, None))


# ─── Журнал действий ─────────────────────────────────────────────────────────

def test_secret_steps_are_not_written_to_audit(tg, audit_file):
    from aiogram.fsm.storage.base import StorageKey
    from bot.states import EditStates, GoldenKeyStates
    key = StorageKey(bot_id=tg.bot.id, chat_id=ADMIN, user_id=ADMIN)
    st = tg.dp.storage
    tg.loop.run_until_complete(st.set_state(key, GoldenKeyStates.waiting_key))
    tg.text("not-a-key-but-secret-anyway")
    tg.loop.run_until_complete(st.set_state(key, EditStates.editing_text))
    tg.loop.run_until_complete(st.set_data(key, {"target": "auto_withdraw.payment_details", "back_to": "auto:withdraw"}))
    tg.text("Сбер 8 900 123 45 67 Иван")
    tg.loop.run_until_complete(st.set_state(key, None))
    tg.loop.run_until_complete(st.set_data(key, {}))
    tg.text("обычное сообщение владельца")
    log = audit_file.read_text(encoding="utf-8")
    assert "not-a-key" not in log and "8 900 123" not in log
    assert "‹скрыто›" in log and "обычное сообщение владельца" in log


def test_secret_looking_text_is_redacted_everywhere(audit_file):
    from utils.audit_log import audit
    audit(1, "TEXT", text="ключ abcdef0123456789abcdef0123456789 и sk-ant-api03-ZZZZZZZZZZZZ, прокси u:p@1.2.3.4:80")
    log = audit_file.read_text(encoding="utf-8")
    assert "abcdef0123" not in log and "sk-ant" not in log and "u:p@" not in log
    audit(1, "TEXT", text="Когда выйдет пост? https://t.me/c/2120185316/100")
    assert "https://t.me/c/2120185316/100" in audit_file.read_text(encoding="utf-8")


def test_old_audit_log_is_scrubbed_once(audit_file):
    from core import app
    from core.state_db import default_db
    audit_file.write_text(
        '2026-01-01 | user=5 | role=unknown | action=TEXT | text="MySecretPass"\n'
        '2026-01-01 | user=5 | role=unknown | action=LOGIN_FAIL | data=attempted=MySecret***\n'
        '2026-01-01 | user=1 | role=admin | action=TEXT | text="abcdef0123456789abcdef0123456789"\n'
        '2026-01-01 | user=1 | role=admin | action=COMMAND | data=/menu | text="/menu"\n', encoding="utf-8")
    default_db().kv_set("audit_scrubbed_v1", None)
    assert app.scrub_audit_once() == 3
    log = audit_file.read_text(encoding="utf-8")
    assert "MySecret" not in log and "abcdef0123" not in log and 'text="/menu"' in log
    assert app.scrub_audit_once() == 0                               # второй раз не трогает


def test_audit_log_rotates_and_tail_is_read_cheaply(audit_file, monkeypatch):
    from utils import audit_log
    monkeypatch.setattr(audit_log, "MAX_BYTES", 2000)
    for i in range(100):
        audit_log.audit(1, "BUTTON_CLICK", data=f"menu:{i}")
    assert audit_file.stat().st_size <= 2200
    assert audit_file.with_name("audit.log.1").exists()
    tail = audit_log.read_recent(3).strip().splitlines()
    assert len(tail) == 3 and tail[-1].endswith("data=menu:99")


def test_audit_command_escapes_html(tg, audit_file):
    from utils.audit_log import audit
    audit(ADMIN, "TEXT", text="<b>не тег</b> & <script>")
    tg.errors.clear()
    s = tg.text("/audit")
    out = " ".join(s.texts())
    assert "&lt;b&gt;не тег&lt;/b&gt;" in out and not tg.errors



def test_export_settings_has_no_secrets_by_default(tg, monkeypatch):
    from config.settings import config_manager
    st = config_manager.settings
    gk = "abcdef0123456789abcdef0123456789"
    monkeypatch.setattr(st.funpay, "golden_key", gk)
    monkeypatch.setattr(st.ai, "api_key", "sk-EXPORT-SECRET-1")
    tg.errors.clear()
    s = tg.text("/export_settings")
    docs = [m for m in s.calls if type(m).__name__ == "SendDocument"]
    assert docs and not tg.errors
    body = docs[0].document.data.decode("utf-8")
    assert gk not in body and "sk-EXPORT-SECRET" not in body and '"funpay"' in body
    assert "без секретов" in docs[0].caption


def test_stranger_flood_is_ignored_owner_is_not(tg, audit_file):
    tg.flags["throttle"] = True
    try:
        replies = [len(tg.text(f"спам {i}", uid=STRANGER).calls) for i in range(25)]
        assert all(replies[:10]) and not any(replies[11:])          # 10 в минуту — дальше тишина
        log = audit_file.read_text(encoding="utf-8").splitlines()
        assert sum(1 for line in log if "FLOOD_IGNORED" in line) == 1
        assert all(len(tg.text("/menu").calls) for _ in range(25))   # владелец не ограничен
    finally:
        tg.flags["throttle"] = False


def test_stranger_throttle_memory_is_bounded():
    from bot import middleware as mw
    t = mw.StrangerThrottle()
    for uid in range(10_000, 10_000 + mw.STRANGER_TRACK_MAX * 3):
        t.allow(uid, 1000.0)
    assert len(t._seen) == mw.STRANGER_TRACK_MAX
    assert t.allow(10_000, 1000.0)                                    # забытый — снова может писать


def test_strangers_in_groups_get_no_answer_owner_still_works(tg):
    group = {"id": -100555, "type": "supergroup", "title": "Обсуждение канала"}
    for t in ("привет всем", "/start", "пароль123"):
        assert not tg.text(t, uid=STRANGER, chat=group).calls          # ни «введите пароль», ни ответа
    assert tg.text("/menu", uid=ADMIN, chat=group).calls                # владелец в группе — как раньше


def test_start_escapes_stranger_name(tg):
    s = tg.text("/start", uid=STRANGER, first_name="<a href='http://x'>Вася</a>")
    sent = [m.text for m in s.calls if type(m).__name__ == "SendMessage"]
    assert sent and "&lt;a href=" in sent[0] and "<a href" not in sent[0]
