"""
Обновление бота с GitHub целиком, с проверкой и откатом (раздел 4.7 задания, дефект 15).

Раньше файлы заменялись по одному прямо в работающем боте: оборвалась связь посреди — половина
файлов новая, половина старая, бот не запускается, откатить нечем. Теперь:

  1. Только проверенная версия: автоматически — только релизы (теги) GitHub, у которых все
     проверки CI зелёные; вручную (/update) — последний коммит ветки, тоже с зелёным CI.
  2. Только в тихое время: автоустановка — ночью (update.auto_from…auto_to по МСК) и когда не идут
     публикация, удаление поста или выдача товара; вручную — дожидается окончания (до 10 минут).
  3. Скачивание в отдельную папку .update/stage: копия текущего кода + изменённые файлы,
     каждый сверяется с SHA из GitHub. Новые зависимости, которых нет в установленных пакетах —
     обновление не ставится (нужна пересборка на хостинге), владельцу — понятное объяснение.
  4. Переключение, пробный запуск, 10 минут наблюдения и откат делает сторож (utils/update_guard.py).
  5. Итог — в ежедневную сводку; если обновление запускали вы командой — ещё и ответом в чат.

Пользовательские данные (data/, plugins_user/) не трогаются никогда.
Если задан прокси (config.funpay.proxy) — запросы к GitHub идут через него.
"""
from __future__ import annotations

import asyncio
import hashlib
import html
import json
import random
import shutil
import time
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

import requests

from config.settings import config_manager
from utils import update_guard as guard
from utils.logger import logger

PROJECT_ROOT = guard.ROOT
PROTECTED_PREFIXES = guard.PROTECTED_PREFIXES
PROTECTED_FILES = guard.PROTECTED_FILES
REQ_FILES = ("requirements.txt", "requirements-security.txt")

_REQUEST_TIMEOUT = 30
QUIET_WAIT_SEC = 600            # вручную: сколько ждать окончания публикации/выдачи
AUTO_EVERY_SEC = 3600           # автоустановка: проверка раз в час (лимит GitHub API — 60 запросов в час)
HEALTH_GRACE_SEC = 180          # FunPay после перезапуска может подключаться не сразу
MSK = timezone(timedelta(hours=3))


# ─── Вспомогательное ────────────────────────────────────────────────────────

def _proxies() -> Optional[Dict[str, str]]:
    proxy = config_manager.settings.funpay.proxy
    if not proxy:
        return None
    if "@" not in proxy and proxy.count(":") == 3:
        login, password, ip, port = proxy.split(":")
        proxy = f"{login}:{password}@{ip}:{port}"
    url = f"http://{proxy}"
    return {"http": url, "https": url}


def _is_protected(rel_path: str) -> bool:
    return guard.is_protected(rel_path)


def _git_blob_sha(data: bytes) -> str:
    """SHA1 в формате git blob: sha1("blob <size>\\0<data>")."""
    h = hashlib.sha1()
    h.update(b"blob " + str(len(data)).encode() + b"\x00")
    h.update(data)
    return h.hexdigest()


def _local_blob_sha(rel_path: str) -> Optional[str]:
    path = PROJECT_ROOT / rel_path
    if not path.is_file():
        return None
    try:
        return _git_blob_sha(path.read_bytes())
    except Exception:
        return None


def _repo() -> str:
    return config_manager.settings.update.repo.strip().strip("/")


def _branch() -> str:
    return config_manager.settings.update.branch.strip() or "main"


def _get(url: str) -> requests.Response:
    return requests.get(url, headers={"Accept": "application/vnd.github+json", "User-Agent": "funpay-bot-updater"},
                        proxies=_proxies(), timeout=_REQUEST_TIMEOUT)


def _api_error(r: requests.Response, what: str) -> str:
    if r.status_code == 404:
        return f"не найдено: {what}"
    if r.status_code in (403, 429):
        return "GitHub временно ограничил запросы (лимит API) — попробую позже"
    return f"GitHub вернул код {r.status_code}"


# ─── GitHub ─────────────────────────────────────────────────────────────────

