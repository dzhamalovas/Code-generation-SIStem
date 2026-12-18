"""Проверки аналитики на синтетической истории (tests/analytics_fixtures.py).

Сценарии проверочных дат воспроизводят описания из приложения к заданию, а не
значения учебной базы: на реальных данных их нужно подтвердить прогоном
`python -m prime.calibrate`.
"""

from contextlib import closing
import importlib.util
import sqlite3
import tempfile
import unittest
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from analytics_fixtures import make_snapshot
from prime import incidents
from prime.analysis import analyze, format_summary, read_analysis, run_analysis, save_analysis
from prime.daydata import build_window
from prime.factors import decompose
from prime.quality import run_checks
from prime.storage import save_snapshot
from prime.thresholds import AnalyticsConfig


def run(report: str, overrides=None, conn=None, baseline=True):
    return analyze(make_snapshot(date.fromisoformat(report), overrides, baseline), conn=conn)[0]


def checks_by_id(result):
    return {c["check_id"]: c for c in result["checks"]}


def triggered(result, kind=None):
    return [a for a in result["anomalies"] if a["triggered"] and (kind is None or a["kind"] == kind)]


def replay(start: str, end: str, conn):
    """Последовательная обработка дат с сохранением, как replay/backfill."""
    results = {}
    day, last = date.fromisoformat(start), date.fromisoformat(end)
    while day <= last:
        result, evaluations = analyze(make_snapshot(day), conn=conn)
        save_analysis(conn, result, evaluations)
        results[day.isoformat()] = result
        day += timedelta(days=1)
    return results


