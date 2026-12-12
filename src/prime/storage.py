"""Атомарное хранение срезов по дате отчёта в SQLite."""

from contextlib import closing
from datetime import date, datetime
from decimal import Decimal
import json
from pathlib import Path
import sqlite3


def _json_default(value):
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)  # Деньги не преобразуем в float.
    raise TypeError(f"Неподдерживаемый тип: {type(value).__name__}")


def write_snapshot(conn: sqlite3.Connection, report_date: date, snapshot: dict) -> None:
    """Записать срез в транзакции вызывающего кода."""
    payload = json.dumps(snapshot, default=_json_default, ensure_ascii=False)
    conn.execute("CREATE TABLE IF NOT EXISTS snapshots (report_date TEXT PRIMARY KEY, payload TEXT NOT NULL)")
    conn.execute("INSERT INTO snapshots (report_date, payload) VALUES (?, ?) "
                 "ON CONFLICT(report_date) DO UPDATE SET payload = excluded.payload",
                 (report_date.isoformat(), payload))


def save_snapshot(path, report_date: date, snapshot: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    # closing: на Windows незакрытое соединение держит файл (например, во временной папке тестов).
    with closing(sqlite3.connect(path)) as conn, conn:
        write_snapshot(conn, report_date, snapshot)


def read_snapshot_from(conn: sqlite3.Connection, report_date: date) -> dict | None:
    row = conn.execute("SELECT payload FROM snapshots WHERE report_date = ?", (report_date.isoformat(),)).fetchone()
    return json.loads(row[0]) if row else None


def read_snapshot(path, report_date: date) -> dict | None:
    # Не создаём пустую БД при попытке прочитать ещё не загруженный отчёт.
    if not Path(path).is_file():
        return None
    with closing(sqlite3.connect(path)) as conn:
        return read_snapshot_from(conn, report_date)