def fetch_remote_tree(ref: Optional[str] = None) -> Tuple[Optional[List[dict]], Optional[str]]:
    """(список файлов {path, sha} версии ref, ошибка)."""
    repo, ref = _repo(), ref or _branch()
    try:
        r = _get(f"https://api.github.com/repos/{repo}/git/trees/{ref}?recursive=1")
    except Exception as e:
        return None, f"Нет связи с GitHub: {e}"
    if r.status_code != 200:
        return None, _api_error(r, f"{repo}@{ref}")
    try:
        data = r.json()
    except Exception as e:
        return None, f"Не удалось разобрать ответ GitHub: {e}"
    if data.get("truncated"):
        return None, "GitHub отдал неполный список файлов — обновление небезопасно"
    blobs = [{"path": el["path"], "sha": el["sha"]} for el in data.get("tree", []) if el.get("type") == "blob"]
    if not blobs:
        return None, "GitHub вернул пустой список файлов"
    return blobs, None


def compute_changes(ref: Optional[str] = None) -> Tuple[Optional[List[dict]], Optional[str]]:
    """Файлы версии ref, которые отличаются от установленных (защищённые пути исключены)."""
    blobs, err = fetch_remote_tree(ref)
    if err:
        return None, err
    return [b for b in blobs if guard.safe_rel(b["path"]) and _local_blob_sha(b["path"]) != b["sha"]], None


def download_file(rel_path: str, ref: Optional[str] = None) -> Optional[bytes]:
    repo, ref = _repo(), ref or _branch()
    safe = "/".join(requests.utils.quote(seg) for seg in rel_path.split("/"))
    try:
        r = requests.get(f"https://raw.githubusercontent.com/{repo}/{ref}/{safe}", proxies=_proxies(),
                         timeout=_REQUEST_TIMEOUT, headers={"User-Agent": "funpay-bot-updater"})
        if r.status_code != 200:
            logger.warning(f"updater: {rel_path} → код {r.status_code}")
            return None
        return r.content
    except Exception as e:
        logger.warning(f"updater: не скачал {rel_path}: {e}")
        return None


def latest_release() -> Tuple[Optional[dict], Optional[str]]:
    """Последний релиз (не черновик, не pre-release). (None, None) — релизов нет."""
    try:
        r = _get(f"https://api.github.com/repos/{_repo()}/releases/latest")
    except Exception as e:
        return None, f"Нет связи с GitHub: {e}"
    if r.status_code == 404:
        return None, None
    if r.status_code != 200:
        return None, _api_error(r, "релиз")
    try:
        d = r.json()
        return {"tag": str(d["tag_name"]), "name": str(d.get("name") or d["tag_name"])}, None
    except Exception as e:
        return None, f"Не удалось разобрать релиз: {e}"


def branch_head() -> Tuple[Optional[str], Optional[str]]:
    try:
        r = _get(f"https://api.github.com/repos/{_repo()}/commits/{_branch()}")
    except Exception as e:
        return None, f"Нет связи с GitHub: {e}"
    if r.status_code != 200:
        return None, _api_error(r, f"ветка {_branch()}")
    try:
        return str(r.json()["sha"]), None
    except Exception as e:
        return None, f"Не удалось разобрать ответ GitHub: {e}"


GREEN, PENDING, RED, NONE = "green", "pending", "red", "none"


def ci_state(ref: str) -> Tuple[str, str]:
    """Проверки CI для коммита/тега: green — все прошли; pending — ещё идут; red — есть упавшие; none — нет."""
    try:
        r = _get(f"https://api.github.com/repos/{_repo()}/commits/{ref}/check-runs?per_page=100")
    except Exception as e:
        return NONE, f"нет связи с GitHub: {e}"
    if r.status_code != 200:
        return NONE, _api_error(r, f"проверки {ref}")
    try:
        runs = r.json().get("check_runs") or []
    except Exception as e:
        return NONE, f"не разобрал ответ GitHub: {e}"
    if not runs:
        return NONE, "у версии нет проверок CI"
    if any(x.get("status") != "completed" for x in runs):
        return PENDING, "проверки CI ещё идут"
    bad = [x.get("name", "?") for x in runs if x.get("conclusion") not in ("success", "neutral", "skipped")]
    if bad:
        return RED, "не прошли проверки: " + ", ".join(bad[:5])
    return GREEN, f"проверок пройдено: {len(runs)}"


# ─── Зависимости ────────────────────────────────────────────────────────────

def _requirement_cls():
    try:
        from packaging.requirements import Requirement
    except Exception:
        from pip._vendor.packaging.requirements import Requirement   # pip есть всегда
    return Requirement


