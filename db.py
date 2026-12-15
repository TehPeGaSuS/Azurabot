"""
db.py — SQLite schema and async helpers.
Only runtime state lives here: last announce times and the announce log.
Networks, channels and their settings always come from config.toml.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import AsyncIterator

import aiosqlite

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS channel_state (
    network_name      TEXT NOT NULL COLLATE NOCASE,
    channel           TEXT NOT NULL COLLATE NOCASE,
    last_announced_at TEXT NOT NULL,
    last_song_id      TEXT NOT NULL,
    PRIMARY KEY (network_name, channel)
);

CREATE TABLE IF NOT EXISTS announce_log (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    network_name TEXT NOT NULL,
    channel      TEXT NOT NULL,
    song_id      TEXT NOT NULL,
    announced_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_announce_log_lookup
    ON announce_log(network_name, channel, song_id, announced_at);
"""


class Database:
    def __init__(self, path: str) -> None:
        self.path = path
        self._db: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()

    async def connect(self) -> None:
        self._db = await aiosqlite.connect(self.path, isolation_level=None)
        self._db.row_factory = aiosqlite.Row
        await self._db.execute("PRAGMA journal_mode=WAL")
        await self._db.executescript(SCHEMA)
        log.info("Database connected: %s", self.path)

    async def close(self) -> None:
        if self._db:
            await self._db.close()

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[aiosqlite.Connection]:
        async with self._lock:
            try:
                await self._db.execute("BEGIN")
                yield self._db
                await self._db.execute("COMMIT")
            except Exception:
                await self._db.execute("ROLLBACK")
                raise

    # ------------------------------------------------------------------ #
    # Announce log
    # ------------------------------------------------------------------ #

    async def was_recently_announced(
        self,
        network_name: str,
        channel: str,
        song_id: str,
        window_sec: int,
    ) -> bool:
        async with self._lock:
            cur = await self._db.execute(
                """
                SELECT 1 FROM announce_log
                WHERE network_name=? AND channel=? AND song_id=?
                  AND datetime(announced_at) >= datetime('now', ?)
                LIMIT 1
                """,
                (network_name, channel, song_id, f"-{window_sec} seconds"),
            )
            return await cur.fetchone() is not None

    async def get_last_announced(self, network_name: str, channel: str) -> aiosqlite.Row | None:
        async with self._lock:
            cur = await self._db.execute(
                "SELECT last_announced_at, last_song_id FROM channel_state WHERE network_name=? AND channel=?",
                (network_name, channel),
            )
            return await cur.fetchone()

    async def log_announce(
        self, network_name: str, channel: str, song_id: str
    ) -> None:
        """Record an announcement: dedup log entry plus the channel's last announce time."""
        now = _now()
        async with self.transaction() as db:
            await db.execute(
                """
                INSERT INTO announce_log (network_name, channel, song_id, announced_at)
                VALUES (?, ?, ?, ?)
                """,
                (network_name, channel, song_id, now),
            )
            await db.execute(
                """
                INSERT INTO channel_state (network_name, channel, last_announced_at, last_song_id)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(network_name, channel)
                DO UPDATE SET last_announced_at=excluded.last_announced_at,
                              last_song_id=excluded.last_song_id
                """,
                (network_name, channel, now, song_id),
            )

    async def prune_announce_log(self, older_than_sec: int) -> int:
        async with self.transaction() as db:
            cur = await db.execute(
                "DELETE FROM announce_log WHERE datetime(announced_at) < datetime('now', ?)",
                (f"-{older_than_sec} seconds",),
            )
            return cur.rowcount


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()
