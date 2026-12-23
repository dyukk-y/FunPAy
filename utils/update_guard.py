"""
Переключение на новую версию и откат (раздел 4.7 задания, дефект 15). Работает в СТОРОЖЕ main.py,
поэтому — только стандартная библиотека: никаких настроек, логгера и aiogram (сторож лёгкий,
и старый код в его памяти не зависит от файлов, которые сейчас заменяются).

Путь обновления:
  1. Бот (utils/updater.py) скачивает версию в .update/stage, сверяет каждый файл с GitHub (SHA),
     пишет state.phase="staged" и штатно выходит с кодом EXIT_UPDATE, дождавшись текущих публикаций.
  2. Сторож (install_staged): пробный запуск новой версии в .update/stage (`main.py --selftest`,
     без секретов в окружении, с пустой data/). Не прошёл — версия отбрасывается, бот запускается прежний.
  3. Прошёл: копии заменяемых файлов — в .update/backup, phase="switching", замена файлов,
     phase="observing". Сторож запускает бота уже новой версии.
  4. 10 минут наблюдения: упал бот (любой код, кроме 0) — сторож возвращает файлы из backup
     (rollback) и запускает прежнюю версию. Бот сам после 10 минут проверяет, что Telegram
     и FunPay работают как до обновления: да — phase="ok", нет — просит откат (EXIT_UPDATE).
  5. Обрыв посреди замены (kill -9, перезапуск контейнера): при старте сторожа phase="switching"
     → откат (recover_on_start).
Плохая версия запоминается (bad_refs) и автоматически больше не ставится.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
DIR = ROOT / ".update"
STATE = DIR / "state.json"
STAGE = DIR / "stage"
BACKUP = DIR / "backup"

EXIT_UPDATE = 4                 # бот → сторож: «версия скачана» или «прошу откат»
OBSERVE_SEC = 600               # 10 минут наблюдения после переключения
SELFTEST_TIMEOUT = 240
STAGED_MAX_AGE = 3600           # скачанная, но не установленная версия старше часа — выбрасываем

# Эти пути обновление не трогает никогда (данные, ключи, плагины пользователя, окружение)
PROTECTED_PREFIXES = ("data/", "plugins_user/", "venv/", ".venv/", ".git/", ".update/", "__pycache__/")
PROTECTED_FILES = {"config.json", ".gitignore"}


def _log(msg: str) -> None:
    print(f"[update] {msg}", flush=True)


def is_protected(rel: str) -> bool:
    rel = rel.replace("\\", "/")
    if rel in PROTECTED_FILES or "/__pycache__/" in f"/{rel}":
        return True
    return any(rel.startswith(p) for p in PROTECTED_PREFIXES)


def safe_rel(rel: str) -> bool:
    """Путь внутри проекта и не защищённый (защита от «../» и абсолютных путей в списке файлов)."""
    if not isinstance(rel, str) or not rel or rel.startswith(("/", "\\")) or ":" in rel:
        return False
    parts = rel.replace("\\", "/").split("/")
    if any(p in ("", ".", "..") for p in parts):
        return False
    return not is_protected(rel)


# ─── Состояние ──────────────────────────────────────────────────────────────

def load() -> dict:
    try:
        data = json.loads(STATE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save(st: dict) -> None:
    DIR.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(DIR), prefix=".state_")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, STATE)
    except Exception:
        try:
            os.unlink(tmp)
        except Exception:
            pass
        raise


def _copy_atomic(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(dst.parent), prefix=".upd_")
    try:
        with os.fdopen(fd, "wb") as f, open(src, "rb") as s:
            shutil.copyfileobj(s, f)
            f.flush()
            os.fsync(f.fileno())
        try:
            shutil.copymode(src, tmp)
        except Exception:
            pass
        os.replace(tmp, dst)
    except Exception:
        try:
            os.unlink(tmp)
        except Exception:
            pass
        raise


def _rmtree(p: Path) -> None:
    shutil.rmtree(p, ignore_errors=True)


def _bad(st: dict, ref: Optional[str]) -> None:
    if ref:
        bad = list(st.get("bad_refs") or [])
        if ref not in bad:
            bad.append(ref)
        st["bad_refs"] = bad[-20:]


# ─── Бот: версия скачана / прошу откат / всё хорошо ─────────────────────────

def stage_ready(ref: str, label: str, files: List[str], delete: List[str], *, manual: bool,
                before: Optional[dict] = None) -> None:
    st = load()
    st.update(phase="staged", ref=ref, label=label, files=list(files), delete=list(delete), manual=bool(manual),
              staged_at=time.time(), before=before or {}, reason="", notified=False)
    save(st)


def request_rollback(reason: str) -> None:
    st = load()
    if st.get("phase") == "observing":
        st.update(phase="rollback_requested", reason=reason)
        save(st)


def mark_ok() -> None:
    st = load()
    if st.get("phase") != "observing":
        return
    st.update(phase="ok", ok_at=time.time(), installed=st.get("ref"), installed_label=st.get("label"),
              notified=False, backup={})
    save(st)
    _rmtree(BACKUP)


def mark_notified() -> None:
    st = load()
    st["notified"] = True
    save(st)


def discard_stage(reason: str) -> None:
    st = load()
    if st.get("phase") == "staged":
        st.update(phase="failed", reason=reason, failed_at=time.time(), notified=False)
        save(st)
    _rmtree(STAGE)


# ─── Сторож ─────────────────────────────────────────────────────────────────

def run_selftest(python: str) -> Tuple[bool, str]:
    """Пробный запуск новой версии в .update/stage — без секретов и без настоящей data/."""
    env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": str(STAGE), "LANG": "C.UTF-8", "PYTHONIOENCODING": "utf-8",
        "PYTHONDONTWRITEBYTECODE": "1", "NO_SUPERVISOR": "1", "TZ": os.environ.get("TZ", "Europe/Moscow"),
    }
    (STAGE / "data").mkdir(parents=True, exist_ok=True)
    try:
        p = subprocess.run([python, "-u", str(STAGE / "main.py"), "--selftest"], cwd=str(STAGE), env=env,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=SELFTEST_TIMEOUT)
    except subprocess.TimeoutExpired:
        return False, f"пробный запуск не уложился в {SELFTEST_TIMEOUT} с"
    except Exception as e:
        return False, f"пробный запуск не стартовал: {e}"
    out = p.stdout.decode("utf-8", "replace")
    ok = p.returncode == 0 and "SELFTEST OK" in out
    tail = "\n".join(out.strip().splitlines()[-6:])
    return ok, tail


def install_staged(python: str) -> str:
    """Сторож: проверить скачанную версию и переключиться. → 'installed' | 'failed' | 'nothing'."""
    st = load()
    if st.get("phase") != "staged":
        return "nothing"
    files = [r for r in st.get("files") or [] if safe_rel(r) and (STAGE / r).is_file()]
    delete = [r for r in st.get("delete") or [] if safe_rel(r)]
    if len(files) != len(st.get("files") or []):
        discard_stage("в скачанной версии не хватает файлов")
        _log("в скачанной версии не хватает файлов — отменено")
        return "failed"
    _log(f"пробный запуск версии {st.get('label')}…")
    ok, tail = run_selftest(python)
    if not ok:
        st = load()
        st.update(phase="failed", reason=f"пробный запуск не прошёл: {tail[-400:]}", failed_at=time.time(),
                  notified=False)
        _bad(st, st.get("ref"))
        save(st)
        _rmtree(STAGE)
        _log("пробный запуск не прошёл — остаюсь на текущей версии")
        return "failed"

    # Копии того, что заменяем/удаляем — для отката
    _rmtree(BACKUP)
    backup = {"replaced": [], "added": [], "deleted": []}
    for rel in files:
        dst = ROOT / rel
        if dst.is_file():
            _copy_atomic(dst, BACKUP / rel)
            backup["replaced"].append(rel)
        else:
            backup["added"].append(rel)
    for rel in delete:
        dst = ROOT / rel
        if dst.is_file():
            _copy_atomic(dst, BACKUP / rel)
            backup["deleted"].append(rel)
    st["backup"] = backup
    st["phase"] = "switching"
    save(st)                                         # с этого момента обрыв = откат при следующем старте

    for rel in files:
        _copy_atomic(STAGE / rel, ROOT / rel)
    for rel in backup["deleted"]:
        try:
            (ROOT / rel).unlink()
        except FileNotFoundError:
            pass
    st.update(phase="observing", switched_at=time.time())
    save(st)
    _rmtree(STAGE)
    _log(f"переключено на {st.get('label')}: файлов {len(files)}, наблюдаю {OBSERVE_SEC // 60} мин")
    return "installed"


def rollback(reason: str) -> bool:
    st = load()
    b = st.get("backup") or {}
    errors = 0
    for rel in list(b.get("replaced") or []) + list(b.get("deleted") or []):
        if not safe_rel(rel):
            continue
        src = BACKUP / rel
        try:
            _copy_atomic(src, ROOT / rel)
        except Exception as e:
            errors += 1
            _log(f"откат: не вернул {rel}: {e}")
    for rel in b.get("added") or []:
        if not safe_rel(rel):
            continue
        try:
            (ROOT / rel).unlink()
        except FileNotFoundError:
            pass
        except Exception as e:
            errors += 1
            _log(f"откат: не удалил {rel}: {e}")
    st.update(phase="rolled_back", reason=reason, rolled_back_at=time.time(), notified=False,
              rollback_errors=errors, backup={})
    _bad(st, st.get("ref"))
    save(st)
    if not errors:
        _rmtree(BACKUP)
    _log(f"откат версии {st.get('label')}: {reason}" + (f" (ошибок: {errors})" if errors else ""))
    return True


def on_child_exit(code: int) -> str:
    """Сторож: бот вышел. → 'installed'/'failed' (обработано обновление), 'rolled_back', или ''."""
    st = load()
    ph = st.get("phase")
    if code == EXIT_UPDATE:
        if ph == "staged":
            return "staged"
        if ph == "rollback_requested":
            rollback(st.get("reason") or "проверка после обновления не прошла")
            return "rolled_back"
        return ""
    if ph == "observing" and code != 0 and time.time() - float(st.get("switched_at") or 0) < OBSERVE_SEC + 300:
        rollback(f"новая версия упала в первые {OBSERVE_SEC // 60} минут (код {code})")
        return "rolled_back"
    if ph == "rollback_requested":
        rollback(st.get("reason") or "проверка после обновления не прошла")
        return "rolled_back"
    return ""


def recover_on_start() -> None:
    """Сторож при запуске: замена файлов оборвалась — откатываем; старую скачанную версию — выбрасываем."""
    st = load()
    ph = st.get("phase")
    if ph == "switching":
        rollback("замена файлов оборвалась (перезапуск посреди обновления)")
    elif ph == "rollback_requested":
        rollback(st.get("reason") or "проверка после обновления не прошла")
    elif ph == "staged" and time.time() - float(st.get("staged_at") or 0) > STAGED_MAX_AGE:
        discard_stage("скачанная версия не была установлена вовремя")
