"""Watches the monitor, and notifies when it goes quiet or loses its beam data.

One state, "ok", "feed down" or "offline", from the statuses that come (see
status.py). Each change of it is announced once; the state last announced is
in the database, so a restart of the site neither repeats an alert nor loses
the all-clear.
"""
import asyncio
import logging
import math
import time
import uuid
from datetime import datetime, timezone
from typing import Callable, Optional, Tuple

from push_site.config import Config
from push_site.prefs import MONITOR_TOPIC
from push_site.storage import Store

logger = logging.getLogger(__name__)

STALE_INTERVALS = 3  # a status this many of its intervals old says the monitor's offline
OFFLINE_AFTER = 300  # seconds without a status before that's announced (or STALE_INTERVALS, if longer)
FEED_DOWN_AFTER = 300  # seconds the monitor's beam data has to be down for (or the offline limit, if longer)
FEED_UP_AFTER = 60  # seconds it has to be connected without a break to be back: a connection may drop at once
CHECK_INTERVAL = 30  # seconds
FEED_DOWN_HEALTH = ("disconnected", "error", "reconnecting")  # health.beam without beam data; as in app.js's healthText()

OK, FEED_DOWN, OFFLINE = "ok", "feed down", "offline"
# What each state's notification says: emoji, title, text, severity.
MESSAGES = {
    OFFLINE: ("⚠️", "Monitor offline", "Nothing has come from the beam monitor since {since}. No beam, experiment, "
              "MCR news or daily summary notifications are being sent until it's back.", "warning"),
    FEED_DOWN: ("⚠️", "Monitor has no beam data", "The beam monitor has reported having no beam or instrument data "
                "since {since}. No beam or experiment notifications are being sent until that's back.", "warning"),
    OK: ("✅", "Monitor working again", "The beam monitor's notifications are being sent again.", "good"),
}


class Watch:
    def __init__(self, config: Config, store: Store, on_notification: Callable[[dict], None],
                 clock: Callable[[], float] = time.monotonic):
        self._config, self._store, self._on_notification, self._clock = config, store, on_notification, clock
        self._announced = store.monitor_state() or OK
        kept = store.status()
        # Seconds without a status that leave a gap in them (_limit() for offline); none do before the first ever.
        self._stale = STALE_INTERVALS * kept[0]["interval_s"] if kept else math.inf
        self._heard_at = clock()  # when the last status came, or the site started
        # What the last status said of the feed (OK, FEED_DOWN or neither), and since when without a change or a gap.
        self._feed, self._feed_since = None, clock()
        # When the feed went down, by `clock` and as Unix time; only FEED_UP_AFTER of OK or a time offline ends it.
        self._feed_down: Optional[Tuple[float, float]] = None
        self._check_failed = False  # whether the last check did

    def heard(self, status: dict) -> None:
        """Take note of a status that has just come, and announce what it changes:
        a feed that keeps dropping may never be down, nor back, at one of run()'s checks."""
        now = self._clock()
        health = status["health"].get("beam")
        feed = OK if health == "connected" else FEED_DOWN if health in FEED_DOWN_HEALTH else "neither"
        if feed != self._feed or now - self._heard_at >= self._stale:
            self._feed, self._feed_since = feed, now
        if now - self._heard_at >= self._limit() or feed == OK and now - self._feed_since >= FEED_UP_AFTER:
            self._feed_down = None
        if feed == FEED_DOWN and self._feed_down is None:
            self._feed_down = now, time.time()
        self._heard_at, self._stale = now, STALE_INTERVALS * status["interval_s"]
        if not self._check_failed:  # else left to run(), as each try may block for the database's busy timeout
            self._check_safely()

    def _limit(self) -> float:
        return max(OFFLINE_AFTER, self._stale)

    def _state(self) -> str:
        """The state to have announced: the last one until it's known to have
        changed. Only offline is judged by silence, the feed by the time
        between statuses."""
        if self._clock() - self._heard_at >= self._limit():
            return OFFLINE
        said_for = self._heard_at - self._feed_since
        if self._feed == FEED_DOWN and self._heard_at - self._feed_down[0] >= max(FEED_DOWN_AFTER, self._limit()):
            return FEED_DOWN
        if self._feed == OK and said_for >= FEED_UP_AFTER:
            return OK
        # A monitor that says neither, e.g. without a feed, is back once it has stayed so.
        if self._announced == OFFLINE and not self._feed_down and said_for >= FEED_DOWN_AFTER:
            return OK
        return self._announced

    def check(self) -> None:
        """Announce the state, if it has changed."""
        state = self._state()
        if state == self._announced:
            return
        emoji, title, text, severity = MESSAGES[state]
        since = self._feed_down[1] if state == FEED_DOWN else self._store.status()[1]
        notification = {
            "id": str(uuid.uuid4()), "title": title, "text": text.format(since=_when(since)), "emoji": emoji,
            "url_label": "", "topic": MONITOR_TOPIC, "severity": severity, "facts": [], "url": None,
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"), "monitor_version": "",
        }
        self._store.add_notification(notification, self._config.feed_items_per_kind, self._config.feed_max_days,
                                     monitor_state=state)
        self._announced = state  # only once it's stored, or else the next check tries again
        logger.info(f"Announced the monitor's state: {state}")
        self._on_notification(notification)

    def _check_safely(self) -> None:
        """An error, e.g. a locked database, is left to run()'s next check, and
        logged once: it mustn't stop the later ones, nor refuse the status that
        has just come."""
        try:
            self.check()
            self._check_failed = False
        except Exception:
            if not self._check_failed:
                logger.exception("Checking on the monitor failed")
            self._check_failed = True

    async def run(self) -> None:
        """Check regularly too, for silence."""
        while True:
            await asyncio.sleep(CHECK_INTERVAL)
            self._check_safely()


def _when(ts: float) -> str:
    """In the server's timezone, named as the reader's may differ."""
    return datetime.fromtimestamp(ts).astimezone().strftime("%d %b %H:%M %Z")
