"""Дефект 15 / раздел 4.7: обновление целиком — отдельная папка, пробный запуск, переключение,
10 минут наблюдения, откат при сбое и при обрыве посреди замены."""
import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

REPO = Path(__file__).resolve().parent.parent


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def proj(tmp_path, monkeypatch):
    """Маленький «проект» во временной папке: update_guard работает с ним вместо настоящего."""
    from utils import update_guard as g
    root = tmp_path / "app"
    (root / "modules").mkdir(parents=True)
    (root / "data").mkdir()
    (root / "main.py").write_text("print('old main')\n")
    (root / "modules" / "a.py").write_text("A = 1\n")
    (root / "modules" / "gone.py").write_text("G = 1\n")
    (root / "data" / "config.json").write_text('{"secret": 1}')
    monkeypatch.setattr(g, "ROOT", root)
    monkeypatch.setattr(g, "DIR", root / ".update")
    monkeypatch.setattr(g, "STATE", root / ".update" / "state.json")
    monkeypatch.setattr(g, "STAGE", root / ".update" / "stage")
    monkeypatch.setattr(g, "BACKUP", root / ".update" / "backup")
    calls = []
    monkeypatch.setattr(g, "run_selftest", lambda py: (calls.append(py) or (True, "SELFTEST OK")))
    return NS(root=root, g=g, selftests=calls)


def _stage(p, files: dict, delete=()):
    for rel, body in files.items():
        f = p.g.STAGE / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(body)
    p.g.stage_ready("v2", "v2.0", list(files), list(delete), manual=False, before={"funpay": True})


def test_install_switches_and_keeps_backup(proj):
    _stage(proj, {"main.py": "print('new main')\n", "modules/b.py": "B = 2\n"}, delete=["modules/gone.py"])
    assert proj.g.on_child_exit(proj.g.EXIT_UPDATE) == "staged"
    assert proj.g.install_staged(sys.executable) == "installed"
    r = proj.root
    assert (r / "main.py").read_text() == "print('new main')\n" and (r / "modules" / "b.py").exists()
    assert not (r / "modules" / "gone.py").exists()
    assert (r / "data" / "config.json").read_text() == '{"secret": 1}'          # данные не тронуты
    st = proj.g.load()
    assert st["phase"] == "observing" and st["backup"]["replaced"] == ["main.py"]
    assert st["backup"]["added"] == ["modules/b.py"] and st["backup"]["deleted"] == ["modules/gone.py"]
    assert not proj.g.STAGE.exists() and proj.selftests


def test_crash_during_observation_rolls_back(proj):
    _stage(proj, {"main.py": "raise SystemExit(1)\n", "modules/b.py": "B = 2\n"}, delete=["modules/gone.py"])
    proj.g.install_staged(sys.executable)
    assert proj.g.on_child_exit(1) == "rolled_back"
    r = proj.root
    assert (r / "main.py").read_text() == "print('old main')\n"
    assert not (r / "modules" / "b.py").exists() and (r / "modules" / "gone.py").read_text() == "G = 1\n"
    st = proj.g.load()
    assert st["phase"] == "rolled_back" and "v2" in st["bad_refs"] and not st["notified"]
    assert proj.g.on_child_exit(1) == ""             # второй раз откатывать нечего — обычный перезапуск


def test_clean_stop_or_late_crash_does_not_roll_back(proj):
    _stage(proj, {"main.py": "print('new')\n"})
    proj.g.install_staged(sys.executable)
    assert proj.g.on_child_exit(0) == ""              # /power_off — не сбой
    st = proj.g.load()
    st["switched_at"] = time.time() - 3600            # упал через час после установки — версия ни при чём
    proj.g.save(st)
    assert proj.g.on_child_exit(1) == "" and (proj.root / "main.py").read_text() == "print('new')\n"


def test_selftest_failure_keeps_old_version(proj, monkeypatch):
    monkeypatch.setattr(proj.g, "run_selftest", lambda py: (False, "ImportError: no module x"))
    _stage(proj, {"main.py": "print('broken')\n"})
    assert proj.g.install_staged(sys.executable) == "failed"
    assert (proj.root / "main.py").read_text() == "print('old main')\n"
    st = proj.g.load()
    assert st["phase"] == "failed" and "ImportError" in st["reason"] and "v2" in st["bad_refs"]
    assert not proj.g.STAGE.exists()


