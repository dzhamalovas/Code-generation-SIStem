from contextlib import closing
from datetime import date
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

from analytics_fixtures import make_snapshot
from dashboard import load_saved_reports, metric_points
from prime.analysis import analyze, save_analysis


APP = str(Path(__file__).resolve().parents[1] / "dashboard.py")


class DashboardTests(TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.storage = directory / "prime.sqlite3"
        self.enterContext(patch.dict(os.environ, PRIME_DASHBOARD_STORAGE=str(self.storage)))

    def save_reports(self, *dates: date) -> None:
        with closing(sqlite3.connect(self.storage)) as conn:
            for day in dates:
                result, evaluations = analyze(make_snapshot(day), conn=conn)
                save_analysis(conn, result, evaluations)

    def test_empty_storage_shows_instructions_without_creating_a_database(self):
        app = AppTest.from_file(APP, default_timeout=15).run()
        self.assertFalse(app.exception)
        self.assertIn("Сохранённых отчётов пока нет", app.info[0].value)
        self.assertFalse(self.storage.exists())

    def test_daily_series_uses_saved_windows_without_joining_gaps(self):
        dates = date(2026, 6, 10), date(2026, 6, 11), date(2026, 8, 23), date(2026, 8, 31)
        self.save_reports(*dates)
        reports = load_saved_reports(self.storage)
        last_window = reports[dates[1]]["daily_series"]
        overlap = next(row for row in last_window if row["day"] == "2026-06-09")
        overlap["revenue"] = "1.00"

        points = metric_points(reports, "day", "revenue")
        by_day = {point["day"]: point for point in points}
        self.assertEqual(len(points), 36)
        self.assertEqual(len(points), len(by_day))
        self.assertEqual(points[0]["day"], "2026-05-27")
        self.assertEqual(by_day["2026-06-10"]["segment"], 1)
        self.assertEqual(by_day["2026-08-09"]["segment"], 2)
        self.assertNotIn("2026-08-30", by_day)
        earliest = by_day["2026-06-09"]
        self.assertEqual(earliest["report_day"], "2026-06-10")
        self.assertEqual(earliest["value"], float(reports[dates[0]]["metrics"]["day"]["revenue"]["value"]))

        weekly = metric_points(reports, "current_week", "revenue")
        self.assertEqual([point["day"] for point in weekly], [day.isoformat() for day in dates[:3]])
        self.assertEqual([point["segment"] for point in weekly], [1, 1, 2])

    def test_issues_filter_excludes_skipped_checks(self):
        with closing(sqlite3.connect(self.storage)) as conn:
            result, evaluations = analyze(make_snapshot(date(2026, 8, 31)), conn=conn)
            result["checks"].append({
                "check_id": "skipped_example", "title": "Проверка пропущена",
                "status": "skipped", "message": "", "action": "",
            })
            save_analysis(conn, result, evaluations)

        app = AppTest.from_file(APP, default_timeout=15).run()
        self.assertFalse(app.exception)
        skipped = next(metric for metric in app.metric if metric.label == "Не выполнено")
        self.assertGreaterEqual(int(skipped.value), 1)
        checks = next(frame.value for frame in app.dataframe if "Проверка" in frame.value)
        self.assertIn("Не выполнена", set(checks["Статус"]))

        app.checkbox(key="issues_only").check().run()
        self.assertFalse(app.exception)
        checks = next(frame.value for frame in app.dataframe if "Проверка" in frame.value)
        self.assertIn("Ошибка", set(checks["Статус"]))
        self.assertLessEqual(set(checks["Статус"]), {"Предупреждение", "Ошибка"})

    def test_old_quality_check_is_shown_without_currency_or_false_warning(self):
        with closing(sqlite3.connect(self.storage)) as conn:
            result, evaluations = analyze(make_snapshot(date(2026, 6, 10)), conn=conn)
            result["external_context"]["cbr"] = {"status": "unavailable"}
            result["data_status"] = "warning"
            external = next(check for check in result["checks"] if check["check_id"] == "external_sources")
            external.update(status="warn", message="ЦБ: unavailable; Open-Meteo: ok; календарь: ok")
            save_analysis(conn, result, evaluations)
        previous = self.storage.read_bytes()

        app = AppTest.from_file(APP, default_timeout=15).run()
        self.assertFalse(app.exception)
        checks = next(frame.value for frame in app.dataframe if "Проверка" in frame.value)
        weather = checks[checks["Проверка"] == "Погода и производственный календарь"].iloc[0]
        self.assertNotIn("ЦБ", weather["Результат"])
        self.assertIn("Open-Meteo", weather["Результат"])
        self.assertEqual(weather["Статус"], "Пройдена")
        self.assertEqual(self.storage.read_bytes(), previous)

    def test_all_sections_and_filters_work_using_only_saved_results(self):
        normal, anomaly, incomplete = date(2026, 6, 10), date(2026, 8, 23), date(2026, 8, 31)
        self.save_reports(normal, anomaly, incomplete)
        before = self.storage.read_bytes()

        with (
            patch("prime.data.get_engine", side_effect=AssertionError("Доступ к учебной базе")),
            patch("prime.data.collect_database", side_effect=AssertionError("Загрузка данных")),
            patch("socket.create_connection", side_effect=AssertionError("Сетевое соединение")),
        ):
            app = AppTest.from_file(APP, default_timeout=15).run()
            self.assertFalse(app.exception)
            self.assertEqual([tab.label for tab in app.tabs],
                             ["Метрики", "Качество данных", "Аномалии", "Факторный анализ"])
            self.assertTrue(any("Факторный анализ недоступен" in notice.value for notice in app.info))

            app.checkbox(key="issues_only").check().run()
            checks = next(frame.value for frame in app.dataframe if "Проверка" in frame.value)
            self.assertIn("Ошибка", checks["Статус"].tolist())
            self.assertNotIn("Пройдена", checks["Статус"].tolist())

            app.date_input(key="report_range").set_value((normal, anomaly)).run()
            self.assertFalse(app.exception)
            self.assertEqual(app.selectbox(key="detail_report").value, anomaly)
            self.assertEqual(len(app.get("vega_lite_chart")), 2)
            self.assertTrue(any(frame.value["Описание"].str.contains("partner_telecom").any()
                                for frame in app.dataframe if "Описание" in frame.value))

            app.selectbox(key="chart_metric").set_value("failed_share")
            app.radio(key="chart_period").set_value("current_week")
            app.checkbox(key="issues_only").check()
            app.selectbox(key="anomaly_kind").set_value("data_quality")
            app.run()
            self.assertFalse(app.exception)
            self.assertEqual(len(app.get("vega_lite_chart")), 2)
            self.assertTrue(any("нет аномалий этого типа" in notice.value for notice in app.info))
            self.assertTrue(any("Предупреждений и ошибок нет" in notice.value for notice in app.info))

            app.date_input(key="report_range").set_value((date(2026, 7, 1), date(2026, 7, 31))).run()
            self.assertFalse(app.exception)
            self.assertIn("нет сохранённых отчётов", app.info[0].value)

        self.assertEqual(self.storage.read_bytes(), before)
