from datetime import date, datetime, timezone
import io
import sqlite3
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from analytics_fixtures import make_snapshot
from prime.analysis import analyze
from prime.reporting import format_report
from prime.sberindex import SberIndexError, download_weekly, parse_weekly, report_context, store_vintage
from prime.telegram_format import format_telegram_report


def sample(value="2.5"):
    return (f'date;category;value\n2026-03-01;Продовольственные товары;{value}\n'
            '2026-03-08;Продовольственные товары;3.0\n').encode()


class SberIndexTests(unittest.TestCase):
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

    def test_rejected_request_has_clear_error_and_is_not_retried(self):
        error = HTTPError('https://example.invalid', 403, 'Forbidden', {}, io.BytesIO())
        with patch('prime.sberindex.urlopen', side_effect=error) as request:
            with self.assertRaisesRegex(SberIndexError, 'HTTP 403'):
                download_weekly()
        self.assertEqual(request.call_count, 1)

    def test_old_version_is_not_replaced_by_duplicate_import(self):
        conn = sqlite3.connect(":memory:")
        first = datetime(2026, 3, 1, tzinfo=timezone.utc)
        store_vintage(conn, sample(), first)
        store_vintage(conn, sample(), datetime(2026, 3, 5, tzinfo=timezone.utc))
        self.assertEqual(conn.execute('SELECT COUNT(*) FROM sber_vintages').fetchone()[0], 1)
        self.assertEqual(conn.execute('SELECT observed_at FROM sber_vintages').fetchone()[0], first.isoformat())
