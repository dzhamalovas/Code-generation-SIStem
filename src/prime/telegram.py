"""Доставка текстового отчёта через Telegram Bot API."""

import json
import logging
import os
import re
import sqlite3
from dataclasses import dataclass, field
from enum import Enum
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


logger = logging.getLogger(__name__)
MAX_MESSAGE_LENGTH = 4096


class TelegramError(RuntimeError):
    """Сообщение об ошибке, безопасное для вывода в терминал."""


class TelegramRejected(TelegramError):
    """Telegram явно отклонил сообщение; доставку можно повторить вручную."""


@dataclass(frozen=True)
class TelegramSettings:
    token: str = field(repr=False)
    chat_id: int

    @classmethod
    def from_env(cls) -> "TelegramSettings":
        token = os.environ.get("PRIME_TELEGRAM_BOT_TOKEN", "").strip()
        chat = os.environ.get("PRIME_TELEGRAM_CHAT_ID", "").strip()
        if not re.fullmatch(r"\d+:[A-Za-z0-9_-]+", token):
            raise TelegramError("Укажите токен бота в PRIME_TELEGRAM_BOT_TOKEN в .env.")
        if not re.fullmatch(r"-?[1-9]\d{0,15}", chat):
            raise TelegramError("Укажите числовой chat_id в PRIME_TELEGRAM_CHAT_ID в .env.")
        return cls(token=token, chat_id=int(chat))


def send_message(settings: TelegramSettings, text: str) -> int:
    request = Request(
        f"https://api.telegram.org/bot{settings.token}/sendMessage",
        data=json.dumps({"chat_id": settings.chat_id, "text": text, "parse_mode": "HTML"}, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urlopen(request, timeout=15) as response:
            payload = json.load(response)
    except HTTPError as exc:
        # HTTPError содержит URL с токеном; наружу передаём только код.
        if exc.code in (400, 401, 403, 404, 429):
            raise TelegramRejected(f"Telegram отклонил отчёт (HTTP {exc.code}).") from None
        raise TelegramError(f"Доставка не подтверждена (HTTP {exc.code}). Проверьте чат.") from None
    except (URLError, OSError, ValueError):
        raise TelegramError("Доставка не подтверждена. Проверьте чат.") from None

    if not isinstance(payload, dict) or payload.get("ok") is not True:
        raise TelegramError("Telegram не подтвердил доставку. Проверьте чат.")
    message = payload.get("result")
    if isinstance(message, dict):
        chat = message.get("chat")
        message_id = message.get("message_id")
        if isinstance(chat, dict) and chat.get("id") == settings.chat_id and type(message_id) is int:
            return message_id
    raise TelegramError("Telegram вернул неполное подтверждение доставки. Проверьте чат.")


class DeliveryKind(Enum):
    REPORT = ("telegram_reports", "report_date")
    ALERT = ("telegram_alerts", "incident_id")


def reserve_delivery(conn: sqlite3.Connection, chat_id: int, kind: DeliveryKind, key: str) -> str | None:
    """Вернуть прежний статус или зарезервировать единственную отправку."""
    table, key_column = kind.value
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            f"CREATE TABLE IF NOT EXISTS {table} ("
            f"chat_id INTEGER NOT NULL, {key_column} TEXT NOT NULL, "
            f"status TEXT NOT NULL, message_id INTEGER, PRIMARY KEY (chat_id, {key_column}))"
        )
        claim = conn.execute(
            f"INSERT INTO {table} (chat_id, {key_column}, status) VALUES (?, ?, 'sending') "
            f"ON CONFLICT (chat_id, {key_column}) DO UPDATE SET status = 'sending' "
            f"WHERE {table}.status = 'failed'",
            (chat_id, key),
        )
        if claim.rowcount == 1:
            return None
        row = conn.execute(f"SELECT status FROM {table} WHERE chat_id = ? AND {key_column} = ?",
                           (chat_id, key)).fetchone()
        return row[0]


def save_delivery(conn: sqlite3.Connection, chat_id: int, kind: DeliveryKind, key: str,
                  status: str, message_id: int | None = None) -> None:
    table, key_column = kind.value
    with conn:
        conn.execute(f"UPDATE {table} SET status = ?, message_id = ? WHERE chat_id = ? AND {key_column} = ?",
                     (status, message_id, chat_id, key))


def deliver_message(conn: sqlite3.Connection, settings: TelegramSettings,
                    kind: DeliveryKind, key: str, text: str) -> bool:
    """Вернуть False, если сообщение с этим ключом уже доставлено в чат."""
    if len(text) > MAX_MESSAGE_LENGTH:
        raise TelegramError("Сообщение длиннее 4096 символов. Сохраните полный отчёт через --output.")
    previous = reserve_delivery(conn, settings.chat_id, kind, key)
    if previous == "sent":
        logger.info("Сообщение %s %s уже доставлено в Telegram", kind.name, key)
        return False
    if previous is not None:
        raise TelegramError("Есть незавершённая или неподтверждённая попытка отправки. Проверьте чат.")

    try:
        message_id = send_message(settings, text)
    except TelegramError as exc:
        status = "failed" if isinstance(exc, TelegramRejected) else "uncertain"
        save_delivery(conn, settings.chat_id, kind, key, status)
        logger.warning("Отправка сообщения %s %s завершилась со статусом %s", kind.name, key, status)
        raise
    save_delivery(conn, settings.chat_id, kind, key, "sent", message_id)
    logger.info("Сообщение %s %s доставлено в Telegram, message_id=%s", kind.name, key, message_id)
    return True


def deliver_report(conn: sqlite3.Connection, settings: TelegramSettings, report_date: str, text: str) -> bool:
    return deliver_message(conn, settings, DeliveryKind.REPORT, report_date, text)


def deliver_alert(conn: sqlite3.Connection, settings: TelegramSettings, incident_id: str, text: str) -> bool:
    return deliver_message(conn, settings, DeliveryKind.ALERT, incident_id, text)
