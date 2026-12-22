"""
Настройка в консоли (локальный запуск): прокси, User-Agent и первичная настройка.
Вынесено из main.py без изменения поведения (раздел 4.9 задания).
"""
from __future__ import annotations

import getpass
import re
import secrets

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/109.0.0.0 Safari/537.36"
)


def setup_proxy() -> None:
    """python main.py --setup-proxy — заново настроить прокси."""
    from config.settings import config_manager
    f = config_manager.settings.funpay
    print("\n" + "=" * 64)
    print(" 🌐 Настройка прокси")
    print("=" * 64 + "\n")

    if f.proxy:
        print(f"Текущий прокси: {f.proxy.split('@')[-1]}")
        print("Введите новый, '-' чтобы удалить, или Enter чтобы оставить.")
    else:
        print("Прокси сейчас не задан.")

    print()
    print("Поддерживаемые форматы:")
    print("  • login:pass@ip:port   (с авторизацией)")
    print("  • ip:port              (без авторизации)")
    print("  • login:pass:ip:port   (альтернативный)")
    print()
    while True:
        proxy = input("Прокси: ").strip()
        if not proxy:
            print("⏭ Без изменений.")
            return
        if proxy in ("-", "нет", "none", "off"):
            f.proxy = ""
            config_manager.save()
            print("🗑 Прокси удалён.")
            return
        if re.search(r"\d+\.\d+\.\d+\.\d+:\d+|@[^:]+:\d+", proxy):
            f.proxy = proxy
            config_manager.save()
            host_port = proxy.split("@")[-1]
            has_auth = "@" in proxy
            print(f"✅ Прокси сохранён: {host_port} (авторизация: {'да' if has_auth else 'нет'})")
            return
        print("❌ Неверный формат. Пример: login:pass@1.2.3.4:8080")



def setup_ua() -> None:
    """python main.py --setup-ua — заново настроить User-Agent."""
    from config.settings import config_manager
    f = config_manager.settings.funpay
    print("\n" + "=" * 64)
    print(" 🪪 Настройка User-Agent для FunPay")
    print("=" * 64 + "\n")
    print("⚠️ КРИТИЧЕСКИ ВАЖНО! Без браузерного User-Agent FunPay не отдаёт")
    print("   чаты и сообщения.\n")

    if f.user_agent:
        short = f.user_agent[:80] + ("..." if len(f.user_agent) > 80 else "")
        print(f"Текущий: {short}\n")

    print("Чтобы получить ваш РЕАЛЬНЫЙ User-Agent (рекомендуется):")
    print("  1. Откройте https://www.whatsmyua.info/ в браузере")
    print("  2. Скопируйте 'Your User Agent String'")
    print("  3. Вставьте сюда\n")
    print("Или нажмите Enter — поставится стандартный (Chrome 109).\n")

    ua = input("User-Agent: ").strip()
    if not ua:
        f.user_agent = DEFAULT_UA
        print(f"✅ Установлен стандартный: {DEFAULT_UA[:60]}...")
    elif "python-requests" in ua:
        print("❌ Это python-requests — именно тот UA что не работает!")
        print("   Попробуйте ещё раз.")
        return setup_ua()
    elif len(ua) < 30:
        print("❌ User-Agent слишком короткий.")
        return setup_ua()
    else:
        f.user_agent = ua
        print(f"✅ User-Agent сохранён.")
    config_manager.save()



def _ask(prompt: str, secret: bool = False) -> str:
    if secret:
        try:
            return getpass.getpass(prompt).strip()
        except Exception:
            return input(prompt).strip()
    return input(prompt).strip()

