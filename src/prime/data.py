"""Загрузка агрегатов для отчёта; все границы задаются в UTC."""

from datetime import date, datetime, time, timedelta, timezone
import logging
import re

from sqlalchemy import text

from prime.config import get_engine
from prime.calendar_api import fetch_calendar
from prime.external import fetch_usd_rate
from prime.storage import save_snapshot
from prime.weather import fetch_weather

logger = logging.getLogger(__name__)
HISTORY_START = date(2025, 1, 6)
HISTORY_END = date(2026, 8, 30)
REPORT_WINDOW_DAYS = 14
FIRST_REPORT_DATE = HISTORY_START + timedelta(days=REPORT_WINDOW_DAYS)
LAST_REPORT_DATE = HISTORY_END + timedelta(days=1)
BASELINE_DAYS = 28  # история до окна отчёта для порогов полноты и аномалий


def _schema(value: str) -> str:
    # Имя схемы нельзя передать параметром SQL; допускаем только идентификатор.
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", value):
        raise ValueError("Некорректное имя схемы")
    return '"' + value + '"'


def collect_database(report_date: date, engine=None, schema: str = "prime") -> dict:
    """Агрегаты за 14 полных дней до report_date; последний день не включён."""
    if not FIRST_REPORT_DATE <= report_date <= LAST_REPORT_DATE:
        raise ValueError("Для двух недель отчёта не хватает доступной истории")
    start_day = report_date - timedelta(days=REPORT_WINDOW_DAYS)
    start = datetime.combine(start_day, time.min, tzinfo=timezone.utc)
    end = datetime.combine(report_date, time.min, tzinfo=timezone.utc)
    middle = end - timedelta(days=7)
    s = _schema(schema)
    own_engine = engine is None
    engine = engine or get_engine()
    queries = {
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
        "paying_subscriptions_weekly": f"""
            SELECT CASE WHEN paid_at < :middle THEN 'previous' ELSE 'current' END AS period,
                   COUNT(DISTINCT subscription_id) AS paying_subscriptions
            FROM {s}.payments WHERE paid_at >= :start AND paid_at < :end AND status = 'success'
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
        # База для порогов аналитики: те же агрегаты за 28 дней до окна отчёта.
        # Окно [baseline_start, start) целиком раньше D, данных из будущего нет.
        "baseline_payments_daily": f"""
            SELECT (paid_at AT TIME ZONE 'UTC')::date AS day, status,
                   COUNT(*) AS payment_count, COUNT(DISTINCT payment_id) AS unique_ids,
                   COALESCE(SUM(amount), 0) AS amount,
                   COUNT(*) FILTER (WHERE amount IS NULL OR amount <= 0) AS invalid_amounts
            FROM {s}.payments WHERE paid_at >= :baseline_start AND paid_at < :start
            GROUP BY 1, 2 ORDER BY 1, 2
        """,
        "baseline_payments_hourly": f"""
            SELECT (paid_at AT TIME ZONE 'UTC')::date AS day,
                   EXTRACT(HOUR FROM paid_at AT TIME ZONE 'UTC')::int AS hour,
                   COUNT(*) AS payment_count
            FROM {s}.payments WHERE paid_at >= :baseline_start AND paid_at < :start
            GROUP BY 1, 2 ORDER BY 1, 2
        """,
        "baseline_ended_subscriptions": f"""
            SELECT (s.ended_at AT TIME ZONE 'UTC')::date AS day,
                   COALESCE(c.acquisition_channel, 'без канала') AS channel,
                   COUNT(*) AS subscriptions
            FROM {s}.subscriptions s LEFT JOIN {s}.clients c ON c.client_id = s.owner_client_id
            WHERE s.ended_at >= :baseline_start AND s.ended_at < :start
            GROUP BY 1, 2 ORDER BY 1, 2
        """,
    }
    baseline_day = max(HISTORY_START, start_day - timedelta(days=BASELINE_DAYS))
    baseline_start = datetime.combine(baseline_day, time.min, tzinfo=timezone.utc)
    params = {"start": start, "middle": middle, "end": end, "lookback": start - timedelta(minutes=20),
              "baseline_start": baseline_start}
    try:
        with engine.connect() as connection:
            # Один согласованный снимок на время чтения всех источников.
            connection = connection.execution_options(isolation_level="REPEATABLE READ")
            result = {name: [dict(row) for row in connection.execute(text(sql), params).mappings()]
                      for name, sql in queries.items()}
    except Exception as exc:
        logger.error("Не удалось загрузить данные за %s: %s", report_date, type(exc).__name__)
        raise RuntimeError(f"Не удалось загрузить данные из базы ({type(exc).__name__})") from None
    finally:
        if own_engine:
            engine.dispose()
    result.update(report_date=report_date, start_date=start_day, end_date=report_date,
                  timezone="UTC", days=[start_day + timedelta(days=i) for i in range(REPORT_WINDOW_DAYS)],
                  baseline_days=[baseline_day + timedelta(days=i) for i in range((start_day - baseline_day).days)],
                  assumptions={
                      "version": 1,
                      "payment_status": "Текущий статус считаем статусом на дату платежа; история изменений не подтверждена.",
                      "refunds": "Успешные платежи и refunded считаем отдельно; net-выручка не восстановлена.",
                      "duplicates": "Возможные повторы не исключаем автоматически.",
                      "subscription_end": "ended_at считаем временем завершения; время заявки и причины неизвестно.",
                      "acquisition_channel": "Текущий канал принимаем неизменным во времени; это допущение не подтверждено.",
                      "external_history": "Историческая доступность версий погоды и календаря не подтверждена; только исследовательский контекст.",
                  })
    counts = {name: len(result[name]) for name in queries}
    logger.info("Загружены агрегаты за %s — %s; строки: %s", start_day,
                report_date - timedelta(days=1), counts)
    return result


def collect_snapshot(report_date: date, engine=None, schema="prime") -> dict:
    """Получить срез из учебной базы и внешних источников."""
    snapshot = collect_database(report_date, engine=engine, schema=schema)
    start = report_date - timedelta(days=REPORT_WINDOW_DAYS)
    snapshot["external"] = fetch_usd_rate(report_date - timedelta(days=1))
    snapshot["weather"] = fetch_weather(start, report_date)
    snapshot["calendar"] = fetch_calendar(start, report_date)
    return snapshot


def load_snapshot(report_date: date, path="data/prime.sqlite3", engine=None, schema="prime") -> dict:
    """Загрузить и атомарно сохранить срез; сбой внешнего API не блокирует данные ПРАЙМ."""
    snapshot = collect_snapshot(report_date, engine=engine, schema=schema)
    save_snapshot(path, report_date, snapshot)
    logger.info("Срез отчёта за %s сохранён; ЦБ: %s; Open-Meteo: %s; календарь: %s", report_date,
                snapshot["external"]["status"], snapshot["weather"]["status"], snapshot["calendar"]["status"])
    return snapshot
