from datetime import date, timedelta
from decimal import Decimal
import os
from unittest import TestCase, skipUnless
from uuid import uuid4

from sqlalchemy import create_engine, text

from analytics_fixtures import make_snapshot, make_grocery_snapshot
from prime.analysis import analyze
from prime.market_context import (analyze_market, comparison_window, grocery_sql, grocery_source_sql, market_lines,
                                  query_params)
from prime.skill_report import resolve
from prime.telegram_format import format_telegram_report


class MarketContextTests(TestCase):
    def test_same_weekdays_and_no_future_day_on_sunday_or_midweek(self):
        for day, expected in [(date(2026, 3, 1), '2026-02-22'),
                              (date(2026, 3, 2), '2026-03-01'), (date(2026, 3, 5), '2026-03-01')]:
            with self.subTest(day=day):
                window = comparison_window(day)
                self.assertEqual(window['week_end'], expected)
                current, previous = [date.fromisoformat(window[p][0]) for p in ('current', 'previous')]
                self.assertEqual((current - previous).days, 364)
                self.assertEqual(current.weekday(), previous.weekday())
                self.assertLess(date.fromisoformat(window['week_end']), day)
        for invalid in (date(2026, 3, 2), date(2026, 3, 8)):
            with self.assertRaises(ValueError):
                comparison_window(date(2026, 3, 5), invalid)

    def test_business_metrics_and_percentage_points_are_separate_from_market(self):
        result = analyze_market(make_grocery_snapshot())
        m = result['metrics']
        self.assertEqual(result['status'], 'ok')
        self.assertEqual(m['spend']['yoy_percent'], '-50.00')
        self.assertEqual(m['buyers']['yoy_percent'], '-50.00')
        self.assertEqual(m['spend_per_buyer']['yoy_percent'], '0.00')
        self.assertEqual(m['own_share_percent']['delta_pp'], '6.67')
        self.assertIsNone(m['own_share_percent']['yoy_percent'])
        baseline, _ = analyze(make_snapshot(date(2026, 3, 2)))
        snapshot = {**make_snapshot(date(2026, 3, 2)), **make_grocery_snapshot()}
        enriched, _ = analyze(snapshot)
        self.assertEqual(enriched['anomalies'], baseline['anomalies'])
        self.assertEqual(enriched['metrics'], baseline['metrics'])
        message = format_telegram_report(enriched)
        self.assertIn('+2,88', message)
        self.assertIn('-50,00 % год к году', message)
        self.assertIn('пересмотр', message)
        self.assertIn('сохранённая версия', message)
        self.assertLessEqual(len(message), 4096)
        self.assertEqual(resolve(enriched, '/market_context/metrics/spend/yoy_percent'), '-50.00')
        with self.assertRaises(ValueError):
            resolve(enriched, '/market_context/metrics/spend/title')

    def test_missing_days_duplicate_keys_and_nonfinite_totals_hide_comparison(self):
        for defect in ('missing_day', 'duplicate', 'NaN', 'Infinity'):
            with self.subTest(defect=defect):
                snapshot = make_grocery_snapshot()
                rows = snapshot['grocery_context']['rows']
                if defect == 'missing_day':
                    rows.pop()
                elif defect == 'duplicate':
                    rows[0]['bad_keys'] = 1
                else:
                    rows[0]['spend'] = defect
                result = analyze_market(snapshot)
                self.assertEqual(result['metrics'], {})
                self.assertIn(result['status'], ('unavailable', 'unreliable'))

    def test_exclusions_are_visible_and_zero_denominators_are_not_growth(self):
        snapshot = make_grocery_snapshot()
        snapshot['grocery_context']['rows'][0].update(spend=0, own_spend=0, buyers=0, excluded_amounts=2)
        context = analyze_market(snapshot)
        self.assertEqual(context['status'], 'warning')
        self.assertIsNone(context['metrics']['spend']['yoy_percent'])
        self.assertIsNone(context['metrics']['spend_per_buyer']['previous'])
        self.assertIsNone(context['metrics']['own_share_percent']['delta_pp'])
        self.assertIn('год назад 2', '\n'.join(market_lines({'market_context': context})))
        snapshot['sber_grocery'] = {'status': 'missing'}
        self.assertTrue(analyze_market(snapshot)['metrics'])
        snapshot['grocery_context']['status'] = 'insufficient_history'
        self.assertEqual(analyze_market(snapshot)['metrics'], {})
        self.assertEqual(analyze_market({})['status'], 'unavailable')

    def test_partial_transaction_feed_in_either_week_hides_business_comparison(self):
        for period in ('previous', 'current'):
            for count in (0, 400, 2000):
                with self.subTest(period=period, count=count):
                    snapshot = make_grocery_snapshot()
                    raw = snapshot['grocery_context']
                    day = raw['periods'][period][0]
                    for row in raw['source_counts']:
                        if row['period'] == period and row['day'] == day:
                            row['count'] = count
                    result = analyze_market(snapshot)
                    self.assertEqual(result['status'], 'unreliable')
                    self.assertEqual(result['metrics'], {})
                    self.assertIn(day, result['source_quality']['issues'])

    def test_transaction_warnings_propagate_but_sessions_and_payments_are_independent(self):
        for defect in ('transactions', 'service_usage', 'payments'):
            with self.subTest(defect=defect):
                snapshot = {**make_snapshot(date(2026, 3, 2)), **make_grocery_snapshot()}
                if defect == 'payments':
                    snapshot['payments_daily'][-3]['invalid_amounts'] = 1
                else:
                    row = next(r for r in snapshot['source_counts']
                               if r['day'] == '2026-03-01' and r['source'] == defect)
                    row['invalid'] = row['count'] // 2
                result, _ = analyze(snapshot)
                market = result['market_context']
                if defect == 'transactions':
                    self.assertEqual(market['status'], 'unreliable')
                    self.assertEqual(market['metrics'], {})
                    self.assertIn('сравнение скрыто', format_telegram_report(result))
                else:
                    self.assertTrue(market['metrics'])

    def test_old_snapshot_requires_rebuild_and_short_baseline_is_disclosed(self):
        snapshot = make_grocery_snapshot()
        del snapshot['grocery_context']['source_counts']
        self.assertEqual(analyze_market(snapshot)['metrics'], {})
        snapshot = make_grocery_snapshot()
        raw = snapshot['grocery_context']
        raw['source_counts'] = [r for r in raw['source_counts']
                                if r['day'] >= raw['periods'][r['period']][0]]
        market = analyze_market(snapshot)
        self.assertEqual(market['status'], 'warning')
        self.assertTrue(market['metrics'])
        self.assertIn('недостаточно предыдущей истории', '\n'.join(market_lines({'market_context': market})))


