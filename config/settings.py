"""
Менеджер конфигурации бота.

Конфиг хранится в data/config.json. Pydantic используется для валидации.
Совместим с Python 3.8 — поэтому везде typing.Optional / typing.List / typing.Dict.
"""
import json
import os
import tempfile
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

CONFIG_PATH = Path(__file__).resolve().parent.parent / "data" / "config.json"
# Канал рекламы, который раньше был зашит в код (дефект 16). Новым установкам — только AD_CHANNEL_ID
# или меню; старым миграция «ad_channel_v7» сохраняет этот канал, чтобы ничего не сломалось.
LEGACY_AD_CHANNEL_ID = -1002120185316
CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)


# ──────────────────────────────────────────────────────────────────────────────
# Схемы настроек по модулям
# ──────────────────────────────────────────────────────────────────────────────

class TelegramSettings(BaseModel):
    """Telegram-бот: токен и список авторизованных пользователей."""
    token: str = ""
    admin_password: str = ""              # bcrypt-хэш пароля администратора (см. utils/passwords.py)
    manager_keys: List[str] = Field(default_factory=list)  # Ключи регистрации менеджеров
    admin_ids: List[int] = Field(default_factory=list)     # tg-id админов
    manager_ids: List[int] = Field(default_factory=list)   # tg-id менеджеров

    # 2FA — двухфакторная авторизация при входе
    twofa_enabled: bool = False
    twofa_secret: str = ""                # секрет для генерации TOTP-кода (RFC 6238)


# ВАЖНО: User-Agent должен быть реальным браузерным! Без него FunPay
# видит python-requests и не отдаёт чаты. Cardinal использует именно этот.
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/109.0.0.0 Safari/537.36"
)


class FunPayAccountSettings(BaseModel):
    """Один FunPay-аккаунт (мультиаккаунт)."""
    alias: str = ""                       # отображаемое имя (пусто = username)
    golden_key: str = ""
    proxy: str = ""                       # формат login:pass@ip:port или ip:port
    user_agent: str = DEFAULT_USER_AGENT
    account_id: Optional[int] = None      # сохраняем после успешного коннекта
    username: Optional[str] = None
    enabled: bool = True                  # выключенные аккаунты не поллятся

    def display_name(self) -> str:
        if self.alias:
            return self.alias
        if self.username:
            return self.username
        if self.account_id:
            return f"ID {self.account_id}"
        return "новый аккаунт"


class FunPaySettings(BaseModel):
    """
    FunPay-аккаунты.

    С мультиаккаунтом источник правды — список accounts + active_index.
    Legacy-поля (golden_key и т.д.) — «вид» АКТИВНОГО аккаунта: старый код
    читает и пишет их как раньше; синхронизация двусторонняя —
    sync_legacy_from_active() при загрузке/переключении, обратное копирование
    legacy → активный аккаунт в ConfigManager.save().
    """
    golden_key: str = ""
    proxy: str = ""                       # формат login:pass@ip:port или ip:port
    user_agent: str = DEFAULT_USER_AGENT
    account_id: Optional[int] = None      # сохраняем после успешного коннекта
    username: Optional[str] = None

    accounts: List[FunPayAccountSettings] = Field(default_factory=list)
    active_index: int = 0

    def active_account(self) -> Optional[FunPayAccountSettings]:
        if not self.accounts:
            return None
        idx = self.active_index
        if not (0 <= idx < len(self.accounts)):
            idx = 0
        return self.accounts[idx]

    def sync_legacy_from_active(self) -> None:
        acc = self.active_account()
        if acc is None:
            return
        self.golden_key = acc.golden_key
        self.proxy = acc.proxy
        self.user_agent = acc.user_agent
        self.account_id = acc.account_id
        self.username = acc.username


class AutoLiftSettings(BaseModel):
    """Автоподнятие лотов."""
    enabled: bool = True
    interval_minutes: int = 240           # FunPay позволяет ~раз в 4 часа
    only_active_categories: bool = True


class AutoGreetingSettings(BaseModel):
    """Приветствие новых диалогов."""
    enabled: bool = False
    text: str = "👋 Привет, $username! Если нужна помощь — пиши, я на связи."
    cooldown_days: int = 2                # не приветствовать одного и того же чаще раза в N дней
    ignore_system_messages: bool = True


class AutoResponseSettings(BaseModel):
    """Автоответчик по ключевым словам."""
    enabled: bool = False
    templates: Dict[str, str] = Field(default_factory=dict)  # keyword -> response