class ControlDatesTests(unittest.TestCase):
    def test_normal_day_has_no_alerts(self):
        result = run("2026-06-10")
        self.assertEqual(result["data_status"], "ok")
        self.assertEqual(triggered(result), [])
        self.assertTrue(all(c["status"] == "pass" for c in result["checks"]), result["checks"])
        self.assertEqual(result["factor_analysis"]["status"], "ok")
        self.assertTrue(result["factor_analysis"]["sum_check"]["passed"])

    def test_missing_april_days_are_data_problem_not_zero_revenue(self):
        for report in ("2026-04-15", "2026-04-16"):
            result = run(report)
            self.assertEqual(checks_by_id(result)["expected_dates"]["status"], "fail")
            day = result["metrics"]["day"]["revenue"]
            self.assertIsNone(day["value"])
            self.assertEqual(day["status"], "unreliable")
            self.assertEqual(result["factor_analysis"]["status"], "unavailable")
            self.assertEqual(triggered(result, "business"), [])
            self.assertEqual(len(triggered(result, "data_quality")), 1)
        result = run("2026-04-16")
        self.assertEqual(checks_by_id(result)["expected_dates"]["days"], ["2026-04-14", "2026-04-15"])
        # 16 апреля данные есть: день достоверен, а недели с пропуском — нет.
        result = run("2026-04-17")
        self.assertTrue(result["target_day_reliable"])
        self.assertIsNotNone(result["metrics"]["day"]["revenue"]["value"])
        self.assertIsNone(result["metrics"]["current_week"]["revenue"]["value"])

    def test_price_change_is_explained_by_average_payment(self):
        result = run("2026-03-09")  # первая полная неделя после подорожания
        factor = result["factor_analysis"]
        self.assertEqual(factor["status"], "ok")
        self.assertEqual(factor["main_factor"], "avg_payment")
        self.assertTrue(factor["methods_agree"])
        contributions = {c["factor"]: Decimal(c["value"]) for c in factor["contributions"]}
        self.assertGreater(contributions["avg_payment"], abs(contributions["paying_subscriptions"]) * 5)
        self.assertEqual(sum(contributions.values()) + Decimal(factor["sum_check"]["rounding_residual"]),
                         Decimal(factor["delta"]))
        report = run("2026-03-02")
        revenue = [a for a in triggered(report) if a["rule"] == "revenue_deviation"]
        self.assertEqual(len(revenue), 1)
        self.assertEqual(revenue[0]["key"], "business:revenue_up")
        self.assertEqual(revenue[0]["details"]["main_driver"], "средний платёж")

    def test_mass_cancellations_detected_with_channel(self):
        result = run("2026-08-23")
        spikes = [a for a in triggered(result) if a["rule"] == "ended_spike"]
        self.assertEqual(len(spikes), 1)
        self.assertEqual(spikes[0]["details"]["channels"][0]["channel"], "partner_telecom")
        by_channel = result["metrics"]["day"]["ended_by_channel"]["value"]
        self.assertIn("без канала", by_channel)
        self.assertEqual(sum(by_channel.values()), result["metrics"]["day"]["ended_subscriptions"]["value"])

    def test_partial_august_30_is_incomplete_not_revenue_drop(self):
        result = run("2026-08-31")
        checks = checks_by_id(result)
        self.assertEqual(checks["day_completeness"]["status"], "fail")
        self.assertEqual(checks["day_completeness"]["days"], ["2026-08-30"])
        self.assertIsNone(result["metrics"]["day"]["revenue"]["value"])
        self.assertIsNotNone(result["metrics"]["day"]["revenue"]["observed"])
        self.assertEqual(triggered(result, "business"), [])
        self.assertFalse(any(a["evaluable"] for a in result["anomalies"] if a["kind"] == "business"))
        alerts = triggered(result, "data_quality")
        self.assertEqual(len(alerts), 1)  # неполнота и пропуск транзакций — одно предупреждение
        self.assertIn("day_completeness", alerts[0]["details"]["checks"])

    def test_one_incident_one_notification(self):
        conn = sqlite3.connect(":memory:")
        results = replay("2026-04-10", "2026-05-02", conn)
        results.update(replay("2026-08-15", "2026-08-31", conn))
        sent = [(d, a["incident_id"]) for d, r in results.items() for a in r["alerts_to_send"]]
        self.assertEqual([d for d, _ in sent], ["2026-04-15", "2026-08-23", "2026-08-31"])
        # Пропуск апреля продолжает инцидент, пока дни остаются в 14-дневном окне.
        self.assertTrue(triggered(results["2026-04-28"], "data_quality"))
        self.assertFalse(results["2026-04-28"]["alerts_to_send"])
        self.assertTrue(any(a["rule"] == "ended_spike" for a in triggered(results["2026-08-24"])))
        self.assertFalse(results["2026-08-24"]["alerts_to_send"])

    def test_revenue_drop_after_cancellations_is_business_and_linked(self):
        # Как в реальной истории: после 22–23.08 платежей стало на ~14 % меньше при обычном
        # распределении по часам — это бизнес-спад, а не неполная выгрузка.
        drop = {date(2026, 8, 24) + timedelta(days=i): {"total": 5400} for i in range(5)}
        conn = sqlite3.connect(":memory:")
        results = {}
        day = date(2026, 8, 20)
        while day <= date(2026, 8, 27):
            result, evaluations = analyze(make_snapshot(day, drop), conn=conn)
            save_analysis(conn, result, evaluations)
            results[day.isoformat()] = result
            day += timedelta(days=1)
        r = results["2026-08-25"]
        self.assertEqual(checks_by_id(r)["day_completeness"]["status"], "pass")
        down = [a for a in r["alerts_to_send"] if a["key"] == "business:revenue_down"]
        self.assertEqual(len(down), 1)
        self.assertEqual(down[0]["related"]["key"], "business:ended_spike")
        self.assertIn("возможная причина", down[0]["message"])
        self.assertFalse(any(a["key"] == "business:revenue_down" for a in results["2026-08-26"]["alerts_to_send"]))

    def test_incident_closes_and_reopens(self):
        conn = sqlite3.connect(":memory:")
        incidents.ensure_schema(conn)
        for day in ("2026-08-01", "2026-08-05"):
            conn.execute("INSERT INTO anomaly_evaluations VALUES (?, 'business:ended_spike', 1, 1)", (day,))
        for day in ("2026-08-02", "2026-08-03", "2026-08-04"):
            conn.execute("INSERT INTO anomaly_evaluations VALUES (?, 'business:ended_spike', 0, 1)", (day,))
        result = run("2026-08-23", conn=conn)
        spike = [a for a in triggered(result) if a["rule"] == "ended_spike"][0]
        self.assertTrue(spike["notify"])  # после 05.08 было много дней без срабатывания


