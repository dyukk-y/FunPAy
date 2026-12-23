# -*- coding: utf-8 -*-
"""Дефект 10: SIGTERM посреди публикации — дождаться окончания действия (до 20 с), сохранить, выйти."""
import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


@pytest.fixture
def sd(monkeypatch):
    from utils import shutdown
    shutdown._reset_for_tests()
    exits, marks = [], []
    monkeypatch.setattr(shutdown, "_hard_exit", lambda code: exits.append(code))
    monkeypatch.setattr(shutdown, "_mark_clean", lambda: marks.append(1))
    yield shutdown, exits, marks
    shutdown._reset_for_tests()


def test_waits_for_running_publication(sd):
    shutdown, exits, marks = sd
    done = []

    async def publish():
        async with shutdown.critical("публикация #A1"):
            await asyncio.sleep(0.3)
            done.append("опубликовано")

    async def go():
        t = asyncio.create_task(publish())
        await asyncio.sleep(0.05)
        await shutdown.graceful_exit(timeout=5)
        await t
    asyncio.run(go())
    assert done == ["опубликовано"]          # действие закончилось ДО выхода
    assert exits == [0] and marks == [1]


def test_gives_up_after_timeout(sd):
    shutdown, exits, marks = sd

    async def stuck():
        async with shutdown.critical("зависло"):
            await asyncio.sleep(30)

    async def go():
        t = asyncio.create_task(stuck())
        await asyncio.sleep(0.01)
        await shutdown.graceful_exit(timeout=0.2)
        t.cancel()
    asyncio.run(go())
    assert exits == [0]


def test_no_new_publication_while_stopping(sd, monkeypatch):
    """После SIGTERM новая публикация не начинается — после перезапуска её продолжит планировщик."""
    shutdown, exits, marks = sd
    import modules.ad_autopost as ap
    import modules.ad_orders as ad
    started = []

    async def fake_do_publish(oid):
        started.append(oid)
    from modules import ad_publish                    # публикация — отдельный модуль (раздел 4.9)
    monkeypatch.setattr(ad_publish, "_do_publish", fake_do_publish)
    ad._save({"Q1": {"order_id": "Q1", "ts": 9e9, "chat_id": 777, "post": {"stage": "ready", "texts": ["t"],
                                                                        "images": []}}})
    shutdown._stopping = True
    asyncio.run(ap.request_publish("Q1", now=True))
    assert started == [] and ad.get("Q1")["post"]["stage"] == "ready"


def test_real_sigterm_waits_for_action(tmp_path):
    """Настоящий SIGTERM процессу посреди действия: действие доводится до конца, код выхода 0."""
    import os
    import signal
    import subprocess
    import time
    root = Path(__file__).resolve().parents[1]
    script = tmp_path / "child.py"
    script.write_text(f"""
import asyncio, sys
sys.path.insert(0, {str(root)!r})
from utils import shutdown
shutdown._mark_clean = lambda: print("CLEAN", flush=True)

async def main():
    shutdown.install(asyncio.get_running_loop())
    async with shutdown.critical("публикация"):
        print("START", flush=True)
        await asyncio.sleep(1.0)
        print("DONE", flush=True)
    await asyncio.sleep(30)

asyncio.run(main())
""", encoding="utf-8")
    p = subprocess.Popen([sys.executable, str(script)], stdout=subprocess.PIPE, text=True,
                         env=dict(os.environ, SHUTDOWN_GRACE_SEC="10"))
    assert p.stdout.readline().strip() == "START"
    time.sleep(0.2)
    p.send_signal(signal.SIGTERM)
    out, _ = p.communicate(timeout=20)
    assert "DONE" in out and "CLEAN" in out and out.index("DONE") < out.index("CLEAN")
    assert p.returncode == 0
