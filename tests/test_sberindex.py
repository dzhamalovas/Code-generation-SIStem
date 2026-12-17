from datetime import date, datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
import os
import sqlite3
from threading import Thread
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import urlopen

from analytics_fixtures import make_snapshot
from prime.analysis import analyze
from prime.reporting import format_report
from prime.sberindex import SberIndexError, download_weekly, parse_weekly, refresh_weekly, report_context, store_vintage
from prime.telegram_format import format_telegram_report


def sample(value="2.5"):
    return (f'date;category;value\n2026-03-01;Продовольственные товары;{value}\n'
            '2026-03-08;Продовольственные товары;3.0\n').encode()


class SberIndexTests(unittest.TestCase):
    def test_grocery_category_is_selected_independently(self):
        with sqlite3.connect(':memory:') as conn:
            store_vintage(conn, sample() + '2026-03-01;Продовольственные магазины;2.87801229\n'.encode(),
                          datetime(2026, 12, 17, tzinfo=timezone.utc))
            grocery = report_context(conn, date(2026, 3, 5), category='Продовольственные магазины')
            self.assertEqual(grocery['week_end'], '2026-03-01')
            self.assertEqual(grocery['change_yoy_percent'], '2.87801229')
            self.assertEqual(grocery['status'], 'retrospective')
            self.assertEqual(report_context(conn, date(2026, 3, 5))['change_yoy_percent'], '2.5')

    def test_refresh_failure_preserves_previous_vintage(self):
        for failure in (SberIndexError('HTTP 403'), None):
            with self.subTest(failure=failure), sqlite3.connect(':memory:') as conn:
                store_vintage(conn, sample(), datetime(2026, 3, 5, tzinfo=timezone.utc))
                with patch('prime.sberindex.download_weekly', side_effect=failure, return_value=b'<html>error</html>'):
                    self.assertEqual(refresh_weekly(conn), {'refresh_status': 'unavailable'})
                self.assertEqual(report_context(conn, date(2026, 3, 6))['change_yoy_percent'], '2.5')
                self.assertEqual(conn.execute('SELECT COUNT(*) FROM sber_vintages').fetchone()[0], 1)

    def test_vintage_is_marked_retrospective_and_prefers_available_version(self):
        conn = sqlite3.connect(":memory:")
        store_vintage(conn, sample(), datetime(2026, 3, 5, 12, tzinfo=timezone.utc))
        retrospective = report_context(conn, date(2026, 3, 5))
        self.assertEqual((retrospective["status"], retrospective["change_yoy_percent"]), ("retrospective", "2.5"))
        result = report_context(conn, date(2026, 3, 6))
        self.assertEqual((result["week_end"], result["change_yoy_percent"]), ("2026-03-01", "2.5"))
        store_vintage(conn, sample("4.5"), datetime(2026, 3, 10, tzinfo=timezone.utc))
        self.assertEqual(report_context(conn, date(2026, 3, 6))["change_yoy_percent"], "2.5")
        self.assertEqual(report_context(conn, date(2026, 3, 10))["change_yoy_percent"], "2.5")
        self.assertEqual(report_context(conn, date(2026, 3, 11))["week_end"], "2026-03-08")

    def test_rejects_html_invalid_and_duplicate_rows(self):
        for raw in (b'<html>error</html>', sample('NaN'), sample() + b'2026-03-01;bad;0\n' +
                    '2026-03-01;Продовольственные товары;2\n'.encode()):
            with self.assertRaises(SberIndexError):
                parse_weekly(raw)

    def test_retrospective_context_is_visible_but_does_not_change_analytics(self):
        snapshot = make_snapshot(date(2026, 3, 5))
        baseline, _ = analyze(snapshot)
        snapshot["sberindex"] = {"status": "retrospective", "week_end": "2026-03-01",
                                 "change_yoy_percent": "3.58338292",
                                 "observed_at": "2026-12-12T10:00:00+00:00"}
        result, _ = analyze(snapshot)
        self.assertEqual(result["metrics"], baseline["metrics"])
        self.assertEqual(result["anomalies"], baseline["anomalies"])
        for text in (format_report(result), format_telegram_report(result)):
            self.assertIn("+3,58", text)
            self.assertIn("пересмотр", text)
            self.assertIn("2026-12-12", text)

    def test_old_version_is_not_replaced_by_duplicate_import(self):
        conn = sqlite3.connect(":memory:")
        first = datetime(2026, 3, 1, tzinfo=timezone.utc)
        store_vintage(conn, sample(), first)
        store_vintage(conn, sample(), datetime(2026, 3, 5, tzinfo=timezone.utc))
        self.assertEqual(conn.execute('SELECT COUNT(*) FROM sber_vintages').fetchone()[0], 1)
        self.assertEqual(conn.execute('SELECT observed_at FROM sber_vintages').fetchone()[0], first.isoformat())


class SberIndexHTTPTests(unittest.TestCase):
    """Реальный HTTP-транспорт: сервер проверяет заголовки полученного запроса."""

    def setUp(self):
        owner = self
        self.requests = 0
        self.responses = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                owner.requests += 1
                if (self.path != '/weekly.csv'
                        or not self.headers.get('User-Agent', '').startswith('prime-monitor/')
                        or self.headers.get('Accept') != 'text/csv'):
                    status, body = 403, b'Forbidden'
                else:
                    status, body = owner.responses.pop(0) if owner.responses else (200, sample())
                self.send_response(status)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = self.enterContext(HTTPServer(('127.0.0.1', 0), Handler))
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        self.url = f'http://127.0.0.1:{server.server_port}/weekly.csv'
        self.enterContext(patch('prime.sberindex.URL', self.url))
        self.enterContext(patch.dict(os.environ, {'no_proxy': '127.0.0.1', 'NO_PROXY': '127.0.0.1'}))

    def test_download_succeeds_where_default_python_request_is_rejected(self):
        # Воспроизводим прежний запрос, затем проверяем исправленный загрузчик.
        with self.assertRaises(HTTPError) as rejected:
            urlopen(self.url, timeout=2)
        self.assertEqual(rejected.exception.code, 403)
        rejected.exception.close()
        self.assertEqual(download_weekly(timeout=2, attempts=1), sample())
        self.assertEqual(self.requests, 2)

    def test_http_403_is_reported_without_retries(self):
        self.responses = [(403, b'Forbidden')]
        with self.assertLogs('prime.sberindex', level='WARNING'):
            with self.assertRaisesRegex(SberIndexError, 'HTTP 403'):
                download_weekly(timeout=2, attempts=3)
        self.assertEqual(self.requests, 1)

    def test_transient_server_error_retries_then_saves_valid_csv(self):
        self.responses = [(503, b'Unavailable'), (200, sample())]
        with sqlite3.connect(':memory:') as conn:
            with self.assertLogs('prime.sberindex', level='WARNING'):
                self.assertEqual(refresh_weekly(conn), {'refresh_status': 'ok'})
            self.assertEqual(report_context(conn, date(2026, 3, 2))['change_yoy_percent'], '2.5')
        self.assertEqual(self.requests, 2)


@unittest.skipUnless(os.environ.get('PRIME_TEST_LIVE_SBERINDEX') == '1',
                     'Включить реальный запрос: PRIME_TEST_LIVE_SBERINDEX=1')
class SberIndexLiveTests(unittest.TestCase):
    def test_official_endpoint_returns_parseable_weekly_data(self):
        """Обнаруживает изменения доступности и формата настоящего источника."""
        rows = parse_weekly(download_weekly(timeout=15, attempts=1))
        self.assertTrue(rows)
