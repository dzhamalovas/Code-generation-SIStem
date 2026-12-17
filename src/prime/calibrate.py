"""Проверка порогов на истории: сколько тревог выдала бы система.

Последовательно анализирует даты отчётов и считает срабатывания и новые
уведомления по каждому правилу. Состояние инцидентов ведётся в памяти,
рабочие таблицы аналитики не меняются.

    # Один проход по базе за всю историю (кэш в data/history.json), затем расчёт в памяти:
    python -m prime.calibrate --start 2025-02-17 --end 2026-08-31
    # Сверить нарезку истории с настоящим срезом загрузчика за дату:
    python -m prime.calibrate --verify-date 2026-08-24
    # По уже сохранённым срезам загрузчика вместо истории:
    python -m prime.calibrate --start 2026-08-01 --end 2026-08-31 --source snapshots

Если уведомлений заметно больше, чем известных событий, порог шумит.
"""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import date, timedelta
import json
import logging
from pathlib import Path
import sqlite3
import sys

from prime import incidents
from prime.analysis import analyze
from prime.storage import read_snapshot
from prime.thresholds import AnalyticsConfig

COMPARED_KEYS = ("days", "baseline_days", "payments_daily", "payments_hourly", "payments_daily_keys",
                 "payment_links", "possible_duplicates", "ended_subscriptions", "source_counts",
                 "paying_subscriptions_weekly", "baseline_payments_daily", "baseline_payments_hourly",
                 "baseline_ended_subscriptions", "payment_amounts", "ended_keys", "tariff_overlaps",
                 "baseline_source_counts", "baseline_payment_amounts", "baseline_ended_keys", "payment_key_conflicts")


def _canonical(rows):
    if not isinstance(rows, list):
        return rows
    return sorted(json.dumps(r, sort_keys=True, ensure_ascii=False) for r in rows)


def verify(history: dict, snapshot: dict) -> dict[str, bool]:
    """Совпадает ли нарезка истории с настоящим срезом загрузчика по каждому полю."""
    from prime.history import snapshot_from_history

    built = snapshot_from_history(history, date.fromisoformat(snapshot["report_date"]))
    return {key: _canonical(built.get(key)) == _canonical(snapshot.get(key)) for key in COMPARED_KEYS}


def get_history(path, start: date, end: date, refresh: bool = False) -> dict:
    from prime.data import HISTORY_START
    from prime.history import collect_history, load_history, save_history

    first = max(HISTORY_START, start - timedelta(days=42))
    last = end - timedelta(days=1)
    cached = None if refresh else load_history(path)
    if (cached and "payment_key_conflicts" in cached
            and cached["first_day"] <= first.isoformat() and cached["last_day"] >= last.isoformat()):
        return cached
    history = collect_history(first, last)
    save_history(path, history)
    return history


def calibrate(start: date, end: date, snapshots, cfg: AnalyticsConfig | None = None) -> dict:
    """snapshots(day) -> срез или None."""
    memory = sqlite3.connect(":memory:")
    triggered, notified, skipped = Counter(), Counter(), Counter()
    notifications, missing, data_days = [], [], []
    day = start
    while day <= end:
        snapshot = snapshots(day)
        if snapshot is None:
            missing.append(day.isoformat())
            day += timedelta(days=1)
            continue
        result, evaluations = analyze(snapshot, cfg, memory)
        with memory:
            incidents.store(memory, day, evaluations)
        if not result["target_day_reliable"]:
            data_days.append(result["target_day"])
        for a in result["anomalies"]:
            rule = a["rule"] if a["kind"] == "business" else "data_quality"
            triggered[rule] += a["triggered"]
            skipped[rule] += not a["evaluable"]
            if a["notify"]:
                notified[rule] += 1
                notifications.append({"report_date": day.isoformat(), "incident_id": a["incident_id"],
                                      "message": a["message"]})
        day += timedelta(days=1)
    memory.close()
    return {"start": start.isoformat(), "end": end.isoformat(), "triggered": dict(triggered),
            "notified": dict(notified), "not_evaluable": dict(skipped), "notifications": notifications,
            "unreliable_target_days": data_days, "missing_snapshots": missing}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Сколько тревог выдали бы правила на истории")
    parser.add_argument("--start", type=date.fromisoformat)
    parser.add_argument("--end", type=date.fromisoformat)
    parser.add_argument("--source", choices=("history", "snapshots"), default="history")
    parser.add_argument("--storage", default="data/prime.sqlite3", help="SQLite со срезами загрузчика")
    parser.add_argument("--history", default="data/history.json", help="Кэш агрегатов за всю историю")
    parser.add_argument("--refresh", action="store_true", help="Перечитать историю из базы")
    parser.add_argument("--verify-date", type=date.fromisoformat, action="append", default=[],
                        help="Сверить нарезку истории с сохранённым срезом за дату (можно несколько раз)")
    parser.add_argument("--json", default=None)
    args = parser.parse_args(argv)
    # Консоль Windows (cp1251) не знает символ ₽: не падаем, а заменяем его.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    Path("logs").mkdir(exist_ok=True)
    logging.basicConfig(filename="logs/analysis.log", level=logging.INFO, encoding="utf-8",
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    from dotenv import find_dotenv, load_dotenv

    load_dotenv(find_dotenv(usecwd=True))

    if args.verify_date:
        history = get_history(args.history, min(args.verify_date), max(args.verify_date), args.refresh)
        ok = True
        for day in args.verify_date:
            snapshot = read_snapshot(args.storage, day)
            if snapshot is None:
                print(f"{day}: среза загрузчика нет, сначала python -m prime.load_data --date {day}")
                ok = False
                continue
            diff = [k for k, same in verify(history, snapshot).items() if not same]
            print(f"{day}: " + ("нарезка совпадает со срезом загрузчика" if not diff
                                else "расхождения в " + ", ".join(diff)))
            ok = ok and not diff
        parser.exit(0 if ok else 1)

    if not args.start or not args.end:
        parser.error("нужны --start и --end")
    if args.source == "history":
        from prime.history import snapshot_from_history

        history = get_history(args.history, args.start, args.end, args.refresh)
        report = calibrate(args.start, args.end, lambda d: snapshot_from_history(history, d))
    else:
        report = calibrate(args.start, args.end, lambda d: read_snapshot(args.storage, d))
    logging.getLogger(__name__).info("Калибровка %s — %s: срабатывания %s, уведомления %s",
                                     report["start"], report["end"], report["triggered"], report["notified"])
    if args.json:
        Path(args.json).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Период {report['start']} — {report['end']}; срезов нет: {len(report['missing_snapshots'])}")
    print("Недостоверные анализируемые дни:", ", ".join(report["unreliable_target_days"]) or "нет")
    print("Срабатываний по правилам:", report["triggered"])
    print("Новых уведомлений:", report["notified"])
    for n in report["notifications"]:
        print(f"  {n['report_date']} {n['incident_id']}: {n['message']}")


if __name__ == "__main__":
    main()
