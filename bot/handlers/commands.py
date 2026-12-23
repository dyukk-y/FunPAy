"""
Все слэш-команды из FunPayBot.com (скрины 6-11):

/menu, /profile, /balance, /restart, /golden_key, /ban, /unban, /black_list,
/upload_chat_img, /upload_offer_img, /test_lot, /logs, /about, /sys, /del_logs,
/power_off, /watermark, /check_updates, /plugins
"""
from __future__ import annotations

import asyncio
import html
import os
import platform
from datetime import datetime
from pathlib import Path

from aiogram import F, Router, types
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import FSInputFile

from bot.handlers.auth import is_admin, is_authorized
from config.settings import config_manager
from core.funpay_client import funpay_client
from utils.logger import logger

router = Router(name="commands")

LOG_DIR = Path(__file__).resolve().parent.parent.parent / "data" / "logs"


def _ensure(msg: types.Message) -> bool:
    if not is_authorized(msg.from_user.id):
        return False
    return True


# ─── /profile ────────────────────────────────────────────────────────────────

@router.message(Command("profile"))
async def cmd_profile(msg: types.Message) -> None:
    if not _ensure(msg):
        return
    fp = config_manager.settings.funpay
    if not funpay_client.account:
        await msg.answer(_NOT_CONNECTED)
        return
    bal = await funpay_client.aget_balance()
    active = await funpay_client.aget_active_orders_count()
    text = (
        f"👤 <b>Профиль FunPay</b>\n\n"
        f"Аккаунт: <b>{fp.username}</b>\n"
        f"ID: <code>{fp.account_id}</code>\n"
        f"Ссылка: https://funpay.com/users/{fp.account_id}/\n\n"
        f"Баланс: <code>{bal['rub']:.2f}₽ / {bal['usd']:.2f}$ / {bal['eur']:.2f}€</code>\n"
        f"Активных заказов: <b>{active}</b>"
    )
    await msg.answer(text, disable_web_page_preview=True)


_NOT_CONNECTED = "🔴 FunPay не подключён — пришлите golden_key: /golden_key"


# ─── /balance ────────────────────────────────────────────────────────────────

@router.message(Command("balance"))
async def cmd_balance(msg: types.Message) -> None:
    if not _ensure(msg):
        return
    if not funpay_client.account:
        await msg.answer(_NOT_CONNECTED)
        return
    bal = await funpay_client.aget_balance()
    await msg.answer(
        f"💰 <b>Баланс</b>\n\n"
        f"<code>{bal['rub']:.2f} ₽</code>\n"
        f"<code>{bal['usd']:.2f} $</code>\n"
        f"<code>{bal['eur']:.2f} €</code>"
    )


# ─── /restart ────────────────────────────────────────────────────────────────

@router.message(Command("restart"))
async def cmd_restart(msg: types.Message) -> None:
    if not is_admin(msg.from_user.id):
        await msg.answer("⛔ Только для админов."); return
    await msg.answer("🔄 Перезапускаю бота...")
    logger.info(f"Перезапуск инициирован админом {msg.from_user.id}")
    # Корректный рестарт через replace процесса (utils/restart.py — штатный, без ложной тревоги)
    from utils.restart import restart_soon
    restart_soon(1.0)


# ─── /golden_key ─────────────────────────────────────────────────────────────

# Команда /golden_key перенесена в bot/handlers/golden_key.py
# (проверка ключа, удаление сообщения с ключом, автоперезапуск).


# ─── /ban /unban /black_list ─────────────────────────────────────────────────

@router.message(Command("ban"))
async def cmd_ban(msg: types.Message) -> None:
    if not _ensure(msg):
        return
    parts = (msg.text or "").split(maxsplit=1)
    if len(parts) < 2:
        await msg.answer("Использование: <code>/ban &lt;ник&gt;</code>"); return
    nick = parts[1].strip()
    if nick not in config_manager.settings.blacklist.nicknames:
        config_manager.settings.blacklist.nicknames.append(nick)
        config_manager.save()
    await msg.answer(f"🚫 Добавлен в чёрный список: <code>{nick}</code>")