def missing_requirements(text: str) -> List[str]:
    """Строки requirements, которым не удовлетворяют установленные пакеты (с учётом маркеров)."""
    from importlib import metadata
    Requirement = _requirement_cls()
    missing = []
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or line.startswith("-"):
            continue
        try:
            req = Requirement(line)
        except Exception:
            missing.append(line)
            continue
        if req.marker is not None and not req.marker.evaluate():
            continue
        try:
            ver = metadata.version(req.name)
        except metadata.PackageNotFoundError:
            missing.append(line)
            continue
        if req.specifier and not req.specifier.contains(ver, prereleases=True):
            missing.append(f"{line} (установлено {ver})")
    return missing


def missing_installed() -> List[str]:
    """Чего из requirements самого проекта не хватает в установленных пакетах. Бывает, если файлы
    обновили без пересборки (например, старой командой /update)."""
    out: List[str] = []
    for name in REQ_FILES:
        p = PROJECT_ROOT / name
        if p.exists():
            out += missing_requirements(p.read_text(encoding="utf-8", errors="replace"))
    return out


async def check_installed() -> List[str]:
    """При запуске: не хватает библиотек — один раз сказать владельцу, что нужна пересборка."""
    try:
        miss = await asyncio.get_running_loop().run_in_executor(None, missing_installed)
    except Exception as e:
        logger.debug(f"updater: проверка библиотек: {e}")
        return []
    if miss:
        logger.warning("Не установлены библиотеки этой версии: " + "; ".join(miss))
        try:
            from core import alerts
            await alerts.inform("📦 <b>Бот обновлён без пересборки</b> — не хватает библиотек:\n"
                                + "\n".join(f"• <code>{html.escape(m)}</code>" for m in miss[:8])
                                + "\n\nБот работает, но без них нет исправлений безопасности и шифрования "
                                  "копии. Пересоберите проект в панели хостинга (кнопка «Пересобрать»).",
                                kind="deps")
        except Exception as e:
            logger.debug(f"updater: уведомление о библиотеках: {e}")
    return miss


# ─── Подготовка версии в отдельной папке ────────────────────────────────────

def _copy_project_to_stage() -> None:
    shutil.rmtree(guard.STAGE, ignore_errors=True)
    guard.STAGE.mkdir(parents=True, exist_ok=True)
    for path in PROJECT_ROOT.rglob("*"):
        if not path.is_file() or path.suffix in (".pyc", ".pyo"):
            continue
        rel = path.relative_to(PROJECT_ROOT).as_posix()
        if not guard.safe_rel(rel):
            continue
        dst = guard.STAGE / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, dst)
    (guard.STAGE / "data").mkdir(exist_ok=True)


def prepare(ref: str) -> Tuple[List[str], List[str], Optional[str]]:
    """Скачать версию ref в .update/stage. → (изменённые файлы, удаляемые файлы, ошибка)."""
    blobs, err = fetch_remote_tree(ref)
    if err:
        return [], [], err
    changed = [b for b in blobs if guard.safe_rel(b["path"]) and _local_blob_sha(b["path"]) != b["sha"]]
    deletions: List[str] = []
    # delete.json (список путей, как в FunPay Cardinal) — файлы, которые новая версия удаляет
    data = download_file("delete.json", ref) if any(b["path"] == "delete.json" for b in blobs) else None
    if data:
        try:
            deletions = [p for p in json.loads(data.decode("utf-8"))
                         if guard.safe_rel(p) and (PROJECT_ROOT / p).is_file()]
        except Exception:
            deletions = []
    if not changed and not deletions:
        return [], [], None

    downloaded: Dict[str, bytes] = {}
    for b in changed:
        body = download_file(b["path"], ref)
        if body is None:
            return [], [], f"не скачался файл {b['path']} — попробую позже"
        if _git_blob_sha(body) != b["sha"]:
            return [], [], f"файл {b['path']} скачался с ошибкой (SHA не совпал) — попробую позже"
        downloaded[b["path"]] = body

    for name in REQ_FILES:
        if name in downloaded:
            miss = missing_requirements(downloaded[name].decode("utf-8", "replace"))
            if miss:
                return [], [], ("новой версии нужны другие библиотеки: " + "; ".join(miss[:5]) +
                                ". Их ставит хостинг при сборке — пересоберите проект в панели хостинга "
                                "(данные и настройки сохранятся).")

    _copy_project_to_stage()
    for rel, body in downloaded.items():
        dst = guard.STAGE / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(body)
    for rel in deletions:
        try:
            (guard.STAGE / rel).unlink()
        except FileNotFoundError:
            pass
    return list(downloaded), deletions, None


