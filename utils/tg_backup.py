"""
💾 Резервная копия в Telegram (на случай, если хостинг стирает data/).

На BotHost при пересборке папка data/ может создаваться заново — бот «забыл» бы посты
в очереди, покупателей, которые прямо сейчас присылают пост, выданные заказы и когда
удалять опубликованные посты. Поэтому копия хранится ещё и в вашем чате с ботом: одно
закреплённое сообщение-файл, которое бот обновляет на месте (без новых уведомлений).

Что в копии (архив zip):
  • state.db целиком — заказы, выданные заказы, отметки «уже ответил», сверка с FunPay;
  • база автоответов (ваши ответы);
  • настройки (без токена бота — он задаётся в панели хостинга);
  • файлы ключей автовыдачи.

🔐 Шифрование (дефект 12). Раньше копия хранила golden_key, ключ ИИ и реквизиты вывода
открытым текстом. Теперь:
  • задан BACKUP_KEY (переменная окружения) → весь архив шифруется (Fernet, ключ из
    BACKUP_KEY через PBKDF2-HMAC-SHA256, 200 000 итераций, случайная соль в файле);
  • BACKUP_KEY не задан → копия БЕЗ секретов (golden_key, прокси, ключ ИИ, реквизиты,
    2FA, ключи автовыдачи вырезаны) и одно предупреждение владельцу;
  • старая открытая копия заменяется новой на месте, владельцу — совет сменить
    golden_key и ключ ИИ.
Раз в неделю бот сам скачивает копию, расшифровывает и открывает базу из неё.

При запуске, если данных нет (data/ стёрли), бот берёт закреплённую копию и
восстанавливает всё, чего нет локально (ничего не затирает), и сообщает об этом.
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import sqlite3
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Optional

from utils.logger import logger

LEGACY_NAME = "ad_orders_backup.json"          # старый формат (открытый JSON) — только читаем и заменяем
ENC_NAME = "help_funpay_backup.enc"            # зашифрованный архив
PLAIN_NAME = "help_funpay_backup.zip"          # архив без секретов (BACKUP_KEY не задан)
NAMES = (ENC_NAME, PLAIN_NAME, LEGACY_NAME)
FILE_NAME = LEGACY_NAME                        # совместимость со старым кодом
CAPTION = "💾 Резервная копия (заказы, автоответы, настройки) — бот обновляет её сам. Не удаляйте и не открепляйте."
DEBOUNCE_SEC = 30
VERIFY_EVERY_SEC = 7 * 86400
MAGIC = b"HFPB2\n"
KDF_ITER = 200_000

_dirty = False
_task: Optional[asyncio.Task] = None
_msg_id: Optional[int] = None
_msg_name: Optional[str] = None
_file_id: Optional[str] = None                 # файл последней загрузки (для еженедельной проверки)
_warned: set = set()
_kdf_cache: dict = {}


class BackupKeyError(Exception):
    """Копия зашифрована, а BACKUP_KEY не задан или не подходит."""


def mark_dirty() -> None:
    global _dirty
    _dirty = True


def backup_key() -> str:
    return (os.environ.get("BACKUP_KEY") or "").strip()


_crypto: Optional[bool] = None


def crypto_ok() -> bool:
    """Установлена ли библиотека шифрования. Её нет, если файлы обновили без пересборки
    (старая команда /update) — тогда копия идёт без секретов, а не пропадает."""
    global _crypto
    if _crypto is None:
        try:
            import cryptography.fernet  # noqa: F401
            _crypto = True
        except Exception:
            _crypto = False
    return _crypto


def _admin_id() -> Optional[int]:
    from config.settings import config_manager
    ids = config_manager.settings.telegram.admin_ids
    return int(ids[0]) if ids else None


def _bot():
    from modules import notifications
    return notifications._bot_ref


async def _tell_once(key: str, text: str, case: Optional[str] = None) -> None:
    """Сообщение владельцу один раз за жизнь процесса. В автономии — строка в ежедневной сводке,
    кроме случая раздела 6 («данные не восстановились» — вызов с кнопкой)."""
    if key in _warned:
        return
    _warned.add(key)
    try:
        from core import alerts
        if case:
            await alerts.call_owner(case, text, key="backup")
        else:
            await alerts.inform(text, kind="backup")
    except Exception as e:
        logger.debug(f"tg_backup: уведомление: {e}")


# ──────────────────────────────────────────────────────────────────────────────
# Шифрование
# ──────────────────────────────────────────────────────────────────────────────

def _fernet(key: str, salt: bytes):
    from cryptography.fernet import Fernet
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
    ck = (key, salt)
    if ck not in _kdf_cache:
        kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=KDF_ITER)
        _kdf_cache.clear()
        _kdf_cache[ck] = Fernet(base64.urlsafe_b64encode(kdf.derive(key.encode("utf-8"))))
    return _kdf_cache[ck]


_salt = os.urandom(16)


def encrypt(data: bytes, key: str) -> bytes:
    return MAGIC + _salt + _fernet(key, _salt).encrypt(data)


def decrypt(blob: bytes, key: str) -> bytes:
    from cryptography.fernet import InvalidToken
    if not blob.startswith(MAGIC):
        raise ValueError("не зашифрованная копия")
    salt, token = blob[len(MAGIC):len(MAGIC) + 16], blob[len(MAGIC) + 16:]
    if not key:
        raise BackupKeyError("копия зашифрована, а BACKUP_KEY не задан")
    try:
        return _fernet(key, salt).decrypt(token)
    except InvalidToken as e:
        raise BackupKeyError("BACKUP_KEY не подходит к копии") from e


# ──────────────────────────────────────────────────────────────────────────────
# Содержимое копии
# ──────────────────────────────────────────────────────────────────────────────

def _scrub_config(d: dict) -> dict:
    """Настройки без секретов (для копии без BACKUP_KEY)."""
    d = json.loads(json.dumps(d))
    tg = d.get("telegram", {})
    for k in ("admin_password", "twofa_secret", "manager_keys"):
        tg.pop(k, None)
    fp = d.get("funpay", {})
    for acc in [fp] + list(fp.get("accounts") or []):
        for k in ("golden_key", "proxy"):
            acc.pop(k, None)
    d.get("ai", {}).pop("api_key", None)
    d.get("auto_withdraw", {}).pop("payment_details", None)
    for section in d.values():                     # прочие *_key / *token / *secret / password
        if isinstance(section, dict):
            for k in list(section):
                if any(x in k.lower() for x in ("api_key", "secret", "password", "token")):
                    section.pop(k, None)
    return d


def _config_for_backup(with_secrets: bool = True) -> dict:
    """Настройки без токена бота (он задаётся в панели хостинга)."""
    from config.settings import config_manager
    d = config_manager.settings.model_dump()
    d.get("telegram", {}).pop("token", None)
    return d if with_secrets else _scrub_config(d)


def _answers_for_backup() -> list:
    try:
        from modules.sales_brain import export_answers
        return export_answers()
    except Exception:
        return []


def _delivery_dir() -> Path:
    from modules import auto_delivery
    return Path(auto_delivery.DELIVERY_FILES_DIR)


def _delivery_files() -> dict:
    out = {}
    try:
        for f in sorted(_delivery_dir().glob("*")):
            if f.is_file() and f.stat().st_size < 5 * 1024 * 1024:
                out[f.name] = f.read_text(encoding="utf-8", errors="replace")
    except Exception as e:
        logger.debug(f"tg_backup: файлы автовыдачи: {e}")
    return out


def _state_db():
    from modules import ad_orders as ad
    return ad._store().db()


def build_archive(with_secrets: bool) -> bytes:
    """Zip-архив копии. Без секретов — без ключей автовыдачи и с вычищенными настройками."""
    from modules import ad_orders as ad
    with ad._lock:
        orders = ad._load()
        db_bytes = _state_db().snapshot_bytes()
    meta = {"v": 2, "ts": time.time(), "secrets": with_secrets}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("meta.json", json.dumps(meta))
        z.writestr("state.db", db_bytes)
        z.writestr("orders.json", json.dumps(orders, ensure_ascii=False))
        z.writestr("config.json", json.dumps(_config_for_backup(with_secrets), ensure_ascii=False))
        z.writestr("answers.json", json.dumps(_answers_for_backup(), ensure_ascii=False))
        if with_secrets:
            for name, text in _delivery_files().items():
                z.writestr(f"delivery_files/{name}", text)
    return buf.getvalue()


def decode_backup(raw: bytes) -> dict:
    """Файл копии (любой версии) → {orders, config, answers, delivery_files, state_db?, meta}."""
    if raw.startswith(MAGIC):
        raw = decrypt(raw, backup_key())
    if raw[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            names = set(z.namelist())
            out = {
                "meta": json.loads(z.read("meta.json")) if "meta.json" in names else {},
                "orders": json.loads(z.read("orders.json")) if "orders.json" in names else {},
                "config": json.loads(z.read("config.json")) if "config.json" in names else {},
                "answers": json.loads(z.read("answers.json")) if "answers.json" in names else [],
                "state_db": z.read("state.db") if "state.db" in names else None,
                "delivery_files": {n.split("/", 1)[1]: z.read(n).decode("utf-8", "replace")
                                   for n in names if n.startswith("delivery_files/") and not n.endswith("/")},
            }
        return out
    data = json.loads(raw.decode("utf-8"))           # старый формат (открытый JSON)
    return {"meta": {"v": 1}, "orders": data.get("orders") or {}, "config": data.get("config") or {},
            "answers": data.get("answers") or [], "state_db": None, "delivery_files": {}}


# ──────────────────────────────────────────────────────────────────────────────
# Telegram
# ──────────────────────────────────────────────────────────────────────────────

async def _pinned_backup(bot, chat_id):
    """Закреплённое сообщение с копией (или None)."""
    try:
        chat = await bot.get_chat(chat_id)
        pm = getattr(chat, "pinned_message", None)
        doc = getattr(pm, "document", None) if pm else None
        if doc is not None and getattr(doc, "file_name", "") in NAMES:
            return pm
    except Exception as e:
        logger.debug(f"tg_backup: get_chat: {e}")
    return None


def _remember_file(msg) -> None:
    global _file_id
    doc = getattr(msg, "document", None)
    if doc is not None and getattr(doc, "file_id", None):
        _file_id = doc.file_id


async def _download_file(bot, file_id: str) -> Optional[bytes]:
    try:
        f = await bot.get_file(file_id)
        buf = await bot.download_file(f.file_path)
        return buf.read() if hasattr(buf, "read") else bytes(buf)
    except Exception as e:
        logger.warning(f"tg_backup: не удалось скачать копию: {e}")
        return None


async def _download_pinned(bot, admin) -> Optional[bytes]:
    global _msg_id, _msg_name
    pm = await _pinned_backup(bot, admin)
    if pm is None:
        return None
    try:
        f = await bot.get_file(pm.document.file_id)
        buf = await bot.download_file(f.file_path)
        raw = buf.read() if hasattr(buf, "read") else bytes(buf)
    except Exception as e:
        logger.warning(f"tg_backup: не удалось скачать копию: {e}")
        return None
    _msg_id, _msg_name = pm.message_id, pm.document.file_name
    return raw


async def _read_backup(bot, admin) -> Optional[dict]:
    raw = await _download_pinned(bot, admin)
    if raw is None:
        return None
    try:
        return decode_backup(raw)
    except BackupKeyError as e:
        logger.error(f"tg_backup: {e}")
        from core import alerts
        await _tell_once("restore-key", f"⚠️ Не могу восстановить данные из резервной копии: {e}.\n"
                                        "Задайте в панели хостинга переменную BACKUP_KEY — ту же, что была, "
                                        "когда копия создавалась, — и перезапустите бота. Пока бот работает "
                                        "с чистого листа: новые заказы ведёт, старые (до сбоя) не видит.",
                         case=alerts.RESOURCES)
    except Exception as e:
        logger.warning(f"tg_backup: не удалось прочитать копию: {e}")
    return None


def restore_config(cfg_data: dict) -> bool:
    """Конфиг создан с нуля (data/ стёрли) — вернуть ваши настройки. True, если нужен перезапуск."""
    from config.settings import config_manager
    if not cfg_data or not config_manager.created_fresh:
        return False
    cur = config_manager.settings
    token = cur.telegram.token
    old_key = cur.funpay.golden_key
    cfg_data = json.loads(json.dumps(cfg_data))
    cfg_data.setdefault("telegram", {})["token"] = token
    # admin_ids из ENV, которых нет в копии, сохраняем
    cfg_data["telegram"]["admin_ids"] = sorted(set(cfg_data["telegram"].get("admin_ids", [])) | set(cur.telegram.admin_ids))
    # копия без секретов: секреты берём из текущих (ENV) — не затираем пустыми
    fp = cfg_data.setdefault("funpay", {})
    if not fp.get("golden_key") and cur.funpay.golden_key:
        fp["golden_key"] = cur.funpay.golden_key
    config_manager.replace_from_dict(cfg_data)
    config_manager.created_fresh = False
    try:
        from utils.env_config import apply_env_overrides
        apply_env_overrides(logger)   # новые значения из панели хостинга по-прежнему главнее
    except Exception:
        pass
    logger.info("💾 Настройки восстановлены из резервной копии в Telegram")
    return config_manager.settings.funpay.golden_key != old_key


async def upload() -> bool:
    """Обновить копию в Telegram (одно закреплённое сообщение, правится на месте)."""
    global _msg_id, _msg_name
    from aiogram.types import BufferedInputFile, InputMediaDocument
    bot, admin = _bot(), _admin_id()
    if bot is None or admin is None:
        return False
    key = backup_key()
    if key and not crypto_ok():
        logger.warning("tg_backup: BACKUP_KEY задан, но cryptography не установлена — копия без секретов")
        await _tell_once("nocrypto", "🔐 BACKUP_KEY задан, но библиотека шифрования не установлена "
                                     "(бота обновили без пересборки). Пока сохраняю копию без секретов. "
                                     "Пересоберите проект в панели хостинга — копия снова станет зашифрованной.")
        key = ""
    loop = asyncio.get_running_loop()
    archive = await loop.run_in_executor(None, build_archive, bool(key))
    if key:
        payload, name = await loop.run_in_executor(None, encrypt, archive, key), ENC_NAME
    else:
        payload, name = archive, PLAIN_NAME
    file = BufferedInputFile(payload, filename=name)
    if _msg_id is None:
        pm = await _pinned_backup(bot, admin)
        if pm is not None:
            _msg_id, _msg_name = pm.message_id, pm.document.file_name
    was_legacy = _msg_name == LEGACY_NAME
    ok = False
    if _msg_id is not None:
        try:
            res = await bot.edit_message_media(chat_id=admin, message_id=_msg_id,
                                               media=InputMediaDocument(media=file, caption=CAPTION))
            _remember_file(res)
            ok = True
        except Exception as e:
            if "not modified" in str(e).lower():
                ok = True
            else:
                logger.debug(f"tg_backup: правка копии не удалась ({e}) — создаю новую")
                if was_legacy:                   # старую открытую копию не оставляем
                    try:
                        await bot.delete_message(admin, _msg_id)
                    except Exception as e2:
                        logger.warning(f"tg_backup: старую копию удалить не удалось: {e2}")
                _msg_id = None
    if not ok:
        try:
            m = await bot.send_document(admin, file, caption=CAPTION, disable_notification=True)
            _msg_id = m.message_id
            _remember_file(m)
            try:
                await bot.pin_chat_message(admin, _msg_id, disable_notification=True)
            except Exception as e:
                logger.debug(f"tg_backup: pin: {e}")
            ok = True
        except Exception as e:
            logger.warning(f"tg_backup: не удалось сохранить копию в Telegram: {e}")
            return False
    _msg_name = name
    try:
        _state_db().kv_set("backup_uploaded", {"ts": time.time(), "encrypted": bool(key)})
    except Exception:
        pass
    if was_legacy:
        await _tell_once("legacy", "🔐 Старая резервная копия в этом чате хранила golden_key, ключ ИИ и реквизиты "
                                   "открытым текстом. Я заменил её новой"
                                   + (" (зашифрованной)." if key else " (без секретов).")
                                   + "\nНа всякий случай рекомендую сменить golden_key (выйти из FunPay на всех "
                                     "устройствах и войти заново, затем прислать мне новый ключ) и ключ ИИ.")
    if not key:
        await _tell_once("no-key", "⚠️ Резервная копия в Telegram сохраняется без секретов (golden_key, ключ ИИ, "
                                   "реквизиты, ключи автовыдачи), потому что не задан BACKUP_KEY.\n"
                                   "Задайте в панели хостинга переменную BACKUP_KEY (любая длинная фраза) — "
                                   "копия станет полной и зашифрованной.")
    return True


# ──────────────────────────────────────────────────────────────────────────────
# Восстановление
# ──────────────────────────────────────────────────────────────────────────────

def _restore_orders(orders: dict) -> int:
    from modules import ad_orders as ad
    if not orders:
        return 0
    with ad._lock:
        cur = ad._load()
        missing = {k: v for k, v in orders.items() if k not in cur}   # дополняем, ничего не затираем
        if not missing:
            return 0
        cur.update(missing)
        ad._save(cur)
    logger.info(f"💾 Восстановлено заказов рекламы из резервной копии: {len(missing)}")
    return len(missing)


def _restore_state_db(blob: Optional[bytes]) -> dict:
    """Дополнить локальную базу данными из копии: выданные заказы, отметки, сверка. Ничего не затирает."""
    res = {"orders": 0, "marks": 0}
    if not blob:
        return res
    fd, name = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    try:
        Path(name).write_bytes(blob)
        src = sqlite3.connect(name)
        try:
            docs = dict(src.execute("SELECT name, data FROM docs").fetchall())
            seen = src.execute("SELECT acc, order_id, ts, mode FROM seen_orders").fetchall()
            marks = src.execute("SELECT acc, chat_id, last_id, ts FROM chat_marks").fetchall()
            kv = src.execute("SELECT key, value FROM kv").fetchall()
        finally:
            src.close()
    except sqlite3.DatabaseError as e:
        logger.warning(f"tg_backup: база в копии не читается: {e}")
        return res
    finally:
        try:
            os.unlink(name)
        except OSError:
            pass
    db = _state_db()
    if "ad_orders" in docs:
        try:
            res["orders"] = _restore_orders(json.loads(docs["ad_orders"]))
        except ValueError:
            pass
    # Отметки «выдано» / «уже ответил» — объединяем (защита от повторной выдачи и повторных ответов)
    from modules import auto_delivery, order_reactions
    for remote_name, local_path in (("delivered_orders", auto_delivery.DELIVERED_ORDERS_PATH),
                                    ("paid_replied", order_reactions._PAID_DONE_PATH)):
        if remote_name not in docs:
            continue
        try:
            local_name = Path(local_path).stem
            remote = json.loads(docs[remote_name])
            cur = db.get_doc(local_name)
            if isinstance(remote, list):
                merged = list(dict.fromkeys(list(cur or []) + remote))
            else:
                merged = dict(remote)
                merged.update(cur or {})
            if merged != cur:
                db.put_doc(local_name, merged)
                res["marks"] += 1
        except Exception as e:
            logger.debug(f"tg_backup: {remote_name}: {e}")
    stmts = [("INSERT OR IGNORE INTO seen_orders (acc, order_id, ts, mode) VALUES (?,?,?,?)", tuple(r)) for r in seen]
    stmts += [("INSERT OR IGNORE INTO chat_marks (acc, chat_id, last_id, ts) VALUES (?,?,?,?)", tuple(r)) for r in marks]
    stmts += [("INSERT OR IGNORE INTO kv (key, value) VALUES (?,?)", tuple(r)) for r in kv]
    if stmts:
        db.write(stmts)
    return res


def _restore_delivery_files(files: dict) -> int:
    n = 0
    d = _delivery_dir()
    for name, text in (files or {}).items():
        if "/" in name or "\\" in name or name.startswith("."):
            continue
        target = d / name
        if target.exists():
            continue                                   # локальный файл свежее — не трогаем
        try:
            d.mkdir(parents=True, exist_ok=True)
            from utils.atomic import write_text
            write_text(target, text)
            n += 1
        except OSError as e:
            logger.warning(f"tg_backup: файл автовыдачи {name}: {e}")
    if n:
        logger.info(f"💾 Восстановлено файлов автовыдачи: {n}")
    return n


async def restore_if_needed() -> int:
    """Восстановить из Telegram заказы, которых нет локально (data/ стёрли). → сколько восстановлено."""
    bot, admin = _bot(), _admin_id()
    if bot is None or admin is None:
        return 0
    data = await _read_backup(bot, admin)
    if not data:
        return 0
    n = _restore_orders(data.get("orders") or {})
    n += _restore_state_db(data.get("state_db"))["orders"]
    return n


async def restore_all() -> dict:
    """Всё, что стёр хостинг: заказы, отметки, база автоответов, ключи автовыдачи, настройки."""
    res = {"orders": 0, "answers": 0, "config": False, "restart": False, "files": 0}
    bot, admin = _bot(), _admin_id()
    if bot is None or admin is None:
        return res
    data = await _read_backup(bot, admin)
    if not data:
        return res
    res["orders"] = _restore_orders(data.get("orders") or {})
    try:
        res["orders"] += _restore_state_db(data.get("state_db"))["orders"]
    except Exception as e:
        logger.warning(f"tg_backup: база состояния: {e}")
    res["files"] = _restore_delivery_files(data.get("delivery_files") or {})
    try:
        from modules.sales_brain import import_answers
        res["answers"] = import_answers(data.get("answers") or [])
    except Exception as e:
        logger.warning(f"tg_backup: база ответов: {e}")
    try:
        from config.settings import config_manager
        if config_manager.created_fresh and data.get("config"):
            restore_config(data["config"])
            res["config"] = True
            res["restart"] = True   # чистый перезапуск — все модули подхватят восстановленные настройки
    except Exception as e:
        logger.warning(f"tg_backup: настройки: {e}")
    return res


async def verify_backup() -> bool:
    """Проверка копии: скачать, расшифровать, открыть базу. Не вышло — одно сообщение владельцу."""
    bot, admin = _bot(), _admin_id()
    if bot is None or admin is None:
        return False
    raw = await _download_file(bot, _file_id) if _file_id else None
    if raw is None:
        raw = await _download_pinned(bot, admin)
    problem = None
    if raw is None:
        problem = "копия не найдена в чате"
    else:
        try:
            data = decode_backup(raw)
            blob = data.get("state_db")
            if blob:
                fd, name = tempfile.mkstemp(suffix=".db")
                os.close(fd)
                try:
                    Path(name).write_bytes(blob)
                    c = sqlite3.connect(name)
                    ok = c.execute("PRAGMA quick_check").fetchone()[0] == "ok"
                    c.close()
                finally:
                    os.unlink(name)
                if not ok:
                    problem = "база в копии повреждена"
        except Exception as e:
            problem = f"копия не открывается ({type(e).__name__}: {str(e)[:100]})"
    if problem:
        logger.error(f"tg_backup: проверка копии: {problem}")
        await _tell_once(f"verify:{int(time.time() // 21600)}",
                         f"⚠️ Еженедельная проверка резервной копии: {problem}. Сделаю новую копию сейчас.")
        mark_dirty()
        return False
    try:
        _state_db().kv_set("backup_verified_ts", time.time())
    except Exception:
        pass
    logger.info("💾 Резервная копия проверена: расшифровывается и открывается")
    return True


async def _loop() -> None:
    global _dirty
    while True:
        await asyncio.sleep(DEBOUNCE_SEC)
        if _dirty:
            _dirty = False
            ok = await upload()
            if not ok:
                _dirty = True
        try:
            last = _state_db().kv_get("backup_verified_ts", None)
            if last is None:                            # первый запуск: первая проверка — через неделю
                _state_db().kv_set("backup_verified_ts", time.time())
            elif time.time() - float(last) > VERIFY_EVERY_SEC and (_msg_id is not None or _file_id):
                await verify_backup()
        except Exception as e:
            logger.debug(f"tg_backup verify: {e}")


async def start() -> None:
    """Вызывать после запуска Telegram-бота: восстановление + фоновое обновление копии."""
    global _task
    try:
        res = await restore_all()
        parts = []
        if res["config"]:
            parts.append("ваши настройки")
        if res["answers"]:
            parts.append(f"база автоответов ({res['answers']})")
        if res["orders"]:
            parts.append(f"заказы рекламы ({res['orders']}) — очередь, сбор постов и удаление по сроку продолжаются")
        if res.get("files"):
            parts.append(f"файлы автовыдачи ({res['files']})")
        from core import simple
        if parts and simple.on():
            logger.info("♻️ Восстановлено из резервной копии: " + "; ".join(parts))   # простой режим — без сообщения
        elif parts:
            from modules.notifications import _send_to_all
            await _send_to_all("♻️ Хостинг очистил данные при перезапуске — восстановил из резервной копии: "
                               + "; ".join(parts) + ".")
        if res["restart"]:
            from utils.restart import restart_soon
            restart_soon(3.0)   # перезапуск с восстановленными настройками (и golden_key)
        mark_dirty()            # сразу обновить копию (и заменить старую открытую, если она была)
    except Exception as e:
        logger.warning(f"tg_backup restore: {e}")
    if _task is None or _task.done():
        _task = asyncio.create_task(_loop(), name="tg-backup")