def test_kill_during_switch_is_rolled_back_on_start(proj, monkeypatch):
    """kill -9 посреди замены файлов: часть новая, часть старая. Сторож при старте откатывает."""
    _stage(proj, {"main.py": "print('new main')\n", "modules/a.py": "A = 2\n"})
    real = proj.g._copy_atomic
    n = {"i": 0}

    def dying_copy(src, dst):
        if proj.g.load().get("phase") == "switching":
            n["i"] += 1
            if n["i"] == 2:
                raise KeyboardInterrupt("kill -9")
        return real(src, dst)
    monkeypatch.setattr(proj.g, "_copy_atomic", dying_copy)
    with pytest.raises(KeyboardInterrupt):
        proj.g.install_staged(sys.executable)
    monkeypatch.setattr(proj.g, "_copy_atomic", real)
    assert proj.g.load()["phase"] == "switching"
    proj.g.recover_on_start()
    assert (proj.root / "main.py").read_text() == "print('old main')\n"
    assert (proj.root / "modules" / "a.py").read_text() == "A = 1\n"
    assert proj.g.load()["phase"] == "rolled_back"


def test_health_rollback_request_and_ok(proj):
    _stage(proj, {"main.py": "print('new')\n"})
    proj.g.install_staged(sys.executable)
    proj.g.request_rollback("FunPay не подключается")
    assert proj.g.on_child_exit(proj.g.EXIT_UPDATE) == "rolled_back"
    assert proj.g.load()["reason"] == "FunPay не подключается"
    _stage(proj, {"main.py": "print('new2')\n"})
    proj.g.install_staged(sys.executable)
    proj.g.mark_ok()
    st = proj.g.load()
    assert st["phase"] == "ok" and st["installed"] == "v2" and not proj.g.BACKUP.exists()


def test_unsafe_paths_are_never_written(proj):
    g = proj.g
    for bad in ("../evil.py", "/etc/passwd", "data/config.json", "plugins_user/x.py", ".update/state.json",
                "a/../../b", "C:/x", ""):
        assert not g.safe_rel(bad), bad
    assert g.safe_rel("modules/ad_autopost.py") and g.safe_rel("main.py")


def test_stale_stage_discarded(proj):
    _stage(proj, {"main.py": "print('new')\n"})
    st = proj.g.load()
    st["staged_at"] = time.time() - 2 * proj.g.STAGED_MAX_AGE
    proj.g.save(st)
    proj.g.recover_on_start()
    assert proj.g.load()["phase"] == "failed" and not proj.g.STAGE.exists()


# ─── Настоящий пробный запуск ───────────────────────────────────────────────

def _copy_repo(dst: Path) -> None:
    files = subprocess.run(["git", "ls-files"], cwd=REPO, capture_output=True, text=True).stdout.split()
    extra = [p.relative_to(REPO).as_posix() for d in ("core", "utils", "bot", "modules", "config", "tests")
             for p in (REPO / d).rglob("*.py")]
    for rel in set(files) | set(extra):
        src = REPO / rel
        if src.is_file() and not rel.startswith("data/"):
            (dst / rel).parent.mkdir(parents=True, exist_ok=True)
            (dst / rel).write_bytes(src.read_bytes())


def test_real_selftest_passes_on_good_and_fails_on_broken_version(tmp_path, monkeypatch):
    from utils import update_guard as g
    stage = tmp_path / "stage"
    _copy_repo(stage)
    monkeypatch.setattr(g, "STAGE", stage)
    ok, tail = g.run_selftest(sys.executable)
    assert ok, tail
    assert not list((REPO / "data").glob("selftest*"))
    (stage / "modules" / "ad_autopost.py").write_text("def broken(:\n")
    ok, tail = g.run_selftest(sys.executable)
    assert not ok and "SyntaxError" in tail


def test_selftest_env_has_no_secrets(tmp_path, monkeypatch):
    from utils import update_guard as g
    seen = {}

    def fake_run(args, cwd, env, stdout, stderr, timeout):
        seen.update(env)
        return NS(returncode=0, stdout=b"SELFTEST OK")
    monkeypatch.setattr(g, "STAGE", tmp_path)
    monkeypatch.setattr(g.subprocess, "run", fake_run)
    monkeypatch.setenv("BOT_TOKEN", "1:secret")
    monkeypatch.setenv("GOLDEN_KEY", "x" * 32)
    assert g.run_selftest(sys.executable)[0]
    assert "BOT_TOKEN" not in seen and "GOLDEN_KEY" not in seen and "DATA_DIR" not in seen


