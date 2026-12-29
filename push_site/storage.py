"""SQLite storage.

Every query is small and indexed, on a local file, so they run directly on
the event loop rather than through a thread pool.
"""
import hashlib
import json
import logging
import math
import os
import secrets
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from typing import List, Optional, Tuple

from push_site.prefs import DEFAULT_PREFS, FEED_KINDS, OTHER_KIND

logger = logging.getLogger(__name__)

SCHEMA = """
-- The monitor's latest status (see status.py); generated_at as Unix time.
CREATE TABLE IF NOT EXISTS status (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    generated_at REAL NOT NULL,
    received_at REAL NOT NULL,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS feed (
    id TEXT PRIMARY KEY,
    received_at REAL NOT NULL,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS feed_received_at ON feed (received_at);
-- Invite and device tokens are random, so a plain SHA-256 of each is stored.
CREATE TABLE IF NOT EXISTS invites (
    token_hash TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    uses_left INTEGER NOT NULL,
    expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS devices (
    id INTEGER PRIMARY KEY,
    token_hash TEXT NOT NULL UNIQUE,
    label TEXT NOT NULL,
    created_at REAL NOT NULL,
    last_seen REAL NOT NULL,
    prefs TEXT NOT NULL  -- JSON, see prefs.parse_prefs()
);
-- Every topic seen in a notification, for the preferences page.
CREATE TABLE IF NOT EXISTS topics (
    name TEXT PRIMARY KEY,
    last_seen REAL NOT NULL
);
-- One per device (browser). Deleted with the device: revoked, forgotten or idle.
CREATE TABLE IF NOT EXISTS subscriptions (
    device_id INTEGER PRIMARY KEY REFERENCES devices (id) ON DELETE CASCADE,
    endpoint TEXT NOT NULL UNIQUE,
    p256dh TEXT NOT NULL,
    auth TEXT NOT NULL
);
"""

# Changes to the tables above, in order; `PRAGMA user_version` counts those a
# database has had. Never edit or remove one. A new column needs a default (or
# to be nullable), so the previous release still works on the database after a rollback.
MIGRATIONS = (
    # How many devices have joined with an invite, to number them.
    "ALTER TABLE invites ADD COLUMN redeemed INTEGER NOT NULL DEFAULT 0",
    # The state of the monitor last announced (see watch.py).
    "CREATE TABLE monitor_state (id INTEGER PRIMARY KEY CHECK (id = 1), announced TEXT NOT NULL)",
    # Every device starts with the Monitor topic on, as new ones do.
    "UPDATE devices SET prefs = json_insert(prefs, '$.topics[#]', 'Monitor') "
    "WHERE NOT EXISTS (SELECT 1 FROM json_each(prefs, '$.topics') WHERE value = 'Monitor')",
)

STATUS_SAVE_INTERVAL = 60  # seconds: the newest status is written at most this often (and on close)
DEVICE_IDLE_LIMIT = 365 * 86400  # a device unused for this long has to be invited again
TOPIC_RETENTION = 90 * 86400  # topics not seen for this long drop off the preferences page
LAST_SEEN_RESOLUTION = 3600  # last_seen is only rewritten when this much older
# Each feed row's kind, for pruning (see prefs.FEED_KINDS); the names are
# fixed identifiers, so they can be written into the SQL.
_KIND = ("CASE json_extract(payload, '$.topic') "
         + " ".join(f"WHEN '{topic}' THEN '{kind}'" for topic, kind in FEED_KINDS.items())
         + f" ELSE '{OTHER_KIND}' END")


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


INVITE_ID_LENGTH = 8  # an invite's id is this much of its hash, which gives nothing of its token away
_INVITE_ID = f"substr(token_hash, 1, {INVITE_ID_LENGTH})"


