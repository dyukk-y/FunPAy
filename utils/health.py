"""
Здоровье бота: сторож зависаний, отчёт о сбоях, контроль памяти.

1. Сторож зависаний. Основной asyncio-цикл раз в 5 сек отмечается «я жив».
   Отдельный поток проверяет отметку: если цикл молчит дольше HANG_SEC —
   бот завис (раньше так выглядели «падения»: процесс жив, но ничего не
   отвечает). Тогда пишем, ГДЕ он застрял (стек основного потока), и
   выходим с кодом 3 — сторож в main.py поднимает бота заново.

2. Отчёт о сбое. Причина аварийного выхода сохраняется в data/last_crash.json
   (пишет сам бот или сторож main.py). При следующем запуске бот присылает
   админам «⚠️ Бот перезапустился после сбоя» с причиной.
   Если процесс остановили снаружи без шансов что-то записать (пересборка,
   перезапуск контейнера хостингом) — это не сбой: сообщения нет. Про нехватку
   памяти бот говорит только с доказательством: ядро убивало процессы (счётчик
   oom_kill в cgroup вырос) или контейнер занимал больше 90 % лимита.

3. Память. Раз в минуту heartbeat пишет потребление памяти и лимит
   контейнера (cgroup, без кэша файлов — как docker stats).
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Optional

DATA = Path(__file__).resolve().parent.parent / "data"
CRASH_PATH = DATA / "last_crash.json"
HEARTBEAT_PATH = DATA / "heartbeat.json"

HANG_SEC = 180          # столько основной цикл может молчать, прежде чем считаем бота зависшим
BEAT_SEC = 5
EXIT_HANG = 3

_last_beat = time.monotonic()
_main_thread_id: Optional[int] = None
_started = False


# ──────────────────────────────────────────────────────────────────────────────
# Память
# ──────────────────────────────────────────────────────────────────────────────

def rss_mb() -> Optional[float]:
    try:
        import psutil
        return psutil.Process().memory_info().rss / 1024 / 1024
    except Exception:
        pass
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024
    except Exception:
        pass
    return None


CGROUP = Path("/sys/fs/cgroup")


def _read(path: Path) -> Optional[str]:
    try:
        return path.read_text().strip()
    except Exception:
        return None


def _stat(path: Path, *keys: str) -> Optional[int]:
    """Число из memory.stat / memory.events по первому найденному ключу."""
    raw = _read(path)
    if not raw:
        return None
    vals = {}
    for line in raw.splitlines():
        k, _, v = line.partition(" ")
        if v.strip().isdigit():
            vals[k] = int(v)
    for k in keys:
        if k in vals:
            return vals[k]
    return None


def env_limit_mb() -> Optional[float]:
    """MEMORY_LIMIT_MB — лимит памяти тарифа, если хостинг его не показывает контейнеру."""
    try:
        v = float(os.environ.get("MEMORY_LIMIT_MB", "") or 0)
        return v if v > 0 else None
    except ValueError:
        return None


def container_memory() -> tuple:
    """(занято МБ, лимит МБ) контейнера по cgroup. None — не узнать / лимита нет.

    «Занято» — как у docker stats: без кэша файлов (inactive_file). Кэш Linux отдаёт по первому
    требованию; с ним «занято» на любом тарифе со временем подбирается к лимиту, и тревога была ложной."""
    used = limit = None
    for usage_f, limit_f, stat_f, cache_keys in (
            (CGROUP / "memory.current", CGROUP / "memory.max", CGROUP / "memory.stat", ("inactive_file",)),
            (CGROUP / "memory/memory.usage_in_bytes", CGROUP / "memory/memory.limit_in_bytes",
             CGROUP / "memory/memory.stat", ("total_inactive_file", "inactive_file"))):
        raw = _read(usage_f)
        if raw is None or not raw.isdigit():
            continue
        cache = _stat(stat_f, *cache_keys) or 0
        used = max(0, int(raw) - cache) / 1024 / 1024
        lim_raw = _read(limit_f)
        if lim_raw and lim_raw.isdigit():
            lim = int(lim_raw) / 1024 / 1024
            limit = lim if lim < 1024 * 1024 else None  # «без лимита» = огромное число
        break
    return used, (env_limit_mb() or limit)


def oom_kills() -> Optional[int]:
    """Сколько раз ядро убивало процессы контейнера за нехватку памяти (с запуска контейнера)."""
    for f in (CGROUP / "memory.events", CGROUP / "memory/memory.oom_control"):
        n = _stat(f, "oom_kill")
        if n is not None:
            return n
    return None


def memory_line() -> str:
    me = rss_mb()
    used, limit = container_memory()
    parts = []
    if me is not None:
        parts.append(f"бот {me:.0f} МБ")
    if used is not None:
        parts.append(f"контейнер {used:.0f}" + (f" из {limit:.0f} МБ" if limit else " МБ"))
    return ", ".join(parts) or "нет данных"


def memory_snapshot() -> dict:
    used, limit = container_memory()
    return {"memory": memory_line(), "used": used, "limit": limit, "oom": oom_kills()}


def memory_was_short(snap: dict, oom_before: Optional[int] = None) -> bool:
    """Есть ли доказательство нехватки памяти: ядро убивало процессы (счётчик вырос) или занято > 90 % лимита."""
    oom_now = oom_kills()
    if oom_before is not None and oom_now is not None and oom_now > oom_before:
        return True
    used, limit = snap.get("used"), snap.get("limit")
    return bool(used and limit and used / limit > 0.9)


# ──────────────────────────────────────────────────────────────────────────────
# Отчёт о сбое
# ──────────────────────────────────────────────────────────────────────────────

def _atomic_write(path: Path, data: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        pass


def record_crash(reason: str, details: str = "") -> None:
    try:
        from utils.logger import redact
        reason, details = redact(reason), redact(details)       # отчёт уходит в Telegram — без секретов
    except Exception:
        pass
    _atomic_write(CRASH_PATH, {"ts": time.time(), "reason": reason, "details": details[-3000:],
                               **memory_snapshot()})


def mark_clean_shutdown() -> None:
    _atomic_write(HEARTBEAT_PATH, {"ts": time.time(), "clean": True, **memory_snapshot()})


def _tail_errors(n: int = 6) -> str:
    """Последние ошибки из лога — подсказка, что было перед сбоем."""
    log = DATA / "logs" / "bot.log"
    try:
        with open(log, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 200_000))
            lines = f.read().decode("utf-8", "replace").splitlines()
        errs = [l for l in lines if "| ERROR" in l or "| CRITICAL" in l]
        return "\n".join(errs[-n:])
    except Exception:
        return ""


def describe_exit(code: int, short_memory: Optional[bool] = None) -> str:
    """Понятное описание кода выхода дочернего процесса (для сторожа main.py).
    short_memory: True — есть доказательство нехватки памяти, False — точно не она, None — не узнать.
    Про память говорим только с доказательством: «чаще всего из-за памяти» пугало зря."""
    if code == EXIT_HANG:
        return "бот завис и был перезапущен сторожем зависаний"
    if code in (-9, 137):
        if short_memory:
            return "процесс убит системой из-за нехватки памяти (OOM)"
        return "процесс убит системой (SIGKILL)" + (" — не из-за памяти" if short_memory is False else "")
    if code in (-15, 143):
        return "процесс остановлен сигналом SIGTERM (перезапуск/остановка хостингом)"
    if code < 0:
        return f"процесс убит сигналом {-code}"
    return f"процесс завершился с ошибкой (код {code})"


def record_child_exit(code: int, oom_before: Optional[int] = None) -> None:
    """Вызывается сторожем main.py, когда дочерний процесс упал. oom_before — счётчик OOM при запуске бота."""
    oom_now = oom_kills()
    short = None if oom_before is None or oom_now is None else oom_now > oom_before
    try:
        prev = json.loads(CRASH_PATH.read_text(encoding="utf-8")) if CRASH_PATH.exists() else None
    except Exception:
        prev = None
    if prev and time.time() - float(prev.get("ts", 0)) < 30:
        prev["exit"] = describe_exit(code, short)   # бот уже сам записал причину — дополняем
        _atomic_write(CRASH_PATH, prev)
        return
    record_crash(describe_exit(code, short), _tail_errors())
    if short:
        try:
            d = json.loads(CRASH_PATH.read_text(encoding="utf-8"))
            d["oom_evidence"] = True
            _atomic_write(CRASH_PATH, d)
        except Exception:
            pass


last_host_restart: Optional[float] = None     # когда хостинг остановил бота без сбоя (для сводки)


def pop_crash_report() -> Optional[str]:
    """Текст отчёта о прошлом сбое (и удаляет его). None — если запуск штатный или бота просто
    перезапустил хостинг (пересборка, перезапуск контейнера): это не сбой, сообщать не о чем."""
    global last_host_restart
    import html
    report = None
    try:
        if CRASH_PATH.exists():
            d = json.loads(CRASH_PATH.read_text(encoding="utf-8"))
            CRASH_PATH.unlink()
            when = time.strftime("%d.%m %H:%M", time.localtime(d.get("ts", time.time())))
            report = (f"⚠️ <b>Бот перезапустился после сбоя</b> ({when})\n\n"
                      f"Причина: <b>{html.escape(d.get('reason', '?'))}</b>")
            if d.get("exit"):
                report += f"\n{html.escape(d['exit'])}"
            if d.get("memory") and (d.get("oom_evidence") or memory_was_short(d)):
                report += f"\nПамять в момент сбоя: {html.escape(d['memory'])}"
            if d.get("details"):
                report += f"\n\n<code>{html.escape(d['details'][-1500:])}</code>"
        elif HEARTBEAT_PATH.exists():
            d = json.loads(HEARTBEAT_PATH.read_text(encoding="utf-8"))
            if not d.get("clean") and time.time() - float(d.get("ts", 0)) < 6 * 3600:
                if memory_was_short(d, d.get("oom")):
                    when = time.strftime("%d.%m %H:%M", time.localtime(d.get("ts", time.time())))
                    report = ("⚠️ <b>Бота остановила нехватка памяти</b>\n\n"
                              f"Последний признак жизни: {when}, память: {html.escape(d.get('memory', '?'))}.")
                else:
                    # Процесс остановили снаружи без сбоя — пересборка или перезапуск контейнера хостингом
                    last_host_restart = float(d.get("ts", 0)) or time.time()
    except Exception:
        return None
    return report


# ──────────────────────────────────────────────────────────────────────────────
# Сторож зависаний + heartbeat
# ──────────────────────────────────────────────────────────────────────────────

def _main_stack() -> str:
    frame = sys._current_frames().get(_main_thread_id) if _main_thread_id else None
    return "".join(traceback.format_stack(frame)[-12:]) if frame else "(стек недоступен)"


def _watchdog_thread() -> None:
    last_hb = 0.0
    while True:
        time.sleep(BEAT_SEC)
        now = time.monotonic()
        silent = now - _last_beat
        if silent > HANG_SEC:
            stack = _main_stack()
            try:
                from utils.logger import logger
                logger.critical(f"Бот завис: основной цикл не отвечает {int(silent)} сек. Где застрял:\n{stack}")
            except Exception:
                pass
            record_crash(f"бот завис — не отвечал {int(silent)} сек", f"Где застрял:\n{stack}")
            os._exit(EXIT_HANG)
        if now - last_hb >= 60:
            last_hb = now
            _atomic_write(HEARTBEAT_PATH, {"ts": time.time(), "clean": False, **memory_snapshot()})


async def _beat() -> None:
    global _last_beat
    while True:
        _last_beat = time.monotonic()
        await asyncio.sleep(BEAT_SEC)


def _thread_excepthook(args) -> None:
    try:
        from utils.logger import logger
        logger.opt(exception=(args.exc_type, args.exc_value, args.exc_traceback)).error(
            f"Необработанная ошибка в потоке {getattr(args.thread, 'name', '?')}: {args.exc_value}")
    except Exception:
        pass


def _loop_exception_handler(loop, context) -> None:
    try:
        from utils.logger import logger
        exc = context.get("exception")
        msg = context.get("message", "")
        if exc is not None:
            logger.opt(exception=exc).error(f"Ошибка в фоновой задаче: {msg} {exc}")
        else:
            logger.error(f"Ошибка в фоновой задаче: {msg}")
    except Exception:
        pass


_beat_task: Optional[asyncio.Task] = None


def start() -> None:
    """Запускать из основного asyncio-цикла после старта бота."""
    global _started, _main_thread_id, _beat_task, _last_beat
    if _started:
        return
    _started = True
    _main_thread_id = threading.get_ident()
    _last_beat = time.monotonic()
    loop = asyncio.get_running_loop()
    loop.set_exception_handler(_loop_exception_handler)
    threading.excepthook = _thread_excepthook
    _beat_task = loop.create_task(_beat(), name="health-beat")
    threading.Thread(target=_watchdog_thread, name="HangWatchdog", daemon=True).start()
