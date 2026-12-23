# -*- coding: utf-8 -*-
"""Секреты не попадают в bot.log, в сообщения об ошибках и в отчёт о падении.
(Отдельный файл: фикстура диспетчера в test_security подменяет report_error на время модуля.)"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def test_bot_log_hides_secrets_and_variable_values(tmp_path, monkeypatch):
    """golden_key, прокси и ключ ИИ не попадают в bot.log ни в тексте, ни в трейсе ошибки (diagnose выключен)."""
    import sys as _sys
    from config.settings import config_manager
    from utils import logger as lg
    st = config_manager.settings
    gk = "abcdef0123456789abcdef0123456789"
    monkeypatch.setattr(st.funpay, "golden_key", gk)
    monkeypatch.setattr(st.funpay, "proxy", "proxyuser:ProxyPass77@10.0.0.1:8080")
    monkeypatch.setattr(st.ai, "api_key", "sk-test-AIKEY-000000")
    lg._cache["t"] = -1e9
    lg.setup_logger("INFO", log_dir=tmp_path)
    try:
        lg.logger.info(f"подключаюсь с ключом {gk} через http://proxyuser:ProxyPass77@10.0.0.1:8080")

        def fails(secret_key):
            raise ValueError("ключ не подошёл")
        try:
            fails(gk + "")
        except ValueError:
            lg.logger.exception("смена ключа не удалась")
        lg.logger.warning("ИИ ответил ошибкой для sk-test-AIKEY-000000")
        lg.logger.complete()
        text = (tmp_path / "bot.log").read_text(encoding="utf-8")
    finally:
        lg.logger.remove()
        lg.logger.configure(patcher=None)
        lg.logger.add(_sys.stderr, level="WARNING")
        lg._cache["t"] = -1e9
    assert gk not in text and "ProxyPass77" not in text and "sk-test-AIKEY" not in text
    assert "‹скрыто›" in text and "смена ключа не удалась" in text and "ключ не подошёл" in text


def test_error_report_and_crash_report_hide_secrets(tmp_path, monkeypatch):
    import asyncio as _asyncio
    import modules.notifications as notif
    import utils.error_reporter as er
    from config.settings import config_manager
    from utils import health
    from utils import logger as lg
    gk = "fedcba9876543210fedcba9876543210"
    monkeypatch.setattr(config_manager.settings.funpay, "golden_key", gk)
    lg._cache["t"] = -1e9
    sent = []

    async def fake_send(text, markup=None, photo_url=None):
        sent.append(text)
    monkeypatch.setattr(notif, "_send_to_all", fake_send)
    monkeypatch.setattr(er, "_is_important", lambda e: True)
    monkeypatch.setattr(er, "_last_sent", {})
    _asyncio.run(er.report_error(RuntimeError(f"golden_key {gk} отклонён"), context="test"))
    assert sent and gk not in sent[0] and "‹скрыто›" in sent[0]
    monkeypatch.setattr(health, "CRASH_PATH", tmp_path / "crash.json")
    health.record_crash("упал", f"Traceback ... key={gk}")
    report = health.pop_crash_report()
    assert report and gk not in report
    lg._cache["t"] = -1e9
