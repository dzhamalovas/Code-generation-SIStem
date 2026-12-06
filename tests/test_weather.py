import io
import json
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from urllib.error import URLError

from prime.data import load_snapshot
from prime.storage import read_snapshot
from prime.weather import fetch_weather
from test_data import FakeEngine


def response_for(day):
    start = datetime.combine(day, datetime.min.time())
    return {"utc_offset_seconds": 0, "hourly": {"time": [(start + timedelta(hours=i)).isoformat(timespec='minutes') for i in range(24)],
                       "temperature_2m_previous_day1": [10.0] * 24,
                       "precipitation_previous_day1": [0.1] * 24}}


class WeatherTests(unittest.TestCase):
    def test_hourly_forecasts_aggregated_for_correct_day(self):
        day = date(2026, 8, 23)
        body = json.dumps(response_for(day)).encode()
        with patch('prime.weather.urlopen', return_value=io.BytesIO(body)) as request:
            result = fetch_weather(day, day + timedelta(days=1))
        self.assertEqual(result['status'], 'ok')
        self.assertEqual(result['days'][0], {'date': day, 'temperature_mean_c': 10.0, 'precipitation_mm': 2.4})
        self.assertIn('previous_day1', request.call_args.args[0])
        self.assertIn('models=gfs_seamless', request.call_args.args[0])

    def test_missing_or_future_hour_rejected(self):
        day = date(2026, 8, 23)
        for kind in ('missing', 'future'):
            response = response_for(day)
            if kind == 'missing':
                response['hourly']['precipitation_previous_day1'][0] = None
            else:
                response['hourly']['time'][-1] = '2026-08-24T00:00'
            with patch('prime.weather.urlopen', return_value=io.BytesIO(json.dumps(response).encode())):
                self.assertEqual(fetch_weather(day, day + timedelta(days=1), attempts=1)['status'], 'unavailable')

    def test_weather_failure_does_not_block_snapshot(self):
        with tempfile.TemporaryDirectory() as directory, \
             patch('prime.weather.urlopen', side_effect=URLError('offline')) as request, \
             patch('prime.weather.time.sleep'), \
             patch('prime.data.fetch_usd_rate', return_value={'status': 'ok'}), \
             patch('prime.data.fetch_calendar', return_value={'status': 'ok'}):
            path = Path(directory) / 'data.sqlite3'
            result = load_snapshot(date(2026, 8, 24), path, engine=FakeEngine())
            self.assertEqual(request.call_count, 3)
            self.assertEqual(result['weather']['status'], 'unavailable')
            self.assertEqual(read_snapshot(path, date(2026, 8, 24))['weather']['status'], 'unavailable')


if __name__ == '__main__':
    unittest.main()
