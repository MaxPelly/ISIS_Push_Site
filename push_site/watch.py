"""Watches the monitor, and notifies when it goes quiet or loses its beam data.

One state, "ok", "feed down" or "offline", from the statuses that come (see
status.py). Each change of it is announced once; the state last announced is
in the database, so a restart of the site neither repeats an alert nor loses
the all-clear.
"""
import asyncio
import logging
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
FEED_DOWN_AFTER = 300  # seconds the monitor's beam data has to be down for
CHECK_INTERVAL = 30  # seconds
FEED_DOWN_HEALTH = ("disconnected", "error", "reconnecting")  # health.beam without beam data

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
        self._announced = store.monitor_state()
        kept = store.status()
        self._limit = _limit(kept[0]) if kept else None  # seconds without a status that mean offline; None before the first
        self._heard_at = clock()  # when the last status came, or the site started
        self._back_at: Optional[float] = None  # when they began to come, since the site started or the monitor was offline
        self._feed_up = False  # whether the last status said so
        # When the feed went down, by `clock` and as Unix time; only "connected" or a time offline ends it.
        self._feed_down: Optional[Tuple[float, float]] = None

    def heard(self, status: dict) -> None:
        """Take note of a status that has just come."""
        now = self._clock()
        if self._back_at is None or now - self._heard_at >= self._limit:
            self._back_at, self._feed_down = now, None
        self._heard_at, self._limit = now, _limit(status)
        feed = status["health"].get("beam")
        self._feed_up = feed == "connected"
        if self._feed_up:
            self._feed_down = None
        elif feed in FEED_DOWN_HEALTH and self._feed_down is None:
            self._feed_down = now, time.time()

    def _state(self) -> str:
        """The state to have announced: the last one until it's known to have
        changed, so there's no all-clear while the feed is, or may be, down."""
        now = self._clock()
        if self._limit is None:
            return self._announced
        if now - self._heard_at >= self._limit:
            return OFFLINE
        if self._back_at is None:
            return self._announced
        if self._feed_down:
            return FEED_DOWN if now - self._feed_down[0] >= FEED_DOWN_AFTER else self._announced
        if self._feed_up:
            return OK
        # Neither up nor down: a monitor that's starting, or one without a feed, which is back once it has stayed so.
        return OK if self._announced == OFFLINE and now - self._back_at >= FEED_DOWN_AFTER else self._announced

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

    async def run(self) -> None:
        while True:
            await asyncio.sleep(CHECK_INTERVAL)
            try:
                self.check()
            except Exception:  # e.g. a locked database; never let one stop the later checks
                logger.exception("Checking on the monitor failed")


def _limit(status: dict) -> float:
    return max(OFFLINE_AFTER, STALE_INTERVALS * status["interval_s"])


def _when(ts: float) -> str:
    """In the server's timezone, named as the reader's may differ."""
    return datetime.fromtimestamp(ts).astimezone().strftime("%d %b %H:%M %Z")
