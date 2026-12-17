"""Загрузка агрегатов для отчёта; все границы задаются в UTC."""

from datetime import date, datetime, time, timedelta, timezone
import logging
import re

from sqlalchemy import text

from prime.config import get_engine
from prime.calendar_api import fetch_calendar
from prime.external import fetch_usd_rate
from prime.storage import save_snapshot
from prime.market_context import comparison_window, grocery_sql, grocery_source_sql, query_params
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


# Запросы ниже общие для загрузчика и для истории калибровки (prime.history):
# одинаковый текст гарантирует, что нарезка истории совпадает со срезом.
# lo и hi — имена параметров границ полуоткрытого интервала [lo, hi).

def finite_sql(column: str) -> str:
    """Предикат для внутренних имён колонок numeric, не для пользовательского ввода."""
    return f"{column}::text NOT IN ('NaN', 'Infinity', '-Infinity')"


def payments_daily_sql(s: str, lo: str, hi: str) -> str:
    return f"""
        SELECT (paid_at AT TIME ZONE 'UTC')::date AS day, status,
               COUNT(*) AS payment_count, COUNT(DISTINCT payment_id) AS unique_ids,
               COALESCE(SUM(amount) FILTER (WHERE {finite_sql('amount')}), 0) AS amount,
               COUNT(*) FILTER (WHERE amount IS NULL OR amount <= 0 OR NOT ({finite_sql('amount')})) AS invalid_amounts
        FROM {s}.payments WHERE paid_at >= :{lo} AND paid_at < :{hi}
        GROUP BY 1, 2 ORDER BY 1, 2
    """


def payment_key_conflicts_sql(s: str, lo: str, hi: str) -> str:
    """Конфликтующие пары по датам, без выгрузки ID. Обе даты должны быть известны к D."""
    return f"""
        WITH loaded AS MATERIALIZED (
            SELECT ctid AS row_id, payment_id, (paid_at AT TIME ZONE 'UTC')::date AS day
            FROM {s}.payments WHERE paid_at >= :{lo} AND paid_at < :{hi}
        )
        SELECT p.day, q.day AS other_day, COUNT(*) AS conflicting_pairs
        FROM loaded p JOIN loaded q ON p.payment_id = q.payment_id AND p.row_id <> q.row_id
        GROUP BY 1, 2
        UNION ALL
        SELECT day, day, COUNT(*) FROM loaded WHERE payment_id IS NULL GROUP BY 1
        ORDER BY 1, 2
    """

def possible_duplicates_sql(s: str) -> str:
    """Повторные успешные списания: та же подписка и сумма менее чем через 20 минут (С3)."""
    return f"""
        WITH ranked AS (
            SELECT paid_at, amount, LAG(paid_at) OVER (
                PARTITION BY subscription_id, amount ORDER BY paid_at, payment_id
            ) AS previous_at
            FROM {s}.payments WHERE status = 'success'
              AND paid_at >= :lookback AND paid_at < :end
        )
        SELECT (paid_at AT TIME ZONE 'UTC')::date AS day,
               COUNT(*) FILTER (WHERE paid_at - previous_at < INTERVAL '20 minutes') AS possible_duplicates,
               COALESCE(SUM(amount) FILTER (WHERE paid_at - previous_at < INTERVAL '20 minutes'
                                           AND {finite_sql('amount')}), 0)
                   AS duplicate_amount
        FROM ranked WHERE paid_at >= :start GROUP BY 1 ORDER BY 1
    """


def source_counts_sql(s: str, lo: str, hi: str) -> str:
    """Объём транзакций и сессий по дням и число строк, нарушающих инвариант (С3).

    Транзакции: сумма пустая или отрицательная (нулевая покупка допустима).
    Сессии: конец раньше начала.
    """
    return f"""
        SELECT 'transactions' AS source, (occurred_at AT TIME ZONE 'UTC')::date AS day, COUNT(*) AS count,
               COUNT(*) FILTER (WHERE amount IS NULL OR amount < 0) AS invalid
        FROM {s}.transactions WHERE occurred_at >= :{lo} AND occurred_at < :{hi} GROUP BY 2
        UNION ALL
        SELECT 'service_usage', (started_at AT TIME ZONE 'UTC')::date, COUNT(*),
               COUNT(*) FILTER (WHERE ended_at < started_at)
        FROM {s}.service_usage WHERE started_at >= :{lo} AND started_at < :{hi} GROUP BY 2
        ORDER BY 1, 2
    """


