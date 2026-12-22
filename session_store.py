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
                    agent_session_id TEXT,
                    PRIMARY KEY (channel, thread_ts)
                )
                """
            )

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path)

    def get(self, channel: str, thread_ts: str) -> Session | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT channel, thread_ts, owner, agent_session_id FROM sessions "
                "WHERE channel = ? AND thread_ts = ?",
                (channel, thread_ts),
            ).fetchone()
        return Session(*row) if row else None

    def get_or_create(self, channel: str, thread_ts: str, owner: str) -> Session:
        """Return the original binding; a later requester cannot take it over."""
        with self._connect() as db:
            db.execute(
                "INSERT OR IGNORE INTO sessions (channel, thread_ts, owner) VALUES (?, ?, ?)",
                (channel, thread_ts, owner),
            )
            row = db.execute(
                "SELECT channel, thread_ts, owner, agent_session_id FROM sessions "
                "WHERE channel = ? AND thread_ts = ?",
                (channel, thread_ts),
            ).fetchone()
        assert row is not None
        return Session(*row)

    def set_agent_session_id(self, channel: str, thread_ts: str, session_id: str | None) -> None:
        with self._connect() as db:
            db.execute(
                "UPDATE sessions SET agent_session_id = ? WHERE channel = ? AND thread_ts = ?",
                (session_id, channel, thread_ts),
            )