class QualityChecksTests(unittest.TestCase):
    day = date(2026, 6, 9)

    def checks(self, **override):
        snapshot = make_snapshot(date(2026, 6, 10), {self.day: override})
        window = build_window(snapshot)
        checks, _, unreliable = run_checks(snapshot, window, AnalyticsConfig())
        return {c.check_id: c for c in checks}, unreliable

    def test_duplicate_keys_fail_and_day_unreliable(self):
        checks, unreliable = self.checks(duplicate_ids=3)
        self.assertEqual(checks["key_uniqueness"].status, "fail")
        self.assertIn(self.day, unreliable)

    def test_invalid_amounts(self):
        checks, unreliable = self.checks(bad_amounts=2)
        self.assertEqual(checks["amounts_valid"].status, "fail")
        self.assertIn(self.day, unreliable)

    def test_unknown_status(self):
        checks, _ = self.checks(unknown_status="chargeback")
        self.assertEqual(checks["known_statuses"].status, "fail")

    def test_possible_duplicates_warn_without_excluding(self):
        checks, unreliable = self.checks(duplicates=60)  # ≈1 % успешных
        self.assertEqual(checks["possible_duplicates"].status, "warn")
        self.assertNotIn(self.day, unreliable)
        result = run("2026-06-10", {self.day: {"duplicates": 60}})
        self.assertEqual(result["metrics"]["day"]["revenue"]["status"], "warning")
        self.assertIsNotNone(result["metrics"]["day"]["revenue"]["value"])

    def test_missing_links_and_join_fanout(self):
        snapshot = make_snapshot(date(2026, 6, 10))
        snapshot["payment_links"][-1]["missing_owner"] = 4
        snapshot["payment_links"][-2]["joined_rows"] += 10
        window = build_window(snapshot)
        checks = {c.check_id: c for c in run_checks(snapshot, window, AnalyticsConfig())[0]}
        self.assertEqual(checks["payment_links"].status, "warn")
        self.assertEqual(checks["reconciliation"].status, "fail")
        self.assertEqual(checks["reconciliation"].days, [date(2026, 6, 8)])

    def test_external_unavailable_does_not_block(self):
        snapshot = make_snapshot(date(2026, 6, 10))
        snapshot["external"] = {"status": "unavailable"}
        result = analyze(snapshot)[0]
        self.assertNotIn("cbr", result["external_context"])
        self.assertEqual(checks_by_id(result)["external_sources"]["status"], "pass")

        snapshot["weather"] = {"status": "unavailable"}
        result = analyze(snapshot)[0]
        self.assertEqual(checks_by_id(result)["external_sources"]["status"], "warn")
        self.assertIsNotNone(result["metrics"]["day"]["revenue"]["value"])
        self.assertEqual(result["alerts_to_send"], [])

    def test_every_check_has_action(self):
        result = run("2026-06-10")
        self.assertGreaterEqual(len(result["checks"]), 5)
        self.assertTrue(all(c["action"] for c in result["checks"]))