# ─── Бот: скачивание, CI, тихое время, зависимости, автоустановка ───────────

@pytest.fixture
def fake_github(proj, monkeypatch):
    from utils import updater as u
    monkeypatch.setattr(u, "PROJECT_ROOT", proj.root)
    remote = {"main.py": b"print('new main')\n", "modules/a.py": b"A = 1\n"}
    state = {"ci": {"total_count": 1, "check_runs": [{"name": "tests", "status": "completed",
                                                         "conclusion": "success"}]},
             "release": {"tag_name": "v2.0", "name": "v2.0"}, "corrupt": set(), "gets": []}

    def tree(ref=None):
        return [{"path": k, "sha": u._git_blob_sha(v)} for k, v in remote.items()], None
    monkeypatch.setattr(u, "fetch_remote_tree", tree)

    def dl(rel, ref=None):
        body = remote.get(rel)
        return (body + b"#") if (body is not None and rel in state["corrupt"]) else body
    monkeypatch.setattr(u, "download_file", dl)

    def get(url):
        state["gets"].append(url)
        if url.endswith("/releases/latest"):
            return NS(status_code=200 if state["release"] else 404, json=lambda: state["release"])
        if "/check-runs" in url:
            return NS(status_code=200, json=lambda: state["ci"])
        if "/commits/" in url:
            return NS(status_code=200, json=lambda: {"sha": "abc1234def"})
        return NS(status_code=404, json=lambda: {})
    monkeypatch.setattr(u, "_get", get)
    monkeypatch.setattr(u, "busy_reason", lambda: None)
    return NS(u=u, remote=remote, state=state, proj=proj)


def test_prepare_downloads_only_changes_into_separate_folder(fake_github):
    u, p = fake_github.u, fake_github.proj
    files, deletions, err = u.prepare("v2.0")
    assert err is None and files == ["main.py"] and deletions == []
    assert (p.g.STAGE / "main.py").read_text() == "print('new main')\n"
    assert (p.g.STAGE / "modules" / "a.py").read_text() == "A = 1\n"          # остальной код скопирован
    assert not (p.g.STAGE / "data" / "config.json").exists()                  # данные — нет
    assert (p.root / "main.py").read_text() == "print('old main')\n"          # рабочая версия не тронута


def test_prepare_rejects_corrupted_download(fake_github):
    fake_github.state["corrupt"].add("main.py")
    files, _d, err = fake_github.u.prepare("v2.0")
    assert not files and "SHA" in err


def test_prepare_refuses_new_dependencies(fake_github):
    fake_github.remote["requirements.txt"] = b"pip>=1\nsomething-not-installed-xyz==9.9\n"
    files, _d, err = fake_github.u.prepare("v2.0")
    assert not files and "something-not-installed-xyz" in err and "пересоберите" in err


def test_missing_requirements_understands_markers_and_versions():
    from utils.updater import missing_requirements
    text = ("# comment\npip>=1\npip<1\n"
            "nonexistent-pkg-abc==1.0 ; python_version < '3.0'\n-r other.txt\n")
    miss = missing_requirements(text)
    assert len(miss) == 1 and miss[0].startswith("pip<1")


def test_start_tells_owner_once_when_libraries_are_missing(tmp_path, monkeypatch):
    """Файлы обновили без пересборки (старый /update): при запуске владелец узнаёт, чего не хватает."""
    import modules.notifications as notif
    from utils import updater
    told = []

    async def fake_all(text, markup=None, photo_url=None):
        told.append(text)
    monkeypatch.setattr(notif, "_send_to_all", fake_all)
    (tmp_path / "requirements.txt").write_text("pip>=1\nsomething-not-installed-xyz==9.9\n", encoding="utf-8")
    monkeypatch.setattr(updater, "PROJECT_ROOT", tmp_path)
    miss = asyncio.run(updater.check_installed())
    assert miss == ["something-not-installed-xyz==9.9"]
    assert len(told) == 1 and "something-not-installed-xyz" in told[0] and "Пересоберите" in told[0]
    (tmp_path / "requirements.txt").write_text("pip>=1\n", encoding="utf-8")
    told.clear()
    assert asyncio.run(updater.check_installed()) == [] and not told     # всё на месте — молчит


