"""Аналитика отчёта: проверки → метрики → факторный анализ → аномалии.

Интерфейс для отчёта и дашборда (часть Александра):

    from prime.analysis import run_analysis
    result = run_analysis(date(2026, 8, 24), "data/prime.sqlite3", chart_dir="reports")

`result` — словарь, готовый к JSON (формат — в README, раздел «Результат
аналитики»). `result["alerts_to_send"]` — только новые инциденты; у каждого
стабильный `incident_id`, по которому отправка защищается от повторов.
Результаты сохраняются в той же SQLite, что и срезы, в таблицах
`analysis_results`, `analysis_metrics`, `analysis_checks`, `analysis_anomalies`
и `anomaly_evaluations`; запись за дату отчёта атомарно заменяется.

Командная строка (срез уже загружен через `python -m prime.load_data`):

    python -m prime.analysis --date 2026-08-24 [--chart-dir reports] [--json out.json]
"""

from __future__ import annotations

import argparse
from contextlib import closing
from datetime import date, datetime, timezone
import json
import logging
import sys
from pathlib import Path
import sqlite3

from prime import incidents
from prime.anomalies import evaluate
from prime.daydata import build_window
from prime.factors import weekly_factor_analysis
from prime.market_context import analyze_market
from prime.metrics import METRIC_TITLES, period_metrics, period_raw, rub
from prime.quality import FAIL, WARN, report_view, run_checks
from prime.storage import read_snapshot
from prime.thresholds import AnalyticsConfig

logger = logging.getLogger(__name__)
RESULT_VERSION = 1

LIMITATIONS = [
    "Статусы платежей и канал владельца взяты из текущего снимка: история изменений не подтверждена, "
    "поэтому отсутствие данных из будущего по этим атрибутам не доказано.",
    "Сумма success — сумма успешных платежей по текущему статусу, а не подтверждённая чистая выручка; "
    "refunded показывается отдельно и не вычитается повторно.",
    "Возможные повторные списания помечаются, но не исключаются из метрик; при доле выше порога "
    "(по умолчанию 2 %) день признаётся недостоверным.",
    "Завершения считаются по ended_at и не равны заявкам на отмену; причина завершения не используется.",
    "Погода и производственный календарь — исследовательский контекст, не основание для алёртов.",
]


def _warnings_by_metric(checks) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for check in checks:
        if check.status == WARN:
            for metric in check.affects:
                out.setdefault(metric, []).append(check.check_id)
    return out


CAUSE_LOOKBACK_DAYS = 14


def _link_consequences(anomalies: list[dict], conn, report_date: date) -> None:
    """Связать падение выручки с недавним всплеском завершений.

    Массовые завершения сокращают платящую базу, и выручка падает в
    следующие дни (так было после 22–23.08.2026). Это отдельное наблюдение
    со своим уведомлением, но в нём указывается вероятная причина, чтобы
    руководитель не искал её заново. Причинность не доказывается.
    """
    current = any(a["key"] == "business:ended_spike" and a["triggered"] for a in anomalies)
    cause = report_date if current else incidents.last_trigger(
        conn, "business:ended_spike", report_date, CAUSE_LOOKBACK_DAYS)
    if cause is None:
        return
    for a in anomalies:
        if a["key"] == "business:revenue_down" and a["triggered"]:
            a["related"] = {"key": "business:ended_spike", "last_triggered_report": cause.isoformat()}
            a["message"] += (f"; возможная причина — всплеск завершений подписок "
                             f"(срабатывал в отчёте за {cause.isoformat()})")


