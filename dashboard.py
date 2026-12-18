"""Дашборд ПРАЙМ по сохранённой витрине SQLite."""

from contextlib import closing
from datetime import date, timedelta
import json
import os
from pathlib import Path
import sqlite3

import altair as alt
import pandas as pd
import streamlit as st

from prime.charts import DECREASE, INCREASE, TOTAL, waterfall_points
from prime.quality import report_view
from prime.reporting import number, show_value


METRIC_STATUSES = {
    "ok": "Достоверно", "warning": "С предупреждением",
    "unreliable": "Недостоверно", "undefined": "Нет значения",
}
CHECK_STATUSES = {"pass": "Пройдена", "warn": "Предупреждение", "fail": "Ошибка", "skipped": "Не выполнена"}
ANOMALY_KINDS = {"business": "Бизнес-аномалия", "data_quality": "Качество данных"}


def load_saved_reports(storage: Path) -> dict[date, dict]:
    """Прочитать одну согласованную выборку уже рассчитанных отчётов."""
    if not storage.is_file():
        return {}
    with closing(sqlite3.connect(storage.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        has_results = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'analysis_results'"
        ).fetchone()
        if not has_results:
            return {}
        rows = conn.execute("SELECT report_date, payload FROM analysis_results ORDER BY report_date")
        return {date.fromisoformat(day): report_view(json.loads(payload)) for day, payload in rows}


def saved_metric_entries(reports: dict[date, dict], period: str, metric: str) -> dict[date, tuple[date, dict]]:
    if period != "day":
        return {day: (day, result["metrics"][period][metric]) for day, result in reports.items()}

    entries = {}
    for report_day, result in sorted(reports.items()):
        target_day = date.fromisoformat(result["target_day"])
        entries.setdefault(target_day, (report_day, result["metrics"]["day"][metric]))
        for row in result["daily_series"]:
            day = date.fromisoformat(row["day"])
            entry = {"value": row.get(metric), "status": "saved" if row["reliable"] else "unreliable"}
            # Для пересекающихся окон оставляем самый ранний отчёт, где уже был этот день.
            entries.setdefault(day, (report_day, entry))
    return entries


def metric_points(reports: dict[date, dict], period: str, metric: str) -> list[dict]:
    points = []
    previous_day = None
    segment = 0
    for day, (report_day, entry) in sorted(saved_metric_entries(reports, period, metric).items()):
        if entry["value"] is None or entry["status"] not in ("ok", "warning", "saved"):
            continue
        if previous_day is None or day - previous_day != timedelta(days=1):
            segment += 1
        value = float(entry["value"])
        points.append({
            "day": day.isoformat(),
            "report_day": report_day.isoformat(),
            "value": value * 100 if metric == "failed_share" else value,
            "display": number(metric, entry["value"]),
            "status": "Сохранённое значение" if entry["status"] == "saved" else METRIC_STATUSES[entry["status"]],
            "segment": segment,
        })
        previous_day = day
    return points


def metric_chart(points: list[dict], title: str, period: str) -> alt.Chart:
    date_title = "День данных" if period == "day" else "Дата отчёта"
    tooltip = [alt.Tooltip("day:T", title=date_title, format="%d.%m.%Y")]
    if period == "day":
        tooltip.append(alt.Tooltip("report_day:T", title="Отчёт-источник", format="%d.%m.%Y"))
    tooltip.extend((alt.Tooltip("display:N", title=title), alt.Tooltip("status:N", title="Статус значения")))

    return alt.Chart(pd.DataFrame(points)).mark_line(
        color="#087F73", strokeWidth=2.5, point={"filled": True, "size": 65},
    ).encode(
        x=alt.X("day:T", title=f"{date_title} · UTC",
                scale=alt.Scale(type="utc"), axis=alt.Axis(format="%d.%m")),
        y=alt.Y("value:Q", title=title, scale=alt.Scale(zero=False)),
        detail=alt.Detail("segment:N"),
        tooltip=tooltip,
    ).properties(height=290)


def show_metrics(reports: dict[date, dict], result: dict) -> None:
    st.subheader("Динамика показателей")
    titles = result["metric_titles"]
    metric_column, period_column = st.columns((2, 1))
    with metric_column:
        metric = st.selectbox("Показатель", list(titles), format_func=titles.__getitem__, key="chart_metric")
    periods = {"day": "День", "current_week": "Последние 7 дней"}
    with period_column:
        period = st.radio("Период", list(periods), format_func=periods.__getitem__, horizontal=True, key="chart_period")

    points = metric_points(reports, period, metric)
    if points:
        title = f"{titles[metric]}, %" if metric == "failed_share" else titles[metric]
        if period == "day":
            st.caption(f"Дневных значений — {len(points)} · из выбранных отчётов")
        else:
            st.caption(f"Недельных значений — {len(points)} · по одному за сохранённый отчёт")
        st.altair_chart(metric_chart(points, title, period), width="stretch",
                        alt="Динамика по сохранённым отчётам. При пропуске даты линия прерывается.")
    else:
        st.info("В выбранном диапазоне нет достоверных значений этого показателя.")

    st.subheader("Метрики выбранного отчёта")
    rows = [
        {"Показатель": title,
         "День": show_value(name, result["metrics"]["day"][name]),
         "Последние 7 дней": show_value(name, result["metrics"]["current_week"][name]),
         "Предыдущие 7 дней": show_value(name, result["metrics"]["previous_week"][name])}
        for name, title in titles.items()
    ]
    st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch",
                 column_config={"Показатель": st.column_config.TextColumn(width="large")})