def test_project_requirements_have_no_false_alarm_in_production_set():
    """В рабочем наборе (Docker: requirements + requirements-security) проверка молчит."""
    from utils import updater
    for name in updater.REQ_FILES:
        text = (Path(__file__).resolve().parent.parent / name).read_text(encoding="utf-8")
        for line in text.splitlines():
            line = line.split("#", 1)[0].strip()
            if line and not line.startswith("-"):
                assert updater._requirement_cls()(line).name          # каждая строка разбирается


@pytest.mark.parametrize("runs,expected", [
    ([], "none"),
    ([{"name": "t", "status": "in_progress", "conclusion": None}], "pending"),
    ([{"name": "t", "status": "completed", "conclusion": "failure"}], "red"),
    ([{"name": "t", "status": "completed", "conclusion": "success"},
      {"name": "l", "status": "completed", "conclusion": "skipped"}], "green"),
])
def test_ci_state(fake_github, runs, expected):
    fake_github.state["ci"] = {"check_runs": runs}
    assert fake_github.u.ci_state("v2.0")[0] == expected


def test_update_to_hands_over_to_supervisor(fake_github, monkeypatch):
    u, p = fake_github.u, fake_github.proj
    exits = []
    from utils import shutdown

    async def fake_exit(code=0, timeout=None):
        exits.append(code)
    monkeypatch.setattr(shutdown, "graceful_exit", fake_exit)

    async def go():
        status, text = await u.update_to("v2.0", "v2.0", manual=True)
        await asyncio.sleep(2.2)
        return status, text
    status, text = run(go())
    assert status == "staged" and "10 минут" in text
    st = p.g.load()
    assert st["phase"] == "staged" and st["files"] == ["main.py"] and st["manual"] is True
    assert exits == [p.g.EXIT_UPDATE]


def test_update_waits_for_quiet_time(fake_github, monkeypatch):
    u = fake_github.u
    monkeypatch.setattr(u, "busy_reason", lambda: "публикация заказа #A1")
    status, text = run(u.update_to("v2.0", "v2.0", manual=False, wait_quiet=False))
    assert status == "busy" and "#A1" in text and not fake_github.proj.g.STAGE.exists()
    assert fake_github.proj.g.load().get("phase") != "staged"


def test_up_to_date_is_recorded(fake_github):
    fake_github.remote["main.py"] = b"print('old main')\n"
    status, _ = run(fake_github.u.update_to("v2.0", "v2.0", manual=False))
    assert status == "uptodate" and fake_github.proj.g.load()["installed"] == "v2.0"


def test_busy_reason_sees_publication_and_critical_sections(monkeypatch):
    from modules import ad_orders
    from utils import shutdown, updater
    monkeypatch.setattr(ad_orders, "_load", lambda: {"P1": {"post": {"stage": "publishing"}}})
    assert "P1" in updater.busy_reason()
    monkeypatch.setattr(ad_orders, "_load", lambda: {})
    monkeypatch.setattr(shutdown, "active", lambda: ["выдача #X"])
    assert updater.busy_reason() == "выдача #X"


def _auto_env(fake_github, monkeypatch, hour=4):
    from datetime import datetime

    from config.settings import config_manager
    u = fake_github.u
    monkeypatch.setattr(config_manager.settings.update, "auto", True)
    monkeypatch.setattr(config_manager.settings.update, "enabled", True)
    monkeypatch.setattr(u, "in_auto_window", lambda now=None: 3 <= hour < 6)
    called = []

    async def fake_update(ref, label, *, manual, wait_quiet=True):
        called.append((ref, manual))
        return "staged", ""
    monkeypatch.setattr(u, "update_to", fake_update)
    return u, called, datetime


def test_auto_installs_only_green_releases_at_night(fake_github, monkeypatch):
    u, called, _ = _auto_env(fake_github, monkeypatch)
    assert run(u.auto_tick()) == "staged" and called == [("v2.0", False)]


def test_auto_skips_red_ci_bad_and_installed_releases(fake_github, monkeypatch):
    u, called, _ = _auto_env(fake_github, monkeypatch)
    fake_github.state["ci"] = {"check_runs": [{"name": "t", "status": "completed", "conclusion": "failure"}]}
    assert run(u.auto_tick()) == "ci:red"
    fake_github.state["ci"] = {"check_runs": [{"name": "t", "status": "completed", "conclusion": "success"}]}
    g = fake_github.proj.g
    g.save({"bad_refs": ["v2.0"]})
    assert run(u.auto_tick()) is None
    g.save({"installed": "v2.0"})
    assert run(u.auto_tick()) is None
    fake_github.state["release"] = None                 # релизов нет — ничего не ставим
    g.save({})
    assert run(u.auto_tick()) is None and called == []