def check_only(ref: Optional[str] = None) -> Tuple[Optional[List[str]], Optional[str]]:
    """Только проверка: какие файлы изменятся (без скачивания)."""
    changed, err = compute_changes(ref)
    if err:
        return None, err
    return [b["path"] for b in changed], None


# ─── Тихое время ────────────────────────────────────────────────────────────

def busy_reason() -> Optional[str]:
    """Что сейчас нельзя прерывать (None — можно обновляться)."""
    from utils import shutdown
    act = shutdown.active()
    if act:
        return ", ".join(act)
    try:
        from modules import ad_orders
        from modules.ad_fsm import PUBLISHING
        for oid, e in (ad_orders._load() or {}).items():
            if ((e or {}).get("post") or {}).get("stage") == PUBLISHING:
                return f"публикация заказа #{oid}"
    except Exception as e:
        logger.debug(f"updater busy: {e}")
    try:
        from core import actions
        rows = actions._db().query("SELECT COUNT(*) FROM actions WHERE status IN (?, ?) AND next_at<=?",
                                   (actions.PENDING, actions.UNKNOWN, time.time() + 60))
        if rows and rows[0][0]:
            return f"в очереди действий {rows[0][0]} — дождусь отправки"
    except Exception as e:
        logger.debug(f"updater busy: {e}")
    return None


def in_auto_window(now: Optional[datetime] = None) -> bool:
    u = config_manager.settings.update
    h = (now or datetime.now(MSK)).hour
    a, b = int(u.auto_from) % 24, int(u.auto_to) % 24
    return a <= h < b if a < b else (h >= a or h < b)


def _snapshot() -> dict:
    """Что работало до обновления — после переключения должно работать так же."""
    try:
        from core.funpay_client import accounts_manager
        fp = bool(accounts_manager.connected_clients())
    except Exception:
        fp = False
    return {"funpay": fp, "ts": time.time()}


# ─── Установка ──────────────────────────────────────────────────────────────

_lock = asyncio.Lock()


async def update_to(ref: str, label: str, *, manual: bool, wait_quiet: bool = True) -> Tuple[str, str]:
    """Скачать и передать сторожу. → (status, текст): uptodate | staged | busy | error."""
    if _lock.locked():
        return "busy", "обновление уже идёт"
    async with _lock:
        st = guard.load()
        if st.get("phase") in ("staged", "switching", "observing", "rollback_requested"):
            return "busy", "предыдущее обновление ещё не завершено (идёт наблюдение после установки)"
        loop = asyncio.get_running_loop()
        files, deletions, err = await loop.run_in_executor(None, prepare, ref)
        if err:
            return "error", err
        if not files and not deletions:
            st = guard.load()
            st.update(installed=ref, installed_label=label)
            guard.save(st)
            return "uptodate", "у вас уже эта версия"
        t0 = time.time()
        while True:
            why = busy_reason()
            if not why:
                break
            if not wait_quiet or time.time() - t0 > QUIET_WAIT_SEC:
                shutil.rmtree(guard.STAGE, ignore_errors=True)
                return "busy", f"бот занят ({why}) — обновлюсь позже"
            await asyncio.sleep(10)
        guard.stage_ready(ref, label, files, deletions, manual=manual, before=_snapshot())
        try:
            from core import decisions
            decisions.log(None, "update_staged", f"{label}: файлов {len(files)}, удалить {len(deletions)}")
        except Exception:
            pass
        logger.info(f"🔄 Обновление {label}: скачано {len(files)} файлов — передаю сторожу на проверку и установку")
        from utils import shutdown
        asyncio.get_running_loop().call_later(2.0, lambda: asyncio.ensure_future(
            shutdown.graceful_exit(guard.EXIT_UPDATE)))
        return "staged", (f"Версия {label} скачана и сверена с GitHub ({len(files)} файлов). Сейчас бот на минуту "
                          "перезапустится: пробный запуск новой версии, затем 10 минут наблюдения. "
                          "Если что-то пойдёт не так — сам вернусь на текущую версию.")


# ─── После перезапуска: наблюдение и отчёт ──────────────────────────────────

def _phase_text(st: dict) -> str:
    label = st.get("label") or st.get("ref") or "?"
    ph = st.get("phase")
    if ph == "ok":
        return f"✅ Обновление {label} установлено: пробный запуск и 10 минут работы без сбоев."
    if ph == "rolled_back":
        return f"↩️ Обновление {label} откатил, работаю на прежней версии. Причина: {st.get('reason') or '—'}"
    if ph == "failed":
        return f"⏭ Обновление {label} не установлено, работаю на прежней версии. Причина: {st.get('reason') or '—'}"
    return ""


