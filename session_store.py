"""Durable ownership and Claude-session bindings for Slack conversations."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Session:
    channel: str
    thread_ts: str
    owner: str
    profile: str
    agent_session_id: str | None


class SessionStore:
    """A small SQLite store, safe to reopen after the dispatcher restarts."""

    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    channel TEXT NOT NULL,
                    thread_ts TEXT NOT NULL,
                    owner TEXT NOT NULL,
                    profile TEXT NOT NULL DEFAULT 'claude',
                    agent_session_id TEXT,
                    PRIMARY KEY (channel, thread_ts)
                )
                """
            )
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS channel_owners (
                    channel TEXT PRIMARY KEY,
                    owner TEXT NOT NULL
                )
                """
            )
            columns = {row[1] for row in db.execute("PRAGMA table_info(sessions)")}
            if "profile" not in columns:
                db.execute("ALTER TABLE sessions ADD COLUMN profile TEXT NOT NULL DEFAULT 'claude'")

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path)

    def get(self, channel: str, thread_ts: str) -> Session | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT channel, thread_ts, owner, profile, agent_session_id FROM sessions "
                "WHERE channel = ? AND thread_ts = ?",
                (channel, thread_ts),
            ).fetchone()
        return Session(*row) if row else None

    def get_or_create(self, channel: str, thread_ts: str, owner: str, profile: str) -> Session:
        """Return the original binding; a later requester cannot take it over."""
        with self._connect() as db:
            db.execute(
                "INSERT OR IGNORE INTO sessions (channel, thread_ts, owner, profile) VALUES (?, ?, ?, ?)",
                (channel, thread_ts, owner, profile),
            )
            row = db.execute(
                "SELECT channel, thread_ts, owner, profile, agent_session_id FROM sessions "
                "WHERE channel = ? AND thread_ts = ?",
                (channel, thread_ts),
            ).fetchone()
        assert row is not None
        return Session(*row)

    def delete(self, channel: str, thread_ts: str) -> None:
        with self._connect() as db:
            db.execute("DELETE FROM sessions WHERE channel = ? AND thread_ts = ?", (channel, thread_ts))

    def get_channel_owner(self, channel: str) -> str | None:
        with self._connect() as db:
            row = db.execute("SELECT owner FROM channel_owners WHERE channel = ?", (channel,)).fetchone()
        return row[0] if row else None

    def set_channel_owner(self, channel: str, owner: str) -> None:
        """Record the allowed person who added tuxAI to this shared channel."""
        with self._connect() as db:
            db.execute(
                "INSERT INTO channel_owners (channel, owner) VALUES (?, ?) "
                "ON CONFLICT(channel) DO UPDATE SET owner = excluded.owner",
                (channel, owner),
            )

    def set_agent_session_id(self, channel: str, thread_ts: str, session_id: str | None) -> None:
        with self._connect() as db:
            db.execute(
                "UPDATE sessions SET agent_session_id = ? WHERE channel = ? AND thread_ts = ?",
                (session_id, channel, thread_ts),
            )
