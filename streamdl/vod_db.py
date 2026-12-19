"""Track VOD downloads and one-shot requests alongside the v3 download table."""

from __future__ import annotations

import os
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

_SCHEMA = """CREATE TABLE IF NOT EXISTS downloaded_vods (
    vod_id TEXT PRIMARY KEY,
    user TEXT NOT NULL,
    site TEXT NOT NULL,
    title TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'downloading',
    started_at TEXT NOT NULL,
    completed_at TEXT
)"""

# A request belongs to one channel, not its entire download history.
_REQUESTS = """CREATE TABLE IF NOT EXISTS vod_redownload_requests (
    site TEXT NOT NULL,
    user TEXT NOT NULL,
    PRIMARY KEY (site, user)
)"""

# Only an explicit request can reclaim a completed VOD for the same channel.
_CLAIM = """INSERT INTO downloaded_vods (vod_id, user, site, title, status, started_at)
VALUES (?, ?, ?, ?, 'downloading', ?)
ON CONFLICT(vod_id) DO UPDATE SET status='downloading', started_at=?, completed_at=NULL
WHERE downloaded_vods.status = 'failed'
   OR (downloaded_vods.status = 'downloading' AND downloaded_vods.started_at <= ?)
   OR (? AND downloaded_vods.status = 'completed'
         AND downloaded_vods.site = excluded.site AND downloaded_vods.user = excluded.user)"""


def _timestamp(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")  # RFC 3339 in UTC, as v3 stored it


class VodDB:
    def __init__(self, path: str, *, existing: bool = False) -> None:
        if existing:
            # A CLI typo must never create a second database.
            uri = Path(path).absolute().as_uri() + "?mode=rw"
            self._conn = sqlite3.connect(uri, uri=True, isolation_level=None)
        else:
            os.makedirs(os.path.dirname(path) or ".", mode=0o755, exist_ok=True)
            self._conn = sqlite3.connect(path, isolation_level=None)
        try:
            # VOD tracking needs only a plain table, even in an existing database.
            self._conn.setconfig(sqlite3.SQLITE_DBCONFIG_TRUSTED_SCHEMA, False)
            self._conn.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, True)
            self._conn.setconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_TRIGGER, False)
            self._conn.setconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_VIEW, False)
            if existing:
                # Accept a v3/v4 history before the first daemon tick after upgrade.
                self._conn.execute(
                    "SELECT vod_id, user, site, status FROM downloaded_vods LIMIT 0"
                )
            else:
                self._conn.execute(_SCHEMA)
            self._conn.execute(_REQUESTS)
        except sqlite3.Error:
            self._conn.close()
            raise

    def close(self) -> None:
        self._conn.close()

    def request_redownload(self, site: str, user: str) -> bool:
        """Queue one check, coalescing repeated commands until the check finishes."""
        cur = self._conn.execute(
            "INSERT INTO vod_redownload_requests (site, user) VALUES (?, ?) "
            "ON CONFLICT DO NOTHING",
            (site, user),
        )
        return cur.rowcount > 0

    def redownload_requested(self, site: str, user: str) -> bool:
        return (
            self._conn.execute(
                "SELECT 1 FROM vod_redownload_requests WHERE site=? AND user=?",
                (site, user),
            ).fetchone()
            is not None
        )

    def finish_redownload(self, site: str, user: str) -> None:
        self._conn.execute(
            "DELETE FROM vod_redownload_requests WHERE site=? AND user=?", (site, user)
        )

    def claim(
        self,
        vod_id: str,
        user: str,
        site: str,
        title: str,
        stale_threshold: float,
        *,
        redownload: bool = False,
    ) -> bool:
        """Atomically claim a new, failed, stale or explicitly requested VOD."""
        now = datetime.now(UTC)
        stamp = _timestamp(now)
        cutoff = _timestamp(now - timedelta(seconds=stale_threshold))
        cur = self._conn.execute(
            _CLAIM, (vod_id, user, site, title, stamp, stamp, cutoff, redownload)
        )
        return cur.rowcount > 0

    def mark_completed(self, vod_id: str) -> None:
        cur = self._conn.execute(
            "UPDATE downloaded_vods SET status='completed', completed_at=? WHERE vod_id=?",
            (_timestamp(datetime.now(UTC)), vod_id),
        )
        if cur.rowcount == 0:
            raise LookupError(f"VOD {vod_id} not found in database")

    def mark_failed(self, vod_id: str) -> None:
        cur = self._conn.execute(
            "UPDATE downloaded_vods SET status='failed' WHERE vod_id=?", (vod_id,)
        )
        if cur.rowcount == 0:
            raise LookupError(f"VOD {vod_id} not found in database")

    def status(self, vod_id: str) -> str | None:
        row = self._conn.execute(
            "SELECT status FROM downloaded_vods WHERE vod_id=?", (vod_id,)
        ).fetchone()
        return row[0] if row else None
