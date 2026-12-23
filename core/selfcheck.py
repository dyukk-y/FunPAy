"""
🩺 Самопроверка (раздел 4.8 задания): раз в час бот проверяет, что видит FunPay и себя так, как ожидает.

Что проверяется (под аккаунтом, тем же клиентом, что и в работе, с паузами между запросами):
  • заказы — список продаж разбирается (запасной путь: страница одного известного заказа);
  • чат — история одного известного чата разбирается (запасной путь: страница чата целиком);
  • лоты — профиль с лотами разбирается.
Ошибка сети / 429 / 5xx — это не «сменилась вёрстка»: идёт в предохранитель FunPay (core/breaker.py).
Ошибка разбора (нет нужного элемента на странице) — подозрение. Повтор через 10 минут; подтвердилось и
запасной путь тоже не сработал → «FunPay изменил страницу» (раздел 6, случай 5):
  • необратимые действия на паузе — возвраты, новые публикации, автовыдача ключей
    (сообщения покупателям идут, всё ждёт и продолжится само);
  • страница сохраняется в data/layout/ без секретов (для разбора);
  • одно сообщение владельцу с кнопкой «Проверить снова».
Как только разбор снова работает — пауза снимается сама.

Ещё раз в час: место на диске и память (случай 6), права в канале (случай 4), недоставленные вызовы.
"""
from __future__ import annotations

import asyncio
import re
import shutil
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from utils.logger import logger

EVERY_SEC = 3600
CONFIRM_SEC = 600               # подозрение на смену вёрстки — перепроверка через 10 минут
FIRST_DELAY_SEC = 300
MIN_FREE_MB = 30                # меньше — «нет места»
MEM_ALERT_MB = 175              # бот больше — «нет памяти» (лимит тарифа — 180)
MEM_CONTAINER_SHARE = 0.95
LAYOUT_DIR = Path(__file__).resolve().parent.parent / "data" / "layout"
KEEP_DUMPS = 6

NETWORK_NAMES = ("ConnectionError", "Timeout", "ReadTimeout", "ConnectTimeout", "ProxyError", "SSLError",
                 "ChunkedEncodingError", "TimeoutError", "ConnectionResetError", "RemoteDisconnected")
PARSE_ERRORS = (AttributeError, TypeError, KeyError, IndexError, ValueError)


def _db():
    from core import state_db
    return state_db.default_db()


# ─── Классификация ошибок ────────────────────────────────────────────────────

def classify(e: BaseException) -> str:
    """→ auth / network / layout / other."""
    name = type(e).__name__
    if name in ("UnauthorizedError", "AccountNotInitiatedError"):
        return "auth"
    if name in NETWORK_NAMES or isinstance(e, (ConnectionError, TimeoutError)):
        return "network"
    if name == "RequestFailedError" or hasattr(e, "status_code"):
        code = getattr(e, "status_code", None)
        if code in (403, 401):
            return "auth"
        return "network"
    if name == "LotParsingError" or isinstance(e, PARSE_ERRORS):
        return "layout"
    return "other"


ORDER_ID_RX = re.compile(r"^[A-Z0-9]{8}$")


# ─── Проверки FunPay (в потоке — FunPayAPI синхронный) ───────────────────────

def _known_order(acc: int) -> Optional[str]:
    rows = _db().query("SELECT order_id FROM seen_orders WHERE acc=? ORDER BY ts DESC LIMIT 1", (acc,))
    return rows[0][0] if rows else None


def _known_chat(acc: int) -> Optional[str]:
    rows = _db().query("SELECT chat_id FROM chat_marks WHERE acc=? ORDER BY ts DESC LIMIT 1", (acc,))
    return rows[0][0] if rows else None


def _check_orders(account, acc: int) -> None:
    res = account.get_sales(include_paid=True, include_closed=True, include_refunded=False)
    orders = res[1] or []
    for o in orders[:5]:
        oid = str(getattr(o, "id", "") or "").lstrip("#")
        if not ORDER_ID_RX.match(oid):
            raise ValueError(f"номер заказа не разобран: {oid[:20]!r}")


def _fallback_orders(account, acc: int) -> None:
    oid = _known_order(acc)
    if not oid:
        raise LookupError("нет известного заказа для запасного пути")
    o = account.get_order(oid)
    if not getattr(o, "id", None):
        raise ValueError("страница заказа не разобрана")