async def _report(st: dict) -> None:
    text = _phase_text(st)
    if not text:
        return
    try:
        from core import decisions
        decisions.log(None, "digest_update", text)
    except Exception:
        pass
    logger.info(text)
    if st.get("manual"):          # обновление запускали вы командой — ответ сразу, а не только в сводке
        try:
            from modules.notifications import _send_to_all
            await _send_to_all(text)
        except Exception as e:
            logger.debug(f"updater report: {e}")
    guard.mark_notified()


async def _health_problem(before: dict) -> Optional[str]:
    try:
        from modules import notifications
        bot = notifications._bot_ref
        if bot is not None:
            await asyncio.wait_for(bot.get_me(), 30)
    except Exception as e:
        return f"Telegram не отвечает после обновления ({type(e).__name__})"
    if before.get("funpay"):
        t0 = time.time()
        while not _snapshot()["funpay"]:
            if time.time() - t0 > HEALTH_GRACE_SEC:
                return "FunPay был подключён до обновления, а после — не подключается"
            await asyncio.sleep(15)
    return None


async def _observe(st: dict) -> None:
    left = guard.OBSERVE_SEC - (time.time() - float(st.get("switched_at") or time.time()))
    logger.info(f"🔄 Наблюдаю за новой версией {st.get('label')}: ещё {max(0, int(left)) // 60} мин")
    await asyncio.sleep(max(0.0, left))
    problem = await _health_problem(st.get("before") or {})
    if problem:
        logger.error(f"🔄 Проверка после обновления не прошла: {problem} — прошу сторожа откатить")
        guard.request_rollback(problem)
        from utils import shutdown
        await shutdown.graceful_exit(guard.EXIT_UPDATE)
        return
    guard.mark_ok()
    await _report(guard.load())


async def after_start() -> None:
    st = guard.load()
    ph = st.get("phase")
    if ph == "observing":
        await _observe(st)
    elif ph == "staged" and time.time() - float(st.get("staged_at") or 0) > 60:
        # Бот вышел с кодом обновления, а сторож его не поставил — значит, сторож старой версии
        guard.discard_stage("сторож запущен старой версией и не умеет ставить обновления — "
                            "перезапустите проект в панели хостинга один раз")
        await _report(guard.load())
    elif ph in ("ok", "rolled_back", "failed") and not st.get("notified"):
        await _report(st)


async def auto_tick() -> Optional[str]:
    """Автоустановка релиза. → что сделано (для тестов и лога) или None."""
    u = config_manager.settings.update
    if not (u.enabled and u.auto) or not in_auto_window():
        return None
    st = guard.load()
    if st.get("phase") in ("staged", "switching", "observing", "rollback_requested"):
        return None
    loop = asyncio.get_running_loop()
    rel, err = await loop.run_in_executor(None, latest_release)
    if err or not rel:
        return None
    tag = rel["tag"]
    if tag in (st.get("bad_refs") or []) or tag == st.get("installed"):
        return None
    state, detail = await loop.run_in_executor(None, ci_state, tag)
    if state != GREEN:
        logger.info(f"🔄 Релиз {tag} пока не ставлю: {detail}")
        return f"ci:{state}"
    if busy_reason():
        return "busy"
    status, text = await update_to(tag, tag, manual=False, wait_quiet=False)
    if status == "error":
        logger.warning(f"🔄 Релиз {tag}: {text}")
        try:
            from core import decisions
            decisions.log(None, "digest_update", f"⏭ Релиз {tag} не установлен: {text}")
        except Exception:
            pass
    return status


async def _auto_loop() -> None:
    await asyncio.sleep(random.uniform(120, 600))
    while True:
        try:
            await auto_tick()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(f"updater auto: {e}")
        await asyncio.sleep(AUTO_EVERY_SEC)


_tasks: List[asyncio.Task] = []


def start() -> None:
    if _tasks:
        return
    _tasks.append(asyncio.ensure_future(after_start()))
    _tasks.append(asyncio.ensure_future(_auto_loop()))


# ─── Совместимость: старое имя ──────────────────────────────────────────────

def perform_update() -> dict:
    """Оставлено для плагинов, которые вызывали старый updater: теперь только сообщает, как обновиться."""
    return {"ok": False, "updated": [], "failed": [], "deleted": [],
            "error": "Обновление теперь ставится целиком с проверкой и откатом — команда /update."}
