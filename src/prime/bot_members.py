"""Доступ к меню Telegram и настройки рассылки в SQLite."""

from dataclasses import dataclass
import sqlite3


@dataclass(frozen=True)
class Member:
    user_id: int
    chat_id: int
    name: str
    username: str
    introduction: str
    status: str
    subscribed: int | None
    notified: int


class Members:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        with conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS telegram_members (
                    user_id INTEGER PRIMARY KEY,
                    chat_id INTEGER NOT NULL UNIQUE,
                    name TEXT NOT NULL,
                    username TEXT NOT NULL,
                    introduction TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL CHECK (status IN ('new', 'pending', 'approved', 'denied')),
                    subscribed INTEGER CHECK (subscribed IN (0, 1)),
                    notified INTEGER NOT NULL DEFAULT 0 CHECK (notified IN (0, 1))
                )
            """)

    def get(self, user_id: int) -> Member | None:
        row = self.conn.execute("SELECT * FROM telegram_members WHERE user_id = ?", (user_id,)).fetchone()
        return Member(*row) if row else None

    def register(self, user_id: int, chat_id: int, name: str, username: str, *, is_admin: bool) -> Member:
        status = "approved" if is_admin else "new"
        with self.conn:
            self.conn.execute("""
                INSERT INTO telegram_members (user_id, chat_id, name, username, status)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (user_id) DO UPDATE SET
                    chat_id = excluded.chat_id, name = excluded.name, username = excluded.username,
                    status = CASE WHEN excluded.status = 'approved' THEN 'approved' ELSE telegram_members.status END
            """, (user_id, chat_id, name, username, status))
        return self.get(user_id)

    def apply(self, user_id: int, introduction: str) -> Member:
        with self.conn:
            self.conn.execute("""
                UPDATE telegram_members SET introduction = ?, status = 'pending', notified = 0
                WHERE user_id = ? AND status = 'new'
            """, (introduction, user_id))
        return self.get(user_id)

    def mark_notified(self, user_id: int) -> None:
        with self.conn:
            self.conn.execute("UPDATE telegram_members SET notified = 1 WHERE user_id = ?", (user_id,))

    def decide(self, user_id: int, *, approve: bool) -> Member | None:
        status = "approved" if approve else "denied"
        with self.conn:
            changed = self.conn.execute("""
                UPDATE telegram_members SET status = ? WHERE user_id = ? AND status = 'pending'
            """, (status, user_id)).rowcount
        return self.get(user_id) if changed else None

    def set_subscription(self, user_id: int, subscribed: bool) -> Member:
        with self.conn:
            self.conn.execute("""
                UPDATE telegram_members SET subscribed = ? WHERE user_id = ? AND status = 'approved'
            """, (subscribed, user_id))
        return self.get(user_id)

    def pending(self) -> list[Member]:
        rows = self.conn.execute("SELECT * FROM telegram_members WHERE status = 'pending' ORDER BY user_id")
        return [Member(*row) for row in rows]

    def approved(self, admin: int) -> list[Member]:
        rows = self.conn.execute("""
            SELECT * FROM telegram_members WHERE status = 'approved' AND user_id != ? ORDER BY name
        """, (admin,))
        return [Member(*row) for row in rows]

    def revoke(self, user_id: int) -> None:
        with self.conn:
            self.conn.execute("""
                UPDATE telegram_members SET status = 'denied', subscribed = 0
                WHERE user_id = ? AND status = 'approved'
            """, (user_id,))

    def recipients(self, configured_chat: int | None) -> list[int]:
        chats = {row[0] for row in self.conn.execute("""
            SELECT chat_id FROM telegram_members WHERE status = 'approved' AND subscribed = 1
        """)}
        if configured_chat is not None:
            row = self.conn.execute(
                "SELECT status, subscribed FROM telegram_members WHERE chat_id = ?", (configured_chat,),
            ).fetchone()
            if row is None or (row[0] == "approved" and row[1] != 0):
                chats.add(configured_chat)
        return sorted(chats)