class MetricsAndFactorsTests(unittest.TestCase):
    def test_zero_denominator_is_undefined_not_zero(self):
        snapshot = make_snapshot(date(2026, 6, 10))
        for row in snapshot["payments_daily"]:
            if row["day"] == "2026-06-09" and row["status"] == "success":
                row["payment_count"] = row["unique_ids"] = 0
                row["amount"] = "0"
        result = analyze(snapshot)[0]
        avg = result["metrics"]["day"]["avg_success_payment"]
        self.assertIn(avg["status"], ("undefined", "unreliable"))
        self.assertIsNone(avg["value"])

    def test_weekly_values_use_weekly_numerators(self):
        result = run("2026-06-10")
        week = result["metrics"]["current_week"]
        revenue = Decimal(week["revenue"]["value"])
        count = week["success_payments"]["value"]
        self.assertEqual(Decimal(week["avg_success_payment"]["value"]),
                         (revenue / count).quantize(Decimal("0.01")))
        daily_paying = sum(d["paying_subscriptions"] for d in result["daily_series"][-7:])
        self.assertLess(week["paying_subscriptions"]["value"], daily_paying)

    def test_decompose_exact_sum(self):
        result = decompose({"revenue": "1000.00", "success_payments": 4, "paying_subscriptions": 4},
                           {"revenue": "1351.13", "success_payments": 5, "paying_subscriptions": 3})
        self.assertEqual(result["sum_check"]["exact_residual"], "0")
        self.assertTrue(result["sum_check"]["passed"])
        with self.assertRaises(ZeroDivisionError):
            decompose({"revenue": "0", "success_payments": 0, "paying_subscriptions": 0},
                      {"revenue": "10", "success_payments": 1, "paying_subscriptions": 1})

    def test_snapshot_without_baseline_still_works(self):
        result = run("2026-06-10", baseline=False)
        self.assertFalse(result["baseline_available"])
        self.assertIn("baseline_", result["limitations"][-1])
        self.assertFalse(any(a["evaluable"] for a in result["anomalies"] if a["kind"] == "business"))

    def test_config_override(self):
        cfg = AnalyticsConfig.from_mapping({"ended_k": "7", "incident_close_after": 5})
        self.assertEqual((cfg.ended_k, cfg.incident_close_after), (7.0, 5))
        with self.assertRaises(ValueError):
            AnalyticsConfig.from_mapping({"unknown": 1})