@router.message(Command("unban"))
async def cmd_unban(msg: types.Message) -> None:
    if not _ensure(msg):
        return
    parts = (msg.text or "").split(maxsplit=1)
    if len(parts) < 2:
        await msg.answer("Использование: <code>/unban &lt;ник&gt;</code>"); return
    nick = parts[1].strip()
    bl = config_manager.settings.blacklist.nicknames
    if nick in bl:
        bl.remove(nick)
        config_manager.save()
        await msg.answer(f"✅ Удалён из чёрного списка: <code>{nick}</code>")
    else:
        await msg.answer(f"Ник <code>{nick}</code> не найден в списке.")


@router.message(Command("black_list"))
async def cmd_black_list(msg: types.Message) -> None:
    if not _ensure(msg):
        return
    nicks = config_manager.settings.blacklist.nicknames
    if not nicks:
        await msg.answer("🚫 Чёрный список пуст."); return
    await msg.answer(
        "🚫 <b>Чёрный список</b>\n\n" + "\n".join(f"• <code>{n}</code>" for n in nicks)
    )


# ─── /upload_chat_img /upload_offer_img ──────────────────────────────────────

@router.message(Command("upload_chat_img"))
async def cmd_upload_chat_img(msg: types.Message, state: FSMContext) -> None:
    if not _ensure(msg):
        return
    await msg.answer(
        "📷 Прикрепите изображение следующим сообщением.\n"
        "Бот загрузит его на FunPay и пришлёт image_id, который можно вставлять в чат."
    )
    from bot.states import EditStates
    await state.set_state(EditStates.editing_text)
    await state.update_data(__upload_mode__="chat")


@router.message(Command("upload_offer_img"))
async def cmd_upload_offer_img(msg: types.Message, state: FSMContext) -> None:
    if not _ensure(msg):
        return
    await msg.answer(
        "📷 Прикрепите изображение следующим сообщением.\n"
        "Бот загрузит его на FunPay для использования в лотах."
    )
    from bot.states import EditStates
    await state.set_state(EditStates.editing_text)
    await state.update_data(__upload_mode__="offer")


@router.message(F.photo)
async def handle_photo_upload(msg: types.Message, state: FSMContext) -> None:
    """Если ждём фото для загрузки — обрабатываем, иначе игнорим."""
    if not _ensure(msg):
        return
    data = await state.get_data()
    mode = data.get("__upload_mode__")
    if not mode:
        return
    if not funpay_client.account:
        await msg.answer("❌ Бот не подключён к FunPay."); await state.clear(); return

    # Скачиваем фото
    largest = msg.photo[-1]
    tmp_path = Path("/tmp") / f"upload_{largest.file_id}.jpg"
    try:
        await msg.bot.download(largest, destination=tmp_path)
    except Exception as e:
        await msg.answer(f"❌ Не удалось скачать: {e}"); await state.clear(); return

    try:
        loop = asyncio.get_event_loop()
        if mode == "chat":
            image_id = await loop.run_in_executor(
                None, funpay_client.account.upload_image, str(tmp_path)
            )
        else:
            image_id = await loop.run_in_executor(
                None,
                lambda: funpay_client.account.upload_image(str(tmp_path), type_="offer"),
            )
        await msg.answer(f"✅ Загружено!\nimage_id: <code>{image_id}</code>")
    except Exception as e:
        await msg.answer(f"❌ Ошибка загрузки: {e}")
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass
        await state.clear()


# ─── /test_lot ───────────────────────────────────────────────────────────────

@router.message(Command("test_lot"))
async def cmd_test_lot(msg: types.Message) -> None:
    if not _ensure(msg):
        return
    parts = (msg.text or "").split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip().isdigit():
        await msg.answer("Использование: <code>/test_lot &lt;ID лота&gt;</code>"); return
    lot_id = parts[1].strip()
    from modules.auto_delivery import test_delivery
    result = await test_delivery(lot_id)
    await msg.answer(f"🧪 <b>Тест лота {lot_id}</b>\n\n{result}")


