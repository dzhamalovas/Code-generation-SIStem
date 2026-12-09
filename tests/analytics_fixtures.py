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

CHANNELS = {"organic": 0.35, "partner_telecom": 0.25, "ads": 0.25, "referral": 0.1, None: 0.05}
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
    }
    if day in MASS_CANCEL:
        spec["ended_total"] = MASS_CANCEL[day]
        spec["mass_cancel"] = True
    spec.update((overrides or {}).get(day, {}))
    return spec


def _day_rows(day: date, spec: dict):
    if spec["missing"]:
        return [], [], 0, 0
    total = spec["total"]
    profile = PROFILE
    if spec["partial"]:
        # Половина дня: объём падает к концу суток, как 30 августа (241 → 6 в час).
        weights = [max(0.01, 1 - h / 23) ** 3 for h in range(24)]
        profile = [w / sum(weights) for w in weights]
        total = round(total * 0.46)
    failed = round(total * spec["failed_rate"])
    refunded = round(total * spec["refunded_rate"])
    success = total - failed - refunded
    avg = Decimal(str(round(spec["avg"], 2)))
    status_rows = [
        ("success", success, (avg * success).quantize(Decimal("0.01")), spec["bad_amounts"]),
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


def _ended_rows(day: date, spec: dict):
    rows = []
    if spec.get("mass_cancel"):
        partner = round(spec["ended_total"] * 0.97)
        rest = spec["ended_total"] - partner
        rows.append({"day": day, "channel": "partner_telecom", "subscriptions": partner})
        rows.append({"day": day, "channel": "без канала", "subscriptions": rest})
        return rows
    for channel, share in CHANNELS.items():
        rows.append({"day": day, "channel": channel or "без канала",
                     "subscriptions": round(spec["ended_total"] * share)})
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
            "paying_subscriptions_weekly": [],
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
        if not payments:
            continue
        paying = round(success * 0.999)
        weekly["previous" if i < 7 else "current"] += paying
        unique = total - spec["duplicate_ids"]
        snap["payments_daily_keys"].append({"day": day, "payment_count": total, "unique_payment_ids": unique,
                                            "paying_subscriptions": paying})
        snap["payment_links"].append({"day": day, "joined_rows": total, "unique_payment_ids": unique,
                                      "missing_subscription": 0, "missing_owner": 0})
        snap["possible_duplicates"].append({"day": day, "possible_duplicates": spec["duplicates"]})
        if spec["sources"]:
            snap["source_counts"].append({"source": "transactions", "day": day, "count": 40_000})
            snap["source_counts"].append({"source": "service_usage", "day": day, "count": 90_000})
    snap["paying_subscriptions_weekly"] = [
        {"period": k, "paying_subscriptions": round(v * 0.995)} for k, v in weekly.items() if v]
    if baseline:
        snap["baseline_days"] = base_days
        snap["baseline_payments_daily"], snap["baseline_payments_hourly"] = [], []
        snap["baseline_ended_subscriptions"] = []
        for day in base_days:
            spec = day_spec(day, overrides)
            payments, hourly, _, _ = _day_rows(day, spec)
            snap["baseline_payments_daily"] += payments
            snap["baseline_payments_hourly"] += hourly
            snap["baseline_ended_subscriptions"] += _ended_rows(day, spec)
    # Как после save_snapshot/read_snapshot: даты и деньги — строки.
    return json.loads(json.dumps(snap, default=_json_default, ensure_ascii=False))