def test_auto_respects_window_and_switch(fake_github, monkeypatch):
    from config.settings import config_manager
    u, called, _ = _auto_env(fake_github, monkeypatch, hour=14)
    assert run(u.auto_tick()) is None
    u2, called2, _ = _auto_env(fake_github, monkeypatch, hour=4)
    monkeypatch.setattr(config_manager.settings.update, "auto", False)
    assert run(u2.auto_tick()) is None and called == called2 == []


def test_window_math(monkeypatch):
    from datetime import datetime

    from config.settings import config_manager
    from utils import updater as u
    monkeypatch.setattr(config_manager.settings.update, "auto_from", 23)
    monkeypatch.setattr(config_manager.settings.update, "auto_to", 2)
    assert u.in_auto_window(datetime(2026, 1, 1, 23, 30)) and u.in_auto_window(datetime(2026, 1, 1, 1, 0))
    assert not u.in_auto_window(datetime(2026, 1, 1, 2, 0)) and not u.in_auto_window(datetime(2026, 1, 1, 12))


def test_observation_ok_reports_once(fake_github, monkeypatch):
    u, g = fake_github.u, fake_github.proj.g
    _stage(fake_github.proj, {"main.py": "print('new')\n"})
    g.install_staged(sys.executable)
    st = g.load()
    st["switched_at"] = time.time() - g.OBSERVE_SEC
    st["manual"] = True
    g.save(st)
    sent = []
    from modules import notifications

    async def fake_send(text, markup=None, photo_url=None):
        sent.append(text)
    monkeypatch.setattr(notifications, "_send_to_all", fake_send)
    monkeypatch.setattr(u, "_snapshot", lambda: {"funpay": True})
    monkeypatch.setattr(notifications, "_bot_ref", None)
    run(u.after_start())
    assert g.load()["phase"] == "ok" and len(sent) == 1 and "10 минут" in sent[0]
    run(u.after_start())                                       # повторно не сообщает
    assert len(sent) == 1


def test_observation_problem_requests_rollback(fake_github, monkeypatch):
    u, g = fake_github.u, fake_github.proj.g
    _stage(fake_github.proj, {"main.py": "print('new')\n"})
    g.install_staged(sys.executable)
    st = g.load()
    st["switched_at"] = time.time() - g.OBSERVE_SEC
    g.save(st)
    monkeypatch.setattr(u, "HEALTH_GRACE_SEC", 0)
    monkeypatch.setattr(u, "_snapshot", lambda: {"funpay": False})
    from modules import notifications
    from utils import shutdown
    monkeypatch.setattr(notifications, "_bot_ref", None)
    exits = []

    async def fake_exit(code=0, timeout=None):
        exits.append(code)
    monkeypatch.setattr(shutdown, "graceful_exit", fake_exit)
    run(u.after_start())
    assert g.load()["phase"] == "rollback_requested" and exits == [g.EXIT_UPDATE]
    assert g.on_child_exit(g.EXIT_UPDATE) == "rolled_back"
    assert (fake_github.proj.root / "main.py").read_text() == "print('old main')\n"


def test_supervisor_handles_update_exit_code():
    """main._supervise: код 4 → install_staged / откат, без паузы и без записи «сбоя»."""
    src = (REPO / "main.py").read_text(encoding="utf-8")
    assert "update_guard.recover_on_start()" in src and "update_guard.on_child_exit(code)" in src
    assert "update_guard.install_staged(sys.executable)" in src
    assert src.index("update_guard.on_child_exit(code)") < src.index("record_child_exit(code)")


def test_supervisor_import_is_stdlib_only():
    """Сторож держит update_guard в памяти: модуль не должен тянуть настройки/aiogram."""
    code = ("import sys; import utils.update_guard; "
            "bad=[m for m in ('aiogram','config.settings','pydantic','loguru') if m in sys.modules]; "
            "print(bad); sys.exit(1 if bad else 0)")
    p = subprocess.run([sys.executable, "-c", code], cwd=REPO, capture_output=True, text=True,
                       env={**os.environ, "PYTHONPATH": str(REPO)})
    assert p.returncode == 0, p.stdout + p.stderr


def test_old_perform_update_is_safe():
    from utils import updater
    r = updater.perform_update()
    assert r["ok"] is False and "/update" in r["error"]
    assert json.dumps(r)
