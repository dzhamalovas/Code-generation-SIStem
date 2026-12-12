"""Метрики подписки ПРАЙМ за день и неделю.

Определения — в README и ДАННЫЕ-И-МЕТРИКИ.md. Правила:

- недельные значения считаются за неделю целиком: уникальные подписки — за
  весь период, средние и доли — из недельных числителя и знаменателя;
- если в периоде есть недостоверный день, значение не публикуется (`value` —
  `None`, статус `unreliable`), а наблюдаемое в источнике число остаётся в
  `observed` только для диагностики — это не нулевая и не «упавшая» выручка;
- при нулевом знаменателе значение не определено (`None`, статус `undefined`).
"""

from __future__ import annotations

from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from fractions import Fraction

from prime.daydata import Window

OK, WARNING, UNRELIABLE, UNDEFINED = "ok", "warning", "unreliable", "undefined"
CENT = Decimal("0.01")

METRIC_TITLES = {
    "revenue": "Сумма успешных платежей, ₽",
    "success_payments": "Успешные платежи, шт.",
    "avg_success_payment": "Средний успешный платёж, ₽",
    "paying_subscriptions": "Платящие подписки, шт.",
    "payments_per_paying_subscription": "Успешных платежей на платящую подписку",
    "failed_share": "Доля неуспешных платежей",
    "refunded_payments": "Платежи в статусе refunded, шт.",
    "refunded_amount": "Сумма платежей в статусе refunded, ₽",
    "ended_subscriptions": "Завершённые подписки (ended_at), шт.",
}


def revenue(payments: list[dict]) -> float:
    """Выручка: сумма списаний (учебный пример из шаблона, оставлен для совместимости)."""
    return sum(p["amount"] for p in payments)


def rub(value, sign: bool = False) -> str:
    """Рубли без копеек с пробелами между разрядами: 1 943 429 ₽."""
    text = f"{float(value):+,.0f}" if sign else f"{float(value):,.0f}"
    return text.replace(",", " ") + " ₽"


def money(value:Decimal | Fraction | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, Fraction):
        value = Decimal(value.numerator) / Decimal(value.denominator)
    return str(value.quantize(CENT, rounding=ROUND_HALF_UP))


def ratio(numerator, denominator) -> Fraction | None:
    """Точное отношение; при нулевом или неизвестном знаменателе — None."""
    if numerator is None or not denominator:
        return None
    return Fraction(Decimal(numerator)) / Fraction(Decimal(denominator))


def _metric(value, status: str, note: str = "", kind: str = "count") -> dict:
    if kind == "money":
        shown = money(value)
    elif kind == "ratio":
        shown = None if value is None else round(float(value), 6)
    else:
        shown = value
    return {"value": shown if status in (OK, WARNING) else None,
            "observed": shown, "status": status, "note": note}


def period_raw(window: Window, days: list[date], weekly_paying: int | None = None) -> dict:
    """Наблюдаемые числители и знаменатели периода без оценки достоверности."""
    rows = [window.days[d] for d in days]
    success = sum(r.status("success").count for r in rows)
    amount = sum((r.status("success").amount for r in rows), Decimal(0))
    failed = sum(r.status("failed").count for r in rows)
    total = sum(r.payment_count for r in rows)
    refunded = sum(r.status("refunded").count for r in rows)
    refunded_amount = sum((r.status("refunded").amount for r in rows), Decimal(0))
    if len(days) == 1:
        paying = rows[0].paying_subscriptions
    else:
        paying = weekly_paying
    by_channel: dict[str, int] = {}
    for r in rows:
        for channel, n in r.ended_by_channel.items():
            by_channel[channel] = by_channel.get(channel, 0) + n
    return {"revenue": amount, "success_payments": success, "failed_payments": failed,
            "all_payments": total, "paying_subscriptions": paying, "refunded_payments": refunded,
            "refunded_amount": refunded_amount, "ended_subscriptions": sum(by_channel.values()),
            "ended_by_channel": dict(sorted(by_channel.items(), key=lambda kv: -kv[1]))}


def period_metrics(window: Window, days: list[date], unreliable: dict[date, list[str]],
                   warnings: dict[str, list[str]], weekly_paying: int | None = None,
                   weekly_invalid: bool = False) -> dict:
    """Метрики периода с явной достоверностью каждого значения."""
    raw = period_raw(window, days, weekly_paying)
    bad_days = [d for d in days if d in unreliable]
    base_status = UNRELIABLE if bad_days else OK
    base_note = ("недостоверные дни: " + ", ".join(d.isoformat() for d in bad_days)) if bad_days else ""

    def status_for(name: str) -> tuple[str, str]:
        if base_status == UNRELIABLE:
            return base_status, base_note
        if name in warnings:
            return WARNING, "предупреждения: " + ", ".join(warnings[name])
        return OK, ""

    def plain(name, value, kind="count"):
        st, note = status_for(name)
        return _metric(value, st, note, kind)

    def derived(name, num, den, kind):
        st, note = status_for(name)
        value = ratio(num, den)
        if value is None and st != UNRELIABLE:
            st, note = UNDEFINED, "нулевой или неизвестный знаменатель"
        return _metric(value, st, note, kind)

    paying = raw["paying_subscriptions"]
    paying_metric = plain("paying_subscriptions", paying)
    if paying is None and paying_metric["status"] != UNRELIABLE:
        paying_metric = _metric(None, UNDEFINED, "число платящих подписок не загружено")
    if weekly_invalid and len(days) > 1:
        paying_metric = _metric(paying, UNRELIABLE, "проверка weekly_distinct не пройдена")

    result = {
        "revenue": plain("revenue", raw["revenue"], "money"),
        "success_payments": plain("success_payments", raw["success_payments"]),
        "avg_success_payment": derived("avg_success_payment", raw["revenue"], raw["success_payments"], "money"),
        "paying_subscriptions": paying_metric,
        "payments_per_paying_subscription": derived(
            "payments_per_paying_subscription", raw["success_payments"], paying, "ratio"),
        "failed_share": derived("failed_share", raw["failed_payments"], raw["all_payments"], "ratio"),
        "refunded_payments": plain("refunded_payments", raw["refunded_payments"]),
        "refunded_amount": plain("refunded_amount", raw["refunded_amount"], "money"),
        "ended_subscriptions": plain("ended_subscriptions", raw["ended_subscriptions"]),
    }
    if weekly_invalid and len(days) > 1:
        result["payments_per_paying_subscription"] = _metric(None, UNRELIABLE, "проверка weekly_distinct не пройдена")
    ended_status = result["ended_subscriptions"]["status"]
    result["ended_by_channel"] = {
        "value": raw["ended_by_channel"] if ended_status in (OK, WARNING) else None,
        "observed": raw["ended_by_channel"], "status": ended_status,
        "note": "канал — текущий срез clients.acquisition_channel; история канала не подтверждена"}
    return result