# ─── /logs /del_logs ─────────────────────────────────────────────────────────

@router.message(Command("logs"))
async def cmd_logs(msg: types.Message) -> None:
    if not is_admin(msg.from_user.id):
        await msg.answer("⛔ Только для админов."); return
    log_path = LOG_DIR / "bot.log"
    if not log_path.exists():
        await msg.answer("❌ Файл логов не найден."); return
    try:
        await msg.answer_document(FSInputFile(log_path), caption="📄 Текущий лог-файл")
    except Exception as e:
        await msg.answer(f"❌ Не удалось отправить: {e}")


@router.message(Command("del_logs"))
async def cmd_del_logs(msg: types.Message) -> None:
    if not is_admin(msg.from_user.id):
        await msg.answer("⛔ Только для админов."); return
    if not LOG_DIR.exists():
        await msg.answer("❌ Папка логов не найдена."); return
    n = 0
    for f in LOG_DIR.glob("bot.log.*"):  # удаляем только архивные
        try:
            f.unlink()
            n += 1
        except Exception:
            pass
    await msg.answer(f"🗑 Удалено старых лог-файлов: <b>{n}</b>")


# ─── /about ──────────────────────────────────────────────────────────────────

def _about_text() -> str:
    from utils.branding import BOT_NAME, ORIGINAL_CREDIT
    return (
        f"🤖 <b>{BOT_NAME}</b> · v{config_manager.settings.version}\n\n"
        "📣 Реклама в канал прямо из чата FunPay: текст и фото от покупателя → пост → ссылка покупателю\n"
        "🧠 Автоответы в вашем стиле — бот учится на ваших ответах\n"
        "📈 Автоподнятие лотов · 🔵 онлайн 24/7\n"
        "🛒 Ответы после оплаты и подтверждения, просьба об отзыве\n"
        "📝 Автообновление текстов и цен лотов\n"
        "📩 Все заказы и сообщения — в Telegram\n"
        "🩺 Сам перезапускается при сбоях и сообщает причину\n\n"
        f"<i>{ORIGINAL_CREDIT}</i>"
    )


@router.message(Command("about"))
async def cmd_about(msg: types.Message) -> None:
    if not _ensure(msg):
        return
    await msg.answer(_about_text(), disable_web_page_preview=True)


@router.callback_query(F.data == "info:about")
async def cb_info_about(c: types.CallbackQuery) -> None:
    """Кнопка «ℹ️ О боте» из приветствия неавторизованного юзера."""
    await c.message.answer(_about_text(), disable_web_page_preview=True)
    await c.answer()


# ─── /sys ────────────────────────────────────────────────────────────────────

@router.message(Command("sys"))
async def cmd_sys(msg: types.Message) -> None:
    if not is_admin(msg.from_user.id):
        await msg.answer("⛔ Только для админов."); return

    # Системная информация
    try:
        import psutil  # опциональная зависимость
        cpu = psutil.cpu_percent(interval=0.5)
        mem = psutil.virtual_memory()
        ram_used = mem.used / 1024**3
        ram_total = mem.total / 1024**3
        ram_line = f"RAM: <code>{ram_used:.1f} / {ram_total:.1f} ГБ ({mem.percent}%)</code>\n"
        cpu_line = f"CPU: <code>{cpu}%</code>\n"
    except ImportError:
        ram_line = "RAM: <i>(установите psutil)</i>\n"
        cpu_line = "CPU: <i>(установите psutil)</i>\n"

    # Размер логов
    log_size = 0
    if LOG_DIR.exists():
        log_size = sum(f.stat().st_size for f in LOG_DIR.glob("**/*") if f.is_file())

    text = (
        f"🖥 <b>Системная информация</b>\n\n"
        f"OS: <code>{platform.system()} {platform.release()}</code>\n"
        f"Python: <code>{platform.python_version()}</code>\n"
        f"{cpu_line}{ram_line}"
        f"Логи: <code>{log_size / 1024:.1f} КБ</code>\n"
        f"Время сервера: <code>{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}</code>\n\n"
        f"FunPay подключён: {'✅' if funpay_client.account else '❌'}"
    )
    await msg.answer(text)