def _check_chat(account, acc: int) -> None:
    chat = _known_chat(acc)
    if not chat:
        return
    msgs = account.get_chat_history(chat)
    for m in (msgs or [])[:5]:
        if getattr(m, "id", None) is None:
            raise ValueError("сообщение без номера")


def _fallback_chat(account, acc: int) -> None:
    chat = _known_chat(acc)
    if not chat:
        raise LookupError("нет известного чата")
    c = account.get_chat(int(chat), with_history=True)
    if getattr(c, "id", None) is None:
        raise ValueError("страница чата не разобрана")


def _check_lots(account, acc: int) -> None:
    profile = account.get_user(account.id)
    profile.get_sorted_lots(2)


CHECKS = (
    ("orders", "Заказы (мои продажи)", _check_orders, _fallback_orders, "https://funpay.com/orders/trade"),
    ("chat", "Чат", _check_chat, _fallback_chat, None),
    ("lots", "Лоты в профиле", _check_lots, None, None),
)
PAUSE_BETWEEN = 2.0     # бережём FunPay: пауза между запросами самопроверки


def _run_checks(client) -> Dict[str, dict]:
    """→ {area: {"ok": bool, "kind": auth/network/layout/other, "error": str, "fallback": bool}}."""
    out: Dict[str, dict] = {}
    acc = getattr(client, "index", 0)
    account = client.account
    for area, _title, check, fallback, _url in CHECKS:
        try:
            check(account, acc)
            out[area] = {"ok": True}
        except Exception as e:
            kind = classify(e)
            r = {"ok": False, "kind": kind, "error": f"{type(e).__name__}: {str(e)[:150]}", "fallback": False}
            if kind == "layout" and fallback is not None:
                time.sleep(PAUSE_BETWEEN)
                try:
                    fallback(account, acc)
                    r.update(ok=True, fallback=True)     # запасной путь сработал — работаем, в сводку
                except Exception as e2:
                    r["fallback_error"] = f"{type(e2).__name__}: {str(e2)[:150]}"
            out[area] = r
        time.sleep(PAUSE_BETWEEN)
    return out


# ─── Сохранение страницы без секретов ───────────────────────────────────────

