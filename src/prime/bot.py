"""Личное меню ПРАЙМ и приём заявок в Telegram."""

from datetime import date
from html import escape
import json
import logging
import sqlite3
from time import sleep

from prime.bot_members import Member, Members
from prime.report_pdf import format_pdf
from prime.telegram import (MAX_MESSAGE_LENGTH, TelegramError, TelegramSettings, call_api,
                            deliver_report, deliver_report_pdf)
from prime.telegram_format import format_telegram_report


logger = logging.getLogger(__name__)

MENU_LABELS = {
    "latest": "Последний отчёт",
    "date": "Отчёт за дату",
    "anomalies": "Аномалии",
    "subscribe": "Подписаться на рассылку",
    "unsubscribe": "Отписаться от рассылки",
    "applications": "Заявки",
    "members": "Участники",
}
TEXT_ACTIONS = {label: action for action, label in MENU_LABELS.items()}


def button(label: str, action: str) -> dict:
    return {"text": label, "callback_data": action}


def sender_in_private_chat(event: dict, message: dict) -> tuple[dict, int] | None:
    sender = event.get("from", {})
    chat = message.get("chat", {})
    if (chat.get("type") == "private" and type(chat.get("id")) is int
            and type(sender.get("id")) is int and not sender.get("is_bot")):
        return sender, chat["id"]
    return None


