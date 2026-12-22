"""
🔎 Вышел ли пост в канал? (дефект 9, раздел 4.4 задания)

Бот перезапустился посреди публикации: Telegram мог успеть принять пост, а бот — не успеть записать это.
Публиковать вслепую нельзя (будет два одинаковых поста), бросать заказ — тоже. Поэтому проверяем канал:

  • открытый канал (есть @username) — публичная страница https://t.me/s/<канал>: ищем пост с нашим
    текстом среди сообщений после последнего известного номера (и не старше начала публикации);
  • закрытый канал — пересылаем следующие за последним известным номера сообщений в служебный чат
    (ваш чат с ботом), сравниваем текст и сразу удаляем пересланную копию.

→ (номер сообщения или None, проверено ли). «Не проверено» — страница недоступна / пересылка запрещена.
"""
from __future__ import annotations

import asyncio
import re
from datetime import datetime
from typing import List, Optional, Tuple

from utils.logger import logger

FORWARD_SPAN = 30            # сколько номеров после последнего известного проверяем пересылкой
FORWARD_MISSES_STOP = 6      # столько «нет такого сообщения» подряд — дальше канала нет
_WORD = re.compile(r"\w+", re.U)


def norm(text: str) -> str:
    """Сравнение без оформления: только слова в нижнем регистре (эмодзи, разметка, пробелы не важны)."""
    return " ".join(_WORD.findall((text or "").lower()))


def similar(ours: str, theirs: str) -> bool:
    a, b = norm(ours), norm(theirs)
    if not a or not b:
        return False
    head = a[:160]
    return head in b or b[:160] in a


def parse_public_page(html_text: str, username: str) -> List[Tuple[int, str, Optional[float]]]:
    """Страница t.me/s/<канал> → [(номер, текст, время)]."""
    from bs4 import BeautifulSoup
    out = []
    soup = BeautifulSoup(html_text, "html.parser")
    for div in soup.select("div.tgme_widget_message[data-post]"):
        post = div.get("data-post") or ""
        name, _, num = post.rpartition("/")
        if not num.isdigit() or name.lower() != username.lower():
            continue
        body = div.select_one(".tgme_widget_message_text")
        text = body.get_text(" ", strip=True) if body else ""
        ts = None
        t = div.select_one("time[datetime]")
        if t is not None:
            try:
                ts = datetime.fromisoformat(t["datetime"].replace("Z", "+00:00")).timestamp()
            except (ValueError, KeyError):
                ts = None
        out.append((int(num), text, ts))
    return out


def _fetch(url: str) -> Optional[str]:
    import requests
    try:
        r = requests.get(url, timeout=15, headers={"User-Agent": "Mozilla/5.0"})
        if r.status_code == 200 and "tgme_widget_message" in r.text:
            return r.text
        logger.debug(f"channel_probe: {url} → HTTP {r.status_code}")
    except Exception as e:
        logger.debug(f"channel_probe: {url}: {e}")
    return None


async def find_public(username: str, text: str, after_mid: Optional[int], since_ts: Optional[float]
                      ) -> Optional[Optional[int]]:
    """→ номер найденного поста, None внутри — не найден; None снаружи (через исключение-флаг) — не проверено."""
    loop = asyncio.get_running_loop()
    urls = [f"https://t.me/s/{username}"]
    if after_mid:
        urls.insert(0, f"https://t.me/s/{username}?after={int(after_mid)}")
    pages = [await loop.run_in_executor(None, _fetch, u) for u in urls]
    pages = [p for p in pages if p]
    if not pages:
        raise LookupError("страница канала недоступна")
    for page in pages:
        for mid, body, ts in parse_public_page(page, username):
            if after_mid and mid <= after_mid:
                continue
            if since_ts and ts and ts < since_ts - 120:
                continue
            if similar(text, body):
                return mid
    return None


async def find_by_forward(bot, channel_id, service_chat, text: str, after_mid: int) -> Optional[int]:
    """Пересылка следующих номеров в служебный чат. → номер или None; LookupError — проверить нельзя."""
    misses = 0
    for mid in range(int(after_mid) + 1, int(after_mid) + FORWARD_SPAN + 1):
        try:
            m = await bot.forward_message(service_chat, channel_id, mid, disable_notification=True)
        except Exception as e:
            low = str(e).lower()
            if "not found" in low or "message_id_invalid" in low:
                misses += 1
                if misses >= FORWARD_MISSES_STOP:
                    return None
                continue
            raise LookupError(f"пересылка из канала не удалась: {e}") from e
        misses = 0
        body = getattr(m, "text", None) or getattr(m, "caption", None) or ""
        try:
            await bot.delete_message(service_chat, m.message_id)
        except Exception:
            pass
        if similar(text, body):
            return mid
    return None


async def find_post(bot, channel_id, username: str, text: str, after_mid: Optional[int],
                    since_ts: Optional[float], service_chat) -> Tuple[Optional[int], bool]:
    """→ (номер поста или None, проверено ли)."""
    if not norm(text):
        return None, False                     # пост без текста — сравнивать нечего
    if username:
        try:
            return await find_public(username, text, after_mid, since_ts), True
        except LookupError as e:
            logger.info(f"channel_probe: {e} — пробую пересылкой")
    if after_mid and service_chat:
        try:
            return await find_by_forward(bot, channel_id, service_chat, text, after_mid), True
        except LookupError as e:
            logger.info(f"channel_probe: {e}")
    return None, False


async def views(username: str, mid: int) -> Optional[str]:
    """Просмотры поста открытого канала (как их показывает t.me, например «1.2K»). None — не узнали."""
    from bs4 import BeautifulSoup
    page = await asyncio.get_running_loop().run_in_executor(
        None, _fetch, f"https://t.me/s/{username}?before={int(mid) + 1}")
    if not page:
        return None
    soup = BeautifulSoup(page, "html.parser")
    div = soup.select_one(f'div.tgme_widget_message[data-post="{username}/{int(mid)}"]')
    v = div.select_one(".tgme_widget_message_views") if div else None
    return v.get_text(strip=True) if v else None
