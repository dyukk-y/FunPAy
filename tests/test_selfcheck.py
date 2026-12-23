# -*- coding: utf-8 -*-
"""Раздел 4.8: самопроверка разбора FunPay, «сменилась вёрстка» → без необратимых действий."""
import asyncio
import time
from types import SimpleNamespace as NS

import pytest

from tests.test_ad_autopost import env  # noqa: F401
from tests.test_alerts import autonomy, owner  # noqa: F401


class Acc:
    """Аккаунт FunPay для самопроверки: какие страницы «сломаны»."""
    id = 1

    def __init__(self):
        self.broken = set()          # orders / chat / lots / order_page / chat_page
        self.network = False
        self.calls = []

    def _hit(self, what):
        self.calls.append(what)
        if self.network:
            raise ConnectionError("FunPay недоступен")
        if what in self.broken:
            raise AttributeError("'NoneType' object has no attribute 'find'")

    def get_sales(self, **kw):
        self._hit("orders")
        return None, [NS(id="ABCD1234")], "ru", {}

    def get_order(self, oid):
        self._hit("order_page")
        return NS(id=oid)

    def get_chat_history(self, chat):
        self._hit("chat")
        return [NS(id=1)]

    def get_chat(self, chat, with_history=True):
        self._hit("chat_page")
        return NS(id=chat)

    def get_user(self, uid):
        self._hit("lots")
        return NS(get_sorted_lots=lambda n: {})

    def method(self, m, url, headers, payload, raise_not_200=False):
        return NS(text='<html><body data-app-data="{&quot;csrf-token&quot;:&quot;s3cr3t&quot;}">'
                       '<input name="csrf_token" value="tok123">abcdefghijklmnopqrstuvwxyz123456 '
                       'me@mail.ru</body></html>')


@pytest.fixture
def fp(monkeypatch, tmp_path):
    from core import selfcheck, state_db
    from core.funpay_client import accounts_manager
    acc = Acc()
    cl = NS(account=acc, index=0, alias="main")
    monkeypatch.setattr(accounts_manager, "connected_clients", lambda: [cl])
    monkeypatch.setattr(selfcheck, "PAUSE_BETWEEN", 0)
    monkeypatch.setattr(selfcheck, "LAYOUT_DIR", tmp_path / "layout")
    selfcheck._suspect.clear()
    db = state_db.default_db()
    db.write([("INSERT INTO seen_orders (acc, order_id, ts, mode) VALUES (0, 'ABCD1234', ?, 'auto')", (time.time(),)),
              ("INSERT INTO chat_marks (acc, chat_id, last_id, ts) VALUES (0, '777', 5, ?)", (time.time(),))])
    return acc


def test_classify_errors():
    from core import selfcheck
    assert selfcheck.classify(ConnectionError()) == "network"
    assert selfcheck.classify(TimeoutError()) == "network"
    assert selfcheck.classify(AttributeError()) == "layout"
    assert selfcheck.classify(IndexError()) == "layout"
    assert selfcheck.classify(type("UnauthorizedError", (Exception,), {})()) == "auth"
    e = type("RequestFailedError", (Exception,), {})()
    e.status_code = 503
    assert selfcheck.classify(e) == "network"


def test_all_pages_read_ok(fp, owner):  # noqa: F811
    from core import selfcheck
    ok, text = asyncio.run(selfcheck.check_funpay())
    assert ok and "читаются" in text and owner.sent == []
    assert selfcheck.irreversible_blocked() is None


def test_fallback_path_keeps_working_and_goes_to_digest(fp, owner):  # noqa: F811
    from core import decisions, selfcheck
    fp.broken = {"orders"}                            # список продаж не разбирается, страница заказа — да
    ok, _ = asyncio.run(selfcheck.check_funpay())
    assert ok and owner.sent == [] and selfcheck.irreversible_blocked() is None
    assert any("запасной путь" in d["detail"] for d in decisions.recent(20) if d["kind"] == "digest_info")


def test_layout_change_confirmed_blocks_irreversible_and_recovers(fp, owner, tmp_path):  # noqa: F811
    from core import alerts, selfcheck
    fp.broken = {"orders", "order_page"}
    ok, text = asyncio.run(selfcheck.check_funpay())
    assert not ok and "перепроверю" in text and owner.sent == []        # одна ошибка — ещё не повод
    assert selfcheck.irreversible_blocked() is None
    ok, text = asyncio.run(selfcheck.check_funpay())                   # через 10 минут — подтвердилось
    assert not ok and "изменил страницу" in text
    assert "Заказы" in selfcheck.irreversible_blocked()
    assert len(owner.sent) == 1 and "FunPay изменил страницу" in owner.sent[0][0]
    assert owner.sent[0][1].inline_keyboard[0][0].callback_data == "al:check:layout"
    dumps = list((tmp_path / "layout").glob("*.html"))
    assert len(dumps) == 1
    saved = dumps[0].read_text(encoding="utf-8")
    assert "s3cr3t" not in saved and "tok123" not in saved and "me@mail.ru" not in saved
    assert "abcdefghijklmnopqrstuvwxyz123456" not in saved
    asyncio.run(selfcheck.check_funpay())                              # ещё час — без нового сообщения
    assert len(owner.sent) == 1
    fp.broken = set()                                                  # бота обновили / FunPay вернул
    ok, _ = asyncio.run(selfcheck.recheck(alerts.LAYOUT))
    assert ok and selfcheck.irreversible_blocked() is None and not alerts.is_active(alerts.LAYOUT)