def payment_amounts_sql(s: str, lo: str, hi: str) -> str:
    """Правдоподобие сумм успешных платежей относительно справочника цен (С4).

    Цена ищется через EXISTS, а не через JOIN: пересекающиеся интервалы
    справочника не размножают платежи. Граница интервала — конвенция курса:
    paid_at >= valid_from и paid_at < valid_to + 1 день, даты справочника — UTC.
    """
    return f"""
        WITH fees AS (
            SELECT monthly_fee,
                   (valid_from::timestamp AT TIME ZONE 'UTC') AS fee_from,
                   ((valid_to + 1)::timestamp AT TIME ZONE 'UTC') AS fee_to
            FROM {s}.tariffs
        ), top AS (SELECT MAX(monthly_fee) AS max_fee FROM {s}.tariffs)
        SELECT (p.paid_at AT TIME ZONE 'UTC')::date AS day,
               COUNT(*) AS checked_payments,
               COUNT(*) FILTER (WHERE NOT EXISTS (
                   SELECT 1 FROM fees f WHERE f.monthly_fee = p.amount
                     AND (f.fee_from IS NULL OR p.paid_at >= f.fee_from)
                     AND (f.fee_to IS NULL OR p.paid_at < f.fee_to))) AS non_tariff_amounts,
               COUNT(*) FILTER (WHERE p.amount > top.max_fee) AS above_max_fee,
               COALESCE(SUM(p.amount) FILTER (WHERE p.amount > top.max_fee AND {finite_sql('p.amount')}), 0) AS above_max_fee_amount,
               MAX(p.amount) FILTER (WHERE {finite_sql('p.amount')}) AS max_amount, MAX(top.max_fee) AS max_fee
        FROM {s}.payments p CROSS JOIN top
        WHERE p.status = 'success' AND p.paid_at >= :{lo} AND p.paid_at < :{hi}
        GROUP BY 1 ORDER BY 1
    """


def ended_keys_sql(s: str, lo: str, hi: str) -> str:
    """Контроль завершений: соединение с клиентами не размножает подписки (С4),
    интервал подписки не перевёрнут (С3)."""
    return f"""
        SELECT (s.ended_at AT TIME ZONE 'UTC')::date AS day,
               COUNT(*) AS joined_rows, COUNT(DISTINCT s.subscription_id) AS unique_subscriptions,
               COUNT(*) FILTER (WHERE s.started_at IS NULL OR s.ended_at < s.started_at) AS reversed
        FROM {s}.subscriptions s LEFT JOIN {s}.clients c ON c.client_id = s.owner_client_id
        WHERE s.ended_at >= :{lo} AND s.ended_at < :{hi}
        GROUP BY 1 ORDER BY 1
    """


def tariff_overlaps_sql(s: str) -> str:
    """Пересекающиеся интервалы цен одного тарифа: самосоединение с a < b (Л4)."""
    return f"""
        SELECT COUNT(*) AS overlapping_pairs
        FROM {s}.tariffs a JOIN {s}.tariffs b
          ON a.tariff_id = b.tariff_id AND a.ctid < b.ctid
         AND a.valid_from <= COALESCE(b.valid_to, 'infinity'::date)
         AND b.valid_from <= COALESCE(a.valid_to, 'infinity'::date)
    """


