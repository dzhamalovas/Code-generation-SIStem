from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import date
from decimal import Decimal
from email import policy
from email.parser import BytesParser
import io
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from urllib.error import HTTPError

from analytics_fixtures import make_snapshot, make_grocery_snapshot
from prime.analysis import read_analysis
from prime.cli import main, replay
from prime.data import collect_database
from prime.reporting import format_report
from prime.sberindex import SberIndexError
from prime.telegram_format import format_telegram_alert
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
        self.sber = self.enterContext(patch("prime.sberindex.download_weekly", return_value=(
            'date;category;value\n2026-03-01;Продовольственные товары;3.58338292\n'.encode()
        )))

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

    @staticmethod
    def telegram_reply(message_id):
        return io.BytesIO(json.dumps({
            "ok": True, "result": {"message_id": message_id, "chat": {"id": 42}},
        }).encode())

    def test_report_writes_pdf_without_telegram(self):
        target = self.storage.parent.parent / "reports" / "2026-06-10.pdf"
        with patch("prime.telegram.urlopen") as send:
            code, _, error = self.command("report", "--date", "2026-06-10", "--output", str(target))
        self.assertEqual(code, 0, error)
        send.assert_not_called()
        self.assertTrue(target.read_bytes().startswith(b"%PDF-"))
        self.assertTrue(target.read_bytes().rstrip().endswith(b"%%EOF"))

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

    def test_sber_refresh_failure_uses_cache_and_warns_in_both_formats(self):
        from prime.telegram_format import format_telegram_report

        self.assertEqual(self.command("report", "--date", "2026-03-02")[0], 0)
        self.sber.side_effect = SberIndexError("HTTP 403")
        with self.assertLogs("prime.sberindex", level="WARNING") as logs:
            code, output, error = self.command("report", "--date", "2026-03-02")
        self.assertEqual((code, error), (0, ""))
        self.assertIn("HTTP 403", logs.output[0])
        result = read_analysis(self.storage, date(2026, 3, 2))
        for text in (output, format_telegram_report(result)):
            self.assertIn("+3,58", text)
            self.assertIn("используется сохранённая версия", text)
            self.assertIn("пересмотр", text)
        self.assertEqual(result["external_context"]["sberindex"]["refresh_status"], "unavailable")
        self.assertEqual(self.query("SELECT COUNT(*) FROM sber_vintages"), [(1,)])

    def test_grocery_source_week_reaches_database_and_all_saved_outputs(self):
        self.sber.return_value += '2026-03-01;Продовольственные магазины;2.87801229\n'.encode()
        self.database.side_effect = lambda day, **kwargs: {**make_snapshot(day), **make_grocery_snapshot()}
        day = date(2026, 3, 5)
        code, output, error = self.command('report', '--date', str(day))
        self.assertEqual((code, error), (0, ''))
        self.database.assert_called_once_with(day, engine=None, schema='training', market_week_end=date(2026, 3, 1))
        result = read_analysis(self.storage, day)
        self.assertEqual(result['market_context']['source']['change_yoy_percent'], '2.87801229')
        self.assertEqual(result['market_context']['periods']['current'], ['2026-02-23', '2026-03-02'])
        self.assertEqual(read_snapshot(self.storage, day)['sber_grocery']['week_end'], '2026-03-01')
        self.assertIn('Рынок и активность клиентов', output)
        self.assertIn('-50,00 %', output)
        self.assertIn('+2,88 %', output)

    def test_sber_failure_without_cache_does_not_stop_report(self):
        self.sber.side_effect = SberIndexError("HTTP 403")
        with self.assertLogs("prime.sberindex", level="WARNING"):
            code, output, error = self.command("report", "--date", "2026-03-02")
        self.assertEqual((code, error), (0, ""))
        self.assertIn("подходящих сохранённых данных нет", output)
        self.assertIsNotNone(read_analysis(self.storage, date(2026, 3, 2))["metrics"]["day"]["revenue"]["value"])

    def test_backfill_downloads_sber_once_for_entire_period(self):
        code, _, error = self.command("backfill", "--start", "2026-03-02", "--end", "2026-03-04")
        self.assertEqual((code, error), (0, ""))
        self.sber.assert_called_once()
        self.assertEqual(self.query("SELECT COUNT(*) FROM analysis_results"), [(3,)])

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

    def test_report_with_telegram_sends_once_and_can_save_a_file(self):
        target = self.storage.parent.parent / "reports" / "2026-06-10.txt"
        self.env.update(PRIME_TELEGRAM_BOT_TOKEN="123:fake-token", PRIME_TELEGRAM_CHAT_ID="42")
        self.weather.return_value = {"status": "unavailable"}
        args = ("report", "--date", "2026-06-10", "--telegram", "--output", str(target))
        with patch("prime.telegram.urlopen", side_effect=[self.telegram_reply(7), self.telegram_reply(17)]) as send:
            self.assertEqual(self.command("report", "--date", "2026-06-10")[0], 0)
            send.assert_not_called()
            self.assertIn("отправлен в Telegram", self.command(*args)[1])
            self.assertIn("уже отправлен в Telegram", self.command(*args)[1])
            self.assertEqual(send.call_count, 2)
            message, document = [call.args[0] for call in send.call_args_list]
            sent = json.loads(message.data)
        self.assertTrue(document.full_url.endswith("/sendDocument"))
        content_type = document.get_header("Content-type")
        multipart = BytesParser(policy=policy.default).parsebytes(
            f"Content-Type: {content_type}\r\n\r\n".encode() + document.data)
        fields = {part.get_param("name", header="content-disposition"): part for part in multipart.iter_parts()}
        self.assertEqual(fields["chat_id"].get_payload(), "42")
        self.assertEqual(json.loads(fields["reply_parameters"].get_payload())["message_id"], 7)
        self.assertEqual(fields["document"].get_filename(), "prime-report-2026-06-10.pdf")
        self.assertEqual(fields["document"].get_content_type(), "application/pdf")
        self.assertTrue(fields["document"].get_payload(decode=True).startswith(b"%PDF-"))
        self.assertEqual(sent["chat_id"], 42)
        self.assertEqual(sent["parse_mode"], "HTML")
        telegram = sent["text"]
        full = target.read_text(encoding="utf-8")
        self.assertEqual(full, format_report(read_analysis(self.storage, date(2026, 6, 10))) + "\n")
        self.assertIn("Допущения и ограничения", full)
        self.assertNotIn("Допущения и ограничения", telegram)
        self.assertIn("<b>ПРАЙМ · отчёт за 10 июня 2026</b>", telegram)
        self.assertIn("Итог · Бизнес-аномалий не выявлено", telegram)
        self.assertIn("Внешний контекст неполный", telegram)
        self.assertIn("Недоступно — Open-Meteo", telegram)
        day_and_week, factors = telegram.split("<b>Вклад в изменение за неделю</b>")
        day, week = day_and_week.split("<b>Неделя ·")
        expected_labels = [
            "Сумма успешных платежей", "Успешных платежей", "Средний платёж",
            "Платящие подписки", "Доля неуспешных платежей", "Завершённые подписки",
        ]
        for block in (day, week):
            lines = [line for line in block.splitlines() if line.startswith("• ")]
            self.assertEqual([line.removeprefix("• ").split(" — ", 1)[0] for line in lines], expected_labels)
            self.assertTrue(all(" (" in line for line in lines))
        self.assertEqual(sum(line.startswith("• ") for line in factors.splitlines()), 3)
        self.assertNotIn("производственный календарь", telegram)
        self.assertLess(len(telegram), len(full))
        self.assertEqual(self.query("SELECT status, message_id FROM telegram_reports"), [("sent", 7)])
        self.assertEqual(self.query("SELECT status, message_id FROM telegram_report_documents"), [("sent", 17)])

    def test_failed_telegram_send_keeps_analysis_and_allows_retry(self):
        self.env.update(PRIME_TELEGRAM_BOT_TOKEN="123:fake-token", PRIME_TELEGRAM_CHAT_ID="42")
        error = HTTPError("https://api.telegram.org/bot123:fake-token/sendMessage", 429, "", {}, None)
        args = ("report", "--date", "2026-06-10", "--telegram")
        with self.assertLogs("prime", level="INFO") as logs:
            with patch("prime.telegram.urlopen", side_effect=error):
                code, _, stderr = self.command(*args)
        self.assertEqual(code, 1)
        self.assertIn("HTTP 429", stderr)
        self.assertNotIn("fake-token", stderr + "\n".join(logs.output))
        self.assertIsNotNone(read_analysis(self.storage, date(2026, 6, 10)))
        self.assertEqual(self.query("SELECT status FROM telegram_reports"), [("failed",)])
        with patch("prime.telegram.urlopen", side_effect=[self.telegram_reply(8), self.telegram_reply(18)]):
            self.assertEqual(self.command(*args)[0], 0)
        self.assertEqual(self.query("SELECT status, message_id FROM telegram_reports"), [("sent", 8)])

    def test_telegram_timeout_does_not_send_a_second_message(self):
        self.env.update(PRIME_TELEGRAM_BOT_TOKEN="123:fake-token", PRIME_TELEGRAM_CHAT_ID="42")
        args = ("report", "--date", "2026-06-10", "--telegram")
        with patch("prime.telegram.urlopen", side_effect=TimeoutError("fake-token")) as send:
            code, _, stderr = self.command(*args)
            self.assertEqual(code, 1)
            self.assertIn("Доставка не подтверждена", stderr)
            self.assertNotIn("fake-token", stderr)
            self.assertEqual(self.command(*args)[0], 1)
            send.assert_called_once()
        self.assertEqual(self.query("SELECT status FROM telegram_reports"), [("uncertain",)])
        self.assertIsNotNone(read_analysis(self.storage, date(2026, 6, 10)))

    def test_report_with_telegram_requires_settings_before_loading(self):
        self.env.update(PRIME_TELEGRAM_BOT_TOKEN="", PRIME_TELEGRAM_CHAT_ID="")
        code, _, stderr = self.command("report", "--date", "2026-06-10", "--telegram")
        self.assertEqual(code, 1)
        self.assertIn("PRIME_TELEGRAM_BOT_TOKEN", stderr)
        self.database.assert_not_called()


    def test_alert_is_separate_and_repeated_report_does_not_send_it_again(self):
        target = self.storage.parent.parent / "reports" / "2026-08-23.txt"
        self.env.update(PRIME_TELEGRAM_BOT_TOKEN="123:fake-token", PRIME_TELEGRAM_CHAT_ID="42")
        replies = [io.BytesIO(json.dumps({
            "ok": True, "result": {"message_id": message_id, "chat": {"id": 42}},
        }).encode()) for message_id in (31, 131, 32, 33, 133)]
        args = ("report", "--date", "2026-08-23", "--telegram", "--output", str(target))
        with patch("prime.telegram.urlopen", side_effect=replies) as send:
            first = self.command(*args)
            self.assertEqual(first[0], 0, first[2])
            self.assertEqual(send.call_count, 3)
            repeated = self.command(*args)
            self.assertEqual(repeated[0], 0, repeated[2])
            self.assertIn("Алёрт уже отправлен", repeated[1])
            self.assertEqual(send.call_count, 3)
            follow_up = self.command("report", "--date", "2026-08-24", "--telegram")
            self.assertEqual(follow_up[0], 0, follow_up[2])
            self.assertEqual(send.call_count, 5)

        report, alert, next_report = [json.loads(call.args[0].data)["text"] for call in send.call_args_list
                                      if call.args[0].full_url.endswith("/sendMessage")]
        self.assertIn("ПРАЙМ · отчёт за 23 августа 2026", report)
        self.assertIn("Итог · Резкий рост завершений подписок", report)
        self.assertIn("partner_telecom", report)
        self.assertIn("<b>ПРАЙМ · Резкий рост завершений подписок</b>", alert)
        self.assertIn("22 августа UTC", alert)
        self.assertIn("<b>13 967</b> завершений", alert)
        self.assertIn("<code>partner_telecom</code>", alert)
        self.assertIn("Проверьте расторжения и массовые отключения", alert)
        self.assertNotIn("ended_at", alert)
        self.assertIn("ПРАЙМ · отчёт за 24 августа 2026", next_report)
        self.assertIn("Резкий рост завершений подписок", target.read_text(encoding="utf-8"))
        self.assertEqual(self.query("SELECT incident_id, status, message_id FROM telegram_alerts"),
                         [("business:ended_spike@2026-08-23", "sent", 32)])

    def test_incomplete_day_sends_a_separate_data_quality_alert(self):
        self.env.update(PRIME_TELEGRAM_BOT_TOKEN="123:fake-token", PRIME_TELEGRAM_CHAT_ID="42")
        replies = [io.BytesIO(json.dumps({
            "ok": True, "result": {"message_id": i, "chat": {"id": 42}},
        }).encode()) for i in (38, 138, 39)]
        with patch("prime.telegram.urlopen", side_effect=replies) as send:
            code, _, error = self.command("report", "--date", "2026-08-31", "--telegram")
        self.assertEqual(code, 0, error)
        self.assertEqual(send.call_count, 3)
        report, alert = [json.loads(call.args[0].data)["text"] for call in send.call_args_list
                                      if call.args[0].full_url.endswith("/sendMessage")]
        self.assertIn("Итог · Часть данных недостоверна", report)
        self.assertIn("данные недостоверны", report)
        self.assertIn("ПРАЙМ · Данные недостоверны", alert)
        self.assertIn("2026-08-30", alert)
        self.assertNotIn("Бизнес-аномалия", alert)

    def test_retry_after_rejected_alert_does_not_resend_confirmed_report(self):
        self.env.update(PRIME_TELEGRAM_BOT_TOKEN="123:fake-token", PRIME_TELEGRAM_CHAT_ID="42")
        report_reply = b'{"ok": true, "result": {"message_id": 41, "chat": {"id": 42}}}'
        alert_reply = b'{"ok": true, "result": {"message_id": 42, "chat": {"id": 42}}}'
        rejection = HTTPError("https://api.telegram.org/bot123:fake-token/sendMessage", 429, "", {}, None)
        args = ("report", "--date", "2026-08-23", "--telegram")
        with patch("prime.telegram.urlopen", side_effect=[
            io.BytesIO(report_reply), self.telegram_reply(141), rejection, io.BytesIO(alert_reply),
        ]) as send:
            code, _, error = self.command(*args)
            self.assertEqual(code, 1)
            self.assertIn("Резкий рост завершений подписок", error)
            self.assertIn("HTTP 429", error)
            self.assertNotIn("fake-token", error)
            self.assertEqual(self.query("SELECT status, message_id FROM telegram_reports"), [("sent", 41)])
            self.assertEqual(self.query("SELECT status, message_id FROM telegram_alerts"), [("failed", None)])
            self.assertEqual(self.command(*args)[0], 0)
            self.assertEqual(send.call_count, 4)
        self.assertEqual(self.query("SELECT status, message_id FROM telegram_alerts"), [("sent", 42)])

    def test_telegram_alert_escapes_analytics_text_in_html(self):
        day = date(2026, 8, 23)
        self.assertEqual(self.command("report", "--date", str(day))[0], 0)
        result = read_analysis(self.storage, day)
        alert = result["alerts_to_send"][0]
        alert["title"] = "Аномалия <партнёра>"
        alert["details"]["channels"][0]["channel"] = "A&B <test>"
        report = format_telegram_alert(result, alert)
        self.assertIn("<b>ПРАЙМ · Аномалия &lt;партнёра&gt;</b>", report)
        self.assertIn("<code>A&amp;B &lt;test&gt;</code>", report)


    def test_replay_calculates_once_and_continues_if_one_subscriber_cannot_receive(self):
        from prime.bot_members import Members
        from prime.telegram import TelegramError

        self.env.update(PRIME_REPLAY_START_DATE="2026-06-10",
                        PRIME_TELEGRAM_BOT_TOKEN="123:fake-token", PRIME_TELEGRAM_CHAT_ID="")
        self.storage.parent.mkdir(parents=True)
        with closing(sqlite3.connect(self.storage)) as conn:
            members = Members(conn)
            for user in (10, 20, 30):
                members.register(user, user, "Участник", "", is_admin=False)
                members.apply(user, "Участник команды")
            for user in (10, 20):
                members.decide(user, approve=True)
                members.set_subscription(user, True)

        def send(conn, settings, result, pdf):
            if settings.chat_id == 10:
                raise TelegramError("Чат недоступен")

        with patch("prime.cli.send_telegram", side_effect=send) as delivery:
            code, _, error = self.command("replay", "--telegram")
        self.assertEqual(code, 1)
        self.assertIn("Чат 10", error)
        self.database.assert_called_once()
        self.assertEqual([call.args[1].chat_id for call in delivery.call_args_list], [10, 20])
        self.assertIs(delivery.call_args_list[0].args[3], delivery.call_args_list[1].args[3])
        self.assertEqual(self.query("SELECT last_completed FROM replay_progress"), [("2026-06-10",)])

    def test_replay_does_not_repeat_existing_delivery_and_sends_next_date(self):
        self.env.update(PRIME_REPLAY_START_DATE="2026-06-10",
                        PRIME_TELEGRAM_BOT_TOKEN="123:fake-token", PRIME_TELEGRAM_CHAT_ID="42")
        replies = [io.BytesIO(json.dumps({
            "ok": True, "result": {"message_id": message_id, "chat": {"id": 42}},
        }).encode()) for message_id in (51, 151, 52, 152)]
        with patch("prime.telegram.urlopen", side_effect=replies) as send:
            self.assertEqual(self.command("report", "--date", "2026-06-10", "--telegram")[0], 0)
            code, output, error = self.command("replay", "--telegram")
            self.assertEqual(code, 0, error)
            self.assertIn("Отчёт за 2026-06-10 уже отправлен", output)
            self.assertEqual(send.call_count, 2)
            code, output, error = self.command("replay", "--telegram")
            self.assertEqual(code, 0, error)
            self.assertIn("Отчёт за 2026-06-11 отправлен", output)
            self.assertEqual(send.call_count, 4)
        self.assertEqual(self.query("SELECT last_completed FROM replay_progress"), [("2026-06-11",)])
        self.assertEqual(self.query("SELECT report_date, message_id FROM telegram_reports ORDER BY report_date"),
                         [("2026-06-10", 51), ("2026-06-11", 52)])

    def test_replay_telegram_failure_preserves_result_and_progress(self):
        self.env.update(PRIME_REPLAY_START_DATE="2026-06-10",
                        PRIME_TELEGRAM_BOT_TOKEN="123:fake-token", PRIME_TELEGRAM_CHAT_ID="42")
        response = b'{"ok": true, "result": {"message_id": 53, "chat": {"id": 42}}}'
        failure = HTTPError("https://api.telegram.org/bot123:fake-token/sendMessage", 429, "", {}, None)
        with patch("prime.telegram.urlopen", side_effect=[failure, io.BytesIO(response), self.telegram_reply(153)]) as send:
            code, _, error = self.command("replay", "--telegram")
            self.assertEqual(code, 1)
            self.assertIn("HTTP 429", error)
            self.assertNotIn("fake-token", error)
            self.assertIsNotNone(read_analysis(self.storage, date(2026, 6, 10)))
            self.assertEqual(self.query("SELECT last_completed FROM replay_progress"), [("2026-06-10",)])
            self.assertEqual(self.query("SELECT status FROM telegram_reports"), [("failed",)])

            self.assertEqual(self.command("report", "--date", "2026-06-10", "--telegram")[0], 0)
            self.assertEqual(send.call_count, 3)
        self.assertEqual(self.query("SELECT status, message_id FROM telegram_reports"), [("sent", 53)])
        self.assertEqual(self.query("SELECT last_completed FROM replay_progress"), [("2026-06-10",)])

    def test_retry_after_rejected_pdf_does_not_resend_confirmed_report(self):
        self.env.update(PRIME_TELEGRAM_BOT_TOKEN="123:fake-token", PRIME_TELEGRAM_CHAT_ID="42")
        rejection = HTTPError("https://api.telegram.org/bot123:fake-token/sendDocument", 429, "", {}, None)
        args = ("report", "--date", "2026-08-23", "--telegram")
        replies = [self.telegram_reply(61), rejection, self.telegram_reply(63), self.telegram_reply(62)]
        with patch("prime.telegram.urlopen", side_effect=replies) as send:
            code, _, error = self.command(*args)
            self.assertEqual(code, 1)
            self.assertIn("PDF за 2026-08-23", error)
            self.assertNotIn("fake-token", error)
            self.assertEqual(self.query("SELECT status FROM telegram_report_documents"), [("failed",)])
            self.assertEqual(self.command(*args)[0], 0)
            self.assertEqual(self.command(*args)[0], 0)
            self.assertEqual([call.args[0].full_url.rsplit("/", 1)[-1] for call in send.call_args_list],
                             ["sendMessage", "sendDocument", "sendMessage", "sendDocument"])
        self.assertEqual(self.query("SELECT status, message_id FROM telegram_reports"), [("sent", 61)])
        self.assertEqual(self.query("SELECT status, message_id FROM telegram_report_documents"), [("sent", 62)])
        self.assertEqual(self.query("SELECT status, message_id FROM telegram_alerts"), [("sent", 63)])
