import io
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch
from urllib.error import URLError

from prime.calendar_api import fetch_calendar
from prime.data import load_snapshot
from prime.storage import read_snapshot
from test_data import FakeEngine


class CalendarTests(unittest.TestCase):
    def test_cross_year_and_period_bounds(self):
        a = '0' * 364 + '1'
        b = '10' + '0' * 363
        with patch('prime.calendar_api.urlopen', side_effect=[io.BytesIO(a.encode()), io.BytesIO(b.encode())]):
            result = fetch_calendar(date(2025, 12, 31), date(2026, 1, 3))
        self.assertEqual(result['status'], 'ok')
        self.assertEqual([(x['date'].isoformat(), x['is_non_working']) for x in result['days']],
                         [('2025-12-31', True), ('2026-01-01', True), ('2026-01-02', False)])

    def test_invalid_year_data_rejected(self):
        with patch('prime.calendar_api.urlopen', return_value=io.BytesIO(b'0' * 364)):
            self.assertEqual(fetch_calendar(date(2026, 1, 1), date(2026, 1, 2), attempts=1)['status'], 'unavailable')

    def test_failure_does_not_block_snapshot(self):
        with tempfile.TemporaryDirectory() as directory, \
             patch('prime.calendar_api.urlopen', side_effect=URLError('offline')) as request, \
             patch('prime.calendar_api.time.sleep'), \
             patch('prime.data.fetch_usd_rate', return_value={'status': 'ok'}), \
             patch('prime.data.fetch_weather', return_value={'status': 'ok'}):
            path = Path(directory) / 'data.sqlite3'
            report = date(2026, 8, 24)
            result = load_snapshot(report, path, engine=FakeEngine())
            self.assertEqual(request.call_count, 3)
            self.assertEqual(result['calendar']['status'], 'unavailable')
            self.assertEqual(read_snapshot(path, report)['calendar']['status'], 'unavailable')


if __name__ == '__main__':
    unittest.main()