# ─── /power_off ──────────────────────────────────────────────────────────────

@router.message(Command("power_off"))
async def cmd_power_off(msg: types.Message) -> None:
    if not is_admin(msg.from_user.id):
        await msg.answer("⛔ Только для админов."); return
    await msg.answer("🛑 Бот выключается. Чтобы запустить снова — выполните <code>python main.py</code> на сервере (на хостинге — нажмите «Перезапустить» в панели).")
    logger.warning(f"Бот выключен админом {msg.from_user.id}")
    from core.funpay_client import accounts_manager
    accounts_manager.stop_all()
    # graceful exit
    from utils.health import mark_clean_shutdown
    mark_clean_shutdown()
    asyncio.get_event_loop().call_later(1, lambda: os._exit(0))


# ─── /watermark ──────────────────────────────────────────────────────────────

@router.message(Command("watermark"))
async def cmd_watermark(msg: types.Message, state: FSMContext) -> None:
    if not is_admin(msg.from_user.id):
        await msg.answer("⛔ Только для админов."); return
    cur = config_manager.settings.watermark.text
    await msg.answer(
        f"💧 <b>Водяной знак</b>\n\nТекущий:\n<code>{cur}</code>\n\nОтправьте новый текст:"
    )
    from bot.states import EditStates
    await state.set_state(EditStates.editing_text)
    await state.update_data(target="watermark.text", back_to="menu:system")


# ─── /check_updates ──────────────────────────────────────────────────────────

def _fmt_file_list(paths: list[str], limit: int = 30) -> str:
    if not paths:
        return ""
    shown = paths[:limit]
    lines = "\n".join(f"• <code>{p}</code>" for p in shown)
    if len(paths) > limit:
        lines += f"\n… и ещё {len(paths) - limit}"
    return lines


def _fmt_update_state() -> str:
    from utils import update_guard
    st = update_guard.load()
    lines = []
    if st.get("installed_label"):
        lines.append(f"Установлено обновлением: <b>{html.escape(str(st['installed_label']))}</b>")
    ph = st.get("phase")
    if ph == "observing":
        lines.append("🔄 Идёт 10-минутное наблюдение за новой версией.")
    elif ph in ("rolled_back", "failed") and st.get("reason"):
        lines.append(f"↩️ Последнее обновление {html.escape(str(st.get('label')))} не встало: "
                     f"{html.escape(str(st['reason'])[:300])}")
    return "\n".join(lines)


@router.message(Command("digest"))
async def cmd_digest(msg: types.Message) -> None:
    """Сводка за последние сутки прямо сейчас (обычно приходит сама в DIGEST_AT)."""
    if not _ensure(msg):
        return
    from core import digest
    import time as _t
    now = _t.time()
    await msg.answer(digest.render(digest.collect(now - 86400, now)), parse_mode="HTML",
                     disable_web_page_preview=True)


@router.message(Command("health"))
async def cmd_health(msg: types.Message) -> None:
    """Самопроверка сейчас: FunPay (заказы, чат, лоты), место и память, права в канале, предохранители."""
    if not _ensure(msg):
        return
    from core import breaker, selfcheck
    wait = await msg.answer("🩺 Проверяю…")
    res = await selfcheck.run_once()
    names = {"resources": "Место и память", "funpay": "FunPay", "channel": "Канал"}
    lines = ["🩺 <b>Самопроверка</b>", ""]
    for k, (ok, text) in res.items():
        lines.append(f"{'✅' if ok else '⚠️'} {names.get(k, k)}: {html.escape(text)}")
    opened = {n: s for n, s in breaker.states().items() if s["open"]}
    for n, s in opened.items():
        lines.append(f"⛑ {n}: пауза ещё {s['remaining']} с ({html.escape(s['last_error'][:80])})")
    await wait.edit_text("\n".join(lines), parse_mode="HTML")