def initial_setup() -> None:
    """Первичная настройка в консоли (локальный запуск без переменных окружения)."""
    from config.settings import config_manager
    s = config_manager.settings.telegram
    f = config_manager.settings.funpay

    DEFAULT_UA = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/109.0.0.0 Safari/537.36"
    )

    print("\n" + "=" * 64)
    print(" 🤖 Help Funpay by yasha — первичная настройка")
    print("=" * 64 + "\n")

    if not s.token:
        print("Шаг 1/4. Создайте бота через @BotFather и получите токен.")
        print("Формат: 1234567890:AAH...30+ символов")
        while True:
            token = _ask("Токен Telegram-бота: ")
            if ":" in token and len(token) >= 35:
                s.token = token
                break
            print("❌ Токен похоже некорректный.")
        print("✅ Токен сохранён.\n")

    if not s.admin_password:
        print("Шаг 2/4. Придумайте пароль администратора.")
        print("Этот пароль вы введёте при первом /start в TG-боте.")
        print("Оставьте пустым, чтобы сгенерировать случайный.")
        pwd = _ask("Пароль админа: ", secret=True)
        if not pwd:
            pwd = secrets.token_urlsafe(12)
            print(f"📋 Сгенерирован: {pwd}")
            print("   ❗ Сохраните его!")
        # В конфиг пишем bcrypt-хэш, а не плейнтекст
        from utils.passwords import hash_password
        s.admin_password = hash_password(pwd)
        print("✅ Пароль сохранён.\n")

    if not f.proxy:
        print("Шаг 3/4. Прокси (опционально, но РЕКОМЕНДУЕТСЯ).")
        print("Бот сам ходит через прокси с авторизацией — Proxifier не нужен.")
        print("Один и тот же прокси используется для FunPay и Telegram.")
        print()
        print("Поддерживаемые форматы:")
        print("  • login:pass@ip:port   (с авторизацией — рекомендуется)")
        print("  • ip:port              (без авторизации)")
        print("  • login:pass:ip:port   (альтернативный)")
        print()
        print("Оставьте пустым, чтобы пропустить (бот пойдёт напрямую).")
        while True:
            proxy = _ask("Прокси: ").strip()
            if not proxy:
                print("⏭ Шаг пропущен. Прокси можно настроить позже:")
                print("   /menu → 🔧 Система → 🌐 Прокси")
                break
            # Минимальная валидация — должно быть ip:port или с @
            if re.search(r"\d+\.\d+\.\d+\.\d+:\d+|@[^:]+:\d+", proxy):
                f.proxy = proxy
                host_port = proxy.split("@")[-1]
                has_auth = "@" in proxy
                print(f"✅ Прокси сохранён: {host_port} (авторизация: {'да' if has_auth else 'нет'})")
                break
            print("❌ Неверный формат. Пример: login:pass@1.2.3.4:8080")
        print()

    # User-Agent — критически важно! Без него FunPay видит python-requests
    # и не отдаёт чаты/сообщения. По умолчанию — Chrome на Win10 (как Cardinal).
    need_ua_setup = (not f.user_agent) or "python-requests" in f.user_agent
    if need_ua_setup:
        print("Шаг 4/4. User-Agent для FunPay.")
        print("⚠️ КРИТИЧЕСКИ ВАЖНО! Без браузерного User-Agent FunPay не отдаёт")
        print("   чаты и сообщения (видит что вы — бот).")
        print()
        print(f"По умолчанию: {DEFAULT_UA[:60]}...")
        print()
        print("Чтобы получить ваш РЕАЛЬНЫЙ User-Agent (рекомендуется):")
        print("  1. Откройте https://www.whatsmyua.info/ в браузере")
        print("  2. Скопируйте строку 'Your User Agent String'")
        print("  3. Вставьте сюда")
        print()
        print("Можно нажать Enter — будет использован стандартный (Chrome 109).")
        ua = _ask("User-Agent (Enter — по умолчанию): ").strip()
        f.user_agent = ua if ua else DEFAULT_UA
        print(f"✅ User-Agent сохранён.\n")

    config_manager.save()
    print("=" * 64)
    print(" ✅ Базовая настройка завершена.")
    print()
    print(" Откройте TG-бота → /start → введите пароль админа.")
    print(" Дальше — введёте golden_key прямо в боте.")
    print("=" * 64 + "\n")