_SECRET_PATTERNS = [
    (re.compile(r'data-app-data="[^"]*"'), 'data-app-data="[скрыто]"'),
    (re.compile(r'(name="csrf_token"[^>]*value=")[^"]*'), r"\1[скрыто]"),
    (re.compile(r'(value=")[^"]*("[^>]*name="csrf_token")'), r"\1[скрыто]\2"),
    (re.compile(r"golden_key[^;\"'<\s]*", re.I), "golden_key=[скрыто]"),
    (re.compile(r"PHPSESSID[^;\"'<\s]*", re.I), "PHPSESSID=[скрыто]"),
    (re.compile(r"\b[a-z0-9]{32}\b"), "[скрыто32]"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+"), "[email]"),
    (re.compile(r"\+?\d[\d\s()-]{9,}\d"), "[номер]"),
]


def strip_secrets(html_text: str) -> str:
    s = html_text or ""
    for rx, repl in _SECRET_PATTERNS:
        s = rx.sub(repl, s)
    return s


def save_page(client, area: str, url: Optional[str]) -> Optional[str]:
    if not url:
        return None
    try:
        r = client.account.method("get", url, {}, {}, raise_not_200=False)
        text = strip_secrets(getattr(r, "text", "") or "")
        LAYOUT_DIR.mkdir(parents=True, exist_ok=True)
        path = LAYOUT_DIR / f"{area}-{time.strftime('%Y%m%d-%H%M%S')}.html"
        path.write_text(text[:2_000_000], encoding="utf-8")
        dumps = sorted(LAYOUT_DIR.glob("*.html"))
        for old in dumps[:-KEEP_DUMPS]:
            old.unlink(missing_ok=True)
        return str(path.name)
    except Exception as e:
        logger.debug(f"selfcheck: сохранить страницу: {e}")
        return None


# ─── Состояние «вёрстка сломана» ────────────────────────────────────────────

def layout_state() -> dict:
    try:
        v = _db().kv_get("layout_broken") or {}
        return v if isinstance(v, dict) else {}
    except Exception:
        return {}


def irreversible_blocked() -> Optional[str]:
    """Причина, если необратимые действия (возврат, публикация, автовыдача) сейчас запрещены."""
    st = layout_state()
    if st:
        return f"FunPay изменил страницу ({', '.join(st.get('areas', []))}) — жду, пока разбор снова заработает"
    return None


_suspect: Dict[str, float] = {}


async def check_funpay(force_confirm: bool = False) -> Tuple[bool, str]:
    """Проверка разбора FunPay. → (всё в порядке, описание)."""
    from core import alerts, breaker
    from core.funpay_client import accounts_manager
    clients = accounts_manager.connected_clients()
    if not clients:
        return True, "FunPay не подключён — проверять нечего"
    if not breaker.allow(breaker.FUNPAY):
        return True, "FunPay сейчас на паузе из-за ошибок — проверю позже"
    loop = asyncio.get_running_loop()
    broken: List[str] = []
    degraded: List[str] = []
    errors: List[str] = []
    titles = {a: t for a, t, *_ in CHECKS}
    urls = {a: u for a, _t, _c, _f, u in CHECKS}
    for cl in clients:
        res = await loop.run_in_executor(None, _run_checks, cl)
        for area, r in res.items():
            if r["ok"]:
                if r.get("fallback"):
                    degraded.append(titles[area])
                continue
            if r["kind"] == "network":
                breaker.fail(breaker.FUNPAY, r["error"])
            elif r["kind"] == "layout":
                broken.append(area)
                errors.append(f"{titles[area]}: {r['error']}" + (f"; запасной путь: {r['fallback_error']}"
                                                                 if r.get("fallback_error") else ""))
    now = time.time()
    _db().kv_set("selfcheck_last", {"ts": now, "ok": not broken,
                                    "problem": "; ".join(errors)[:300] if broken else ""})
    if degraded:
        from core import decisions
        decisions.log(None, "digest_info", f"FunPay: основной разбор не сработал, помог запасной путь — "
                                           f"{', '.join(sorted(set(degraded)))}")
    if not broken:
        _suspect.clear()
        if layout_state():
            _db().kv_set("layout_broken", {})
            await alerts.resolve(alerts.LAYOUT, why="страницы FunPay снова разбираются")
            logger.info("🩺 FunPay: страницы снова разбираются — необратимые действия разрешены")
        return True, "FunPay: заказы, чат и лоты читаются"
    key = ",".join(sorted(set(broken)))
    first = _suspect.get(key)
    if not first and not force_confirm:
        _suspect[key] = now
        logger.warning(f"🩺 FunPay: подозрение на смену страницы ({'; '.join(errors)}) — перепроверю через 10 мин")
        return False, "Похоже, FunPay изменил страницу — перепроверю через 10 минут"
    st = layout_state()
    if not st:
        saved = [n for n in (save_page(clients[0], a, urls.get(a)) for a in sorted(set(broken))) if n]
        st = {"since": now, "areas": [titles[a] for a in sorted(set(broken))], "errors": errors[:5], "saved": saved}
        _db().kv_set("layout_broken", st)
        logger.error(f"🩺 FunPay изменил страницу: {'; '.join(errors)}")
    import html as _h
    await alerts.call_owner(
        alerts.LAYOUT,
        f"🧩 <b>FunPay изменил страницу</b> — бот не может прочитать: {_h.escape(', '.join(st['areas']))}.\n"
        f"<code>{_h.escape('; '.join(st.get('errors', []))[:400])}</code>\n\n"
        "Пока так: возвраты, новые публикации и автовыдачу не делаю (всё ждёт), покупателям отвечаю. "
        "Каждый час проверяю сам и продолжу, как только страница снова читается.\n"
        "Нужно обновить бота (кнопка ниже проверит ещё раз)."
        + (f"\nКопия страницы без секретов: data/layout/{_h.escape(st['saved'][0])}" if st.get("saved") else ""))
    return False, "FunPay изменил страницу: " + ", ".join(st["areas"])


# ─── Ресурсы ────────────────────────────────────────────────────────────────

def resources_problem() -> Optional[str]:
    from core import state_db
    data_dir = Path(state_db.default_db().path).parent
    try:
        free = shutil.disk_usage(data_dir).free / 1024 / 1024
        if free < MIN_FREE_MB:
            return f"на диске осталось {free:.0f} МБ"
        probe = data_dir / ".selfcheck"
        probe.write_bytes(b"x" * 4096)
        probe.unlink()
    except OSError as e:
        return f"не могу записать в data/ ({type(e).__name__}: {str(e)[:80]})"
    try:
        from utils.health import container_memory, rss_mb
        me = rss_mb()
        if me is not None and me > MEM_ALERT_MB:
            return f"бот занимает {me:.0f} МБ памяти (лимит тарифа ~180 МБ)"
        used, limit = container_memory()
        if used and limit and used / limit > MEM_CONTAINER_SHARE:
            return f"контейнер занял {used:.0f} из {limit:.0f} МБ памяти"
    except Exception:
        pass
    return None


_res_strikes = 0


async def check_resources() -> Tuple[bool, str]:
    global _res_strikes
    from core import alerts
    p = resources_problem()
    if not p:
        _res_strikes = 0
        if alerts.is_active(alerts.RESOURCES, "disk"):
            await alerts.resolve(alerts.RESOURCES, "disk", "место и память в норме")
        return True, "Место на диске и память в норме"
    _res_strikes += 1
    if _res_strikes < 2:                    # один всплеск — не повод тревожить
        return False, f"Подозрение: {p} — перепроверю"
    await alerts.call_owner(
        alerts.RESOURCES,
        f"💾 <b>Не хватает ресурсов:</b> {p}.\n\nБот продолжает работать, но может упасть или не сохранить данные. "
        "Освободите место / перейдите на тариф с большим объёмом памяти в панели хостинга и перезапустите бота.",
        key="disk")
    return False, p


# ─── Права в канале ─────────────────────────────────────────────────────────

async def check_channel() -> Tuple[bool, str]:
    try:
        from modules import ad_autopost
        if not ad_autopost.active():
            return True, "Автопубликация выключена"
        ok, msg = await ad_autopost.channel_status(force=True)
        return ok, ("Права в канале есть" if ok else msg)
    except Exception as e:
        return True, f"канал не проверен: {e}"


async def check_golden_key() -> Tuple[bool, str]:
    from core.funpay_client import accounts_manager
    if accounts_manager.connected_clients():
        from core import alerts
        await alerts.resolve(alerts.GOLDEN_KEY, why="FunPay подключён")
        return True, "FunPay подключён"
    return False, "FunPay пока не подключён — пришлите новый golden_key кнопкой «Обновить golden_key»"


async def recheck(case: str) -> Tuple[bool, str]:
    """Кнопка «Проверить снова» в вызове владельца."""
    from core import alerts
    try:
        if case == alerts.LAYOUT:
            return await check_funpay(force_confirm=True)
        if case == alerts.CHANNEL:
            return await check_channel()
        if case == alerts.RESOURCES:
            global _res_strikes
            _res_strikes = 1
            return await check_resources()
        if case == alerts.GOLDEN_KEY:
            return await check_golden_key()
    except Exception as e:
        return False, f"Проверка не удалась: {type(e).__name__}"
    return True, "Проверять здесь нечего — нажмите «Понятно», когда разберётесь"


# ─── Цикл ───────────────────────────────────────────────────────────────────

async def run_once() -> Dict[str, Tuple[bool, str]]:
    out = {}
    from core import alerts
    for name, fn in (("resources", check_resources), ("funpay", check_funpay), ("channel", check_channel)):
        try:
            out[name] = await fn()
        except Exception as e:
            logger.warning(f"selfcheck {name}: {e}")
    try:
        await alerts.retry_undelivered()
        await alerts.resume_orphan_lots()
        from core import refunds
        await refunds.ask_held()          # возвраты, остановленные выключением автономии, — владельцу
    except Exception as e:
        logger.debug(f"selfcheck retry: {e}")
    return out


_task: Optional[asyncio.Task] = None


async def _loop() -> None:
    await asyncio.sleep(FIRST_DELAY_SEC)
    while True:
        res = await run_once()
        suspect = any(not ok and "перепровер" in txt for ok, txt in res.values())
        await asyncio.sleep(CONFIRM_SEC if suspect else EVERY_SEC)


def start() -> None:
    global _task
    if _task is None or _task.done():
        _task = asyncio.get_running_loop().create_task(_loop())
