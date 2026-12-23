"""
🤖/✋/🚀 Режим работы — переключается одной кнопкой или командой когда угодно.

✋ Ручной (/manual):
  • реклама: бот присылает вам карточку заказа, пост публикуете вы и присылаете боту
    ссылку — он отправит её покупателю со сроком (и по-прежнему ответит после подтверждения);
  • автоответы: бот ничего не отправляет сам — только предлагает готовые ответы,
    отправляете вы одной кнопкой;
  • автономия выключена мгновенно: никаких возвратов и других решений без вас.

🤖 Автоматический (/auto):
  • реклама: бот сам собирает пост у покупателя в чате FunPay, публикует в канал,
    отправляет ссылку и срок, удаляет по истечении срока;
  • автоответы: уверен — отвечает сам (вашими словами), не уверен — присылает вам варианты;
  • необратимые решения (возврат денег) бот только записывает — «теневой режим»; уведомления как раньше.

🚀 Автономный (/autonomy или «✅ Включить» в отчёте теневого режима):
  • всё, что в автоматическом, плюс бот сам делает возвраты в понятных случаях (в пределах лимитов),
    сам проверяет посты и отвечает на вопросы по данным лота;
  • пишет вам только в шести случаях (core/alerts.py), остальное — в ежедневной сводке.

В любом режиме работают: онлайн 24/7, автоподнятие, обучение на ваших ответах,
благодарность и просьба об отзыве после подтверждения заказа.

Режим не хранится отдельно — он определяется настройками (автопубликация + режим
автоответов + autonomy.enabled), поэтому не может «разъехаться» с ними. Если настроить их
по-разному вручную — режим показывается как «смешанный».
"""
from __future__ import annotations

from typing import List

from config.settings import config_manager
from utils.logger import logger

AUTO, MANUAL, MIXED, AUTONOMY = "auto", "manual", "mixed", "autonomy"
MODES = (AUTONOMY, AUTO, MANUAL)


def current() -> str:
    s = config_manager.settings
    ad_auto = s.ad_post.enabled
    replies_auto = s.sales_brain.mode == "auto"
    autonomy = bool(s.autonomy.enabled)
    if ad_auto and replies_auto:
        return AUTONOMY if autonomy else AUTO
    if not ad_auto and not replies_auto and not autonomy:
        return MANUAL
    return MIXED


def label(mode: str = "") -> str:
    return {AUTONOMY: "🚀 Автономный", AUTO: "🤖 Автоматический", MANUAL: "✋ Ручной",
            MIXED: "🔀 Смешанный"}[mode or current()]


def describe(mode: str) -> List[str]:
    if mode == AUTONOMY:
        return ["Всё, что в автоматическом, и ещё: бот сам делает возвраты в понятных случаях (в пределах лимитов), "
                "сам проверяет посты и отвечает на вопросы покупателей по данным лота",
                "📵 Пишет вам только в 6 случаях (спор, возврат выше лимита, golden_key, права в канале, "
                "FunPay изменился, место/память) — остальное в ежедневной сводке"]
    if mode == AUTO:
        return ["📣 Реклама: бот сам собирает пост в чате FunPay, публикует в канал, отправляет ссылку и срок, "
                "удаляет пост по сроку",
                "🧠 Автоответы: уверен — отвечает сам, не уверен — присылает вам варианты",
                "👁 Возвраты бот не делает — только записывает, что сделал бы; уведомления приходят как обычно"]
    return ["📣 Реклама: бот присылает вам карточку заказа, пост публикуете вы и присылаете боту ссылку — "
            "он отправит её покупателю со сроком",
            "🧠 Автоответы: бот ничего не отправляет сам — только предлагает готовые ответы, вы жмёте номер",
            "⛔ Никаких возвратов и решений без вас"]


def apply(mode: str, in_flight: str = "finish") -> str:
    """
    Переключить режим (мгновенно, с записью в config.json). in_flight — что делать с заказами рекламы,
    которые бот сейчас ведёт сам (при переходе на ручной): «finish» — довести автоматически
    (без возвратов — их решаете вы), «manual» — передать вам. → короткий отчёт.
    """
    from modules import ad_autopost as ap
    if mode not in MODES:
        raise ValueError(f"неизвестный режим: {mode}")
    prev = current()
    s = config_manager.settings
    was_autonomous = bool(s.autonomy.enabled)
    s.ad_flow.enabled = True              # карточки заказов и отправка ссылки покупателю есть всегда
    if mode == MANUAL:
        s.autonomy.enabled = False        # первым делом: решения без вас прекращаются сразу
        s.ad_post.enabled = False
        s.sales_brain.mode = "suggest"
    else:
        s.ad_post.enabled = True
        s.sales_brain.mode = "auto"
        s.autonomy.enabled = mode == AUTONOMY
    config_manager.save()
    notes: List[str] = []
    if prev != mode:
        try:
            from core import decisions
            decisions.log(None, f"mode:{mode}", f"{label(prev)} → {label(mode)}")
        except Exception as e:
            logger.debug(f"work_mode: журнал: {e}")
    if was_autonomous and mode != AUTONOMY:
        held = _hold_refunds()
        if held:
            notes.append(f"Возвраты, которые ещё не ушли ({held}), остановлены — пришлю их вам с кнопками.")
    if mode == MANUAL:
        orders = ap.in_flight_orders()
        if orders and in_flight == "manual":
            for e in orders:
                ap.to_manual(e["order_id"])
            notes.append(f"Заказы в работе ({len(orders)}) переданы вам — пришлите по ним ссылки на посты.")
        elif orders:
            notes.append(f"Заказы, которые бот уже ведёт ({len(orders)}), он доведёт сам; новые — вручную.")
    note = (" " + " ".join(notes)) if notes else ""
    logger.info(f"Режим работы: {label(mode)}.{note}")
    return f"Режим: {label(mode)}.{note}"


def _hold_refunds() -> int:
    """Автономия выключена: возвраты из очереди, которые ещё не начаты, не делаем — решает владелец."""
    try:
        from core import refunds
        return len(refunds.hold_pending("вы выключили автономию — без вас возврат не делаю"))
    except Exception as e:
        logger.warning(f"work_mode: остановка возвратов: {e}")
        return 0