class AutoReviewReplySettings(BaseModel):
    """Автоответ на отзывы."""
    enabled: bool = False
    reply_5: str = "Спасибо за оценку! 🌟"
    reply_4: str = "Спасибо за отзыв!"
    reply_3: str = "Спасибо за обратную связь, мы стараемся стать лучше."
    reply_2: str = "Извините, что не оправдали ожиданий. Свяжитесь с нами для решения проблемы."
    reply_1: str = "Извините за неудобства. Напишите в ЛС — разберёмся."


class AskReviewSettings(BaseModel):
    """Просьба оставить отзыв после подтверждения заказа."""
    enabled: bool = True
    text: str = "Если не тяжело, напишите отзыв пожалуйста о рекламе, нам важно ваше мнение 😉"
    delay_minutes: int = 0                # 0 — сразу следующим сообщением


class AutoActivationSettings(BaseModel):
    """Авто-активация / деактивация лотов."""
    enabled: bool = False
    deactivate_on_zero_stock: bool = True
    activate_on_restock: bool = True


class AutoWithdrawSettings(BaseModel):
    """Авто-вывод средств с баланса."""
    enabled: bool = False
    # Триггер вывода:
    #   "schedule" — по расписанию (раз в день/неделю/месяц)
    #   "amount"   — при достижении суммы
    trigger: str = "schedule"
    # Минимальная сумма для вывода (в рублях)
    min_amount_rub: int = 1000
    # Расписание (если trigger=schedule):
    schedule: str = "weekly"              # daily / weekly / monthly
    # Час дня вывода (0-23)
    schedule_hour: int = 12
    # Куда выводить (тип счёта FunPay): card / qiwi / yoomoney / usdt / btc и т.д.
    # Возможные значения зависят от FunPayAPI — оставляем строкой.
    payment_method: str = "card"
    # Реквизиты получателя (карта/кошелёк/адрес)
    payment_details: str = ""


class AntiDumpingSettings(BaseModel):
    """
    Авто-снятие демпинга (фича №39).

    Если по нашему лоту минимальная цена конкурентов УПАЛА более чем на X%,
    бот автоматически снимает наш лот с публикации (деактивирует).
    Когда конкурент пропадёт или цена восстановится — лот можно вернуть руками
    или включить auto_restore.
    """
    enabled: bool = False
    interval_minutes: int = 30
    threshold_percent: float = 15.0       # на сколько % просадки ниже нашей цены = демпинг
    notify: bool = True                   # уведомлять в TG когда сняли


class LotDescGeneratorSettings(BaseModel):
    """
    Генерация описаний лотов через ИИ (фича №41).

    Когда юзер вызывает /gen_desc <lot_id>, бот шлёт промпт в ИИ
    (используя текущий ключ из AISettings) и возвращает 2-3 варианта описания.
    Можно настроить тон и длину.
    """
    enabled: bool = False
    tone: str = "профессиональный"        # дружелюбный / профессиональный / краткий
    max_length: int = 500                 # символов в одном описании
    include_emoji: bool = True
    custom_prompt: str = ""               # опциональный кастомный системный промпт


class BlacklistSettings(BaseModel):
    """Чёрный список покупателей."""
    enabled: bool = True
    nicknames: List[str] = Field(default_factory=list)


class OnlineKeeperSettings(BaseModel):
    """Поддержание онлайн-статуса."""
    enabled: bool = True
    poll_interval_seconds: int = 60


class AntibanSettings(BaseModel):
    """Защита от банов."""
    human_like_delays: bool = True
    min_delay_ms: int = 800
    max_delay_ms: int = 2200


class AnalyticsSettings(BaseModel):
    """Аналитика и статистика."""
    enabled: bool = True
    save_orders_history: bool = True      # записывать заказы в analytics.db (выручка в /stats и сводке)


class AISettings(BaseModel):
    """ИИ-функции (28-30 из списка)."""
    enabled: bool = False
    api_key: str = ""                     # ключ DeepSeek / Anthropic / OpenAI
    provider: str = "deepseek"            # deepseek / anthropic / openai
    model: str = "deepseek-v4-flash"      # дешёвая модель DeepSeek (5М токенов бесплатно при регистрации)

    # 28: автоответ ИИ если продавец не отвечает > N часов
    auto_reply_after_hours: int = 5
    auto_reply_instruction: str = (
        "Ты — вежливый ассистент продавца на FunPay. "
        "Отвечай кратко, по делу, на русском. Не обещай скидок и не выдавай товар. "
        "Если вопрос сложный — пиши, что продавец скоро ответит."
    )

    # 29: улучшение черновиков сообщений
    rewrite_drafts: bool = False