def analyze(snapshot: dict, cfg: AnalyticsConfig | None = None, conn: sqlite3.Connection | None = None) -> tuple[dict, list]:
    """Рассчитать результат по срезу. conn нужен только для истории инцидентов."""
    cfg = cfg or AnalyticsConfig()
    window = build_window(snapshot)
    checks, assessments, unreliable = run_checks(snapshot, window, cfg)
    warnings = _warnings_by_metric(checks)
    weekly_invalid = any(c.check_id == "weekly_distinct" and c.status == FAIL for c in checks)

    target = [window.target_day]
    metrics = {
        "day": period_metrics(window, target, unreliable, warnings),
        "current_week": period_metrics(window, window.current_week, unreliable, warnings,
                                       window.weekly_paying.get("current"), weekly_invalid),
        "previous_week": period_metrics(window, window.previous_week, unreliable, warnings,
                                        window.weekly_paying.get("previous"), weekly_invalid),
    }
    daily_series = []
    for d in window.window_days:
        m = period_metrics(window, [d], unreliable, warnings)
        daily_series.append({"day": d.isoformat(), "reliable": d not in unreliable,
                             "problems": unreliable.get(d, []),
                             **{name: m[name]["value"] for name in METRIC_TITLES},
                             "observed_revenue": m["revenue"]["observed"]})

    factor = weekly_factor_analysis(
        metrics["previous_week"], metrics["current_week"],
        period_raw(window, window.previous_week, window.weekly_paying.get("previous")),
        period_raw(window, window.current_week, window.weekly_paying.get("current")))

    evaluations = evaluate(window, checks, unreliable, cfg)
    anomalies = incidents.resolve(conn, window.report_date, evaluations, cfg.incident_close_after)
    _link_consequences(anomalies, conn, window.report_date)

    failed = [c for c in checks if c.status == FAIL]
    data_status = ("unreliable" if window.target_day in unreliable or failed
                   else "warning" if any(c.status == WARN for c in checks) else "ok")
    result = {
        "version": RESULT_VERSION,
        "report_date": window.report_date.isoformat(),
        "target_day": window.target_day.isoformat(),
        "periods": {"day": [window.target_day.isoformat(), window.report_date.isoformat()],
                    "current_week": [window.current_week[0].isoformat(), window.report_date.isoformat()],
                    "previous_week": [window.previous_week[0].isoformat(), window.current_week[0].isoformat()]},
        "timezone": "UTC",
        "data_status": data_status,
        "target_day_reliable": window.target_day not in unreliable,
        "baseline_available": window.has_baseline,
        "checks": [c.as_dict() for c in checks],
        "metric_titles": METRIC_TITLES,
        "metrics": metrics,
        "daily_series": daily_series,
        "factor_analysis": factor,
        "anomalies": anomalies,
        "alerts_to_send": [a for a in anomalies if a["notify"]],
        "market_context": analyze_market(snapshot, cfg, checks),
        "external_context": {
            "weather_status": (snapshot.get("weather") or {}).get("status"),
            "calendar_status": (snapshot.get("calendar") or {}).get("status"),
            "sberindex": snapshot.get("sberindex") or {"status": "missing"},
            "note": "Погода и календарь — исследовательский контекст: историческая доступность их версий "
                    "не подтверждена, в правилах аномалий не используются.",
        },
        "assumptions": snapshot.get("assumptions"),
        "limitations": LIMITATIONS,
        "thresholds": cfg.__dict__.copy(),
    }
    if not window.has_baseline:
        result["limitations"] = LIMITATIONS + [
            "Срез загружен без baseline_*: база правил ограничена 13 днями окна, "
            "часть правил может быть не оценена."]
    return result, evaluations


SCHEMA = [
    "CREATE TABLE IF NOT EXISTS analysis_results (report_date TEXT PRIMARY KEY, created_at TEXT NOT NULL, "
    "data_status TEXT NOT NULL, payload TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS analysis_metrics (report_date TEXT NOT NULL, period TEXT NOT NULL, "
    "metric TEXT NOT NULL, value TEXT, observed TEXT, status TEXT NOT NULL, "
    "PRIMARY KEY (report_date, period, metric))",
    "CREATE TABLE IF NOT EXISTS analysis_checks (report_date TEXT NOT NULL, check_id TEXT NOT NULL, "
    "status TEXT NOT NULL, message TEXT NOT NULL, PRIMARY KEY (report_date, check_id))",
    "CREATE TABLE IF NOT EXISTS analysis_anomalies (report_date TEXT NOT NULL, alert_key TEXT NOT NULL, "
    "kind TEXT NOT NULL, rule TEXT NOT NULL, triggered INTEGER NOT NULL, evaluable INTEGER NOT NULL, "
    "notify INTEGER NOT NULL, incident_id TEXT, severity TEXT, message TEXT, "
    "PRIMARY KEY (report_date, alert_key))",
]


def _cell(value) -> str | None:
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False) if isinstance(value, dict) else str(value)


def save_analysis(conn: sqlite3.Connection, result: dict, evaluations: list) -> None:
    """Атомарно заменить все результаты за дату отчёта."""
    with conn:
        write_analysis(conn, result, evaluations)


def write_analysis(conn: sqlite3.Connection, result: dict, evaluations: list) -> None:
    """Заменить результаты в транзакции вызывающего кода."""
    report = result["report_date"]
    for statement in SCHEMA:
        conn.execute(statement)
    for table in ("analysis_results", "analysis_metrics", "analysis_checks", "analysis_anomalies"):
        conn.execute(f"DELETE FROM {table} WHERE report_date = ?", (report,))
    conn.execute("INSERT INTO analysis_results VALUES (?, ?, ?, ?)",
                 (report, datetime.now(timezone.utc).isoformat(timespec="seconds"), result["data_status"],
                  json.dumps(result, ensure_ascii=False)))
    conn.executemany("INSERT INTO analysis_metrics VALUES (?, ?, ?, ?, ?, ?)", [
        (report, period, name, _cell(m["value"]), _cell(m["observed"]), m["status"])
        for period, values in result["metrics"].items() for name, m in values.items()])
    conn.executemany("INSERT INTO analysis_checks VALUES (?, ?, ?, ?)",
                     [(report, c["check_id"], c["status"], c["message"]) for c in result["checks"]])
    conn.executemany("INSERT INTO analysis_anomalies VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", [
        (report, a["key"], a["kind"], a["rule"], int(a["triggered"]), int(a["evaluable"]), int(a["notify"]),
         a["incident_id"], a["severity"], a["message"]) for a in result["anomalies"]])
    incidents.store(conn, date.fromisoformat(report), evaluations)


