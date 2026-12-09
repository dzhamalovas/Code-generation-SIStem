"""Состояние инцидентов: одно событие — одно уведомление.

Хранятся не изменяемые счётчики, а результаты оценки правил за каждую дату
отчёта (`anomaly_evaluations`). Состояние инцидента на дату D каждый раз
выводится заново по оценкам строго до D, поэтому повторный запуск той же даты
даёт тот же `incident_id` и то же решение `notify`.

Правила состояния:
- срабатывание при закрытом инциденте открывает новый (`notify = True`);
- срабатывание при открытом продолжает его (`notify = False`);
- `incident_close_after` отчётов подряд без срабатывания закрывают инцидент;
- оценка, которую нельзя выполнить из-за проблем с данными (`evaluable = 0`),
  не продлевает и не закрывает инцидент;
- дата без записи о ключе считается отчётом без срабатывания.
"""

from __future__ import annotations

from datetime import date, timedelta
import sqlite3

LOOKBACK_DAYS = 120

SCHEMA = """
CREATE TABLE IF NOT EXISTS anomaly_evaluations (
    report_date TEXT NOT NULL,
    alert_key   TEXT NOT NULL,
    triggered   INTEGER NOT NULL,
    evaluable   INTEGER NOT NULL,
    PRIMARY KEY (report_date, alert_key)
)
"""


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(SCHEMA)


def _history(conn: sqlite3.Connection | None, report_date: date) -> dict[str, dict[date, tuple[bool, bool]]]:
    if conn is None:
        return {}
    ensure_schema(conn)
    start = report_date - timedelta(days=LOOKBACK_DAYS)
    rows = conn.execute(
        "SELECT report_date, alert_key, triggered, evaluable FROM anomaly_evaluations "
        "WHERE report_date >= ? AND report_date < ?", (start.isoformat(), report_date.isoformat())).fetchall()
    history: dict[str, dict[date, tuple[bool, bool]]] = {}
    for day, key, triggered, evaluable in rows:
        history.setdefault(key, {})[date.fromisoformat(day)] = (bool(triggered), bool(evaluable))
    return history


def members(ev) -> list[str]:
    """Ключи состояния оценки.

    Проблема данных затрагивает конкретные дни, и серия дней в окне меняется:
    растёт, когда пропуск продолжается, и укорачивается, когда старый день
    выходит из 14-дневного окна. Поэтому состояние ведётся по каждому дню
    (`data-day:2026-04-14`), а серия считается продолжением инцидента, если
    хотя бы один её день уже был в открытом инциденте.
    """
    days = ev.details.get("days") if ev.kind == "data_quality" else None
    return [f"data-day:{d}" for d in days] if days else [ev.key]


def _state(rows: dict[date, tuple[bool, bool]], report_date: date, close_after: int) -> date | None:
    """Дата открытия инцидента, открытого на момент report_date (по оценкам до неё), иначе None."""
    is_open, opened, clear = False, None, 0
    day = report_date - timedelta(days=LOOKBACK_DAYS)
    while day < report_date:
        triggered, evaluable = rows.get(day, (False, True))
        if triggered:
            if not is_open:
                is_open, opened = True, day
            clear = 0
        elif evaluable and is_open:
            clear += 1
            if clear >= close_after:
                is_open, opened, clear = False, None, 0
        day += timedelta(days=1)
    return opened if is_open else None


def resolve(conn: sqlite3.Connection | None, report_date: date, evaluations: list, close_after: int) -> list[dict]:
    """Добавить к сработавшим оценкам incident_id, opened_on и notify."""
    history = _history(conn, report_date)
    resolved = []
    for ev in evaluations:
        item = ev.as_dict()
        if not ev.triggered:
            item.update(incident_id=None, opened_on=None, notify=False)
            resolved.append(item)
            continue
        opened = [o for o in (_state(history.get(k, {}), report_date, close_after) for k in members(ev)) if o]
        opened_on = min(opened) if opened else report_date
        item.update(incident_id=f"{ev.key}@{opened_on.isoformat()}", opened_on=opened_on.isoformat(),
                    notify=not opened)
        resolved.append(item)
    return resolved


def last_trigger(conn: sqlite3.Connection | None, key: str, report_date: date, days: int) -> date | None:
    """Последняя дата отчёта в [report_date − days, report_date), когда срабатывал ключ."""
    if conn is None:
        return None
    ensure_schema(conn)
    row = conn.execute(
        "SELECT MAX(report_date) FROM anomaly_evaluations WHERE alert_key = ? AND triggered = 1 "
        "AND report_date >= ? AND report_date < ?",
        (key, (report_date - timedelta(days=days)).isoformat(), report_date.isoformat())).fetchone()
    return date.fromisoformat(row[0]) if row and row[0] else None


def store(conn: sqlite3.Connection, report_date: date, evaluations: list) -> None:
    """Заменить оценки даты отчёта (вызывать внутри общей транзакции сохранения)."""
    ensure_schema(conn)
    conn.execute("DELETE FROM anomaly_evaluations WHERE report_date = ?", (report_date.isoformat(),))
    rows = {}
    for ev in evaluations:
        for key in members(ev):
            triggered, evaluable = rows.get(key, (0, 1))
            rows[key] = (max(triggered, int(ev.triggered)), min(evaluable, int(ev.evaluable)))
    conn.executemany(
        "INSERT INTO anomaly_evaluations (report_date, alert_key, triggered, evaluable) VALUES (?, ?, ?, ?)",
        [(report_date.isoformat(), key, t, e) for key, (t, e) in rows.items()])
