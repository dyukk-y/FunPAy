"""
Help Funpay by yasha — точка входа (основано на PaltoFunPayBot © PaltoProjects).

Если что-то падает на старте — пишет полный traceback в data/logs/startup_error.log
и не закрывает консоль, а ждёт Enter, чтобы можно было прочитать ошибку.
"""
import os
import sys
import traceback
from pathlib import Path
from datetime import datetime

# Windows: при перенаправленном выводе (pipe, > файл) stdout использует
# cp1251/cp866 и падает на эмодзи. Принудительно UTF-8 с заменой символов.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _show_error_and_wait(err_text: str) -> None:
    """Показывает ошибку и держит консоль открытой."""
    log_dir = Path(__file__).resolve().parent / "data" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    err_file = log_dir / "startup_error.log"
    try:
        with open(err_file, "a", encoding="utf-8") as f:
            f.write(f"\n{'=' * 70}\n")
            f.write(f"СТАРТ: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
            f.write(f"{'=' * 70}\n")
            f.write(err_text)
            f.write("\n")
    except Exception:
        pass

    print()
    print("=" * 70)
    print("❌ ОШИБКА ПРИ ЗАПУСКЕ БОТА")
    print("=" * 70)
    print(err_text)
    print("=" * 70)
    print(f"📄 Полный лог сохранён: {err_file}")
    print("=" * 70)
    print()
    # На хостинге (нет консоли) не ждём Enter — просто выходим, сторож перезапустит
    if sys.stdin is not None and sys.stdin.isatty() and not os.environ.get("FPB_CHILD"):
        try:
            input("Нажмите Enter, чтобы закрыть окно...")
        except Exception:
            pass


def _print_funpay_warning() -> None:
    """FunPayAPI не загрузилась — объясняем причину (бот запустится только с Telegram-меню)."""
    from core.funpay_client import FUNPAY_IMPORT_ERROR
    print()
    print("⚠️ " + "=" * 66)
    print(" ВНИМАНИЕ: библиотека FunPayAPI не загрузилась.")
    print("=" * 70)
    if "operand" in str(FUNPAY_IMPORT_ERROR) or "unsupported" in str(FUNPAY_IMPORT_ERROR):
        py_ver = ".".join(map(str, sys.version_info[:3]))
        print(f" Причина: ваша версия Python ({py_ver}) не поддерживает")
        print(" современный синтаксис типов, который использует FunPayAPI.")
        print()
        print(" 🔧 РЕШЕНИЕ: установите Python 3.10 или новее с python.org")
        print(" После установки — переустановите зависимости в новом venv:")
        print("   python -m venv venv")
        print("   venv\\Scripts\\activate         (Windows)")
        print("   pip install -r requirements.txt")
    else:
        print(f" Ошибка: {FUNPAY_IMPORT_ERROR}")
        print(" Установите: pip install FunPayAPI")
    print()
    print(" Бот запустится, но БЕЗ подключения к FunPay (только Telegram-меню).")
    print("=" * 70)
    print()


BANNER = r"""
  _   _      _         _____                                 _
 | | | | ___| |_ __   |  ___|   _ _ __  _ __   __ _ _   _   | |__  _   _
 | |_| |/ _ \ | '_ \  | |_ | | | | '_ \| '_ \ / _` | | | |  | '_ \| | | |
 |  _  |  __/ | |_) | |  _|| |_| | | | | |_) | (_| | |_| |  | |_) | |_| |
 |_| |_|\___|_| .__/  |_|   \__,_|_| |_| .__/ \__,_|\__, |  |_.__/ \__, |
              |_|                      |_|          |___/          |___/
                                   y a s h a
"""


def _main_safe() -> None:
    """Обёртка — ловит все ошибки старта и пишет их. Сам запуск — core/app.py (раздел 4.9)."""
    try:
        import asyncio

        from utils.logger import setup_logger
        setup_logger()

        print("\033[36m" + BANNER + "\033[0m")  # cyan
        print("\033[35m" + "  Help Funpay by yasha — помощник продавца FunPay (основано на PaltoFunPayBot)" + "\033[0m\n")

        # python main.py --setup-proxy / --setup-ua — заново настроить прокси или User-Agent
        if "--setup-proxy" in sys.argv or "--proxy" in sys.argv:
            from utils.cli_setup import setup_proxy
            setup_proxy()
            print("\nЗапустите бота: python main.py")
            return
        if "--setup-ua" in sys.argv or "--ua" in sys.argv or "--user-agent" in sys.argv:
            from utils.cli_setup import setup_ua
            setup_ua()
            print("\nЗапустите бота: python main.py")
            return

        from core.funpay_client import FUNPAY_AVAILABLE
        if not FUNPAY_AVAILABLE:
            _print_funpay_warning()

        # SIGTERM до запуска главного цикла (бот ещё ничего не делает) — штатная остановка сразу.
        # Когда цикл запущен, обработчик заменяет utils/shutdown.install (ждёт текущие действия).
        try:
            import signal as _signal

            def _on_term(signum, frame):
                try:
                    from utils.health import mark_clean_shutdown
                    mark_clean_shutdown()
                finally:
                    os._exit(0)
            _signal.signal(_signal.SIGTERM, _on_term)
        except Exception:
            pass

        from core import app
        try:
            asyncio.run(app.run())
        except KeyboardInterrupt:
            print("\nОстановка по Ctrl+C.")
        except SystemExit:
            # Если кто-то позвал /power_off → sys.exit; код выхода пробрасываем
            # наружу — по нему сторож решает, перезапускать ли бота
            raise

    except Exception:
        # Полный traceback с указанием файла и строки
        err = traceback.format_exc()
        try:
            from utils.health import record_crash
            record_crash("ошибка в работе бота", err)
        except Exception:
            pass
        _show_error_and_wait(err)
        sys.exit(1)


# ──────────────────────────────────────────────────────────────────────────────
# Сторож (supervisor): держит бота живым
# ──────────────────────────────────────────────────────────────────────────────
# python main.py запускает НЕ самого бота, а сторожа, который запускает бота
# дочерним процессом и перезапускает его, если тот упал (ошибка, обрыв сети,
# умер поток FunPay и т.п.). Коды выхода бота:
#   0 — штатная остановка (/power_off, Ctrl+C) → сторож тоже выходит
#   2 — бот не настроен (нет токена/пароля) → перезапуск бесполезен, выходим
#   4 — обновление: версия скачана (сторож проверяет и переключает) или откат (utils/update_guard.py)
#   остальное — падение → перезапуск с паузой (5с, 10с, 20с … до 2 мин);
#   в первые 10 минут после обновления — сначала откат на прежнюю версию
# Отключить сторожа: переменная NO_SUPERVISOR=1 или флаг --no-supervisor.

EXIT_OK = 0
EXIT_NOT_CONFIGURED = 2


def _supervise() -> None:
    import signal
    import subprocess
    import time

    from utils.env_config import prepare_data_dir
    prepare_data_dir()
    # Обновление: модуль загружается в сторож ОДИН раз — откат работает, даже если новые файлы сломаны
    from utils import update_guard
    try:
        update_guard.recover_on_start()
    except Exception as e:
        print(f"[supervisor] update_guard: {e}", flush=True)

    script = str(Path(__file__).resolve())
    args = [sys.executable, "-u", script] + [a for a in sys.argv[1:] if a != "--no-supervisor"]
    env = dict(os.environ, FPB_CHILD="1", PYTHONUNBUFFERED="1")

    child = {"p": None}
    stopping = {"v": False}

    def _forward(signum, _frame):
        stopping["v"] = True
        p = child["p"]
        if p is not None and p.poll() is None:
            try:
                p.send_signal(signum)
            except Exception:
                pass

    for sig in (getattr(signal, "SIGTERM", None), getattr(signal, "SIGINT", None)):
        if sig is not None:
            try:
                signal.signal(sig, _forward)
            except Exception:
                pass

    delay = 5
    while True:
        started = time.time()
        try:
            from utils.health import oom_kills
            oom_at_start = oom_kills()      # вырастет к падению → убила нехватка памяти, иначе — не она
        except Exception:
            oom_at_start = None
        print(f"[supervisor] Запуск бота ({time.strftime('%Y-%m-%d %H:%M:%S')})", flush=True)
        try:
            child["p"] = subprocess.Popen(args, env=env, cwd=str(Path(__file__).resolve().parent))
            code = child["p"].wait()
        except KeyboardInterrupt:
            stopping["v"] = True
            try:
                code = child["p"].wait(timeout=15) if child["p"] else 0
            except Exception:
                code = 0
        except Exception as e:
            print(f"[supervisor] Не удалось запустить бота: {e}", flush=True)
            code = 1

        if stopping["v"]:
            print("[supervisor] Остановлено.", flush=True)
            return
        try:
            upd = update_guard.on_child_exit(code)
            if upd == "staged":
                update_guard.install_staged(sys.executable)
            if upd:
                delay = 5
                continue                   # сразу запускаем бота (новой версии или прежней после отката)
        except Exception as e:
            print(f"[supervisor] update_guard: {e}", flush=True)
        if code == EXIT_OK:
            print("[supervisor] Бот остановлен штатно (код 0).", flush=True)
            return
        if code == EXIT_NOT_CONFIGURED:
            print("[supervisor] Бот не настроен — перезапуск не поможет. См. HOSTING.md", flush=True)
            sys.exit(EXIT_NOT_CONFIGURED)

        # Бот проработал долго — значит это разовый сбой, начинаем паузы заново
        if time.time() - started > 300:
            delay = 5
        try:
            from utils.health import describe_exit, oom_kills, record_child_exit
            record_child_exit(code, oom_at_start)
            now_oom = oom_kills()
            why = describe_exit(code, None if oom_at_start is None or now_oom is None else now_oom > oom_at_start)
        except Exception:
            why = f"код {code}"
        print(f"[supervisor] ⚠️ Бот упал: {why}. Перезапуск через {delay} с...", flush=True)
        try:
            time.sleep(delay)
        except KeyboardInterrupt:
            return
        delay = min(delay * 2, 120)


if __name__ == "__main__":
    if "--selftest" in sys.argv:            # пробный запуск новой версии при обновлении (core/app.py)
        from core.app import selftest
        sys.exit(selftest())
    _interactive_cli = any(a in sys.argv for a in (
        "--setup-proxy", "--proxy", "--setup-ua", "--ua", "--user-agent",
    ))
    if (os.environ.get("FPB_CHILD") or os.environ.get("NO_SUPERVISOR")
            or "--no-supervisor" in sys.argv or _interactive_cli):
        from utils.env_config import prepare_data_dir
        prepare_data_dir()
        _main_safe()
    else:
        _supervise()