@router.message(Command("check_updates"))
async def cmd_check_updates(msg: types.Message) -> None:
    if not _ensure(msg):
        return
    from utils import updater
    u = config_manager.settings.update
    wait = await msg.answer(f"🔄 Текущая версия: <b>{config_manager.settings.version}</b>\n\nПроверяю GitHub…")
    loop = asyncio.get_running_loop()
    rel, rel_err = await loop.run_in_executor(None, updater.latest_release)
    sha, err = await loop.run_in_executor(None, updater.branch_head)
    parts = [f"🔄 Текущая версия: <b>{config_manager.settings.version}</b>"]
    state = _fmt_update_state()
    if state:
        parts.append(state)
    if rel:
        parts.append(f"🏷 Последний релиз: <b>{html.escape(rel['tag'])}</b> — "
                     + ("ставится сам ночью (3:00–6:00 МСК), если проверки CI зелёные" if u.auto
                        else "автоустановка выключена"))
    elif rel_err:
        parts.append(f"🏷 Релизы: не проверил ({html.escape(rel_err)})")
    else:
        parts.append("🏷 Релизов пока нет — автоустановка ждёт первый релиз.")
    if err or not sha:
        parts.append(f"❌ Ветка {html.escape(u.branch)}: {html.escape(err or 'нет ответа')}")
        await wait.edit_text("\n".join(parts))
        return
    changed, cerr = await loop.run_in_executor(None, updater.check_only, sha)
    ci, ci_detail = await loop.run_in_executor(None, updater.ci_state, sha)
    if cerr:
        parts.append(f"❌ Не удалось сравнить файлы: <code>{html.escape(cerr)}</code>")
    elif not changed:
        parts.append(f"✅ Код совпадает с веткой {html.escape(u.branch)} — обновлять нечего.")
    else:
        mark = {"green": "✅", "pending": "⏳", "red": "❌", "none": "⚠️"}.get(ci, "⚠️")
        parts.append(f"📦 В ветке {html.escape(u.branch)} изменено файлов: <b>{len(changed)}</b>\n"
                     f"{_fmt_file_list(changed, 15)}\n\nПроверки CI: {mark} {html.escape(ci_detail)}")
        parts.append("Установить: /update (проверка, переключение, 10 минут наблюдения, откат при сбое)"
                     if ci == "green" else "Установка станет доступна, когда проверки CI пройдут.")
    await wait.edit_text("\n".join(parts))


# ─── /update ───────────────────────────────────────────────────────────────────

@router.message(Command("update"))
async def cmd_update(msg: types.Message) -> None:
    """Последний коммит ветки — только с зелёным CI; /update force — без проверки CI
    (пробный запуск, наблюдение и откат остаются)."""
    if not is_admin(msg.from_user.id):
        await msg.answer("⛔ Только для админов.")
        return
    from utils import updater
    if not config_manager.settings.update.enabled:
        await msg.answer("⚠️ Обновления отключены в настройках.")
        return
    force = "force" in (msg.text or "").lower().split()[1:]
    wait = await msg.answer("🔄 Проверяю последнюю версию на GitHub…")
    loop = asyncio.get_running_loop()
    sha, err = await loop.run_in_executor(None, updater.branch_head)
    if err or not sha:
        await wait.edit_text(f"❌ Обновление не выполнено:\n<code>{html.escape(err or 'нет ответа GitHub')}</code>")
        return
    ci, detail = await loop.run_in_executor(None, updater.ci_state, sha)
    if ci != updater.GREEN and not force:
        hint = {"pending": "Проверки ещё идут — повторите /update через пару минут.",
                "red": "Эта версия не прошла проверки — ставить её небезопасно.",
                "none": "Проверок нет. Поставить всё равно: /update force (пробный запуск и откат при сбое останутся)."}
        await wait.edit_text(f"⏸ Не обновляю: {html.escape(detail)}\n{hint.get(ci, '')}")
        return
    label = f"{config_manager.settings.update.branch}@{sha[:7]}"
    await wait.edit_text(f"⬇️ Скачиваю {html.escape(label)} в отдельную папку и сверяю с GitHub… "
                         "Если сейчас идёт публикация или выдача — дождусь её окончания (до 10 минут).")
    status, text = await updater.update_to(sha, label, manual=True)
    icon = {"staged": "✅", "uptodate": "✅", "busy": "⏸", "error": "❌"}.get(status, "ℹ️")
    await wait.edit_text(f"{icon} {html.escape(text)}")


