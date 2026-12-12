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
from prime.data import BASELINE_DAYS, HISTORY_END, HISTORY_START, _schema
from prime.storage import _json_default

logger = logging.getLogger(__name__)


def _queries(s: str) -> dict[str, str]:
    return {
        "payments_daily": f"""
            SELECT (paid_at AT TIME ZONE 'UTC')::date AS day, status,
                   COUNT(*) AS payment_count, COUNT(DISTINCT payment_id) AS unique_ids,
                   COALESCE(SUM(amount), 0) AS amount,
                   COUNT(*) FILTER (WHERE amount IS NULL OR amount <= 0) AS invalid_amounts
            FROM {s}.payments WHERE paid_at >= :start AND paid_at < :end
            GROUP BY 1, 2 ORDER BY 1, 2
        """,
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
        "possible_duplicates": f"""
            WITH ranked AS (
                SELECT paid_at, LAG(paid_at) OVER (
                    PARTITION BY subscription_id, amount ORDER BY paid_at, payment_id
                ) AS previous_at
                FROM {s}.payments WHERE status = 'success'
                  AND paid_at >= :lookback AND paid_at < :end
            )
            SELECT (paid_at AT TIME ZONE 'UTC')::date AS day,
                   COUNT(*) FILTER (WHERE paid_at - previous_at < INTERVAL '20 minutes') AS possible_duplicates
            FROM ranked WHERE paid_at >= :start GROUP BY 1 ORDER BY 1
        """,
        "ended_subscriptions": f"""
            SELECT (s.ended_at AT TIME ZONE 'UTC')::date AS day,
                   COALESCE(c.acquisition_channel, 'без канала') AS channel,
                   COUNT(*) AS subscriptions
            FROM {s}.subscriptions s LEFT JOIN {s}.clients c ON c.client_id = s.owner_client_id
            WHERE s.ended_at >= :start AND s.ended_at < :end
            GROUP BY 1, 2 ORDER BY 1, 2
        """,
        "source_counts": f"""
            SELECT 'transactions' AS source, (occurred_at AT TIME ZONE 'UTC')::date AS day, COUNT(*) AS count
            FROM {s}.transactions WHERE occurred_at >= :start AND occurred_at < :end GROUP BY 2
            UNION ALL
            SELECT 'service_usage', (started_at AT TIME ZONE 'UTC')::date, COUNT(*)
            FROM {s}.service_usage WHERE started_at >= :start AND started_at < :end GROUP BY 2
            ORDER BY 1, 2
        """,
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
        return [dict(r) for r in history[name] if r["day"] in days]  # копии: срез не меняет историю

    weekly = {r["week_end"]: r["paying_subscriptions"] for r in history["paying_weekly_rolling"]}
    periods = []
    for period, end in (("previous", start_day + timedelta(days=6)), ("current", report_date - timedelta(days=1))):
        if end.isoformat() in weekly:
            periods.append({"period": period, "paying_subscriptions": weekly[end.isoformat()]})
    return {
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
        "external": {"status": "not_requested"}, "weather": {"status": "not_requested"},
        "calendar": {"status": "not_requested"},
        "assumptions": {"version": 1, "note": "срез нарезан из истории для калибровки"},
    }