class UpdateSettings(BaseModel):
    """Обновление бота с GitHub: /update — вручную (ветка), auto — релизы ночью. Всегда с проверкой
    и откатом (utils/updater.py, utils/update_guard.py)."""
    enabled: bool = True
    repo: str = "dyukk-y/FunPAy"                 # owner/repo на GitHub (твой форк; оригинал — PaltoProjects/PaltoFunPayBot)
    branch: str = "main"                          # ветка для обновлений
    auto: bool = True                             # сам ставить новые РЕЛИЗЫ GitHub с зелёным CI (UPDATE_AUTO)
    auto_from: int = 3                            # окно автоустановки по МСК: с 3:00…
    auto_to: int = 6                              # …до 6:00


class PluginsSettings(BaseModel):
    """Система плагинов."""
    enabled: bool = True
    plugins_dir: str = "plugins_user"
    enabled_plugins: List[str] = Field(default_factory=list)
    pinned_plugins: List[str] = Field(default_factory=list)


class AutoDeliverySettings(BaseModel):
    """Автовыдача товаров — конфиг на каждый лот вручную."""
    enabled: bool = False
    # lot_id (str) → {type: 'static'|'file', content: ...}
    lots: Dict[str, dict] = Field(default_factory=dict)
    out_of_stock_message: str = (
        "К сожалению, товар временно закончился. "
        "Продавец свяжется с вами в ближайшее время. Извините за неудобства!"
    )


class MultiDeliverySettings(BaseModel):
    """Мульти-выдача — несколько ключей за один заказ."""
    enabled: bool = False


class AutoRestoreSettings(BaseModel):
    """Автовосстановление лотов после автоматической деактивации."""
    enabled: bool = False
    check_interval_minutes: int = 30


class LegacyMessageModeSettings(BaseModel):
    """Устаревший режим сообщений: читать сообщения из списка чатов сразу, не дожидаясь,
    пока бот сам заметит, что события NEW_MESSAGE перестали приходить."""
    enabled: bool = False


class ReadReceiptSettings(BaseModel):
    """Не отмечать чат прочитанным, когда бот отправляет в него сообщение (leave_as_unread FunPayAPI)."""
    enabled: bool = False  # включено = НЕ отмечать


class OrderConfirmReplySettings(BaseModel):
    """Ответ на подтверждение заказа покупателем."""
    enabled: bool = True
    text: str = "Был рад посотрудничать, будем ждать вас вновь! ❤️"


class OrderPaidReplySettings(BaseModel):
    """Автоответ покупателю сразу после оплаты заказа (форк)."""
    enabled: bool = True
    text: str = ("Спасибо за покупку! 🙌 Пришлите сюда, в этот чат, текст рекламного поста (и фото, если нужно) — "
                 "опубликую и пришлю ссылку.")
    delay_sec: int = 3                    # пауза, чтобы ответ пришёл после системного сообщения FunPay


class AdFlowSettings(BaseModel):
    """
    Заказ рекламы (форк): после оплаты бот ждёт от вас ссылку на пост,
    затем сам пишет покупателю ссылку и когда можно подтвердить заказ.
    В шаблоне: {link} — ссылка, {where} — «в канале»/«в истории»,
    {until} — «сейчас или по истечении 24 часов», {duration} — «24 часа», $username.
    """
    enabled: bool = True
    template: str = "{link} — реклама {where}.\nПодтвердить лот можете {until}."
    default_hours: int = 0                # срок, если в лоте не найден (0 — спросить у вас)


