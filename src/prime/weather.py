"""Исторические прогнозы Open-Meteo для контекста отчёта."""

from datetime import date, datetime, timedelta
import json
import logging
import math
import time
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import urlopen

logger = logging.getLogger(__name__)
URL = "https://previous-runs-api.open-meteo.com/v1/forecast"


def fetch_weather(start: date, end: date, timeout: float = 8, attempts: int = 3) -> dict:
    """Прогнозы для каждого дня [start, end); каждый час предсказан за 24 ч до него."""
    if start >= end or timeout <= 0 or attempts < 1:
        raise ValueError("Некорректный период, тайм-аут или число попыток")
    base = {"source": "Open-Meteo", "location": "Москва", "latitude": 55.7558,
            "longitude": 37.6173, "timezone": "UTC", "start_date": start,
            "end_date": end, "kind": "forecast_previous_day1", "model": "gfs_seamless"}
    params = {"latitude": base["latitude"], "longitude": base["longitude"],
              "start_date": start.isoformat(), "end_date": (end - timedelta(days=1)).isoformat(),
              "hourly": "temperature_2m_previous_day1,precipitation_previous_day1",
              "models": base["model"], "timezone": "GMT"}
    url = URL + "?" + urlencode(params)
    for attempt in range(attempts):
        try:
            with urlopen(url, timeout=timeout) as response:
                content = response.read(1_000_001)
            if len(content) > 1_000_000:
                raise ValueError("Слишком большой ответ")
            data = json.loads(content)
            if data.get("utc_offset_seconds") != 0:
                raise ValueError("Неверный часовой пояс прогноза")
            hourly = data["hourly"]
            times, temperatures, precipitation = (hourly[k] for k in
                ("time", "temperature_2m_previous_day1", "precipitation_previous_day1"))
            expected = [datetime.combine(start + timedelta(days=d), datetime.min.time()) + timedelta(hours=h)
                        for d in range((end-start).days) for h in range(24)]
            if len(times) != len(expected) or len(temperatures) != len(expected) or len(precipitation) != len(expected):
                raise ValueError("Неполный почасовой прогноз")
            days = []
            for i, moment in enumerate(expected):
                if datetime.fromisoformat(times[i]) != moment:
                    raise ValueError("Неверная дата или час прогноза")
                for value in (temperatures[i], precipitation[i]):
                    if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value):
                        raise ValueError("Недоступное значение прогноза")
                if precipitation[i] < 0:
                    raise ValueError("Некорректные осадки")
                if i % 24 == 0:
                    days.append({"date": moment.date(), "temperature_sum": 0.0, "precipitation_mm": 0.0})
                days[-1]["temperature_sum"] += temperatures[i]
                days[-1]["precipitation_mm"] += precipitation[i]
            for day in days:
                day["temperature_mean_c"] = round(day.pop("temperature_sum") / 24, 2)
                day["precipitation_mm"] = round(day["precipitation_mm"], 2)
            return {**base, "status": "ok", "days": days}
        except (URLError, OSError, TimeoutError, ValueError, TypeError, KeyError, OverflowError) as exc:
            logger.warning("Ошибка Open-Meteo, попытка %s/%s: %s", attempt + 1, attempts, type(exc).__name__)
            if attempt + 1 < attempts:
                time.sleep(0.2 * (attempt + 1))
    return {**base, "status": "unavailable", "days": []}