@skipUnless(os.environ.get('PRIME_TEST_POSTGRES_DSN'), 'Нужен отдельный тестовый PostgreSQL')
class GrocerySQLTests(TestCase):
    """Настоящий SQL на временных таблицах: имена колонок и семантика фиксированной группы."""

    def test_new_clients_invalid_purchases_weekly_buyers_and_cross_day_duplicate(self):
        engine = create_engine(os.environ['PRIME_TEST_POSTGRES_DSN'])
        self.addCleanup(engine.dispose)
        with engine.connect() as conn, conn.begin():
            conn.execute(text("SET LOCAL TIME ZONE 'UTC'"))
            conn.execute(text('CREATE TEMP TABLE clients (client_id uuid, registered_at timestamptz) ON COMMIT DROP'))
            conn.execute(text('CREATE TEMP TABLE transactions (transaction_id uuid, client_id uuid, '
                              'occurred_at timestamptz, amount numeric, mcc_code integer, service_id integer, '
                              'status text) ON COMMIT DROP'))
            old, inactive, new = [uuid4() for _ in range(3)]
            for client, registered in [(old, '2025-01-01'), (old, '2025-01-01'),
                                       (inactive, '2025-01-01'), (new, '2025-02-24')]:
                conn.execute(text('INSERT INTO clients VALUES (:id, :registered)'),
                             {'id': client, 'registered': registered})
            window = comparison_window(date(2026, 3, 2))
            def purchase(client, day, amount, service=None, status='success', mcc=5411, key=None):
                conn.execute(text('INSERT INTO transactions VALUES (:key,:client,:day,:amount,:mcc,:service,:status)'),
                             dict(key=key or uuid4(), client=client, day=day, amount=amount,
                                  mcc=mcc, service=service, status=status))
            for period in ('previous', 'current'):
                start = date.fromisoformat(window[period][0])
                for i in range(7):
                    purchase(new, start + timedelta(days=i), 10000, 5)
            purchase(old, '2025-02-24', 100, 5)
            purchase(old, '2025-02-25', 100)
            purchase(inactive, '2025-02-26', 100)
            purchase(old, '2026-02-23', 90)
            purchase(old, '2026-03-01', 60, 6)
            for invalid in (None, 0, -10, Decimal('NaN'), Decimal('Infinity')):
                purchase(old, '2026-02-24', invalid, 5)
            purchase(old, '2026-02-24', 999, 5, status='declined')
            purchase(old, '2026-02-24', 999, 5, status='reversed')
            purchase(old, '2026-02-24', 999, 5, mcc=5812)
            purchase(old, '2026-03-02', 999, 5)
            for period in ('previous', 'current'):
                params = query_params(window)
                start_key = 'market_source_start' if period == 'current' else 'market_previous_source_start'
                end_key = 'market_end' if period == 'current' else 'market_previous_end'
                conn.execute(text("""INSERT INTO transactions
                    SELECT md5(d::text || n::text)::uuid, :client, d, 100, 5812, null, 'success'
                    FROM generate_series(CAST(:start AS timestamptz),
                         CAST(:end AS timestamptz) - interval '1 day', interval '1 day') d
                    CROSS JOIN generate_series(1, 100) n"""),
                    {'client': old, 'start': params[start_key], 'end': params[end_key]})
            def calculate():
                rows = [dict(r) for r in conn.execute(text(grocery_sql('pg_temp')), query_params(window)).mappings()]
                counts = [dict(r) for r in conn.execute(text(grocery_source_sql('pg_temp')),
                                                       query_params(window)).mappings()]
                return analyze_market({'grocery_context': {'status': 'ok', 'periods': window, 'rows': rows,
                                                          'source_counts': counts}})
            result = calculate()
            self.assertEqual(result['metrics']['spend']['previous'], '300.00')
            self.assertEqual(result['metrics']['spend']['current'], '150.00')
            self.assertEqual(result['metrics']['buyers']['previous'], '2.00')
            self.assertEqual(result['metrics']['buyers']['current'], '1.00')
            self.assertEqual(result['metrics']['own_share_percent']['delta_pp'], '6.67')
            self.assertEqual(result['excluded_amounts']['current'], 5)
            key = uuid4()
            purchase(old, '2026-02-23', 10, key=key)
            purchase(old, '2026-02-24', 10, key=key)
            self.assertEqual(calculate()['status'], 'unreliable')
