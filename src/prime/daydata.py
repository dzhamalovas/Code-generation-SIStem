"""Приведение среза загрузчика к дневным записям для аналитики.

Срез хранится в JSON: даты — строки ISO, деньги — строки. Здесь всё
приводится к `date`, `Decimal` и `int`. Дни без строк в источнике остаются
в календаре с пустыми значениями: отсутствие строки не превращается в ноль.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal

KNOWN_STATUSES = ("success", "failed", "refunded")
NO_CHANNEL = "без канала"


def as_date(value) -> date:
    return value if isinstance(value, date) else date.fromisoformat(str(value)[:10])


def as_decimal(value) -> Decimal:
    if value is None:
        return Decimal(0)
    return value if isinstance(value, Decimal) else Decimal(str(value))


def as_int(value) -> int:
    return 0 if value is None else int(value)


@dataclass
class StatusRow:
    count: int = 0
    unique_ids: int = 0
    amount: Decimal = Decimal(0)
    invalid_amounts: int = 0


@dataclass
class Day:
    """Все известные агрегаты одного дня UTC."""

    day: date
    in_window: bool
    statuses: dict[str, StatusRow] = field(default_factory=dict)
    hourly: dict[int, int] = field(default_factory=dict)
    ended_by_channel: dict[str, int] = field(default_factory=dict)
    # Ниже — поля, которые загрузчик даёт только для 14 дней отчёта.
    key_count: int | None = None
    key_unique: int | None = None
    key_conflicts: int | None = None
    paying_subscriptions: int | None = None
    joined_rows: int | None = None
    link_unique: int | None = None
    missing_subscription: int | None = None
    missing_owner: int | None = None
    possible_duplicates: int | None = None
    duplicate_amount: Decimal | None = None
    sources: dict[str, int] = field(default_factory=dict)
    # Число строк источника, нарушающих инвариант (сумма < 0, сессия наоборот).
    source_invalid: dict[str, int] = field(default_factory=dict)
    # Правдоподобие сумм успешных платежей относительно справочника цен.
    amounts_checked: int | None = None
    non_tariff_amounts: int | None = None
    above_max_fee: int | None = None
    above_max_fee_amount: Decimal | None = None
    max_amount: Decimal | None = None
    max_fee: Decimal | None = None
    # Контроль завершений подписок.
    ended_joined: int | None = None
    ended_unique: int | None = None
    ended_reversed: int | None = None

    @property
    def payment_count(self) -> int:
        return sum(row.count for row in self.statuses.values())

    @property
    def has_payments(self) -> bool:
        return self.payment_count > 0

    def status(self, name: str) -> StatusRow:
        return self.statuses.get(name, StatusRow())

    @property
    def ended_total(self) -> int:
        return sum(self.ended_by_channel.values())


@dataclass
class Window:
    report_date: date
    target_day: date
    window_days: list[date]
    baseline_days: list[date]
    days: dict[date, Day]
    weekly_paying: dict[str, int | None]
    has_baseline: bool
    tariff_overlaps: int | None = None

    @property
    def current_week(self) -> list[date]:
        return self.window_days[-7:]

    @property
    def previous_week(self) -> list[date]:
        return self.window_days[:7]

    @property
    def all_days(self) -> list[date]:
        return self.baseline_days + self.window_days


def _fill_payments(days: dict[date, Day], rows, hourly_rows, ended_rows) -> None:
    for row in rows or []:
        day = days.get(as_date(row["day"]))
        if day is None:
            continue
        amount = as_decimal(row.get("amount"))
        invalid = as_int(row.get("invalid_amounts"))
        if not amount.is_finite():
            # Старый/повреждённый срез: сумма неизвестна. Признак запрещает
            # публикацию value и использование такого дня в базе правил.
            amount, invalid = Decimal(0), max(1, invalid)
        day.statuses[str(row["status"])] = StatusRow(
            count=as_int(row.get("payment_count")),
            unique_ids=as_int(row.get("unique_ids", row.get("payment_count"))),
            amount=amount,
            invalid_amounts=invalid,
        )
    for row in hourly_rows or []:
        day = days.get(as_date(row["day"]))
        if day is not None:
            day.hourly[int(row["hour"])] = as_int(row["payment_count"])
    for row in ended_rows or []:
        day = days.get(as_date(row["day"]))
        if day is not None:
            channel = row.get("channel") or NO_CHANNEL
            day.ended_by_channel[channel] = day.ended_by_channel.get(channel, 0) + as_int(row["subscriptions"])


def build_window(snapshot: dict) -> Window:
    """Построить календарь дней из среза; пропущенные даты остаются пустыми."""
    report_date = as_date(snapshot["report_date"])
    window_days = [as_date(d) for d in snapshot["days"]]
    if len(window_days) != 14 or window_days[-1] != report_date - timedelta(days=1):
        raise ValueError("Срез должен содержать 14 полных дней до даты отчёта")
    baseline_days = [as_date(d) for d in snapshot.get("baseline_days", [])]
    days = {d: Day(d, in_window=False) for d in baseline_days}
    days.update({d: Day(d, in_window=True) for d in window_days})

    _fill_payments(days, snapshot.get("payments_daily"), snapshot.get("payments_hourly"),
                   snapshot.get("ended_subscriptions"))
    _fill_payments(days, snapshot.get("baseline_payments_daily"), snapshot.get("baseline_payments_hourly"),
                   snapshot.get("baseline_ended_subscriptions"))

    def diagnostic_money(day, value):
        amount = as_decimal(value)
        if not amount.is_finite():
            day.statuses.setdefault("success", StatusRow()).invalid_amounts += 1
            return Decimal(0)
        return amount

    if "payment_key_conflicts" in snapshot:
        for day in days.values():
            day.key_conflicts = 0
        for row in snapshot["payment_key_conflicts"]:
            day = days.get(as_date(row["day"]))
            if day is not None and as_date(row["other_day"]) in days:
                day.key_conflicts += as_int(row["conflicting_pairs"])

    for row in snapshot.get("payments_daily_keys") or []:
        day = days.get(as_date(row["day"]))
        if day is not None:
            day.key_count = as_int(row["payment_count"])
            day.key_unique = as_int(row["unique_payment_ids"])
            day.paying_subscriptions = as_int(row["paying_subscriptions"])
    for row in snapshot.get("payment_links") or []:
        day = days.get(as_date(row["day"]))
        if day is not None:
            day.joined_rows = as_int(row["joined_rows"])
            day.link_unique = as_int(row["unique_payment_ids"])
            day.missing_subscription = as_int(row["missing_subscription"])
            day.missing_owner = as_int(row["missing_owner"])
    for row in snapshot.get("possible_duplicates") or []:
        day = days.get(as_date(row["day"]))
        if day is not None:
            day.possible_duplicates = as_int(row["possible_duplicates"])
            if "duplicate_amount" in row:
                day.duplicate_amount = diagnostic_money(day, row["duplicate_amount"])
    for row in (snapshot.get("source_counts") or []) + (snapshot.get("baseline_source_counts") or []):
        day = days.get(as_date(row["day"]))
        if day is not None:
            day.sources[str(row["source"])] = as_int(row["count"])
            if "invalid" in row:
                day.source_invalid[str(row["source"])] = as_int(row["invalid"])
    for row in (snapshot.get("payment_amounts") or []) + (snapshot.get("baseline_payment_amounts") or []):
        day = days.get(as_date(row["day"]))
        if day is not None:
            day.amounts_checked = as_int(row["checked_payments"])
            day.non_tariff_amounts = as_int(row["non_tariff_amounts"])
            day.above_max_fee = as_int(row["above_max_fee"])
            day.above_max_fee_amount = diagnostic_money(day, row.get("above_max_fee_amount"))
            day.max_amount = None if row.get("max_amount") is None else diagnostic_money(day, row["max_amount"])
            day.max_fee = None if row.get("max_fee") is None else diagnostic_money(day, row["max_fee"])
    for row in (snapshot.get("ended_keys") or []) + (snapshot.get("baseline_ended_keys") or []):
        day = days.get(as_date(row["day"]))
        if day is not None:
            day.ended_joined = as_int(row["joined_rows"])
            day.ended_unique = as_int(row["unique_subscriptions"])
            day.ended_reversed = as_int(row["reversed"])
    overlaps = snapshot.get("tariff_overlaps")
    tariff_overlaps = as_int(overlaps[0]["overlapping_pairs"]) if overlaps else None

    weekly = {"previous": None, "current": None}
    for row in snapshot.get("paying_subscriptions_weekly") or []:
        weekly[str(row["period"])] = as_int(row["paying_subscriptions"])
    # Отсутствие строки недели оставляем None: это не «0 платящих подписок».

    return Window(report_date=report_date, target_day=window_days[-1], window_days=window_days,
                  baseline_days=baseline_days, days=days, weekly_paying=weekly,
                  has_baseline="baseline_days" in snapshot, tariff_overlaps=tariff_overlaps)