def show_quality(result: dict) -> None:
    st.subheader("Проверки выбранного отчёта")
    checks = result["checks"]
    summary = (("pass", "Пройдено"), ("warn", "Предупреждения"), ("fail", "Ошибки"),
               ("skipped", "Не выполнено"))
    columns = st.columns(len(summary))
    for column, (status, title) in zip(columns, summary):
        column.metric(title, sum(check["status"] == status for check in checks))

    show = st.checkbox("Только предупреждения и ошибки", key="issues_only")
    rows = [
        {"Проверка": check["title"], "Статус": CHECK_STATUSES[check["status"]],
         "Результат": check["message"], "Действие": check["action"]}
        for check in checks if not show or check["status"] in ("warn", "fail")
    ]
    if rows:
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch",
                     column_config={
                         "Проверка": st.column_config.TextColumn(width="medium"),
                         "Результат": st.column_config.TextColumn(width="large"),
                         "Действие": st.column_config.TextColumn(width="large"),
                     })
    else:
        st.info("Предупреждений и ошибок нет.")


def show_anomalies(reports: dict[date, dict]) -> None:
    st.subheader("История аномалий")
    kinds = {"all": "Все", **ANOMALY_KINDS}
    kind = st.selectbox("Тип события", list(kinds), format_func=kinds.__getitem__, key="anomaly_kind")
    rows = [
        {"Дата отчёта": report_day, "Событие": alert["title"], "Тип": ANOMALY_KINDS[alert["kind"]],
         "Статус": "Новая" if alert.get("notify") else "Продолжается", "Описание": alert["message"]}
        for report_day, result in reversed(reports.items())
        for alert in result["anomalies"] if alert["triggered"] and (kind == "all" or alert["kind"] == kind)
    ]
    if rows:
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch",
                     column_config={
                         "Дата отчёта": st.column_config.DateColumn(format="DD.MM.YYYY"),
                         "Событие": st.column_config.TextColumn(width="medium"),
                         "Описание": st.column_config.TextColumn(width="large"),
                     })
    else:
        st.info("За выбранные даты нет аномалий этого типа.")