def collect_database(report_date: date, engine=None, schema: str = "prime", *, market_week_end: date | None = None) -> dict:
    """Агрегаты за 14 полных дней до report_date; последний день не включён."""
    if not FIRST_REPORT_DATE <= report_date <= LAST_REPORT_DATE:
        raise ValueError("Для двух недель отчёта не хватает доступной истории")
    start_day = report_date - timedelta(days=REPORT_WINDOW_DAYS)
    start = datetime.combine(start_day, time.min, tzinfo=timezone.utc)
    end = datetime.combine(report_date, time.min, tzinfo=timezone.utc)
    middle = end - timedelta(days=7)
    s = _schema(schema)
    market_periods = comparison_window(report_date, market_week_end)
    market_available = date.fromisoformat(market_periods["previous"][0]) >= HISTORY_START
    own_engine = engine is None
    engine = engine or get_engine()
    queries = {
        "payments_daily": payments_daily_sql(s, "start", "end"),
        "payment_key_conflicts": payment_key_conflicts_sql(s, "key_start", "end"),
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
        # База для порогов аналитики: те же агрегаты за 28 дней до окна отчёта.
        # Окно [baseline_start, start) целиком раньше D, данных из будущего нет.
        "baseline_payments_daily": payments_daily_sql(s, "baseline_start", "start"),
        "baseline_payments_hourly": f"""
            SELECT (paid_at AT TIME ZONE 'UTC')::date AS day,
                   EXTRACT(HOUR FROM paid_at AT TIME ZONE 'UTC')::int AS hour,
                   COUNT(*) AS payment_count
            FROM {s}.payments WHERE paid_at >= :baseline_start AND paid_at < :start
            GROUP BY 1, 2 ORDER BY 1, 2
        """,
        "baseline_ended_subscriptions": f"""
            SELECT (s.ended_at AT TIME ZONE 'UTC')::date AS day,
                   COALESCE(NULLIF(LOWER(BTRIM(c.acquisition_channel)), ''), 'без канала') AS channel,
                   COUNT(*) AS subscriptions
            FROM {s}.subscriptions s LEFT JOIN {s}.clients c ON c.client_id = s.owner_client_id
            WHERE s.ended_at >= :baseline_start AND s.ended_at < :start
            GROUP BY 1, 2 ORDER BY 1, 2
        """,
        # Нормальный уровень «вечных» дефектов (суммы не по прейскуранту,
        # перевёрнутые интервалы) и объём других источников — тоже по базе.
        "baseline_source_counts": source_counts_sql(s, "baseline_start", "start"),
        "baseline_payment_amounts": payment_amounts_sql(s, "baseline_start", "start"),
        "baseline_ended_keys": ended_keys_sql(s, "baseline_start", "start"),
    }
    baseline_day = max(HISTORY_START, start_day - timedelta(days=BASELINE_DAYS))
    baseline_start = datetime.combine(baseline_day, time.min, tzinfo=timezone.utc)
    params = {"start": start, "middle": middle, "end": end, "lookback": start - timedelta(minutes=20),
              "baseline_start": baseline_start, "key_start": baseline_start}
    if market_available:
        queries["grocery_rows"] = grocery_sql(s)
        queries["grocery_source_counts"] = grocery_source_sql(s)
        params.update(query_params(market_periods))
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
                      "duplicates": "Возможные повторы не исключаем автоматически; массовые делают день недостоверным.",
                      "subscription_end": "ended_at считаем временем завершения; время заявки и причины неизвестно.",
                      "acquisition_channel": "Текущий канал принимаем неизменным во времени; это допущение не подтверждено.",
                      "external_history": "Историческая доступность версий погоды и календаря не подтверждена; только исследовательский контекст.",
                  })
    counts = {name: len(result[name]) for name in queries}
    result["grocery_context"] = {"status": "ok" if market_available else "insufficient_history",
                                 "periods": market_periods, "rows": result.pop("grocery_rows", []),
                                 "source_counts": result.pop("grocery_source_counts", [])}
    logger.info("Загружены агрегаты за %s — %s; строки: %s", start_day,
                report_date - timedelta(days=1), counts)
    return result


def collect_snapshot(report_date: date, engine=None, schema="prime", *, market_week_end: date | None = None) -> dict:
    """Получить срез из учебной базы и внешних источников."""
    options = {"market_week_end": market_week_end} if market_week_end is not None else {}
    snapshot = collect_database(report_date, engine=engine, schema=schema, **options)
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
