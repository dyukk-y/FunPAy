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
        self.home = "ok"             # главная FunPay: ok / guard (страница защиты) / login / 503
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
        if url == "https://funpay.com/":
            self.calls.append("home")
            if self.home == "guard":
                return NS(status_code=200, text="<html><title>DDoS-Guard</title>Проверка браузера…</html>")
            if self.home == "login":
                return NS(status_code=200, text='<body data-app-data="{&quot;userId&quot;:0}">Войти</body>')
            if self.home == "503":
                return NS(status_code=503, text="Технические работы")
            return NS(status_code=200, text='<body data-app-data="{&quot;locale&quot;:&quot;ru&quot;,'
                                            '&quot;userId&quot;:1}">ok</body>')
        return NS(status_code=200,
                  text='<html><body data-app-data="{&quot;csrf-token&quot;:&quot;s3cr3t&quot;}">'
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
    clock = {"t": 2_000_000.0}
    monkeypatch.setattr(selfcheck, "time", NS(time=lambda: clock["t"], sleep=lambda s: None, strftime=time.strftime))
    acc.clock = clock
    db = state_db.default_db()
    # ключ аккаунта в базе — ID аккаунта FunPay (1), как пишет core/reconcile, а не индекс в списке (0)
    db.write([("INSERT INTO seen_orders (acc, order_id, ts, mode) VALUES (1, 'ABCD1234', ?, 'auto')", (time.time(),)),
              ("INSERT INTO chat_marks (acc, chat_id, last_id, ts) VALUES (1, '777', 5, ?)", (time.time(),))])
    return acc


def _hours(fp, h):
    fp.clock["t"] += h * 3600


def test_classify_errors():
    from core import selfcheck
    assert selfcheck.classify(ConnectionError()) == "network"
    assert selfcheck.classify(TimeoutError()) == "network"
    assert selfcheck.classify(AttributeError()) == "layout"
    assert selfcheck.classify(IndexError()) == "layout"
    assert selfcheck.classify(type("UnauthorizedError", (Exception,), {})()) == "auth"
    import json
    try:
        json.loads("<html>DDoS-Guard</html>")
    except ValueError as e:                     # вместо данных — страница защиты: это недоступность, не вёрстка
        assert selfcheck.classify(e) == "network"
    e = type("RequestFailedError", (Exception,), {})()
    e.status_code = 503
    assert selfcheck.classify(e) == "network"


def test_all_pages_read_ok(fp, owner):  # noqa: F811
    from core import selfcheck
    ok, text = asyncio.run(selfcheck.check_funpay())
    assert ok and "читаются" in text and owner.sent == []
    assert selfcheck.irreversible_blocked() is None


def test_fallback_path_keeps_working_quietly(fp, owner):  # noqa: F811
    """Список продаж не разобрался, страница известного заказа — да: работаем, без сообщений и строк в сводке.
    Известный заказ ищется по ID аккаунта FunPay — раньше искался по индексу, и запасной путь не срабатывал."""
    from core import decisions, selfcheck
    fp.broken = {"orders"}
    ok, _ = asyncio.run(selfcheck.check_funpay())
    assert ok and owner.sent == [] and selfcheck.irreversible_blocked() is None
    assert "order_page" in fp.calls
    assert not [d for d in decisions.recent(20) if d["kind"] == "digest_info"]


def test_chat_is_checked_by_funpay_account_id(fp, owner):  # noqa: F811
    from core import selfcheck
    asyncio.run(selfcheck.check_funpay())
    assert "chat" in fp.calls                         # известный чат найден — история проверяется


def test_layout_change_confirmed_blocks_irreversible_and_recovers(fp, owner, tmp_path):  # noqa: F811
    from core import alerts, selfcheck
    fp.broken = {"orders", "order_page"}
    for _ in range(6):                                                 # каждые 10 минут целый час — молча
        ok, text = asyncio.run(selfcheck.check_funpay())
        assert not ok and "перепроверю" in text
        fp.clock["t"] += 600
    assert owner.sent == [] and selfcheck.irreversible_blocked() is None
    ok, text = asyncio.run(selfcheck.check_funpay())                   # час подряд — подтвердилось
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


def test_one_good_check_resets_the_hour(fp, owner):  # noqa: F811
    from core import selfcheck
    fp.broken = {"orders", "order_page"}
    asyncio.run(selfcheck.check_funpay())
    _hours(fp, 0.9)
    fp.broken = set()
    assert asyncio.run(selfcheck.check_funpay())[0]                    # разовый сбой прошёл
    fp.broken = {"orders", "order_page"}
    _hours(fp, 0.2)
    asyncio.run(selfcheck.check_funpay())
    _hours(fp, 0.5)
    ok, text = asyncio.run(selfcheck.check_funpay())
    assert not ok and "перепроверю" in text and owner.sent == [] and selfcheck.irreversible_blocked() is None


@pytest.mark.parametrize("home", ["guard", "login", "503"])
def test_unreadable_page_when_funpay_itself_is_off_is_not_layout(fp, owner, monkeypatch, home):  # noqa: F811
    """Страница защиты, вход, техработы — FunPay временно недоступен, а не «изменил страницу»: никогда не тревожим."""
    from core import breaker, selfcheck
    fp.broken = {"orders", "order_page", "lots"}
    fp.home = home
    for _ in range(5):
        ok, _ = asyncio.run(selfcheck.check_funpay())
        assert ok
        _hours(fp, 1)
    assert owner.sent == [] and selfcheck.irreversible_blocked() is None
    assert breaker.get(breaker.FUNPAY).fails >= 5                     # учтено как недоступность FunPay


def test_chat_with_text_id_does_not_look_like_layout(fp, owner):  # noqa: F811
    from core import selfcheck, state_db
    state_db.default_db().write([("UPDATE chat_marks SET chat_id='users-1-2' WHERE acc=1", ())])
    fp.broken = {"chat"}
    for _ in range(8):
        asyncio.run(selfcheck.check_funpay())
        fp.clock["t"] += 600
    # история чата сломана, запасного пути для такого номера нет — но и ложного ValueError из int() тоже нет
    assert all("invalid literal" not in t for t, _ in owner.sent)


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


def test_digest_warns_only_about_confirmed_breakage(fp, owner):  # noqa: F811
    """Разовый сбой прямо перед сводкой — не «⚠️ есть замечания»."""
    from core import digest, selfcheck, state_db
    fp.broken = {"orders", "order_page"}
    asyncio.run(selfcheck.check_funpay())                              # разовый сбой
    line = [x for x in digest.system_state() if x.startswith("Самопроверка FunPay")][0]
    assert line == "Самопроверка FunPay: всё читается"
    state_db.default_db().kv_set("layout_broken", {"since": time.time(), "areas": ["Заказы"]})
    line = [x for x in digest.system_state() if x.startswith("Самопроверка FunPay")][0]
    assert "⚠️" in line and "Заказы" in line