class StorageInterfaceTests(unittest.TestCase):
    def test_run_analysis_rerun_is_idempotent(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "prime.sqlite3"
            report = date(2026, 8, 23)
            save_snapshot(path, report, make_snapshot(report))
            first = run_analysis(report, path, chart_dir=Path(directory) / "charts")
            second = run_analysis(report, path)
            self.assertEqual([a["incident_id"] for a in first["alerts_to_send"]],
                             [a["incident_id"] for a in second["alerts_to_send"]])
            self.assertEqual(len(second["alerts_to_send"]), 1)
            with closing(sqlite3.connect(path)) as conn:
                for table in ("analysis_results", "analysis_checks"):
                    days = conn.execute(f"SELECT COUNT(DISTINCT report_date), COUNT(*) FROM {table}").fetchone()
                    self.assertEqual(days[0], 1)
                rows = conn.execute("SELECT COUNT(*) FROM analysis_metrics").fetchone()[0]
                self.assertEqual(rows, 3 * 10)
            stored = read_analysis(path, report)
            self.assertEqual(stored["report_date"], "2026-08-23")
            self.assertIn("ПРАЙМ", format_summary(stored))
            if importlib.util.find_spec("matplotlib"):
                self.assertTrue(Path(first["factor_analysis"]["chart_path"]).is_file())

    def test_missing_snapshot_raises(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(LookupError):
                run_analysis(date(2026, 8, 23), Path(directory) / "none.sqlite3")


if __name__ == "__main__":
    unittest.main()


class DataManipulationTests(unittest.TestCase):
    """Подложные дефекты данных: система говорит «проблема данных», а не «бизнес-событие».

    Анализируемый день — 09.06.2026 (отчёт за 10.06), обычный по всем прочим признакам.
    """

    report, day = "2026-06-10", date(2026, 6, 9)

    def analyze_day(self, **override):
        return run(self.report, {self.day: override})

    def assert_data_problem_not_business(self, result, check_id, status="fail"):
        checks = checks_by_id(result)
        self.assertEqual(checks[check_id]["status"], status, checks[check_id]["message"])
        self.assertEqual(triggered(result, "business"), [], "дефект данных выдан за бизнес-событие")
        data = triggered(result, "data_quality")
        self.assertEqual(len(data), 1)
        self.assertIn(check_id, data[0]["details"]["checks"])
        if status == "fail":
            self.assertFalse(result["target_day_reliable"])
            self.assertIsNone(result["metrics"]["day"]["revenue"]["value"])

    def test_normal_day_new_checks_pass(self):
        checks = checks_by_id(run(self.report))
        for check_id in ("amounts_plausible", "ended_integrity", "known_channels", "other_sources"):
            self.assertEqual(checks[check_id]["status"], "pass", checks[check_id]["message"])
        self.assertIn("пересекающихся пар", checks["amounts_plausible"]["message"])

    def test_mass_duplicate_charges_make_day_unreliable(self):
        result = self.analyze_day(duplicates=400, volume_multiplier=1.06)
        self.assert_data_problem_not_business(result, "possible_duplicates")
        self.assertIn("₽", checks_by_id(result)["possible_duplicates"]["message"])

    def test_day_loaded_twice_with_new_ids_is_not_revenue_growth(self):
        result = self.analyze_day(volume_multiplier=2.0)
        self.assert_data_problem_not_business(result, "day_completeness")
        self.assertIn("повторная загрузка", checks_by_id(result)["day_completeness"]["message"])

    def test_hole_inside_the_day_is_incomplete(self):
        # Минус три часа посреди суток: объём ≈85 %, хвост суток цел — старые проверки молчат.
        result = self.analyze_day(gap_hours=(10, 11, 12))
        self.assert_data_problem_not_business(result, "day_completeness")
        self.assertIn("провал платежей в 10:00–13:00", checks_by_id(result)["day_completeness"]["message"])

    def test_extra_zero_in_amounts(self):
        result = self.analyze_day(outliers=40, outlier_amount=3250)
        self.assert_data_problem_not_business(result, "amounts_plausible")

    def test_single_huge_payment(self):
        result = self.analyze_day(outliers=1, outlier_amount=1_000_000)
        self.assert_data_problem_not_business(result, "amounts_plausible")
        self.assertIn("1000000", checks_by_id(result)["amounts_plausible"]["message"])

    def test_amounts_off_price_list_warn(self):
        result = self.analyze_day(non_tariff_share=0.08)
        checks = checks_by_id(result)
        self.assertEqual(checks["amounts_plausible"]["status"], "warn")
        self.assertTrue(result["target_day_reliable"])
        self.assertEqual(result["metrics"]["day"]["revenue"]["status"], "warning")

    def test_fan_out_of_subscriptions_is_not_mass_churn(self):
        result = self.analyze_day(ended_dupes=12_000)
        self.assert_data_problem_not_business(result, "ended_integrity")

    def test_reversed_subscription_intervals_warn(self):
        result = self.analyze_day(ended_reversed=60)
        self.assertEqual(checks_by_id(result)["ended_integrity"]["status"], "warn")
        self.assertTrue(result["target_day_reliable"])

    def test_unknown_channel_value_warns(self):
        result = self.analyze_day(channel_name="partner-telecom")
        checks = checks_by_id(result)
        self.assertEqual(checks["known_channels"]["status"], "warn")
        self.assertIn("partner-telecom", checks["known_channels"]["message"])

    def test_partial_transactions_and_invalid_rows_warn(self):
        for override, text in (({"tx_ratio": 0.4}, "транзакций 40%"),
                               ({"tx_invalid_share": 0.05}, "покупок с суммой < 0")):
            result = self.analyze_day(**override)
            check = checks_by_id(result)["other_sources"]
            self.assertEqual(check["status"], "warn")
            self.assertIn(text, check["message"])
            self.assertTrue(result["target_day_reliable"])
            self.assertEqual(triggered(result, "business"), [])

    def test_defect_in_baseline_does_not_poison_thresholds(self):
        # Двойная загрузка за 3 недели до отчёта: день исключён из базы, обычный день — без тревог.
        result = run(self.report, {date(2026, 5, 19): {"volume_multiplier": 2.0}})
        self.assertEqual(triggered(result), [])

    def test_old_snapshot_without_new_fields_skips_new_checks(self):
        snapshot = make_snapshot(date.fromisoformat(self.report))
        for key in ("payment_amounts", "ended_keys", "baseline_payment_amounts", "baseline_ended_keys",
                    "tariff_overlaps"):
            snapshot.pop(key)
        result = analyze(snapshot)[0]
        checks = checks_by_id(result)
        self.assertEqual(checks["amounts_plausible"]["status"], "skipped")
        self.assertEqual(checks["ended_integrity"]["status"], "skipped")
        self.assertEqual(triggered(result), [])