class AdPostSettings(BaseModel):
    """
    Автопубликация рекламы в ваш Telegram-канал прямо из чата FunPay (форк).
    Покупатель оплатил → бот в чате FunPay просит текст (и фото) → показывает,
    как будет выглядеть пост → «да» → бот публикует в канал (закрепляет, если
    в лоте есть «закреп»), отправляет покупателю ссылку и срок, а по истечении
    срока удаляет пост. Бот должен быть админом канала.
    """
    enabled: bool = True
    channel_id: int = 0                   # канал (AD_CHANNEL_ID); 0 — не задан. Старым установкам миграция
                                          # сохраняет прежний канал (LEGACY_AD_CHANNEL_ID ниже)
    channel_username: str = ""            # заполняется сам (для красивых ссылок t.me/<username>/<id>)
    channel_title: str = ""
    require_approval: bool = False        # True — перед публикацией спросить вас «✅ Опубликовать?»
    delete_after_expiry: bool = True      # удалить пост, когда закончится срок размещения
    footer: str = ""                      # подпись под каждым постом (например «#реклама»)
    quiet_from: int = -1                  # «тихие часы» МСК: не публиковать с quiet_from до quiet_to (-1 — выкл)
    quiet_to: int = -1
    remind_after_min: int = 60            # напомнить покупателю, если пост не прислан / не подтверждён
    prompt: str = (
        "Спасибо за покупку! 🙌\n"
        "Пришлите сюда, в этот чат, текст рекламного поста. Если к посту нужно фото — отправьте и его "
        "(можно несколько).\n"
        "• нужен репост вашего поста — просто пришлите ссылку на него;\n"
        "• нужно другое время — напишите, например, «завтра в 18:00»;\n"
        "• нужна кнопка под постом — строкой «Кнопка: текст — ссылка».\n"
        "Когда всё отправите, напишите «готово» — я покажу, как будет выглядеть пост.\n"
        "Все команды — слово «помощь» 🙂"
    )

    def active(self) -> bool:
        return bool(self.enabled and self.channel_id)


class WatermarkSettings(BaseModel):
    """Водяной знак на исходящие сообщения бота."""
    enabled: bool = False
    text: str = "\n\n— Help Funpay by yasha"


class NotificationSettings(BaseModel):
    """Уведомления в Telegram о событиях FunPay."""
    new_orders: bool = True
    order_paid: bool = True
    order_confirmed: bool = True
    order_refunded: bool = True
    new_messages: bool = True             # ← ВКЛ по умолчанию (главная фича — пересылка чатов в TG)
    new_reviews: bool = True
    bot_started_stopped: bool = True
    lot_lifted: bool = False
    delivery_sent: bool = True


class NotificationStyleSettings(BaseModel):
    """Внешний вид уведомлений в TG."""
    use_emoji: bool = True
    show_buyer_link: bool = True
    show_lot_link: bool = True
    show_balance_after_order: bool = True
    compact_mode: bool = False
    show_own_messages: bool = False  # показывать свои сообщения в TG
    short_paid_messages: bool = True  # системное «Покупатель оплатил заказ…» → карточка «🛒 Новая продажа»
    effects: bool = True              # анимация сообщения: 🎉 продажа, ❤️ отзыв 5★ (utils/rich.py)
    muted_chats: Dict[str, float] = Field(default_factory=dict)  # chat_id -> до какого времени заглушён


class ResponseTemplatesSettings(BaseModel):
    """Шаблоны ответов (отдельно от автоответчика — для быстрых ответов в чате)."""
    templates: Dict[str, str] = Field(default_factory=lambda: {
        "Здравствуйте": "Здравствуйте! Чем могу помочь?",
        "Спасибо": "Пожалуйста! Обращайтесь ещё 🙂",
    })


# ──────────────────────────────────────────────────────────────────────────────
# Корневой конфиг
# ──────────────────────────────────────────────────────────────────────────────


# ─── Тексты и цены лотов (форк: автообновление счётчика/даты, замены, цены) ───

DEFAULT_COUNTER_TEMPLATE = (
    "📅 Актуально на {date}, {time} МСК:\n"
    "Мы уже успешно продали {count} рекламных размещений! 🚀"
)


class LotCounterRule(BaseModel):
    """
    «Живой» счётчик в тексте лотов: раз в неделю ставит свежую дату/время
    и прибавляет к числу реальное количество закрытых заказов (core/sales_ledger.py).
    inc_min / inc_max больше не используются (оставлены для совместимости config.json).
    В шаблоне: {date} — дата ДД.ММ.ГГГГ, {time} — ЧЧ:ММ, {count} — число.
    """
    enabled: bool = True
    template: str = DEFAULT_COUNTER_TEMPLATE
    count: Optional[int] = None           # None = взять из лотов при первом запуске
    count_manual: bool = False            # число задали вручную — следующий запуск считает от него
    inc_min: int = 3
    inc_max: int = 10


class LotReplaceRule(BaseModel):
    """Замена текста «найти → заменить» во всех лотах."""
    find: str
    replace: str = ""
    weekly: bool = True                   # True — применять при каждом автообновлении


