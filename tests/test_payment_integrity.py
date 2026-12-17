"""Регрессии битых сумм и повторных ключей: срез, история и настоящий PostgreSQL."""

from datetime import date
from decimal import Decimal
import json
import os
from unittest import TestCase, skipUnless

from sqlalchemy import create_engine, text

from analytics_fixtures import make_snapshot
from prime.analysis import analyze
from prime.calibrate import verify
from prime.data import collect_database
from prime.daydata import build_window
from prime.history import collect_history, snapshot_from_history
from prime.quality import run_checks
from prime.storage import _json_default
from prime.thresholds import AnalyticsConfig


class PaymentIntegrityTests(TestCase):
    def test_nonfinite_money_in_saved_snapshots_is_unreliable_and_does_not_crash(self):
        for value in ('NaN', 'Infinity', '-Infinity'):
            for status in ('success', 'refunded'):
                with self.subTest(value=value, status=status):
                    snapshot = make_snapshot(date(2026, 6, 10))
                    row = next(r for r in snapshot['payments_daily']
                               if r['day'] == '2026-06-09' and r['status'] == status)
                    row['amount'] = value
                    result, _ = analyze(snapshot)
                    self.assertFalse(result['target_day_reliable'])
                    self.assertIsNone(result['metrics']['day']['revenue']['value'])
                    self.assertEqual(result['factor_analysis']['status'], 'unavailable')
                    self.assertFalse(any(a['triggered'] and a['kind'] == 'business' for a in result['anomalies']))

    def test_invalid_baseline_money_and_keys_are_excluded_from_reference(self):
        snapshot = make_snapshot(date(2026, 6, 10))
        row = snapshot['baseline_payments_daily'][0]
        row['amount'] = 'Infinity'
        first = row['day']
        second = snapshot['baseline_days'][1]
        snapshot['payment_key_conflicts'] = [
            {'day': second, 'other_day': '2026-06-08', 'conflicting_pairs': 1},
            {'day': '2026-06-08', 'other_day': second, 'conflicting_pairs': 1}]
        window = build_window(snapshot)
        _, _, unreliable = run_checks(snapshot, window, AnalyticsConfig())
        self.assertIn('baseline_amounts', unreliable[date.fromisoformat(first)])
        self.assertIn('baseline_keys', unreliable[date.fromisoformat(second)])
        result, _ = analyze(snapshot)
        self.assertTrue(result['target_day_reliable'])
        self.assertFalse(any(a['triggered'] and a['kind'] == 'business' for a in result['anomalies']))