class Store:
    def __init__(self, path: Path):
        if str(path) != ":memory:" and not path.exists():
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            # Created owner-only; SQLite gives the -wal/-shm files the same mode.
            os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
        # A short busy timeout: queries run on the event loop, so a CLI command
        # holding a write lock mustn't stall every request for the default 5s.
        self.db = sqlite3.connect(path, timeout=1)  # each `with self.db:` block is one transaction
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode = WAL")
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.executescript(SCHEMA)
        self._migrate()
        # The newest status, kept in memory as it comes every few seconds and
        # saved at most every STATUS_SAVE_INTERVAL (and on close), so a restart
        # can serve it at once: (status, generated_at, received_at).
        row = self.db.execute("SELECT payload, generated_at, received_at FROM status").fetchone()
        self._status = (json.loads(row["payload"]), row["generated_at"], row["received_at"]) if row else None
        self._status_saved_at, self._status_unsaved = -math.inf, False
        self._status_save_failed = False

    def _migrate(self) -> None:
        def done() -> int:
            return self.db.execute("PRAGMA user_version").fetchone()[0]

        if done() >= len(MIGRATIONS):  # (more after a rollback)
            return
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")  # the site and a command may both be starting
            for number, change in enumerate(MIGRATIONS[done():], done() + 1):
                self.db.execute(change)
                self.db.execute(f"PRAGMA user_version = {number}")

    def close(self) -> None:
        try:
            if self._status_unsaved:
                self._save_status(time.time())
            if self._status_unsaved:
                logger.warning("The latest status wasn't saved, so a restart won't serve it until the next comes")
        finally:
            self.db.close()

    def add_notification(self, notification: dict, per_kind: int, max_days: float,
                         now: Optional[float] = None, monitor_state: Optional[str] = None) -> bool:
        """Store a notification and prune the feed to the newest `per_kind`
        of each kind, none older than `max_days`. False if one with the same
        id was already stored (a retry or replay). With the `monitor_state`
        it announces, if it does, saved in the same transaction."""
        now = time.time() if now is None else now
        with self.db:
            inserted = self.db.execute(
                "INSERT OR IGNORE INTO feed (id, received_at, payload) VALUES (?, ?, ?)",
                (notification["id"], now, json.dumps(notification)),
            ).rowcount == 1
            # Newest by rowid (insertion order), so a clock step can't reorder it.
            self.db.execute(
                "DELETE FROM feed WHERE received_at < ? OR rowid IN (SELECT rowid FROM ("
                f"SELECT rowid, ROW_NUMBER() OVER (PARTITION BY {_KIND} ORDER BY rowid DESC) AS n FROM feed"
                ") WHERE n > ?)",
                (now - max_days * 86400, per_kind),
            )
            if inserted and notification.get("topic"):
                self.db.execute("INSERT OR REPLACE INTO topics (name, last_seen) VALUES (?, ?)",
                                (notification["topic"], now))
                self.db.execute("DELETE FROM topics WHERE last_seen < ?", (now - TOPIC_RETENTION,))
            if monitor_state:
                self.db.execute("INSERT OR REPLACE INTO monitor_state (id, announced) VALUES (1, ?)", (monitor_state,))
        return inserted

    def monitor_state(self) -> Optional[str]:
        """The state of the monitor last announced, if any has been."""
        row = self.db.execute("SELECT announced FROM monitor_state").fetchone()
        return row["announced"] if row else None

    def feed(self, limit: int) -> List[dict]:
        """The newest `limit` notifications, newest first."""
        rows = self.db.execute("SELECT payload FROM feed ORDER BY rowid DESC LIMIT ?", (max(limit, 0),))
        return [json.loads(row["payload"]) for row in rows]

    def create_invite(self, label: str, uses: int, ttl: float, now: Optional[float] = None) -> str:
        """A new invite token, valid for `uses` redemptions within `ttl` seconds."""
        now = time.time() if now is None else now
        token = secrets.token_urlsafe(32)
        with self.db:
            self.db.execute("DELETE FROM invites WHERE expires_at <= ?", (now,))
            self._delete_idle_devices(now)
            self.db.execute(
                "INSERT INTO invites (token_hash, label, uses_left, expires_at) VALUES (?, ?, ?, ?)",
                (_hash(token), label, uses, now + ttl),
            )
        return token

    def redeem_invite(self, invite: str, now: Optional[float] = None) -> Optional[str]:
        """Use up one redemption of an invite and register a new device;
        returns the device's token, or None if the invite isn't valid.
        Devices that share an invite are numbered: "Group A #1", "Group A #2"."""
        now = time.time() if now is None else now
        with self.db:
            # Checked and used up in one statement, as a command may cancel it at any moment.
            rows = self.db.execute(
                "UPDATE invites SET uses_left = uses_left - 1, redeemed = redeemed + 1 "
                "WHERE token_hash = ? AND uses_left > 0 AND expires_at > ? RETURNING label, uses_left, redeemed",
                (_hash(invite), now),
            ).fetchall()
            if not rows:
                return None
            row = rows[0]
            self.db.execute("DELETE FROM invites WHERE uses_left <= 0")
            shared = row["uses_left"] + row["redeemed"] > 1
            label = f"{row['label']} #{row['redeemed']}" if shared else row["label"]
            token = secrets.token_urlsafe(32)
            self.db.execute(
                "INSERT INTO devices (token_hash, label, created_at, last_seen, prefs) VALUES (?, ?, ?, ?, ?)",
                (_hash(token), label, now, now, json.dumps(DEFAULT_PREFS)),
            )
        return token

    def invites(self, now: Optional[float] = None) -> List[sqlite3.Row]:
        """The invites that can still be used, the first to expire first."""
        return self.db.execute(
            f"SELECT {_INVITE_ID} AS id, label, uses_left, expires_at FROM invites "
            "WHERE uses_left > 0 AND expires_at > ? ORDER BY expires_at",
            (time.time() if now is None else now,),
        ).fetchall()

    def cancel_invite(self, invite_id: str, now: Optional[float] = None) -> Optional[str]:
        """Delete the usable invite with this id (see invites()); returns its
        label, or None if there isn't one."""
        now = time.time() if now is None else now
        with self.db:
            rows = self.db.execute(f"DELETE FROM invites WHERE {_INVITE_ID} = ? AND expires_at > ? RETURNING label",
                                   (invite_id, now)).fetchall()
        return rows[0]["label"] if rows else None

    def device_for_token(self, token: str, now: Optional[float] = None) -> Optional[int]:
        """The id of the device with this token, if it's been used within
        DEVICE_IDLE_LIMIT; keeps its last_seen (to the hour) up to date."""
        now = time.time() if now is None else now
        row = self.db.execute(
            "SELECT id, last_seen FROM devices WHERE token_hash = ? AND last_seen > ?",
            (_hash(token), now - DEVICE_IDLE_LIMIT),
        ).fetchone()
        if row is None:
            return None
        if now - row["last_seen"] >= LAST_SEEN_RESOLUTION:
            with self.db:
                self.db.execute("UPDATE devices SET last_seen = ? WHERE id = ?", (now, row["id"]))
        return row["id"]

    def device_label(self, device_id: int) -> Optional[str]:
        row = self.db.execute("SELECT label FROM devices WHERE id = ?", (device_id,)).fetchone()
        return row["label"] if row else None

    def _delete_idle_devices(self, now: float) -> None:
        self.db.execute("DELETE FROM devices WHERE last_seen <= ?", (now - DEVICE_IDLE_LIMIT,))

    def devices(self, now: Optional[float] = None) -> List[sqlite3.Row]:
        """The signed-in devices, with whether each has a push subscription
        (`push`) and its prefs (JSON); ones idle too long are deleted first."""
        with self.db:
            self._delete_idle_devices(time.time() if now is None else now)
        return self.db.execute(
            "SELECT id, label, created_at, last_seen, prefs, "
            "EXISTS (SELECT 1 FROM subscriptions WHERE device_id = devices.id) AS push FROM devices ORDER BY id"
        ).fetchall()

    def delete_device(self, device_id: int, label: Optional[str] = None) -> bool:
        """Delete a device, if a `label` is given only while that's its label;
        False if there was none to delete."""
        with self.db:
            return self.db.execute("DELETE FROM devices WHERE id = ? AND label = COALESCE(?, label)",
                                   (device_id, label)).rowcount == 1

    def set_subscription(self, device_id: int, endpoint: str, p256dh: str, auth: str) -> None:
        """Save a device's push subscription, replacing its old one, and any
        other device's with the same endpoint (the same browser signed in again)."""
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO subscriptions (device_id, endpoint, p256dh, auth) VALUES (?, ?, ?, ?)",
                (device_id, endpoint, p256dh, auth),
            )

    def delete_subscription(self, device_id: int) -> None:
        with self.db:
            self.db.execute("DELETE FROM subscriptions WHERE device_id = ?", (device_id,))

    def delete_endpoint(self, endpoint: str, device_id: int) -> None:
        """Drop a subscription the push service says has gone. Only the
        device it was sent to: another may have claimed the endpoint since."""
        with self.db:
            self.db.execute("DELETE FROM subscriptions WHERE endpoint = ? AND device_id = ?", (endpoint, device_id))

    def prefs(self, device_id: int) -> dict:
        return json.loads(self.db.execute("SELECT prefs FROM devices WHERE id = ?", (device_id,)).fetchone()["prefs"])

    def set_prefs(self, device_id: int, prefs: dict) -> None:
        with self.db:
            self.db.execute("UPDATE devices SET prefs = ? WHERE id = ?", (json.dumps(prefs), device_id))

    def set_status(self, status: dict, now: Optional[float] = None) -> bool:
        """Keep the monitor's status if it's newer than the one kept; False if
        it isn't (an older one re-sent, or out of order)."""
        now = time.time() if now is None else now
        generated = datetime.fromisoformat(status["generated_at"]).timestamp()
        if self._status and generated <= self._status[1]:
            return False
        self._status, self._status_unsaved = (status, generated, now), True
        if now - self._status_saved_at >= STATUS_SAVE_INTERVAL:
            self._save_status(now)
        return True

    def _save_status(self, now: float) -> None:
        """A database error (e.g. locked for longer than the busy timeout)
        leaves the status in memory, to be saved STATUS_SAVE_INTERVAL later
        rather than at every status, and is warned of once until a save works."""
        status, generated, received = self._status
        self._status_saved_at = now
        try:
            with self.db:
                self.db.execute(
                    "INSERT INTO status (id, generated_at, received_at, payload) VALUES (1, ?, ?, ?) "
                    "ON CONFLICT (id) DO UPDATE SET generated_at = excluded.generated_at, "
                    "received_at = excluded.received_at, payload = excluded.payload",
                    (generated, received, json.dumps(status, ensure_ascii=False)),
                )
        except sqlite3.Error as exc:
            if not self._status_save_failed:
                logger.warning(f"Couldn't save the status, still kept in memory: {exc}")
            self._status_save_failed = True
            return
        if self._status_save_failed:
            logger.info("Saved the status again")
        self._status_unsaved = self._status_save_failed = False

    def status(self) -> Optional[Tuple[dict, float]]:
        """The status kept, and when it came."""
        return (self._status[0], self._status[2]) if self._status else None

    def topics(self) -> List[str]:
        return [row["name"] for row in self.db.execute("SELECT name FROM topics ORDER BY name")]

    def push_targets(self, now: Optional[float] = None) -> List[dict]:
        """Every subscription of a device that's still signed in, with its prefs."""
        now = time.time() if now is None else now
        rows = self.db.execute(
            "SELECT s.device_id, s.endpoint, s.p256dh, s.auth, d.prefs FROM subscriptions s "
            "JOIN devices d ON d.id = s.device_id WHERE d.last_seen > ?",
            (now - DEVICE_IDLE_LIMIT,),
        )
        return [{**row, "prefs": json.loads(row["prefs"])} for row in map(dict, rows)]