class LotTextsSettings(BaseModel):
    """Автообновление текстов лотов по расписанию (время — МСК)."""
    enabled: bool = True                  # еженедельный автозапуск (первый — в ближайший слот после установки)
    weekday: int = 0                      # 0 = понедельник … 6 = воскресенье
    hour: int = 4
    minute: int = 0
    counter: LotCounterRule = Field(default_factory=LotCounterRule)
    replaces: List[LotReplaceRule] = Field(default_factory=list)
    extra_lot_ids: List[int] = Field(default_factory=list)    # лоты, которых нет в профиле (выключенные)
    exclude_lot_ids: List[int] = Field(default_factory=list)  # эти лоты никогда не трогаем
    delay_min_sec: float = 2.0            # пауза между сохранениями лотов (антибан)
    delay_max_sec: float = 5.0
    last_auto_run: str = ""               # ISO-время последнего автозапуска (МСК)
    last_report: str = ""



class SalesBrainSettings(BaseModel):
    """
    Анализ переписки и автопродажи (форк). Учитываются ТОЛЬКО чаты,
    где первым написал покупатель.
    """
    collect: bool = True                  # запоминать переписку (локально, в data/sales_brain.db)
    mode: str = "auto"                    # off | suggest | auto (уверен — отвечает сам, не уверен — подсказка вам)
    suggest_threshold: float = 0.45       # с какой похожести вопроса предлагать ответ
    auto_threshold: float = 0.7           # с какой похожести отвечать самому
    auto_enable_min_uses: int = 3         # ответ, который вы дали N+ раз, бот сам разрешает отправлять автоматически
    auto_delay_min: int = 15              # пауза перед автоответом, сек (успеть ответить самому)
    auto_delay_max: int = 45
    max_auto_per_chat: int = 3            # не больше N автоответов в одном чате за сутки
    skip_if_active_min: int = 10          # не отвечать автоматически, если я сам писал в чат недавно
    ai_suggest: bool = False              # если в базе нет ответа — подсказка от ИИ в моём стиле
    ai_auto: bool = False                 # ИИ может отправлять ответ сам (рискованно)
    history_chats_limit: int = 200        # сколько последних чатов изучать при импорте
    min_cluster: int = 2                  # вопрос должен встретиться хотя бы N раз, чтобы попасть в базу
    last_import: str = ""


class AutonomySettings(BaseModel):
    """
    Автономная работа (решения владельца из задания, раздел 2). Значения по умолчанию выбраны владельцем;
    каждое можно задать переменной окружения с тем же именем (REFUND_AUTO, SILENT_BUYER_REFUND_H …).
    Пока enabled=False, новые самостоятельные решения (возвраты и т.п.) только записываются в журнал
    решений, а заказ ведётся прежним путём (теневой режим, этап 5 задания).
    """
    enabled: bool = False                 # «Включить» — бот сам исполняет решения (после теневого режима)
    refund_auto: bool = True              # REFUND_AUTO — бот сам делает возврат в случаях из раздела 5
    refund_max_order_rub: int = 1000      # REFUND_MAX_ORDER_RUB — выше — спрашивает владельца
    refund_max_day_rub: int = 3000        # REFUND_MAX_DAY_RUB
    silent_buyer_refund_h: int = 72       # SILENT_BUYER_REFUND_H — покупатель не прислал пост за N ч → возврат
    default_ad_hours: int = 24            # DEFAULT_AD_HOURS — срок, если в лоте не указан
    ai_provider: str = ""                 # AI_PROVIDER — пусто: из settings.ai
    ai_daily_limit: int = 300             # AI_DAILY_LIMIT — запросов к ИИ в сутки (МСК), 0 — без предела
    shadow_days: int = 3                  # SHADOW_DAYS — сколько дней решения только записываются
    digest_at: str = "10:00"              # DIGEST_AT — ежедневная сводка (МСК)
    quiet_owner: bool = True              # при включённой автономии писать владельцу только в 6 случаях (раздел 6)
    shadow_started: str = ""              # когда начался теневой режим (ISO-дата)


class SimpleModeSettings(BaseModel):
    """🟢 Простой режим (core/simple.py): только онлайн, поднятие лотов и ответы покупателям через бота.
    Остальные функции и системные сообщения выключены; настройки модулей при этом не меняются."""
    enabled: bool = False
    previous: str = ""                    # режим до простого — в него вернётся выход


