from contextlib import closing
import io
import json
import sqlite3
import tempfile
import unittest
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from urllib.error import URLError

from prime.data import collect_database, load_snapshot
from prime.external import fetch_usd_rate
from prime.storage import read_snapshot, save_snapshot


class FakeConnection:
    def __init__(self):
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def execution_options(self, **options):
        self.options = options
        return self

    def execute(self, query, params):
        self.calls.append((str(query), params.copy()))
        return self

    def mappings(self):
        return []


class FakeEngine:
    def __init__(self):
        self.connection = FakeConnection()

    def connect(self):
        return self.connection


class DataTests(unittest.TestCase):
    def test_utc_boundaries_and_weekly_distinct(self):
        engine = FakeEngine()
        result = collect_database(date(2026, 8, 24), engine=engine)
        self.assertEqual(len(result['days']), 14)
        self.assertEqual(result['days'][0], date(2026, 8, 10))
        self.assertEqual(result['days'][-1], date(2026, 8, 23))
        self.assertEqual(result['assumptions']['version'], 1)
        self.assertIn('история изменений не подтверждена', result['assumptions']['payment_status'])
        sql, params = engine.connection.calls[0]
        self.assertEqual(params['end'], datetime(2026, 8, 24, tzinfo=timezone.utc))
        self.assertEqual(params['middle'], datetime(2026, 8, 17, tzinfo=timezone.utc))
        self.assertEqual(params['lookback'].isoformat(), '2026-08-09T23:40:00+00:00')
        weekly_sql = next(sql for sql, _ in engine.connection.calls if "AS paying_subscriptions" in sql and "AS period" in sql)
        self.assertIn('COUNT(DISTINCT subscription_id)', weekly_sql)
        self.assertEqual(engine.connection.options['isolation_level'], 'REPEATABLE READ')

    def test_baseline_history_before_window(self):
        engine = FakeEngine()
        result = collect_database(date(2026, 8, 24), engine=engine)
        self.assertEqual(len(result['baseline_days']), 28)
        self.assertEqual(result['baseline_days'][0], date(2026, 7, 13))
        self.assertEqual(result['baseline_days'][-1], date(2026, 8, 9))
        _, params = engine.connection.calls[0]
        self.assertEqual(params['baseline_start'], datetime(2026, 7, 13, tzinfo=timezone.utc))
        baseline_sql = [sql for sql, _ in engine.connection.calls if ':baseline_start' in sql]
        self.assertEqual(len(baseline_sql), 6)
        self.assertTrue(all('< :start' in sql for sql in baseline_sql))
        # В начале истории база укорачивается, а не выходит за 6 января 2025.
        early_engine = FakeEngine()
        early = collect_database(date(2025, 1, 20), engine=early_engine)
        self.assertEqual(early['baseline_days'], [])
        self.assertEqual(early['grocery_context']['status'], 'insufficient_history')
        self.assertFalse(any('market_start' in sql for sql, _ in early_engine.connection.calls))

    def test_market_period_comes_from_source_and_uses_same_read_transaction(self):
        engine = FakeEngine()
        result = collect_database(date(2026, 3, 5), engine=engine, market_week_end=date(2026, 3, 1))
        params = engine.connection.calls[-1][1]
        self.assertEqual(params['market_start'], datetime(2026, 2, 23, tzinfo=timezone.utc))
        self.assertEqual(params['market_end'], datetime(2026, 3, 2, tzinfo=timezone.utc))
        self.assertEqual(params['market_previous_start'], datetime(2025, 2, 24, tzinfo=timezone.utc))
        self.assertEqual(params['market_previous_end'], datetime(2025, 3, 3, tzinfo=timezone.utc))
        self.assertEqual(result['grocery_context']['periods']['cohort_before'], '2025-02-24')

    def test_outside_history_and_bad_schema(self):
        for report in (date(2025, 1, 19), date(2026, 9, 1)):
            with self.assertRaises(ValueError):
                collect_database(report, engine=FakeEngine())
        with self.assertRaises(ValueError):
            collect_database(date(2026, 8, 24), engine=FakeEngine(), schema='prime; DROP TABLE x')

    def test_snapshot_replace_and_money_precision(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'data.sqlite3'
            report = date(2026, 8, 24)
            save_snapshot(path, report, {'amount': Decimal('123.4500')})
            save_snapshot(path, report, {'amount': Decimal('4.20')})
            self.assertEqual(read_snapshot(path, report), {'amount': '4.20'})
            with closing(sqlite3.connect(path)) as conn:
                self.assertEqual(conn.execute('SELECT COUNT(*) FROM snapshots').fetchone()[0], 1)
            with self.assertRaises(TypeError):
                save_snapshot(path, report, {'bad': object()})
            self.assertEqual(read_snapshot(path, report), {'amount': '4.20'})

    def test_external_weekend_date_and_nominal(self):
        xml = b'<ValCurs Date="22.08.2026"><Valute><CharCode>USD</CharCode><Nominal>10</Nominal><Value>900,25</Value></Valute></ValCurs>'
        with patch('prime.external.urlopen', return_value=io.BytesIO(xml)):
            result = fetch_usd_rate(date(2026, 8, 23))
        self.assertEqual(result['rate_date'], date(2026, 8, 22))
        self.assertEqual(result['rub_per_usd'], Decimal('90.025'))

    def test_external_retry_and_failure_does_not_prevent_storage(self):
        with tempfile.TemporaryDirectory() as directory, \
             patch('prime.external.urlopen', side_effect=URLError('failure')) as request, \
             patch('prime.external.time.sleep'), \
             patch('prime.data.fetch_weather', return_value={'status': 'unavailable'}), \
             patch('prime.data.fetch_calendar', return_value={'status': 'ok'}):
            path = Path(directory) / 'data.sqlite3'
            result = load_snapshot(date(2026, 8, 24), path, engine=FakeEngine())
            self.assertEqual(request.call_count, 3)
            self.assertEqual(result['external']['status'], 'unavailable')
            self.assertEqual(read_snapshot(path, date(2026, 8, 24))['external']['status'], 'unavailable')

    def test_future_external_rate_rejected(self):
        xml = b'<ValCurs Date="24.08.2026"><Valute><CharCode>USD</CharCode><Nominal>1</Nominal><Value>90,00</Value></Valute></ValCurs>'
        with patch('prime.external.urlopen', return_value=io.BytesIO(xml)):
            self.assertEqual(fetch_usd_rate(date(2026, 8, 23), attempts=1)['status'], 'unavailable')


if __name__ == '__main__':
    unittest.main()