def read_analysis(path, report_date: date) -> dict | None:
    if not Path(path).is_file():
        return None
    with closing(sqlite3.connect(path)) as conn:
        try:
            row = conn.execute("SELECT payload FROM analysis_results WHERE report_date = ?",
                               (report_date.isoformat(),)).fetchone()
        except sqlite3.OperationalError:
            return None
    return json.loads(row[0]) if row else None


def run_analysis(report_date: date, storage="data/prime.sqlite3", cfg: AnalyticsConfig | None = None,
                 chart_dir=None, save: bool = True) -> dict:
    """Прочитать срез, рассчитать, сохранить и при возможности построить каскад."""
    snapshot = read_snapshot(storage, report_date)
    if snapshot is None:
        raise LookupError(f"Срез за {report_date} не найден в {storage}; сначала выполните загрузку")
    with closing(sqlite3.connect(storage)) as conn:
        result, evaluations = analyze(snapshot, cfg, conn)
        if chart_dir and result["factor_analysis"].get("status") in ("ok", "warning"):
            from prime.charts import render_waterfall

            chart = render_waterfall(result["factor_analysis"], Path(chart_dir) / f"waterfall_{report_date}.png")
            result["factor_analysis"]["chart_path"] = str(chart)
        if save:
            save_analysis(conn, result, evaluations)
    checks = {c["status"] for c in result["checks"]}
    logger.info("Аналитика за %s: данные %s; проверки %s; аномалий сработало %s, новых уведомлений %s",
                report_date, result["data_status"], sorted(checks),
                sum(a["triggered"] for a in result["anomalies"]), len(result["alerts_to_send"]))
    return result


def format_summary(result: dict) -> str:
    """Короткая текстовая сводка для консоли и запасного вывода без Telegram."""
    result = report_view(result)
    day = result["metrics"]["day"]
    week = result["metrics"]["current_week"]

    def show(m):
        if m["value"] is None:
            return "н/д" if m["status"] == "undefined" else "недостоверно"
        return str(m["value"])

    lines = [f"ПРАЙМ, отчёт за {result['report_date']} (день {result['target_day']}, UTC); "
             f"данные: {result['data_status']}"]
    for name in ("revenue", "success_payments", "avg_success_payment", "paying_subscriptions",
                 "failed_share", "ended_subscriptions"):
        lines.append(f"  {result['metric_titles'][name]}: день {show(day[name])}, неделя {show(week[name])}")
    factor = result["factor_analysis"]
    if factor.get("status") in ("ok", "warning"):
        parts = "; ".join(f"{c['title']} {rub(c['value'], sign=True)}" for c in factor["contributions"])
        lines.append(f"  Выручка неделя к неделе: {rub(factor['delta'], sign=True)} ({parts})")
    else:
        lines.append(f"  Факторный анализ недоступен: {factor.get('reason')}")
    bad = [c for c in result["checks"] if c["status"] in (FAIL, WARN)]
    for c in bad:
        lines.append(f"  [{c['status']}] {c['title']}: {c['message']}")
    for a in result["anomalies"]:
        if a["triggered"]:
            mark = "НОВОЕ" if a["notify"] else "продолжается"
            lines.append(f"  ! {a['title']} ({mark}, {a['incident_id']}): {a['message']}")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Аналитика ПРАЙМ по сохранённому срезу")
    parser.add_argument("--date", required=True, type=date.fromisoformat)
    parser.add_argument("--storage", default="data/prime.sqlite3")
    parser.add_argument("--chart-dir", default=None, help="Папка для PNG каскадной диаграммы")
    parser.add_argument("--json", default=None, help="Сохранить полный результат в JSON-файл")
    parser.add_argument("--no-save", action="store_true", help="Не записывать результат в SQLite")
    args = parser.parse_args(argv)
    # Консоль Windows (cp1251) не знает символ ₽: не падаем, а заменяем его.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    Path("logs").mkdir(exist_ok=True)
    logging.basicConfig(filename="logs/analysis.log", level=logging.INFO, encoding="utf-8",
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        result = run_analysis(args.date, args.storage, chart_dir=args.chart_dir, save=not args.no_save)
    except (LookupError, ValueError) as exc:
        logging.error("Аналитика не выполнена: %s", exc)
        parser.exit(1, f"Аналитика не выполнена: {exc}\n")
    if args.json:
        Path(args.json).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(format_summary(result))


if __name__ == "__main__":
    main()