class Settings(BaseModel):
    """Корневая модель всех настроек бота."""
    version: str = "1.2.1"
    setup_completed: bool = False

    telegram: TelegramSettings = Field(default_factory=TelegramSettings)
    funpay: FunPaySettings = Field(default_factory=FunPaySettings)

    # Основные модули (Core)
    auto_lift: AutoLiftSettings = Field(default_factory=AutoLiftSettings)
    auto_response: AutoResponseSettings = Field(default_factory=AutoResponseSettings)
    auto_delivery: AutoDeliverySettings = Field(default_factory=AutoDeliverySettings)
    multi_delivery: MultiDeliverySettings = Field(default_factory=MultiDeliverySettings)
    auto_restore: AutoRestoreSettings = Field(default_factory=AutoRestoreSettings)
    auto_activation: AutoActivationSettings = Field(default_factory=AutoActivationSettings)
    legacy_message_mode: LegacyMessageModeSettings = Field(default_factory=LegacyMessageModeSettings)
    read_receipt: ReadReceiptSettings = Field(default_factory=ReadReceiptSettings)

    # Автоматизация (детальные настройки)
    auto_greeting: AutoGreetingSettings = Field(default_factory=AutoGreetingSettings)
    auto_review_reply: AutoReviewReplySettings = Field(default_factory=AutoReviewReplySettings)
    ask_review: AskReviewSettings = Field(default_factory=AskReviewSettings)
    order_confirm_reply: OrderConfirmReplySettings = Field(default_factory=OrderConfirmReplySettings)

    # Прочее
    auto_withdraw: AutoWithdrawSettings = Field(default_factory=AutoWithdrawSettings)
    anti_dumping: AntiDumpingSettings = Field(default_factory=AntiDumpingSettings)
    lot_desc_generator: LotDescGeneratorSettings = Field(default_factory=LotDescGeneratorSettings)
    blacklist: BlacklistSettings = Field(default_factory=BlacklistSettings)
    online_keeper: OnlineKeeperSettings = Field(default_factory=OnlineKeeperSettings)
    antiban: AntibanSettings = Field(default_factory=AntibanSettings)
    analytics: AnalyticsSettings = Field(default_factory=AnalyticsSettings)
    ai: AISettings = Field(default_factory=AISettings)
    plugins: PluginsSettings = Field(default_factory=PluginsSettings)
    update: UpdateSettings = Field(default_factory=UpdateSettings)

    # Система и конфиги
    notifications: NotificationSettings = Field(default_factory=NotificationSettings)
    notification_style: NotificationStyleSettings = Field(default_factory=NotificationStyleSettings)
    response_templates: ResponseTemplatesSettings = Field(default_factory=ResponseTemplatesSettings)
    watermark: WatermarkSettings = Field(default_factory=WatermarkSettings)

    # Форк: тексты/цены лотов и служебное
    lot_texts: LotTextsSettings = Field(default_factory=LotTextsSettings)
    sales_brain: SalesBrainSettings = Field(default_factory=SalesBrainSettings)
    order_paid_reply: OrderPaidReplySettings = Field(default_factory=OrderPaidReplySettings)
    ad_flow: AdFlowSettings = Field(default_factory=AdFlowSettings)
    ad_post: AdPostSettings = Field(default_factory=AdPostSettings)
    autonomy: AutonomySettings = Field(default_factory=AutonomySettings)
    simple_mode: SimpleModeSettings = Field(default_factory=SimpleModeSettings)
    env_applied: Dict[str, str] = Field(default_factory=dict)  # отпечатки применённых ENV (см. utils/env_config.py)