# ─── /plugins ────────────────────────────────────────────────────────────────
# (перенесён в bot/handlers/plugins.py — там полноценное меню как в FunPayBot.com)


# ─── /test_msg — тестовое уведомление ────────────────────────────────────────

@router.message(Command("test_msg"))
async def cmd_test_msg(msg: types.Message) -> None:
    """Имитирует входящее сообщение в FunPay-чате — для проверки внешнего вида."""
    if not _ensure(msg):
        return

    # Создаём фейковое сообщение
    # chat_id = -1 — сентинел для тестовых сообщений. funpay_client.send_message
    # проверяет cid <= 0 и тихо пропускает — реальный запрос к FunPay не уходит.
    class FakeMessage:
        author = "TestBuyer"
        author_id = 999999
        chat_id = -1
        chat_name = "TestBuyer"
        text = (
            "Привет! Это тестовое уведомление.\n"
            "Хотел бы заказать ваш товар — расскажите подробнее, пожалуйста?"
        )

    from core.event_bus import Event, event_bus
    await event_bus.emit(Event.NEW_MESSAGE, FakeMessage())
    await msg.answer(
        "✅ Тестовое уведомление отправлено.\n\n"
        "Если ничего не пришло — проверьте, что включены уведомления "
        "о сообщениях в /menu → 🔧 Система → 🔔 Уведомления."
    )


# ─── /gen_desc — генерация описания лота через ИИ ────────────────────────────

@router.message(Command("gen_desc"))
async def cmd_gen_desc(msg: types.Message) -> None:
    """Использование: /gen_desc <lot_id> [подсказка для ИИ]"""
    if not _ensure(msg):
        return

    parts = (msg.text or "").split(maxsplit=2)
    if len(parts) < 2 or not parts[1].strip().isdigit():
        await msg.answer(
            "Использование: <code>/gen_desc &lt;lot_id&gt; [подсказка]</code>\n\n"
            "Пример: <code>/gen_desc 12345</code>\n"
            "С подсказкой: <code>/gen_desc 12345 сделай акцент на скорости выдачи</code>"
        )
        return

    from config.settings import config_manager
    if not config_manager.settings.lot_desc_generator.enabled:
        await msg.answer(
            "🔴 Генератор описаний выключен.\n"
            "Включите его: /menu → 🤖 Автоматизация → 🧠 ИИ-помощник → 📝 Описания лотов"
        )
        return
    if not config_manager.settings.ai.api_key:
        await msg.answer(
            "❌ Не задан API-ключ ИИ.\n"
            "Настройте: /menu → 🤖 Автоматизация → 🧠 ИИ-помощник → 🔑 Ключ"
        )
        return

    lot_id = int(parts[1])
    hint = parts[2] if len(parts) > 2 else ""

    status_msg = await msg.answer("⏳ Генерирую описания...")

    from modules.lot_descriptions import generate_descriptions
    variants = await generate_descriptions(lot_id, hint)

    if not variants:
        await status_msg.edit_text(
            "❌ Не удалось сгенерировать описания.\n"
            "Возможные причины: лот не найден, ИИ-API вернул ошибку, ключ недействителен."
        )
        return

    text = f"✨ <b>Сгенерированные варианты для лота {lot_id}:</b>\n\n"
    for i, v in enumerate(variants, 1):
        text += f"<b>━━━ Вариант {i} ━━━</b>\n{v}\n\n"
    text += "<i>Выберите понравившийся и вставьте в редактор лота на FunPay.</i>"

    # Telegram режет длинные сообщения на 4096 — обрезаем если надо
    if len(text) > 4000:
        text = text[:4000] + "\n\n<i>... (обрезано)</i>"
    await status_msg.edit_text(text)
