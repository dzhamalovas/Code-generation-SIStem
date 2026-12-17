"""Дневные агрегаты за всю историю одним проходом — для калибровки порогов.

Чтобы проверить правила на всей истории, не нужно загружать ~590 срезов
(каждый — 14 + 28 дней агрегатов, итого ~25 000 дней, прочитанных из общей базы
по многу раз). Здесь те же агрегаты, что у загрузчика (`prime.data`),
считаются один раз за весь период, а срез за любую дату отчёта нарезается из
них в памяти (`snapshot_from_history`). Совпадение нарезки с настоящим срезом
загрузчика проверяется командой `python -m prime.calibrate --verify-date`.

Вся история читается в одном снимке базы (REPEATABLE READ). Внешние источники
не запрашиваются: для правил аномалий они не используются.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
import json
import logging
from pathlib import Path

from sqlalchemy import text

from prime.config import get_engine
from prime.data import (BASELINE_DAYS, HISTORY_END, HISTORY_START, _schema, ended_keys_sql,
                        payment_amounts_sql, payment_key_conflicts_sql, payments_daily_sql,
                        possible_duplicates_sql, source_counts_sql,
                        tariff_overlaps_sql)
from prime.storage import _json_default

logger = logging.getLogger(__name__)


def _queries(s: str) -> dict[str, str]:
    return {
        "payments_daily": payments_daily_sql(s, "start", "end"),
        "payment_key_conflicts": payment_key_conflicts_sql(s, "start", "end"),
        "payments_hourly": f"""
            SELECT (paid_at AT TIME ZONE 'UTC')::date AS day,
                   EXTRACT(HOUR FROM paid_at AT TIME ZONE 'UTC')::int AS hour,
                   COUNT(*) AS payment_count
            FROM {s}.payments WHERE paid_at >= :start AND paid_at < :end
            GROUP BY 1, 2 ORDER BY 1, 2
        """,
        "payments_daily_keys": f"""
            SELECT (paid_at AT TIME ZONE 'UTC')::date AS day, COUNT(*) AS payment_count,
                   COUNT(DISTINCT payment_id) AS unique_payment_ids,
                   COUNT(DISTINCT subscription_id) FILTER (WHERE status = 'success') AS paying_subscriptions
            FROM {s}.payments WHERE paid_at >= :start AND paid_at < :end
            GROUP BY 1 ORDER BY 1
        """,
        "payment_links": f"""
            SELECT (p.paid_at AT TIME ZONE 'UTC')::date AS day,
                   COUNT(*) AS joined_rows, COUNT(DISTINCT p.payment_id) AS unique_payment_ids,
                   COUNT(*) FILTER (WHERE s.subscription_id IS NULL) AS missing_subscription,
                   COUNT(*) FILTER (WHERE s.subscription_id IS NOT NULL AND c.client_id IS NULL) AS missing_owner
            FROM {s}.payments p
            LEFT JOIN {s}.subscriptions s ON s.subscription_id = p.subscription_id
            LEFT JOIN {s}.clients c ON c.client_id = s.owner_client_id
            WHERE p.paid_at >= :start AND p.paid_at < :end GROUP BY 1 ORDER BY 1
        """,
        "possible_duplicates": possible_duplicates_sql(s),
        "ended_subscriptions": f"""
            SELECT (s.ended_at AT TIME ZONE 'UTC')::date AS day,
                   COALESCE(NULLIF(LOWER(BTRIM(c.acquisition_channel)), ''), 'без канала') AS channel,
                   COUNT(*) AS subscriptions
            FROM {s}.subscriptions s LEFT JOIN {s}.clients c ON c.client_id = s.owner_client_id
            WHERE s.ended_at >= :start AND s.ended_at < :end
            GROUP BY 1, 2 ORDER BY 1, 2
        """,
        "source_counts": source_counts_sql(s, "start", "end"),
        "payment_amounts": payment_amounts_sql(s, "start", "end"),
        "ended_keys": ended_keys_sql(s, "start", "end"),
        "tariff_overlaps": tariff_overlaps_sql(s),
        # Уникальные платящие подписки за 7 дней, заканчивающихся днём week_end
        # включительно: и предыдущая, и текущая неделя любого отчёта — такое окно.
        "paying_weekly_rolling": f"""
            WITH paid AS (
                SELECT DISTINCT (paid_at AT TIME ZONE 'UTC')::date AS day, subscription_id
                FROM {s}.payments WHERE status = 'success' AND paid_at >= :start AND paid_at < :end
            ), ends AS (
                SELECT generate_series(CAST(:first_end AS date), CAST(:last_end AS date),
                                       INTERVAL '1 day')::date AS week_end
            )
            SELECT e.week_end, COUNT(DISTINCT p.subscription_id) AS paying_subscriptions
            FROM ends e JOIN paid p ON p.day BETWEEN e.week_end - 6 AND e.week_end
            GROUP BY 1 ORDER BY 1
        """,
    }


def collect_history(first_day: date = HISTORY_START, last_day: date = HISTORY_END, engine=None,
                    schema: str = "prime") -> dict:
    """Агрегаты за дни [first_day, last_day] включительно, UTC."""
    if first_day > last_day:
        raise ValueError("Пустой период истории")
    start = datetime.combine(first_day, time.min, tzinfo=timezone.utc)
    end = datetime.combine(last_day + timedelta(days=1), time.min, tzinfo=timezone.utc)
    params = {"start": start, "end": end, "lookback": start - timedelta(minutes=20),
              "first_end": first_day + timedelta(days=6), "last_end": last_day}
    own_engine = engine is None
    engine = engine or get_engine()
    try:
        with engine.connect() as connection:
            connection = connection.execution_options(isolation_level="REPEATABLE READ")
            result = {name: [dict(row) for row in connection.execute(text(sql), params).mappings()]
                      for name, sql in _queries(_schema(schema)).items()}
    except Exception as exc:
        logger.error("Не удалось загрузить историю %s — %s: %s", first_day, last_day, type(exc).__name__)
        raise RuntimeError(f"Не удалось загрузить историю из базы ({type(exc).__name__})") from None
    finally:
        if own_engine:
            engine.dispose()
    result.update(first_day=first_day, last_day=last_day)
    logger.info("История %s — %s загружена; строки: %s", first_day, last_day,
                {k: len(v) for k, v in result.items() if isinstance(v, list)})
    return json.loads(json.dumps(result, default=_json_default, ensure_ascii=False))


def save_history(path, history: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(history, default=_json_default, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def load_history(path) -> dict | None:
    path = Path(path)
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None


def snapshot_from_history(history: dict, report_date: date) -> dict:
    """Срез за дату отчёта в формате `read_snapshot`, нарезанный из истории."""
    start_day = report_date - timedelta(days=14)
    first, last = date.fromisoformat(history["first_day"]), date.fromisoformat(history["last_day"])
    if start_day < first or report_date - timedelta(days=1) > last:
        raise ValueError(f"История {first} — {last} не покрывает отчёт за {report_date}")
    window = [start_day + timedelta(days=i) for i in range(14)]
    baseline_day = max(HISTORY_START, first, start_day - timedelta(days=BASELINE_DAYS))
    baseline = [baseline_day + timedelta(days=i) for i in range((start_day - baseline_day).days)]
    win = {d.isoformat() for d in window}
    base = {d.isoformat() for d in baseline}

    def pick(name, days):
        # Копии: срез не меняет историю. Кэш старой версии без поля — пустой список
        # (проверка тогда пропускается); перечитать: python -m prime.calibrate --refresh.
        return [dict(r) for r in history.get(name, []) if r["day"] in days]

    weekly = {r["week_end"]: r["paying_subscriptions"] for r in history["paying_weekly_rolling"]}
    periods = []
    for period, end in (("previous", start_day + timedelta(days=6)), ("current", report_date - timedelta(days=1))):
        if end.isoformat() in weekly:
            periods.append({"period": period, "paying_subscriptions": weekly[end.isoformat()]})
    snapshot = {
        "report_date": report_date.isoformat(), "start_date": start_day.isoformat(),
        "end_date": report_date.isoformat(), "timezone": "UTC",
        "days": sorted(win), "baseline_days": sorted(base),
        "payments_daily": pick("payments_daily", win), "payments_hourly": pick("payments_hourly", win),
        "payments_daily_keys": pick("payments_daily_keys", win), "payment_links": pick("payment_links", win),
        "possible_duplicates": pick("possible_duplicates", win),
        "ended_subscriptions": pick("ended_subscriptions", win),
        "source_counts": pick("source_counts", win),
        "paying_subscriptions_weekly": sorted(periods, key=lambda r: r["period"]),
        "baseline_payments_daily": pick("payments_daily", base),
        "baseline_payments_hourly": pick("payments_hourly", base),
        "baseline_ended_subscriptions": pick("ended_subscriptions", base),
        "payment_amounts": pick("payment_amounts", win), "ended_keys": pick("ended_keys", win),
        "baseline_source_counts": pick("source_counts", base),
        "baseline_payment_amounts": pick("payment_amounts", base),
        "baseline_ended_keys": pick("ended_keys", base),
        "tariff_overlaps": [dict(r) for r in history.get("tariff_overlaps", [])],
        "external": {"status": "not_requested"}, "weather": {"status": "not_requested"},
        "calendar": {"status": "not_requested"},
        "assumptions": {"version": 1, "note": "срез нарезан из истории для калибровки"},
    }
    if "payment_key_conflicts" in history:
        # Пара с будущим днём ещё не является известным конфликтом. Исключаем
        # также пары с датой за пределами тех же 14 + 28 дней обычного загрузчика.
        loaded = win | base
        snapshot["payment_key_conflicts"] = [dict(r) for r in history["payment_key_conflicts"]
                                              if r["day"] in loaded and r["other_day"] in loaded]
    return snapshot