def test_network_errors_are_not_layout(fp, owner, monkeypatch):  # noqa: F811
    from core import breaker, selfcheck
    monkeypatch.setattr(breaker, "THRESHOLD", 3)
    fp.network = True
    for _ in range(3):
        ok, _ = asyncio.run(selfcheck.check_funpay())
        assert ok
    assert owner.sent == [] and selfcheck.irreversible_blocked() is None
    assert not breaker.allow(breaker.FUNPAY)
    ok, text = asyncio.run(selfcheck.check_funpay())
    assert ok and "паузе" in text


def test_refund_and_delivery_wait_while_layout_broken(fp, monkeypatch):
    from core import actions, refunds, selfcheck, state_db
    state_db.default_db().kv_set("layout_broken", {"since": time.time(), "areas": ["Заказы"]})
    ran = []

    async def fake_refund(pl):
        ran.append(pl)
        return True
    monkeypatch.setitem(actions._executors, "fp_refund", fake_refund)
    autonomy(True)
    res = asyncio.run(refunds.refund("ORD00009", 0, 100, "тест", "cancel"))
    assert res == refunds.QUEUED and ran == []
    row = actions.get("ORD00009:refund") or [r for r in actions.pending() if r["order_id"] == "ORD00009"][0]
    assert row["next_at"] > time.time() + 500 and "изменил страницу" in (row["error"] or "")
    state_db.default_db().kv_set("layout_broken", {})
    assert selfcheck.irreversible_blocked() is None
    actions._set(row["key"], next_at=0)
    assert asyncio.run(actions._execute(actions.get(row["key"])))
    assert len(ran) == 1


def test_publication_waits_while_layout_broken(env, owner):  # noqa: F811
    from core import state_db
    state_db.default_db().kv_set("layout_broken", {"since": time.time(), "areas": ["Заказы"]})
    env.pay("ORD00001", "Реклама 1/24")
    env.buyer("Пост номер один")
    env.buyer("готово")
    env.buyer("да")
    assert env.bot.channel_posts() == []
    p = env.ad.get("ORD00001")["post"]
    assert p["stage"] == "queued" and p["publish_at"] > env.clock["t"] + 500
    assert sum("задерживается" in t for _, t in env.acc.sent) == 1
    state_db.default_db().kv_set("layout_broken", {})
    env.clock["t"] = p["publish_at"] + 1
    env.run(env.ap._tick())
    assert len(env.bot.channel_posts()) == 1


def test_recheck_other_cases(owner, monkeypatch):  # noqa: F811
    from core import alerts, selfcheck
    from core.funpay_client import accounts_manager
    monkeypatch.setattr(accounts_manager, "connected_clients", lambda: [])
    ok, text = asyncio.run(selfcheck.recheck(alerts.GOLDEN_KEY))
    assert not ok and "golden_key" in text
    ok, text = asyncio.run(selfcheck.recheck(alerts.DISPUTE))
    assert ok and "Понятно" in text


def test_strip_secrets():
    from core import selfcheck
    s = selfcheck.strip_secrets('golden_key=abcdefghijklmnopqrstuvwxyz123456; PHPSESSID=xyz +7 (999) 123-45-67')
    assert "abcdefghijklmnopqrstuvwxyz123456" not in s and "xyz" not in s and "123-45-67" not in s


def test_run_once_resumes_orphan_lots(owner, monkeypatch):  # noqa: F811
    from core import alerts, selfcheck
    back = []

    async def fake_resume(case):
        back.append(case)
        alerts._kv_set(f"alert_lots:{case}", [])
        return [1]
    monkeypatch.setattr(alerts, "resume_lots", fake_resume)
    alerts._kv_set("alert_lots:channel", [{"lot": 1, "acc": 0}])
    monkeypatch.setattr(selfcheck, "check_resources", lambda: asyncio.sleep(0, (True, "")))
    monkeypatch.setattr(selfcheck, "check_funpay", lambda: asyncio.sleep(0, (True, "")))
    monkeypatch.setattr(selfcheck, "check_channel", lambda: asyncio.sleep(0, (True, "")))
    asyncio.run(selfcheck.run_once())
    assert back == ["channel"]
