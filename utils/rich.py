"""
Оформление сообщений владельцу в Telegram — единый «богатый» вид.

Всё, что приходит в разметку, экранируется здесь: текст покупателя, ники, названия лотов.
Возможности Telegram (HTML):
  <blockquote> / <blockquote expandable>  — цитата; длинная сворачивается в 3 строки с «Показать ещё»
  <tg-spoiler>                             — скрытый текст (выданный товар: не видно через плечо)
  <a href>                                 — заказ, покупатель, чат на FunPay — кликабельны
  эффекты сообщений (🎉, ❤️)                — анимация при продаже и отзыве 5★, только в личке

Вид карточки:
  🛒 <b>Новая продажа</b> · #ABCD1234
  ├ 📦 Пост в канале на 24 ч
  ├ 💵 <b>700 ₽</b>
  └ 👤 Vasya
"""
from __future__ import annotations

import html
import re
from typing import Iterable, List, Optional, Sequence, Tuple, Union

TEXT_LIMIT = 4096          # Telegram: длина текста сообщения (видимые символы, без тегов)
CAPTION_LIMIT = 1024       # подпись к фото

# Эффекты сообщений (Bot API 7.4, только личные чаты). Неизвестный эффект Telegram отклоняет —
# отправка тогда повторяется без эффекта (modules/notifications.py).
EFFECT_PARTY = "5046509860389126442"     # 🎉
EFFECT_HEART = "5044134455711629726"     # ❤️
EFFECT_LIKE = "5107584321108051014"      # 👍
EFFECT_FIRE = "5104841245755180586"      # 🔥

_ORDER_RX = re.compile(r"^[A-Za-z0-9]{8}$")


def esc(x) -> str:
    return html.escape(str(x if x is not None else ""), quote=False)


def attr(x) -> str:
    return html.escape(str(x or ""), quote=True)


def b(x) -> str:
    return f"<b>{esc(x)}</b>"


def i(x) -> str:
    return f"<i>{esc(x)}</i>"


def code(x) -> str:
    return f"<code>{esc(x)}</code>"


def link(text, url: Optional[str]) -> str:
    """Ссылка — только http(s); иначе просто текст."""
    u = str(url or "")
    if not u.startswith(("https://", "http://")):
        return esc(text)
    return f'<a href="{attr(u)}">{esc(text)}</a>'


def spoiler(x) -> str:
    return f"<tg-spoiler>{esc(x)}</tg-spoiler>"


def cut(text, limit: int) -> str:
    """Обрезать обычный (не HTML) текст по словам, с «…»."""
    t = str(text or "")
    if len(t) <= limit:
        return t
    t = t[:limit]
    sp = t.rfind(" ")
    if sp > limit * 0.7:
        t = t[:sp]
    return t.rstrip(" ,.;:—-") + "…"


def quote(text, limit: int = 1000, expand_over: int = 280, expand_lines: int = 5,
          expandable: Optional[bool] = None) -> str:
    """Цитата. Длинная (больше expand_over символов или expand_lines строк) — сворачиваемая."""
    t = cut(str(text or "").strip(), limit)
    if not t:
        return ""
    if expandable is None:
        expandable = len(t) > expand_over or t.count("\n") + 1 > expand_lines
    tag = "blockquote expandable" if expandable else "blockquote"
    return f"<{tag}>{esc(t)}</blockquote>"


def quote_html(inner_html: str, expandable: bool = True) -> str:
    """Цитата из уже готовой разметки (списки сводки и т.п.)."""
    if not inner_html.strip():
        return ""
    tag = "blockquote expandable" if expandable else "blockquote"
    return f"<{tag}>{inner_html}</blockquote>"


Row = Union[str, Tuple[str, str]]


def tree(rows: Iterable[Optional[Row]]) -> str:
    """Строки карточки с «├ … └». rows — готовая разметка (или (эмодзи, разметка)); пустые пропускаются."""
    items: List[str] = []
    for r in rows:
        if not r:
            continue
        if isinstance(r, tuple):
            r = " ".join(x for x in r if x)
        items.append(r)
    out = []
    for n, r in enumerate(items):
        out.append(("└ " if n == len(items) - 1 else "├ ") + r)
    return "\n".join(out)


def title(emoji: str, text: str, *extra: str) -> str:
    """Заголовок: «🛒 <b>Новая продажа</b> · #ABCD1234». extra — готовая разметка."""
    head = (f"{emoji} " if emoji else "") + f"<b>{esc(text)}</b>"
    rest = [x for x in extra if x]
    return head + ("" if not rest else " · " + " · ".join(rest))


# ─── FunPay ─────────────────────────────────────────────────────────────────