@skipUnless(os.environ.get('PRIME_TEST_POSTGRES_DSN'), 'Нужен отдельный тестовый PostgreSQL')
class PaymentSQLTests(TestCase):
    def setUp(self):
        self.engine = create_engine(os.environ['PRIME_TEST_POSTGRES_DSN'])
        self.addCleanup(self.engine.dispose)
        # Только временные таблицы отдельного тестового подключения.
        with self.engine.begin() as conn:
            conn.execute(text("SET TIME ZONE 'UTC'"))
            for ddl in (
                'CREATE TEMP TABLE clients (client_id uuid, registered_at timestamptz, acquisition_channel text)',
                'CREATE TEMP TABLE subscriptions (subscription_id uuid, owner_client_id uuid, '
                'started_at timestamptz, ended_at timestamptz)',
                'CREATE TEMP TABLE payments (payment_id uuid, subscription_id uuid, '
                'paid_at timestamptz, amount numeric, status text)',
                'CREATE TEMP TABLE tariffs (tariff_id int, monthly_fee numeric, valid_from date, valid_to date)',
                'CREATE TEMP TABLE transactions (transaction_id uuid, client_id uuid, occurred_at timestamptz, '
                'amount numeric, mcc_code int, service_id int, status text)',
                'CREATE TEMP TABLE service_usage (started_at timestamptz, ended_at timestamptz)',
            ):
                conn.execute(text(ddl))
            conn.execute(text("INSERT INTO clients VALUES (md5('client')::uuid, '2025-01-01', 'organic')"))
            conn.execute(text("""INSERT INTO subscriptions SELECT md5('sub' || s)::uuid,
                md5('client')::uuid, '2025-01-01', null FROM generate_series(1,10) s"""))
            conn.execute(text("INSERT INTO tariffs VALUES (1, 100, '2025-01-01', null)"))
            conn.execute(text("""INSERT INTO payments
                SELECT md5('payment' || d::text || s.subscription_id::text)::uuid,
                       s.subscription_id, d, 100, 'success'
                FROM generate_series('2026-04-20'::timestamptz, '2026-06-09 23:00'::timestamptz,
                                     interval '1 hour') d CROSS JOIN subscriptions s"""))
            conn.execute(text("""INSERT INTO transactions SELECT md5(d::text)::uuid, md5('client')::uuid,
                d, 100, 5812, null, 'success' FROM generate_series('2026-04-20'::timestamptz,
                '2026-06-09 23:00'::timestamptz, interval '1 hour') d"""))
            conn.execute(text("""INSERT INTO service_usage
                SELECT occurred_at, occurred_at + interval '5 minutes' FROM transactions"""))

    def snapshot(self):
        raw = collect_database(date(2026, 6, 10), engine=self.engine, schema='pg_temp')
        return json.loads(json.dumps(raw, default=_json_default))

    def test_sql_nonfinite_amounts_are_counted_without_poisoning_sums(self):
        clean, _ = analyze(self.snapshot())
        self.assertTrue(clean['target_day_reliable'])
        for status in ('success', 'refunded'):
            for value in ('NaN', 'Infinity', '-Infinity'):
                with self.subTest(value=value, status=status):
                    with self.engine.begin() as conn:
                        conn.execute(text("""UPDATE payments SET amount = CAST(:amount AS numeric), status = :status
                            WHERE paid_at = '2026-06-09' AND subscription_id = md5('sub1')::uuid"""),
                                     {'amount': value, 'status': status})
                    snapshot = self.snapshot()
                    row = next(r for r in snapshot['payments_daily']
                               if r['day'] == '2026-06-09' and r['status'] == status)
                    self.assertEqual(row['invalid_amounts'], 1)
                    self.assertTrue(Decimal(row['amount']).is_finite())
                    result, _ = analyze(snapshot)
                    self.assertIsNone(result['metrics']['day']['revenue']['value'])
                    self.assertEqual(result['factor_analysis']['status'], 'unavailable')
                    self.assertFalse(any(a['triggered'] and a['kind'] == 'business' for a in result['anomalies']))
                    history = collect_history(date(2026, 4, 20), date(2026, 6, 9), self.engine, 'pg_temp')
                    self.assertTrue(all(verify(history, snapshot).values()))

    def test_duplicate_ids_across_days_and_statuses_invalidate_both_days(self):
        with self.engine.begin() as conn:
            conn.execute(text("""UPDATE payments SET payment_id = (
                SELECT payment_id FROM payments WHERE paid_at = '2026-06-08'
                AND subscription_id = md5('sub1')::uuid), status = 'refunded'
                WHERE paid_at = '2026-06-09' AND subscription_id = md5('sub1')::uuid"""))
        snapshot = self.snapshot()
        result, _ = analyze(snapshot)
        check = next(c for c in result['checks'] if c['check_id'] == 'key_uniqueness')
        self.assertEqual(check['status'], 'fail')
        self.assertEqual(check['days'], ['2026-06-08', '2026-06-09'])
        self.assertIsNone(result['metrics']['day']['revenue']['value'])
        self.assertIsNone(result['metrics']['current_week']['revenue']['value'])
        history = collect_history(date(2026, 4, 20), date(2026, 6, 9), self.engine, 'pg_temp')
        self.assertTrue(all(verify(history, snapshot).values()))
        # Дубль из 9 июня не должен менять отчёт на начало 9 июня.
        early = snapshot_from_history(history, date(2026, 6, 9))
        self.assertEqual(early['payment_key_conflicts'], [])

    def test_null_payment_id_is_also_unreliable(self):
        with self.engine.begin() as conn:
            conn.execute(text("""UPDATE payments SET payment_id = null
                WHERE paid_at = '2026-06-09' AND subscription_id = md5('sub1')::uuid"""))
        result, _ = analyze(self.snapshot())
        self.assertFalse(result['target_day_reliable'])
        self.assertEqual(next(c['status'] for c in result['checks'] if c['check_id'] == 'key_uniqueness'), 'fail')