class ConfigManager:
    """Загрузка / сохранение / горячее обновление конфига."""

    def __init__(self, path: Path = CONFIG_PATH) -> None:
        self.path = path
        self._lock = threading.RLock()
        # Конфиг создан с нуля (первый запуск или хостинг стёр data/) — можно восстановить из копии в Telegram
        self.created_fresh: bool = not path.exists()
        # Какие одноразовые миграции уже применены. Храним в памяти и пишем при КАЖДОМ сохранении:
        # раньше save() их терял, и после перезапуска миграции срабатывали снова — сбрасывали
        # тексты и включали выключенные владельцем модули.
        self._migrations: dict = {}
        self.settings: Settings = self._load()

    def _load(self) -> Settings:
        if not self.path.exists():
            settings = Settings()
            # Новый файл: миграция канала «для старых установок» не нужна (канал задаётся явно)
            self._migrations = {"ad_channel_v7": True}
            self._write(settings)
            return settings
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            settings = Settings.model_validate(data)

            # ── Миграции для старых конфигов ────────────────────────────────
            migrations = data.get("_migrations_applied", {}) or {}
            if not isinstance(migrations, dict):
                migrations = {}
            self._migrations = migrations
            need_save = False

            # На старых конфигах new_messages=False по дефолту → включаем
            if not migrations.get("notif_new_messages_default_true"):
                settings.notifications.new_messages = True
                migrations["notif_new_messages_default_true"] = True
                need_save = True

            # Пароль администратора: плейнтекст → bcrypt-хэш.
            # Без флага миграции: условие самодостаточно (is_hashed), а пароль
            # мог быть перезаписан плейнтекстом старой версией бота.
            from utils.passwords import BCRYPT_AVAILABLE, hash_password, is_hashed
            if (BCRYPT_AVAILABLE and settings.telegram.admin_password
                    and not is_hashed(settings.telegram.admin_password)):
                settings.telegram.admin_password = hash_password(settings.telegram.admin_password)
                need_save = True

            # На старых конфигах user_agent был пустым → ставим браузерный.
            # Без него FunPay видит python-requests/2.28.1 и не отдаёт чаты.
            if not migrations.get("user_agent_browser_default"):
                if not settings.funpay.user_agent or "python-requests" in settings.funpay.user_agent:
                    settings.funpay.user_agent = DEFAULT_USER_AGENT
                migrations["user_agent_browser_default"] = True
                need_save = True

            # Мультиаккаунт: legacy-поля funpay.* → accounts[0]
            if settings.funpay.golden_key and not settings.funpay.accounts:
                settings.funpay.accounts = [FunPayAccountSettings(
                    golden_key=settings.funpay.golden_key,
                    proxy=settings.funpay.proxy,
                    user_agent=settings.funpay.user_agent,
                    account_id=settings.funpay.account_id,
                    username=settings.funpay.username,
                )]
                settings.funpay.active_index = 0
                need_save = True

            # Форк (один раз): тексты после подтверждения заказа и подсказки ответов
            if not migrations.get("fork_confirm_texts_v1"):
                settings.order_confirm_reply.enabled = True
                settings.order_confirm_reply.text = OrderConfirmReplySettings().text
                settings.ask_review.enabled = True
                settings.ask_review.text = AskReviewSettings().text
                settings.ask_review.delay_minutes = 0
                if settings.sales_brain.mode == "off":
                    settings.sales_brain.mode = "suggest"
                migrations["fork_confirm_texts_v1"] = True
                need_save = True

            # Форк v2 (один раз): полностью автоматический режим
            if not migrations.get("fork_auto_v2"):
                settings.auto_lift.enabled = True
                settings.online_keeper.enabled = True
                if settings.sales_brain.mode in ("off", "suggest"):
                    settings.sales_brain.mode = "auto"
                settings.sales_brain.auto_threshold = max(settings.sales_brain.auto_threshold, 0.7)
                settings.ad_post.enabled = True
                migrations["fork_auto_v2"] = True
                need_save = True

            # Дефект 16: ID канала больше не зашит в код. Старая установка (файл создан прежней версией)
            # с пустым каналом раньше работала на канале по умолчанию — сохраняем его явно.
            if not migrations.get("ad_channel_v7"):
                if not settings.ad_post.channel_id:
                    settings.ad_post.channel_id = LEGACY_AD_CHANNEL_ID
                migrations["ad_channel_v7"] = True
                need_save = True

            # Форк v6: еженедельное обновление счётчика в лотах включено (первый запуск — в следующий слот)
            if not migrations.get("fork_lot_auto_v6"):
                settings.lot_texts.enabled = True
                migrations["fork_lot_auto_v6"] = True
                need_save = True

            # Форк v5: в инструкции — подсказка про «помощь» (если вы её не меняли)
            if not migrations.get("fork_prompt_v5"):
                v4 = AdPostSettings().prompt.rsplit("\nВсе команды", 1)[0]
                if settings.ad_post.prompt.strip() == v4.strip():
                    settings.ad_post.prompt = AdPostSettings().prompt
                migrations["fork_prompt_v5"] = True
                need_save = True

            # Форк v4: инструкция покупателю с репостом/временем/кнопкой (если вы её не меняли)
            if not migrations.get("fork_prompt_v4"):
                old_prompt = ("Спасибо за покупку! 🙌\nПришлите сюда, в этот чат, текст рекламного поста. Если к посту "
                              "нужно фото — отправьте и его (можно несколько).\nКогда всё отправите, напишите "
                              "«готово» — я покажу, как будет выглядеть пост.")
                if settings.ad_post.prompt.strip() == old_prompt:
                    settings.ad_post.prompt = AdPostSettings().prompt
                migrations["fork_prompt_v4"] = True
                need_save = True

            # Форк v3: «всё в чате FunPay» — прежний текст после оплаты (с @theaugustine) → новый
            if not migrations.get("fork_paid_text_v3"):
                if settings.order_paid_reply.text.strip() in ("Пришлите пост на @theaugustine",
                                                               "Присылайте текст рекламы на @theaugustine"):
                    settings.order_paid_reply.text = OrderPaidReplySettings().text
                migrations["fork_paid_text_v3"] = True
                need_save = True

            # Форк: старый текст ответа после оплаты по умолчанию → новый
            if settings.order_paid_reply.text.strip() == "Присылайте текст рекламы на @theaugustine":
                settings.order_paid_reply.text = OrderPaidReplySettings().text
                need_save = True

            # Версия в конфиге — информационная, всегда равна версии кода
            code_version = Settings.model_fields["version"].default
            if settings.version != code_version:
                settings.version = code_version
                need_save = True

            # Клампим active_index и синхронизируем legacy-вид с активным
            if settings.funpay.accounts:
                if not (0 <= settings.funpay.active_index < len(settings.funpay.accounts)):
                    settings.funpay.active_index = 0
                    need_save = True
                settings.funpay.sync_legacy_from_active()

            if need_save:
                self._write(settings)          # вместе с _migrations_applied
            return settings
        except Exception:
            # Файл повреждён — делаем backup и создаём новый.
            # os.replace перезаписывает существующий .broken.json (на Windows
            # Path.rename падает с FileExistsError) — поэтому бот не зависнет
            # на старте, если конфиг повредился повторно.
            try:
                backup = self.path.with_suffix(".broken.json")
                os.replace(self.path, backup)
            except Exception:
                pass
            settings = Settings()
            self._migrations = {}
            self._write(settings)
            return settings

    def _write(self, settings: Settings) -> None:
        full = settings.model_dump()
        full["_migrations_applied"] = dict(self._migrations)   # pydantic-модель их не хранит
        self._atomic_write(json.dumps(full, ensure_ascii=False, indent=2))

    def _atomic_write(self, text: str) -> None:
        """
        Атомарная запись: пишем во временный файл в той же папке и заменяем
        целевой через os.replace. Прерывание (рестарт/выключение) посреди
        записи больше не оставит битый config.json.
        """
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(dir=str(self.path.parent), prefix=".config.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(text)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, self.path)
        except Exception:
            try:
                os.unlink(tmp_path)
            except Exception:
                pass
            raise

    def save(self) -> None:
        with self._lock:
            # Legacy-поля funpay.* — «вид» активного аккаунта: правки старого
            # кода (смена golden_key/прокси/UA через меню) протаскиваем в него.
            # При переключении аккаунта сначала вызывается
            # sync_legacy_from_active(), поэтому копирование здесь — no-op.
            fp = self.settings.funpay
            acc = fp.active_account()
            if acc is not None:
                acc.golden_key = fp.golden_key
                acc.proxy = fp.proxy
                acc.user_agent = fp.user_agent
                acc.account_id = fp.account_id
                acc.username = fp.username
            self._write(self.settings)
        try:
            from utils import tg_backup
            tg_backup.mark_dirty()
        except Exception:
            pass

    def replace_from_dict(self, data: dict) -> None:
        """Подменить настройки целиком (восстановление из резервной копии)."""
        with self._lock:
            self.settings = Settings.model_validate(data)
            mig = data.get("_migrations_applied") if isinstance(data, dict) else None
            if isinstance(mig, dict):
                self._migrations = dict(mig)
            self._write(self.settings)

    def update(self, **kwargs: Any) -> None:
        """Точечное обновление полей корневого уровня (редко используется)."""
        with self._lock:
            for k, v in kwargs.items():
                setattr(self.settings, k, v)
            self._write(self.settings)


# Глобальный синглтон конфига
config_manager = ConfigManager()