def factor_chart(points: list[dict]) -> alt.LayerChart:
    labels = [point["label"] for point in points]
    frame = pd.DataFrame([
        {**point, "start": float(point["start"]), "end": float(point["end"]),
         "display": number("revenue", point["value"], change=True) + " ₽"}
        for point in points
    ])
    baseline = alt.Chart(pd.DataFrame({"zero": [0]})).mark_rule(color="#79909C").encode(y=alt.Y("zero:Q", title=None))
    bars = alt.Chart(frame).mark_bar(cornerRadius=4, size=48).encode(
        x=alt.X("label:N", title=None, sort=labels, axis=alt.Axis(labelAngle=-10, labelLimit=190)),
        y=alt.Y("start:Q", title="Вклад, ₽"),
        y2="end:Q",
        color=alt.Color("kind:N", scale=alt.Scale(domain=["increase", "decrease", "total"],
                                                range=[INCREASE, DECREASE, TOTAL]), legend=None),
        tooltip=[alt.Tooltip("label:N", title="Фактор"), alt.Tooltip("display:N", title="Вклад")],
    )
    return (baseline + bars).properties(height=305)


def show_factors(result: dict) -> None:
    st.subheader("Изменение суммы успешных платежей")
    factor = result["factor_analysis"]
    if factor["status"] not in ("ok", "warning"):
        st.info(f"Факторный анализ недоступен. {factor['reason']}")
        return
    if factor["status"] == "warning":
        st.warning(factor["reason"])

    week_before, week_now, change = st.columns(3)
    week_before.metric("Предыдущие 7 дней", number("revenue", factor["previous"]["revenue"]).removesuffix(",00") + " ₽")
    week_now.metric("Последние 7 дней", number("revenue", factor["current"]["revenue"]).removesuffix(",00") + " ₽")
    change.metric("Изменение", number("revenue", factor["delta"], change=True).removesuffix(",00") + " ₽")

    points = waterfall_points(factor)
    st.altair_chart(factor_chart(points), width="stretch", alt="Каскад вкладов факторов в недельное изменение.")
    st.dataframe(pd.DataFrame([
        {"Фактор": point["label"], "Вклад": number("revenue", point["value"], change=True) + " ₽"}
        for point in points
    ]), hide_index=True, width="stretch")


def main() -> None:
    st.set_page_config(page_title="Мониторинг ПРАЙМ", page_icon="📊", layout="wide")
    st.title("Мониторинг ПРАЙМ")
    storage = Path(os.environ.get("PRIME_DASHBOARD_STORAGE", "data/prime.sqlite3"))
    try:
        reports = load_saved_reports(storage)
    except (sqlite3.Error, ValueError):
        st.error("Не удалось прочитать сохранённые результаты. Проверьте путь к SQLite и состояние файла.")
        return
    if not reports:
        st.info("Сохранённых отчётов пока нет. Сформируйте отчёт или запустите пересчёт периода.")
        st.code("uv run prime report --date 2026-06-10", language="bash")
        return

    start, end = min(reports), max(reports)
    range_column, report_column = st.columns((1, 1))
    with range_column:
        span = st.date_input("Даты отчётов", (start, end), min_value=start, max_value=end,
                             format="DD.MM.YYYY", key="report_range")
    if not span or len(span) != 2:
        st.info("Выберите начало и конец диапазона.")
        return
    selected = {day: result for day, result in reports.items() if span[0] <= day <= span[1]}
    if not selected:
        st.info("В этом диапазоне нет сохранённых отчётов.")
        return
    with report_column:
        dates = list(selected)
        report_day = st.selectbox("Отчёт для деталей", dates, index=len(dates) - 1,
                                  format_func=lambda value: value.strftime("%d.%m.%Y"), key="detail_report")
    result = selected[report_day]
    st.caption(f"Сохранено отчётов за период — {len(selected)} · день выбранного отчёта — {result['target_day']} UTC")

    metrics, quality, anomalies, factors = st.tabs(("Метрики", "Качество данных", "Аномалии", "Факторный анализ"))
    with metrics:
        show_metrics(selected, result)
    with quality:
        show_quality(result)
    with anomalies:
        show_anomalies(selected)
    with factors:
        show_factors(result)


if __name__ == "__main__":
    main()
