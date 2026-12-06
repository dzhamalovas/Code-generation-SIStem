"""Производственный календарь России: исторические дни для контекста отчёта."""

import calendar
from datetime import date, timedelta
import logging
import time
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import urlopen

logger = logging.getLogger(__name__)
URL = "https://isdayoff.ru/api/getdata"


def fetch_calendar(start: date, end: date, timeout: float = 5, attempts: int = 3) -> dict:
    """Дни пятидневной рабочей недели за полуоткрытый период [start, end)."""
    if start >= end or timeout <= 0 or attempts < 1:
        raise ValueError("Некорректный период, тайм-аут или число попыток")
    result = {"source": "isdayoff.ru", "country": "RU", "start_date": start,
              "end_date": end, "week": "five_day"}
    years = {}
    for year in range(start.year, (end - timedelta(days=1)).year + 1):
        url = URL + "?" + urlencode({"year": year, "cc": "ru"})
        for attempt in range(attempts):
            try:
                with urlopen(url, timeout=timeout) as response:
                    raw = response.read(1000).decode("ascii").strip()
                if len(raw) != (366 if calendar.isleap(year) else 365) or not set(raw) <= {'0', '1'}:
                    raise ValueError("Некорректный годовой календарь")
                years[year] = raw
                break
            except (URLError, OSError, TimeoutError, UnicodeError, ValueError) as exc:
                logger.warning("Ошибка isdayoff.ru, год %s, попытка %s/%s: %s", year, attempt + 1, attempts, type(exc).__name__)
                if attempt + 1 < attempts:
                    time.sleep(0.2 * (attempt + 1))
        else:
            return {**result, "status": "unavailable", "days": []}
    days = []
    day = start
    while day < end:
        code = years[day.year][day.timetuple().tm_yday - 1]
        days.append({"date": day, "is_non_working": code == '1'})
        day += timedelta(days=1)
    return {**result, "status": "ok", "days": days}
