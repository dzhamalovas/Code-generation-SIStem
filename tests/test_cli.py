from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import date
from decimal import Decimal
import io
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from analytics_fixtures import make_snapshot
from prime.analysis import read_analysis
from prime.cli import main, replay
from prime.data import collect_database
from prime.storage import read_snapshot


class CommandTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.storage = root / "data" / "prime.sqlite3"
        self.log = root / "logs" / "prime.log"
        self.enterContext(patch("prime.cli.LOG_FILE", self.log))
        self.enterContext(patch("prime.cli.logging.basicConfig"))
        self.enterContext(patch("prime.cli.find_dotenv", return_value=""))
        self.env = self.enterContext(patch.dict(os.environ, {
            "PRIME_REPLAY_START_DATE": "2026-08-29", "PRIME_SCHEMA": "training",
        }))
        self.database = self.enterContext(patch("prime.data.collect_database", side_effect=self.snapshot))
        self.cbr = self.enterContext(patch("prime.data.fetch_usd_rate", side_effect=lambda day: {
            "status": "ok", "rate_date": day, "rub_per_usd": Decimal("90.1"),
        }))
        self.weather = self.enterContext(patch("prime.data.fetch_weather", return_value={"status": "ok"}))
        self.calendar = self.enterContext(patch("prime.data.fetch_calendar", return_value={"status": "ok"}))

    @staticmethod
    def snapshot(day, **kwargs):
        return make_snapshot(day)

    def command(self, *args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = main([*args, "--storage", str(self.storage)])
        return code, stdout.getvalue(), stderr.getvalue()

    def query(self, sql):
        with closing(sqlite3.connect(self.storage)) as conn:
            return conn.execute(sql).fetchall()

    def test_report_console_loads_and_persists_a_historical_date(self):
        day = date(2026, 6, 10)
        code, output, error = self.command("report", "--date", str(day))
        self.assertEqual((code, error), (0, ""))
        self.database.assert_called_once_with(day, engine=None, schema="training")
        self.cbr.assert_called_once_with(date(2026, 6, 9))
        self.assertIn("День — 2026-06-09 UTC", output)
        self.assertIn("Неделя — [2026-06-03, 2026-06-10) UTC", output)
        self.assertIn("Факторный анализ", output)
        self.assertIn("история изменений не подтверждена", output)
        self.assertIn("п. п.", output)
        self.assertEqual(read_snapshot(self.storage, day)["external"]["rub_per_usd"], "90.1")
        self.assertEqual(read_analysis(self.storage, day)["data_status"], "ok")

        self.assertEqual(self.command("report", "--date", str(day)), (0, output, ""))
        for table in ("snapshots", "analysis_results"):
            self.assertEqual(self.query(f"SELECT report_date FROM {table}"), [(str(day),)])
        self.assertEqual(self.query("SELECT name FROM sqlite_master WHERE name = 'replay_progress'"), [])

    def test_file_report_marks_incomplete_data_and_each_unavailable_source(self):
        target = self.storage.parent.parent / "reports" / "2026-08-31.txt"
        self.cbr.side_effect = None
        self.cbr.return_value = {"status": "unavailable"}
        self.weather.return_value = {"status": "unavailable"}
        self.calendar.return_value = {"status": "unavailable"}
        code, output, error = self.command("report", "--date", "2026-08-31", "--output", str(target))
        self.assertEqual((code, error), (0, ""))
        self.assertIn(str(target), output)
        report = target.read_text(encoding="utf-8")
        self.assertIn("Сумма успешных платежей, ₽ — день данные недостоверны, изменение н/д", report)
        self.assertIn("Факторный анализ недоступен", report)
        for source in ("Банк России", "Open-Meteo", "Производственный календарь"):
            self.assertIn(f"{source} — данные недоступны", report)
        result = read_analysis(self.storage, date(2026, 8, 31))
        self.assertIsNone(result["metrics"]["day"]["revenue"]["value"])
        self.assertTrue(all(alert["kind"] == "data_quality" for alert in result["alerts_to_send"]))

    def test_weather_failure_alone_does_not_hide_source_warning_or_metrics(self):
        self.weather.return_value = {"status": "unavailable"}
        code, output, _ = self.command("report", "--date", "2026-06-10")
        self.assertEqual(code, 0)
        self.assertIn("Open-Meteo — данные недоступны", output)
        self.assertIsNotNone(read_analysis(self.storage, date(2026, 6, 10))["metrics"]["day"]["revenue"]["value"])

    def test_replay_advances_to_the_end_without_loading_beyond_history(self):
        self.env["PRIME_REPLAY_START_DATE"] = "2026-08-30"
        self.assertIn("отчёт за 2026-08-30", self.command("replay")[1])
        self.env["PRIME_REPLAY_START_DATE"] = "2026-06-10"
        self.assertIn("отчёт за 2026-08-31", self.command("replay")[1])
        code, output, error = self.command("replay")
        self.assertEqual((code, error), (0, ""))
        self.assertIn("История закончилась", output)
        self.assertEqual(self.database.call_count, 2)
        self.assertEqual(self.query("SELECT last_completed FROM replay_progress"), [("2026-08-31",)])

    def test_replay_rolls_back_everything_if_progress_cannot_be_saved(self):
        self.assertEqual(self.command("replay")[0], 0)
        private_detail = "postgresql://test-user:test-password@invalid/prime"
        with closing(sqlite3.connect(self.storage)) as conn, conn:
            conn.execute("CREATE TRIGGER fail_progress BEFORE UPDATE ON replay_progress "
                         f"BEGIN SELECT RAISE(ABORT, '{private_detail}'); END")
        with self.assertLogs("prime.cli", level="INFO") as logs:
            code, _, error = self.command("replay")
        self.assertEqual(code, 1)
        self.assertNotIn(private_detail, error + "\n".join(logs.output))
        self.assertEqual(self.query("SELECT last_completed FROM replay_progress"), [("2026-08-29",)])
        self.assertIsNone(read_snapshot(self.storage, date(2026, 8, 30)))
        self.assertIsNone(read_analysis(self.storage, date(2026, 8, 30)))
        self.assertEqual(self.query("SELECT DISTINCT report_date FROM anomaly_evaluations"), [("2026-08-29",)])
        with closing(sqlite3.connect(self.storage)) as conn, conn:
            conn.execute("DROP TRIGGER fail_progress")
        self.assertIn("отчёт за 2026-08-30", self.command("replay")[1])

    def test_two_replays_on_the_same_database_choose_different_dates(self):
        self.storage.parent.mkdir()

        def replay_once():
            with closing(sqlite3.connect(self.storage)) as conn:
                return replay(conn, "training")["report_date"]

        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(replay_once)
            second = pool.submit(replay_once)
            self.assertEqual({first.result(), second.result()}, {"2026-08-29", "2026-08-30"})
        self.assertEqual(self.query("SELECT last_completed FROM replay_progress"), [("2026-08-30",)])

    def test_backfill_is_ordered_inclusive_and_leaves_replay_progress_alone(self):
        self.assertEqual(self.command("replay")[0], 0)
        args = ("backfill", "--start", "2026-08-23", "--end", "2026-08-24")
        with patch("socket.create_connection", side_effect=AssertionError("Неожиданный сетевой вызов")):
            self.assertEqual(self.command(*args)[0], 0)
            original = self.query("SELECT report_date, payload FROM analysis_results ORDER BY report_date")
            self.assertEqual(self.command(*args)[0], 0)
        self.assertEqual(self.query("SELECT report_date, payload FROM analysis_results ORDER BY report_date"), original)
        self.assertEqual([call.args[0].isoformat() for call in self.database.call_args_list], [
            "2026-08-29", "2026-08-23", "2026-08-24", "2026-08-23", "2026-08-24",
        ])
        self.assertEqual(self.query("SELECT last_completed FROM replay_progress"), [("2026-08-29",)])
        result = read_analysis(self.storage, date(2026, 8, 24))
        alert = next(item for item in result["anomalies"] if item["rule"] == "ended_spike")
        self.assertTrue(alert["triggered"])
        self.assertFalse(alert["notify"])

    def test_invalid_range_and_out_of_history_stop_before_loading(self):
        cases = [("report", "--date", "2026-09-01"), ("report", "--date", "20260831"),
                 ("backfill", "--start", "2026-08-30", "--end", "2026-08-29")]
        for args in cases:
            with self.subTest(args=args), self.assertRaises(SystemExit) as failure:
                self.command(*args)
            self.assertEqual(failure.exception.code, 2)
        self.database.assert_not_called()
        self.assertFalse(self.storage.exists())

    def test_bad_dsn_is_explained_without_echoing_it_or_connecting(self):
        cases = {
            "": "Не найдена переменная PRIME_DSN",
            "invalid-secret": "Некорректный формат PRIME_DSN",
            "postgresql+psycopg://ЛОГИН:example-secret@localhost/prime": "остались шаблонные ЛОГИН или ПАРОЛЬ",
        }
        with (
            patch("prime.data.collect_database", wraps=collect_database),
            patch("prime.config.find_dotenv", return_value=""),
            patch("prime.config.create_engine") as engine,
        ):
            for dsn, expected in cases.items():
                with self.subTest(message=expected), patch.dict(os.environ, PRIME_DSN=dsn):
                    with self.assertLogs("prime.cli", level="INFO") as logs:
                        code, _, error = self.command("report", "--date", "2026-06-10")
                    self.assertEqual(code, 2)
                    self.assertIn(expected, error)
                    self.assertNotIn("secret", error + "\n".join(logs.output))
        engine.assert_not_called()