def order_url(order_id) -> Optional[str]:
    oid = str(order_id or "").lstrip("#")
    return f"https://funpay.com/orders/{oid}/" if _ORDER_RX.match(oid) else None


def order_link(order_id) -> str:
    """«#ABCD1234» — ссылкой на страницу заказа (если номер похож на настоящий)."""
    oid = str(order_id or "").lstrip("#")
    if not oid:
        return ""
    url = order_url(oid)
    return link(f"#{oid}", url) if url else esc(f"#{oid}")


def user_url(uid) -> Optional[str]:
    try:
        uid = int(uid)
    except (TypeError, ValueError):
        return None
    return f"https://funpay.com/users/{uid}/" if uid > 0 else None


def user_link(name, uid=None) -> str:
    url = user_url(uid)
    return link(name or "?", url) if url else b(name or "?")


def chat_url(chat_id) -> Optional[str]:
    cid = str(chat_id or "")
    if not cid:
        return None
    if cid.startswith("users-") or cid.isdigit():
        return f"https://funpay.com/chat/?node={cid}"
    return None


# ─── Числа ──────────────────────────────────────────────────────────────────

def money(x, currency: str = "₽") -> str:
    """1234.5 → «1 234,5 ₽»; уже строка с валютой — как есть."""
    if x is None or x == "":
        return ""
    if isinstance(x, str):
        s = x.strip()
        try:
            x = float(s.replace(" ", "").replace(",", "."))
        except ValueError:
            return s
    try:
        v = float(x)
    except (TypeError, ValueError):
        return str(x)
    txt = f"{v:,.2f}".rstrip("0").rstrip(".").replace(",", " ").replace(".", ",")
    return f"{txt} {currency}".strip()


def currency_sign(cur) -> str:
    s = str(getattr(cur, "name", cur) or "").upper()
    return {"RUB": "₽", "USD": "$", "EUR": "€"}.get(s, "₽")


def stars(n) -> str:
    try:
        n = int(n)
    except (TypeError, ValueError):
        return ""
    if not 1 <= n <= 5:
        return ""
    return "⭐" * n + "☆" * (5 - n)


def bar(share: float, width: int = 10) -> str:
    """0.7 → «▰▰▰▰▰▰▰▱▱▱»."""
    try:
        share = max(0.0, min(1.0, float(share)))
    except (TypeError, ValueError):
        return ""
    full = round(share * width)
    return "▰" * full + "▱" * (width - full)


# ─── Длина ──────────────────────────────────────────────────────────────────

_TOKEN_RX = re.compile(r"(<[^>]+>)|([^<]+)")


def visible_len(markup: str) -> int:
    """Длина так, как её считает Telegram: без тегов, сущности (&amp;) — один символ."""
    return len(html.unescape(re.sub(r"<[^>]+>", "", markup or "")))


def fit(markup: str, limit: int = TEXT_LIMIT) -> str:
    """Укоротить разметку до limit видимых символов, не ломая теги (открытые — закрываются)."""
    if visible_len(markup) <= limit:
        return markup
    budget = max(0, limit - 1)
    out: List[str] = []
    stack: List[str] = []
    for m in _TOKEN_RX.finditer(markup):
        tag, text = m.group(1), m.group(2)
        if tag:
            name = re.match(r"</?\s*([a-zA-Z-]+)", tag)
            if not name:
                continue
            nm = name.group(1).lower()
            if tag.startswith("</"):
                if stack and stack[-1] == nm:
                    stack.pop()
                    out.append(tag)
                continue
            if budget <= 0:
                break
            stack.append(nm)
            out.append(tag)
            continue
        raw = html.unescape(text)
        if len(raw) <= budget:
            out.append(text)
            budget -= len(raw)
            continue
        out.append(esc(raw[:budget]))
        budget = 0
        break
    out.append("…")
    for nm in reversed(stack):
        out.append(f"</{nm}>")
    return "".join(out)


def join(*parts: Optional[str], sep: str = "\n") -> str:
    return sep.join(p for p in parts if p)


def blocks(*parts: Optional[str]) -> str:
    """Блоки карточки через пустую строку (цитата — без пустой строки перед ней не нужна)."""
    return "\n\n".join(p for p in parts if p)


def lines(items: Sequence[str], bullet: str = "•", limit: int = 0) -> str:
    """Готовые строки разметки списком; limit — показать не больше, «… и ещё N»."""
    shown = list(items[:limit]) if limit else list(items)
    out = [f"{bullet} {x}" for x in shown]
    if limit and len(items) > limit:
        out.append(f"<i>… и ещё {len(items) - limit}</i>")
    return "\n".join(out)
