from contextlib import closing
from datetime import date
import sqlite3
from tempfile import TemporaryDirectory
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from analytics_fixtures import make_snapshot
from prime.analysis import analyze, save_analysis
from prime.bot import Bot
from prime.telegram import TelegramError


ADMIN = 10
MEMBER = 20


def message(user_id: int, text: str, *, username: str = "") -> dict:
    sender = {"id": user_id, "first_name": "<Илья>", "last_name": "Петров", "username": username}
    return {"message": {"chat": {"type": "private", "id": user_id}, "from": sender, "text": text}}


def callback(user_id: int, action: str) -> dict:
    return {"callback_query": {
        "id": "test-callback", "from": {"id": user_id}, "data": action,
        "message": {"chat": {"type": "private", "id": user_id}},
    }}


class BotTests(TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.database = directory / "prime.sqlite3"
        self.conn = self.enterContext(closing(sqlite3.connect(self.database)))
        self.bot = Bot(self.conn, "123:fake", ADMIN, ADMIN)
        self.api = self.enterContext(patch("prime.bot.call_api"))

    def sent(self, chat: int) -> list[dict]:
        return [fields for call in self.api.call_args_list
                if (fields := call.args[2]).get("chat_id") == chat and call.args[1] == "sendMessage"]

    def apply(self, user_id: int) -> None:
        self.bot.handle_update(message(user_id, "/start", username="ilya"))
        self.bot.handle_update(message(user_id, "Илья Петров, команда & проект", username="ilya"))

    def test_application_requires_admin_then_can_subscribe_and_be_revoked(self):
        self.bot.handle_update(message(ADMIN, "/start"))
        self.apply(MEMBER)
        applicant = self.bot.members.get(MEMBER)
        self.assertEqual(applicant.status, "pending")
        card = self.sent(ADMIN)[-1]
        self.assertIn("&lt;Илья&gt; Петров · @ilya", card["text"])
        self.assertIn("команда &amp; проект", card["text"])
        self.assertEqual([item["callback_data"] for item in card["reply_markup"]["inline_keyboard"][0]],
                         ["approve:20", "deny:20"])

        self.bot.handle_update(callback(MEMBER, "approve:20"))
        self.bot.handle_update(callback(MEMBER, "latest"))
        self.assertEqual(self.bot.members.get(MEMBER).status, "pending")
        self.assertIn("Доступ к отчётам открывает администратор", self.sent(MEMBER)[-1]["text"])

        self.bot.handle_update(callback(ADMIN, "approve:20"))
        count = len(self.sent(MEMBER))
        self.bot.handle_update(callback(ADMIN, "approve:20"))
        self.assertEqual(len(self.sent(MEMBER)), count)
        markup = self.sent(MEMBER)[-1]["reply_markup"]
        self.assertTrue(markup["one_time_keyboard"])
        self.assertFalse(markup.get("is_persistent", False))
        self.assertTrue(markup["resize_keyboard"])
        self.assertEqual([item["text"] for row in markup["keyboard"] for item in row],
                         ["Последний отчёт", "Отчёт за дату", "Аномалии", "Подписаться на рассылку"])
        self.assertEqual(self.bot.members.recipients(ADMIN), [ADMIN])
        self.bot.handle_update(message(MEMBER, "Подписаться на рассылку"))
        with closing(sqlite3.connect(self.database)) as restarted_conn:
            restarted = Bot(restarted_conn, "123:fake", ADMIN, ADMIN)
            self.assertEqual(restarted.members.recipients(ADMIN), [ADMIN, MEMBER])

        self.bot.handle_update(message(MEMBER, "Отписаться от рассылки"))
        self.assertEqual(self.bot.members.recipients(ADMIN), [ADMIN])
        self.bot.handle_update(message(MEMBER, "Подписаться на рассылку"))
        self.bot.handle_update(message(ADMIN, "Участники"))
        self.bot.handle_update(callback(ADMIN, "revoke:20"))
        self.assertEqual(self.bot.members.recipients(ADMIN), [ADMIN])
        self.assertEqual(self.bot.members.get(MEMBER).status, "denied")
        self.bot.handle_update(message(MEMBER, "Последний отчёт"))
        self.assertEqual(self.sent(MEMBER)[-1]["reply_markup"], {"remove_keyboard": True})

    def test_unavailable_admin_keeps_pending_and_decline_prevents_access(self):
        self.apply(MEMBER)
        self.assertEqual(self.bot.members.get(MEMBER).status, "pending")
        self.assertFalse(self.sent(ADMIN))
        self.bot.handle_update(message(ADMIN, "/start"))
        self.bot.handle_update(message(ADMIN, "Заявки"))
        self.assertIn("Заявка на доступ", self.sent(ADMIN)[-1]["text"])
        self.bot.handle_update(callback(ADMIN, "deny:20"))
        self.assertIn("отклонена", self.sent(MEMBER)[-1]["text"])
        self.bot.handle_update(message(MEMBER, "Подписаться на рассылку"))
        self.assertEqual(self.bot.members.recipients(None), [])

    def test_approved_user_reads_saved_report_and_anomalies_without_loading(self):
        self.bot.handle_update(message(ADMIN, "/start"))
        self.apply(MEMBER)
        self.bot.handle_update(callback(ADMIN, "approve:20"))
        day = date(2026, 8, 23)
        result, evaluations = analyze(make_snapshot(day), conn=self.conn)
        save_analysis(self.conn, result, evaluations)
        with (
            patch("prime.data.collect_snapshot", side_effect=AssertionError("Учебная база")),
            patch("prime.bot.deliver_report") as report,
            patch("prime.bot.deliver_report_pdf") as pdf,
        ):
            self.bot.handle_update(message(MEMBER, "Последний отчёт"))
            self.assertEqual(report.call_args.args[1].chat_id, MEMBER)
            self.assertEqual(report.call_args.args[2], str(day))
            self.assertTrue(pdf.call_args.args[3].startswith(b"%PDF-"))
            self.bot.handle_update(message(MEMBER, "Отчёт за дату"))
            self.assertNotIn("reply_markup", self.sent(MEMBER)[-1])
            self.bot.handle_update(message(MEMBER, "2026-08-24"))
            missing = self.sent(MEMBER)[-1]
            self.assertIn("ещё не сохранён", missing["text"])
            markup = missing["reply_markup"]
            self.assertTrue(markup["one_time_keyboard"])
            self.assertEqual(markup["keyboard"][0][0]["text"], "Последний отчёт")
            self.bot.handle_update(message(MEMBER, str(day)))
            self.assertEqual(report.call_count, 2)
            self.bot.handle_update(message(MEMBER, "Аномалии"))
        self.assertIn("Резкий рост завершений подписок", self.sent(MEMBER)[-1]["text"])

    def test_request_survives_failed_admin_notification(self):
        self.bot.handle_update(message(ADMIN, "/start"))

        def call(token, method, fields):
            if fields.get("chat_id") == ADMIN:
                raise TelegramError("Test failure")

        self.api.side_effect = call
        self.apply(MEMBER)
        self.assertEqual(self.bot.members.get(MEMBER).status, "pending")
        self.assertEqual(self.bot.members.get(MEMBER).notified, 0)
        self.api.side_effect = None
        self.bot.handle_update(message(ADMIN, "Заявки"))
        self.assertEqual(self.bot.members.get(MEMBER).notified, 1)
