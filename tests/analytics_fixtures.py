"""Синтетическая история ПРАЙМ в формате среза загрузчика.

Это не реальные данные: объёмы подобраны по наблюдениям из ДАННЫЕ-И-МЕТРИКИ.md
(≈6 300 платежей в день, средний платёж ≈275 ₽ до марта и ≈325 ₽ после,
≈250 завершений в день) с шумом и недельным циклом. Сценарии проверочных дат
воспроизводят описания из приложения к заданию, а не значения базы.
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
import json
import random

from prime.storage import _json_default

CHANNELS = {"organic": 0.35, "partner_telecom": 0.25, "performance": 0.25, "referral": 0.1, None: 0.05}
PRICE_CHANGE = date(2026, 3, 1)
MISSING = {date(2026, 4, 14), date(2026, 4, 15)}
MASS_CANCEL = {date(2026, 8, 22): 13_967, date(2026, 8, 23): 14_215}
PARTIAL = date(2026, 8, 30)
# Почасовой профиль обычного дня UTC (сумма = 1).
_PROFILE = [3, 2.5, 2.5, 3, 3.5, 4, 4.5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 4.5, 4, 4, 3.5, 3, 3]
PROFILE = [p / sum(_PROFILE) for p in _PROFILE]


def day_spec(day: date, overrides: dict | None = None) -> dict:
    rng = random.Random(day.toordinal())
    spec = {
        "missing": day in MISSING,
        "partial": day == PARTIAL,
        "total": round(6300 * (0.97 if day.weekday() >= 5 else 1.0) * (1 + rng.gauss(0, 0.015))),
        "failed_rate": 0.035 + rng.gauss(0, 0.002),
        "refunded_rate": 0.006,
        "avg": (325 if day >= PRICE_CHANGE else 275) * (1 + rng.gauss(0, 0.004)),
        "ended_total": max(150, round(250 + rng.gauss(0, 15))),
        "duplicates": rng.randint(2, 7),
        "sources": day not in MISSING and day != PARTIAL,
        "bad_amounts": 0,
        "duplicate_ids": 0,
        "unknown_status": None,
        # Сценарии «махинаций» с данными (по умолчанию — обычный день).
        "volume_multiplier": 1.0,     # повторная загрузка дня с новыми ID и временем
        "gap_hours": (),              # часы UTC без платежей посреди суток
        "outliers": 0,                # платежи дороже самого дорогого тарифа
        "outlier_amount": 2750,       # сумма одного такого платежа («лишний ноль»)
        "non_tariff_share": 0.003,    # доля сумм не по справочнику цен
        "ended_dupes": 0,             # подписки, размноженные соединением с clients
        "ended_reversed": 1,          # подписки, завершённые раньше начала
        "tx_ratio": 1.0,              # объём транзакций относительно обычного
        "tx_invalid_share": 0.003,    # покупки с суммой < 0
        "channel_name": None,         # переименовать канал partner_telecom (сбой справочника)
    }
    if day in MASS_CANCEL:
        spec["ended_total"] = MASS_CANCEL[day]
        spec["mass_cancel"] = True
    spec.update((overrides or {}).get(day, {}))
    return spec


def _day_rows(day: date, spec: dict):
    if spec["missing"]:
        return [], [], 0, 0
    total = round(spec["total"] * spec["volume_multiplier"])
    profile = PROFILE
    if spec["partial"]:
        # Половина дня: объём падает к концу суток, как 30 августа (241 → 6 в час).
        weights = [max(0.01, 1 - h / 23) ** 3 for h in range(24)]
        profile = [w / sum(weights) for w in weights]
        total = round(total * 0.46)
    if spec["gap_hours"]:
        # Выгрузка прервалась посреди суток: в этих часах платежей нет.
        total = round(total * (1 - sum(profile[h] for h in spec["gap_hours"])))
        profile = [0 if h in spec["gap_hours"] else w for h, w in enumerate(profile)]
        profile = [w / sum(profile) for w in profile]
    failed = round(total * spec["failed_rate"])
    refunded = round(total * spec["refunded_rate"])
    success = total - failed - refunded
    avg = Decimal(str(round(spec["avg"], 2)))
    extra = Decimal(str(spec["outlier_amount"])) - avg  # выброс заменяет обычный платёж
    status_rows = [
        ("success", success, (avg * success + extra * spec["outliers"]).quantize(Decimal("0.01")),
         spec["bad_amounts"]),
        ("failed", failed, (avg * failed).quantize(Decimal("0.01")), 0),
        ("refunded", refunded, (avg * refunded).quantize(Decimal("0.01")), 0),
    ]
    if spec["unknown_status"]:
        status_rows.append((spec["unknown_status"], 10, avg * 10, 0))
    payments = [{"day": day, "status": s, "payment_count": n, "unique_ids": n - (spec["duplicate_ids"] if s == "success" else 0),
                 "amount": a, "invalid_amounts": bad} for s, n, a, bad in status_rows]
    counts = [round(total * p) for p in profile]
    counts[11] += total - sum(counts)
    hourly = [{"day": day, "hour": h, "payment_count": c} for h, c in enumerate(counts)]
    return payments, hourly, success, sum(r["payment_count"] for r in payments)


def _amount_row(day: date, spec: dict, success: int, payments: list) -> dict:
    return {"day": day, "checked_payments": success,
            "non_tariff_amounts": round(success * spec["non_tariff_share"]) + spec["outliers"],
            "above_max_fee": spec["outliers"],
            "above_max_fee_amount": Decimal(str(spec["outlier_amount"])) * spec["outliers"],
            "max_amount": Decimal(str(spec["outlier_amount"])) if spec["outliers"] else Decimal("449.00"),
            "max_fee": Decimal("449.00")}


def _ended_keys(day: date, spec: dict) -> dict:
    total = sum(r["subscriptions"] for r in _ended_rows(day, spec))
    return {"day": day, "joined_rows": total, "unique_subscriptions": total - spec["ended_dupes"],
            "reversed": spec["ended_reversed"]}


def _source_rows(day: date, spec: dict) -> list[dict]:
    if not spec["sources"]:
        return []
    tx = round(40_000 * spec["tx_ratio"])
    return [{"source": "transactions", "day": day, "count": tx, "invalid": round(tx * spec["tx_invalid_share"])},
            {"source": "service_usage", "day": day, "count": 90_000, "invalid": 360}]


def _ended_rows(day: date, spec: dict):
    rows = []
    if spec.get("mass_cancel"):
        partner = round(spec["ended_total"] * 0.97)
        rest = spec["ended_total"] - partner
        rows.append({"day": day, "channel": "partner_telecom", "subscriptions": partner})
        rows.append({"day": day, "channel": "без канала", "subscriptions": rest})
        return rows
    for channel, share in CHANNELS.items():
        name = spec["channel_name"] if channel == "partner_telecom" and spec["channel_name"] else channel
        rows.append({"day": day, "channel": name or "без канала",
                     "subscriptions": round(spec["ended_total"] * share)})
    rows[0]["subscriptions"] += spec["ended_dupes"]  # размножение добавляет строки
    return rows


def make_snapshot(report_date: date, overrides: dict | None = None, baseline: bool = True) -> dict:
    """Срез за дату отчёта в том же виде, в каком его возвращает read_snapshot."""
    start = report_date - timedelta(days=14)
    window = [start + timedelta(days=i) for i in range(14)]
    base_start = max(date(2025, 1, 6), start - timedelta(days=28))
    base_days = [base_start + timedelta(days=i) for i in range((start - base_start).days)]
    snap = {"report_date": report_date, "start_date": start, "end_date": report_date, "timezone": "UTC",
            "days": window, "payments_daily": [], "payments_hourly": [], "payments_daily_keys": [],
            "payment_links": [], "possible_duplicates": [], "ended_subscriptions": [], "source_counts": [],
            "paying_subscriptions_weekly": [], "payment_amounts": [], "ended_keys": [],
            "tariff_overlaps": [{"overlapping_pairs": 2}],
            "external": {"status": "ok", "source": "CBR", "rub_per_usd": Decimal("90.1")},
            "weather": {"status": "ok"}, "calendar": {"status": "ok"},
            "assumptions": {"version": 1}}
    weekly = {"previous": 0, "current": 0}
    for i, day in enumerate(window):
        spec = day_spec(day, overrides)
        payments, hourly, success, total = _day_rows(day, spec)
        snap["payments_daily"] += payments
        snap["payments_hourly"] += hourly
        snap["ended_subscriptions"] += _ended_rows(day, spec)
        snap["ended_keys"].append(_ended_keys(day, spec))
        if not payments:
            continue
        snap["payment_amounts"].append(_amount_row(day, spec, success, payments))
        paying = round(success * 0.999)
        weekly["previous" if i < 7 else "current"] += paying
        unique = total - spec["duplicate_ids"]
        snap["payments_daily_keys"].append({"day": day, "payment_count": total, "unique_payment_ids": unique,
                                            "paying_subscriptions": paying})
        snap["payment_links"].append({"day": day, "joined_rows": total, "unique_payment_ids": unique,
                                      "missing_subscription": 0, "missing_owner": 0})
        snap["possible_duplicates"].append({"day": day, "possible_duplicates": spec["duplicates"],
                                            "duplicate_amount": Decimal(spec["duplicates"]) * Decimal(str(round(spec["avg"], 2)))})
        snap["source_counts"] += _source_rows(day, spec)
    snap["paying_subscriptions_weekly"] = [
        {"period": k, "paying_subscriptions": round(v * 0.995)} for k, v in weekly.items() if v]
    if baseline:
        snap["baseline_days"] = base_days
        snap["baseline_payments_daily"], snap["baseline_payments_hourly"] = [], []
        snap["baseline_ended_subscriptions"] = []
        snap["baseline_source_counts"], snap["baseline_payment_amounts"], snap["baseline_ended_keys"] = [], [], []
        for day in base_days:
            spec = day_spec(day, overrides)
            payments, hourly, success, _ = _day_rows(day, spec)
            snap["baseline_payments_daily"] += payments
            snap["baseline_payments_hourly"] += hourly
            snap["baseline_ended_subscriptions"] += _ended_rows(day, spec)
            snap["baseline_ended_keys"].append(_ended_keys(day, spec))
            snap["baseline_source_counts"] += _source_rows(day, spec)
            if payments:
                snap["baseline_payment_amounts"].append(_amount_row(day, spec, success, payments))
    # Как после save_snapshot/read_snapshot: даты и деньги — строки.
    return json.loads(json.dumps(snap, default=_json_default, ensure_ascii=False))


def make_grocery_snapshot():
    from prime.market_context import comparison_window

    window = comparison_window(date(2026, 3, 2))
    rows, source_counts = [], []
    for period, spend, buyers, own in [('previous', '300', 2, '100'), ('current', '150', 1, '60')]:
        rows.append(dict(period=period, day=None, weekly=1, source_rows=10, bad_keys=0,
                         success_rows=2, excluded_amounts=0, buyers=buyers, spend=spend, own_spend=own))
        start = date.fromisoformat(window[period][0])
        source_counts.extend(dict(period=period, day=(start + timedelta(days=i)).isoformat(), count=1000)
                             for i in range(-28, 7))
        rows.extend(dict(period=period, day=(start + timedelta(days=i)).isoformat(),
                         weekly=0, source_rows=1) for i in range(7))
    return {'grocery_context': {'status': 'ok', 'periods': window, 'rows': rows,
                               'source_counts': source_counts},
            'sber_grocery': {'status': 'retrospective', 'category': 'Продовольственные магазины',
                             'week_end': '2026-03-01', 'observed_at': '2026-12-17T12:00:00+00:00',
                             'change_yoy_percent': '2.87801229', 'refresh_status': 'unavailable'}}