class Bot:
    def __init__(self, conn: sqlite3.Connection, token: str, admin: int, configured_chat: int | None):
        self.conn = conn
        self.members = Members(conn)
        self.token = token
        self.admin = admin
        self.configured_chat = configured_chat

    def send(self, chat: int, text: str, *, reply_markup: dict | None = None,
             reply_to: int | None = None) -> None:
        fields = {"chat_id": chat, "text": text, "parse_mode": "HTML"}
        if reply_markup is not None:
            fields["reply_markup"] = reply_markup
        if reply_to is not None:
            fields["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
        call_api(self.token, "sendMessage", fields)

    def menu(self, member: Member, message: str = "ПРАЙМ · выберите действие.") -> None:
        active = member.subscribed == 1 or (member.subscribed is None and member.chat_id == self.configured_chat)
        subscription = "unsubscribe" if active else "subscribe"
        rows = [("latest", "date"), ("anomalies",), (subscription,)]
        if member.user_id == self.admin:
            rows.append(("applications", "members"))
        keyboard = [[{"text": MENU_LABELS[action]} for action in row] for row in rows]
        self.send(member.chat_id, message,
                  reply_markup={"keyboard": keyboard, "one_time_keyboard": True, "resize_keyboard": True})

    def application_card(self, chat: int, member: Member) -> None:
        profile = escape(member.name)
        if member.username:
            profile += f" · @{escape(member.username)}"
        self.send(chat, f"<b>Заявка на доступ к ПРАЙМ</b>\nПрофиль Telegram — {profile}\n"
                        f"Представился — {escape(member.introduction)}",
                  reply_markup={"inline_keyboard": [[button("Одобрить", f"approve:{member.user_id}"),
                                                     button("Отклонить", f"deny:{member.user_id}")]]})
        self.members.mark_notified(member.user_id)

    def notify_admin(self, applicant: Member) -> None:
        admin = self.members.get(self.admin)
        if admin and not applicant.notified:
            try:
                self.application_card(admin.chat_id, applicant)
            except TelegramError:
                logger.warning("Заявка сохранена. Уведомить администратора не удалось")

    def decide(self, admin_chat: int, user_id: int, *, approve: bool) -> None:
        member = self.members.decide(user_id, approve=approve)
        if member is None:
            self.send(admin_chat, "Эта заявка уже обработана.")
            return
        try:
            if approve:
                self.menu(member, "Доступ к отчётам ПРАЙМ открыт.")
            else:
                self.send(member.chat_id, "Заявка на доступ к ПРАЙМ отклонена.")
        except TelegramError:
            self.send(admin_chat, "Решение сохранено. Уведомить участника не удалось.")
        else:
            decision = "одобрен" if approve else "отклонён"
            self.send(admin_chat, f"Доступ для {escape(member.name)} — {decision}.")

    def saved_report(self, day: str | None = None) -> dict | None:
        exists = self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'analysis_results'",
        ).fetchone()
        if exists is None:
            return None
        if day is None:
            row = self.conn.execute("SELECT payload FROM analysis_results ORDER BY report_date DESC LIMIT 1").fetchone()
        else:
            row = self.conn.execute("SELECT payload FROM analysis_results WHERE report_date = ?", (day,)).fetchone()
        return json.loads(row[0]) if row else None

    def show_report(self, member: Member, day: str | None = None) -> None:
        result = self.saved_report(day)
        if result is None:
            self.menu(member, f"Отчёт за {day} ещё не сохранён." if day else "Сохранённых отчётов пока нет.")
            return
        chat = member.chat_id
        key = result["report_date"]
        settings = TelegramSettings(self.token, chat)
        try:
            sent = deliver_report(self.conn, settings, key, format_telegram_report(result))
            pdf_sent = deliver_report_pdf(self.conn, settings, key, format_pdf(result))
        except TelegramError:
            self.send(chat, f"Доставка отчёта за {key} не подтверждена. Проверь сообщения в чате.")
            return
        if not sent and not pdf_sent:
            message_id = self.conn.execute(
                "SELECT message_id FROM telegram_reports WHERE chat_id = ? AND report_date = ?", (chat, key),
            ).fetchone()[0]
            self.send(chat, f"Отчёт за {key} уже есть в этом чате.", reply_to=message_id)

    def show_anomalies(self, chat: int) -> None:
        result = self.saved_report()
        if result is None:
            self.send(chat, "Сохранённых отчётов пока нет.")
            return
        title = f"<b>Аномалии в отчёте за {result['report_date']}</b>"
        alerts = [alert["title"] + " — " + alert["message"]
                  for alert in result["anomalies"] if alert["triggered"]]
        text = title if alerts else title + "\nСрабатываний нет."
        for alert in alerts:
            line = "\n\n• " + escape(alert[:700])
            if len(text) + len(line) > MAX_MESSAGE_LENGTH:
                self.send(chat, text)
                text = title
            text += line
        self.send(chat, text)

    def handle_message(self, message: dict) -> None:
        identity = sender_in_private_chat(message, message)
        text = (message.get("text") or "").strip()
        if identity is None or not text:
            return
        sender, chat = identity
        command = text.split(maxsplit=1)[0].split("@", 1)[0]
        if command != "/start" and self.members.get(sender["id"]) is None:
            self.send(chat, "Для начала отправь /start.")
            return
        name = " ".join(filter(None, (sender.get("first_name"), sender.get("last_name")))) or str(sender["id"])
        member = self.members.register(sender["id"], chat, name, sender.get("username") or "",
                                       is_admin=sender["id"] == self.admin)
        if member.status == "approved":
            if command == "/start" or command == "/menu":
                self.menu(member)
                return
            action = TEXT_ACTIONS.get(text)
            if action is not None:
                self.handle_action(member, action)
                return
            try:
                selected = date.fromisoformat(text)
            except ValueError:
                self.send(chat, "Выберите действие через /menu или введите дату в формате ГГГГ-ММ-ДД.")
                return
            if selected.isoformat() != text:
                self.send(chat, "Укажите дату в формате ГГГГ-ММ-ДД.")
                return
            self.show_report(member, text)
        elif member.status == "pending":
            self.notify_admin(member)
            self.send(chat, "Заявка ожидает решения администратора.")
        elif member.status == "denied":
            self.send(chat, "У тебя пока нет доступа к отчётам ПРАЙМ.",
                      reply_markup={"remove_keyboard": True})
        elif text.startswith("/") or not 2 <= len(text) <= 200:
            self.send(chat, "Чтобы подать заявку, напиши одним сообщением своё имя и откуда ты. До 200 символов.")
        else:
            member = self.members.apply(member.user_id, " ".join(text.split()))
            self.notify_admin(member)
            self.send(chat, "Заявка сохранена. Бот сообщит о решении администратора.")

    def handle_callback(self, callback: dict) -> None:
        callback_id = callback.get("id")
        if isinstance(callback_id, str):
            try:
                call_api(self.token, "answerCallbackQuery", {"callback_query_id": callback_id})
            except TelegramError:
                logger.warning("Не удалось подтвердить нажатие кнопки Telegram")
        identity = sender_in_private_chat(callback, callback.get("message", {}))
        if identity is None:
            return
        sender, chat = identity
        member = self.members.get(sender["id"])
        if member is None or member.status != "approved" or member.chat_id != chat:
            self.send(chat, "Доступ к отчётам открывает администратор. Начни с /start.")
            return

        action, _, target = (callback.get("data") or "").partition(":")
        self.handle_action(member, action, target)

    def handle_action(self, member: Member, action: str, target: str = "") -> None:
        chat = member.chat_id
        if action in ("approve", "deny", "applications", "members", "revoke"):
            if member.user_id == self.admin:
                self.admin_action(chat, action, target)
            return
        if action == "latest":
            self.show_report(member)
        elif action == "date":
            self.send(chat, "Введи дату отчёта в формате ГГГГ-ММ-ДД, например 2026-08-23.")
        elif action == "anomalies":
            self.show_anomalies(chat)
        elif action in ("subscribe", "unsubscribe"):
            subscribed = action == "subscribe"
            member = self.members.set_subscription(member.user_id, subscribed)
            message = "Ежедневная рассылка включена." if subscribed else "Ежедневная рассылка отключена."
            self.menu(member, message)

    def admin_action(self, chat: int, action: str, target: str) -> None:
        if action == "applications":
            pending = self.members.pending()
            if not pending:
                self.send(chat, "Новых заявок нет.")
            for member in pending:
                self.application_card(chat, member)
        elif action == "members":
            approved = self.members.approved(self.admin)
            if not approved:
                self.send(chat, "Пока нет одобренных участников.")
            for member in approved:
                self.send(chat, escape(member.name),
                          reply_markup={"inline_keyboard": [[button("Отозвать доступ", f"revoke:{member.user_id}")]]})
        elif target.isascii() and target.isdecimal() and len(target) <= 16:
            user_id = int(target)
            if action in ("approve", "deny"):
                self.decide(chat, user_id, approve=action == "approve")
            elif action == "revoke" and user_id != self.admin:
                self.members.revoke(user_id)
                self.send(chat, "Доступ отозван.")

    def handle_update(self, update: dict) -> None:
        if "callback_query" in update:
            self.handle_callback(update["callback_query"])
        elif "message" in update:
            self.handle_message(update["message"])

    def poll(self) -> None:
        offset = 0
        while True:
            try:
                updates = call_api(self.token, "getUpdates",
                                   {"offset": offset, "timeout": 25, "allowed_updates": ["message", "callback_query"]},
                                   timeout=35)
            except TelegramError as exc:
                logger.warning("Не удалось получить события Telegram: %s", exc)
                sleep(5)
                continue
            for update in updates:
                try:
                    self.handle_update(update)
                except sqlite3.Error as exc:
                    logger.warning("Не удалось сохранить событие Telegram. Повторим обработку (%s)",
                                   type(exc).__name__)
                    sleep(2)
                    break
                except TelegramError as exc:
                    logger.warning("Не удалось ответить в Telegram (%s)", type(exc).__name__)
                offset = update["update_id"] + 1
