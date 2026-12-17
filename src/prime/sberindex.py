"""Выгрузка СберИндекса с сохранением времени получения каждой версии."""

from __future__ import annotations

import csv
from datetime import date, datetime, time, timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import io
import json
import ssl
import time as clock
import logging
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import truststore

URL = "https://sberindex.ru/api/dataset/deprecated/csv/ru/ver-izmenenie-trat-po-kategoriyam.csv"
MAX_BYTES = 10_000_000
CATEGORY = "Продовольственные товары"
logger = logging.getLogger(__name__)


class SberIndexError(RuntimeError):
    """Ошибка получения или разбора выгрузки без содержимого ответа."""


def download_weekly(timeout: float = 15, attempts: int = 3) -> bytes:
    if timeout <= 0 or attempts < 1:
        raise ValueError("Тайм-аут и число попыток должны быть положительными")
    request = Request(URL, headers={
        "User-Agent": "prime-monitor/0.1 (educational analytics; CSV client)",
        "Accept": "text/csv",
    })
    for attempt in range(attempts):
        try:
            context = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            with urlopen(request, timeout=timeout, context=context) as response:
                raw = response.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                raise SberIndexError("Выгрузка СберИндекса превышает допустимый размер.")
            return raw
        except HTTPError as exc:
            logger.warning("СберИндекс: HTTP %s, попытка %s/%s", exc.code, attempt + 1, attempts)
            if exc.code < 500 or attempt + 1 == attempts:
                raise SberIndexError(f"СберИндекс отклонил запрос: HTTP {exc.code}.") from None
        except (URLError, OSError, TimeoutError) as exc:
            logger.warning("СберИндекс: %s, попытка %s/%s", type(exc).__name__, attempt + 1, attempts)
            if attempt + 1 == attempts:
                raise SberIndexError(f"Не удалось получить данные СберИндекса ({type(exc).__name__}).") from None
        clock.sleep(0.2 * (attempt + 1))
    raise SberIndexError("Не удалось получить данные СберИндекса.")


def parse_weekly(raw: bytes) -> list[dict]:
    if len(raw) > MAX_BYTES:
        raise SberIndexError("Выгрузка СберИндекса превышает допустимый размер.")
    try:
        reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig")), delimiter=";")
        if reader.fieldnames != ["date", "category", "value"]:
            raise ValueError("Неожиданные столбцы")
        rows, keys = [], set()
        for row in reader:
            if not row["value"].strip():
                continue
            day = date.fromisoformat(row["date"].strip())
            category = row["category"].strip()
            value = Decimal(row["value"].strip())
            key = (day, category)
            if day.weekday() != 6 or not category or not value.is_finite() or key in keys:
                raise ValueError("Некорректная или повторная запись")
            keys.add(key)
            rows.append({"week_end": day.isoformat(), "category": category, "change_yoy_percent": str(value)})
        if not rows or not any(row["category"] == CATEGORY for row in rows):
            raise ValueError("Нет данных категории продуктов")
        return rows
    except (UnicodeError, KeyError, AttributeError, ValueError, InvalidOperation, csv.Error, TypeError):
        raise SberIndexError("Выгрузка СберИндекса имеет неожиданный формат.") from None


def store_vintage(conn, raw: bytes, observed_at: datetime | None = None) -> dict:
    rows = parse_weekly(raw)
    observed = observed_at or datetime.now(timezone.utc)
    if observed.tzinfo is None or observed > datetime.now(timezone.utc):
        raise SberIndexError("Время получения должно быть известно и не может быть в будущем.")
    observed = observed.astimezone(timezone.utc)
    digest = sha256(raw).hexdigest()
    conn.execute("CREATE TABLE IF NOT EXISTS sber_vintages ("
                 "sha256 TEXT PRIMARY KEY, observed_at TEXT NOT NULL, payload TEXT NOT NULL)")
    conn.execute("INSERT OR IGNORE INTO sber_vintages VALUES (?, ?, ?)",
                 (digest, observed.isoformat(), json.dumps(rows, ensure_ascii=False)))
    stored_at = conn.execute("SELECT observed_at FROM sber_vintages WHERE sha256 = ?", (digest,)).fetchone()[0]
    return {"observed_at": stored_at, "sha256": digest, "rows": len(rows)}


def refresh_weekly(conn) -> dict:
    """Обновить выгрузку; при сетевом сбое или неверном CSV сохранить кэш."""
    try:
        saved = store_vintage(conn, download_weekly())
    except SberIndexError as exc:
        logger.warning("СберИндекс не обновлён; используем сохранённые данные: %s", exc)
        return {"refresh_status": "unavailable"}
    logger.info("СберИндекс обновлён: %s строк, версия %s", saved["rows"], saved["observed_at"])
    return {"refresh_status": "ok"}


def report_context(conn, report_date: date, category: str = CATEGORY) -> dict:
    """Предпочитать доступную к дате версию; иначе явно пометить позднюю."""
    exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sber_vintages'").fetchone()
    if not exists:
        return {"status": "missing"}
    cutoff = datetime.combine(report_date, time.min, tzinfo=timezone.utc).isoformat()
    vintage = conn.execute("SELECT observed_at, payload FROM sber_vintages WHERE observed_at < ? "
                           "ORDER BY observed_at DESC LIMIT 1", (cutoff,)).fetchone()
    status = "ok"
    if not vintage:
        vintage = conn.execute("SELECT observed_at, payload FROM sber_vintages "
                               "ORDER BY observed_at DESC LIMIT 1").fetchone()
        status = "retrospective"
    if not vintage:
        return {"status": "missing"}
    observed_day = datetime.fromisoformat(vintage[0]).date().isoformat()
    rows = [row for row in json.loads(vintage[1]) if row["category"] == category
            and row["week_end"] < report_date.isoformat() and row["week_end"] < observed_day]
    if not rows:
        return {"status": "no_period"}
    result = max(rows, key=lambda row: row["week_end"])
    return {"status": status, "observed_at": vintage[0], **result}
