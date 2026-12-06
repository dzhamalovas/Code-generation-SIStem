"""Исторический курс доллара Банка России: контекст, а не причина изменений выручки."""

from datetime import date, datetime
from decimal import Decimal, InvalidOperation
import logging
import time
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import urlopen
import xml.etree.ElementTree as ET

logger = logging.getLogger(__name__)
URL = "https://www.cbr.ru/scripts/XML_daily.asp"


def fetch_usd_rate(as_of: date, timeout: float = 5, attempts: int = 3) -> dict:
    if attempts < 1 or timeout <= 0:
        raise ValueError("attempts и timeout должны быть положительными")
    url = URL + "?" + urlencode({"date_req": as_of.strftime("%d/%m/%Y")})
    for attempt in range(attempts):
        try:
            with urlopen(url, timeout=timeout) as response:
                root = ET.fromstring(response.read())
            actual_date = datetime.strptime(root.attrib["Date"], "%d.%m.%Y").date()
            if actual_date > as_of:
                raise ValueError("Источник вернул курс из будущего")
            currency = next(item for item in root.findall("Valute") if item.findtext("CharCode") == "USD")
            nominal = int(currency.findtext("Nominal"))
            rate = Decimal(currency.findtext("Value").replace(",", ".")) / nominal
            if rate <= 0:
                raise ValueError("Некорректный курс")
            return {"status": "ok", "source": "CBR", "requested_date": as_of,
                    "rate_date": actual_date, "currency": "USD", "rub_per_usd": rate}
        except (URLError, TimeoutError, OSError, ET.ParseError, KeyError, StopIteration,
                ValueError, TypeError, InvalidOperation, ZeroDivisionError) as exc:
            logger.warning("Ошибка получения курса ЦБ, попытка %s/%s: %s", attempt + 1, attempts, type(exc).__name__)
            if attempt + 1 < attempts:
                time.sleep(0.2 * (attempt + 1))
    return {"status": "unavailable", "source": "CBR", "requested_date": as_of}
