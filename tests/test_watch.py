"""The watch on the monitor, with a clock the tests move."""
import asyncio
import sqlite3
import time
from unittest.mock import AsyncMock, patch

import pytest

from push_site import push, watch
from push_site.__main__ import build_app
from push_site.app import WATCH, create_app
from push_site.push import generate_vapid_key, push_urgency
from push_site.status import parse_status
from push_site.storage import Store
from push_site.watch import FEED_DOWN, OFFLINE, OK, Watch
from tests.helpers import make_config, payload, signed, status
from tests.test_push import add_device

TITLES = {OFFLINE: "Monitor offline", FEED_DOWN: "Monitor has no beam data", OK: "Monitor working again"}
START = 1e6


class Site:
    """The watch and its store, checked every 30s as run() does while the clock
    moves on by the second, the first time after `phase` seconds; or every
    second, if that's None."""

    def __init__(self, tmp_path, phase=None):
        self.path, self.config, self.now, self.sent = tmp_path / "push.db", make_config(tmp_path), START, []
        self.phase, self.every = (0, 1) if phase is None else (phase, watch.CHECK_INTERVAL)
        self.announced = []  # each state announced, and how many seconds after the start
        self.store = None
        self.restart()

    def announce(self, notification):
        self.sent.append(notification)
        state = next(state for state, title in TITLES.items() if notification["title"] == title)
        self.announced.append((state, self.now - START))

    def restart(self):
        if self.store:
            self.store.close()
        self.store = Store(self.path)
        self.watch = Watch(self.config, self.store, self.announce, clock=lambda: self.now)

    def status(self, feed="connected", interval_s=30):
        """One status, and what's announced within a second of it."""
        health = {"mcr": "connected"} if feed is None else {"beam": feed, "mcr": "connected"}
        taken = parse_status(status(health=health, interval_s=interval_s))
        self.store._status, self.store._status_unsaved = (taken, self.now, self.now), True
        before = len(self.announced)
        self.watch.heard(taken)
        self.wait(1)
        return [state for state, _ in self.announced[before:]]

    def wait(self, seconds):
        """What's announced as time passes without a status."""
        before = len(self.announced)
        for _ in range(int(seconds)):
            self.now += 1
            if (self.now - START) % self.every == self.phase:
                self.watch.check()
        return [state for state, _ in self.announced[before:]]

    def run(self, feed, seconds, every=10, interval_s=30):
        """What's announced over `seconds` of a status every so many, the first at once."""
        return [state for _ in range(seconds // every) for state in self.status(feed, interval_s) + self.wait(every - 1)]


@pytest.fixture(params=[0, 7, 19])
def site(tmp_path, request):
    site = Site(tmp_path, request.param)
    yield site
    site.store.close()


# For a test of the exact second something's due without a status.
every_second = pytest.mark.parametrize("site", [None], indirect=True)
every_phase = pytest.mark.parametrize("site", range(30), indirect=True)
DOWN = ["disconnected", "error", "reconnecting"]
NEITHER = ["unknown", "starting", None]


@every_second
def test_offline_after_300s_and_one_all_clear(site):
    assert site.status() == []
    assert site.wait(298) == [] and site.wait(1) == [OFFLINE]
    assert site.wait(10_000) == []
    assert site.run("connected", 60) == [] and site.status() == [OK]
    assert site.run("connected", 1000) == []


@every_second
def test_offline_waits_for_three_of_a_long_interval(site):
    site.status(interval_s=200)
    site.restart()  # which takes the interval from the status it kept
    assert site.wait(599) == [] and site.wait(1) == [OFFLINE]
    site.run("connected", 400, 200, 200)
    assert site.sent.pop()["title"] == TITLES[OK]
    assert site.wait(399) == [] and site.wait(1) == [OFFLINE]


@pytest.mark.parametrize("feed", DOWN)
def test_feed_down_after_300s_and_one_all_clear(site, feed):
    assert site.run("connected", 100) == []
    assert site.run(feed, 300) == [] and site.status(feed) == [FEED_DOWN]
    assert site.run(feed, 1000) == []
    assert site.run("connected", 60) == [] and site.status() == [OK]
    assert site.run("connected", 1000) == []


def test_the_ways_of_being_down_count_together(site):
    for feed in DOWN:
        assert site.run(feed, 100) == []
    assert site.status("error") == [FEED_DOWN]


def test_a_feed_that_keeps_dropping_is_down(site):
    """Connected for up to 50s at a time: announced once, with no all-clear until it stays connected."""
    for _ in range(5):
        assert site.run("disconnected", 10) == [] and site.run("connected", 50) == []
    assert site.status("disconnected") == [FEED_DOWN]
    for _ in range(50):
        assert site.run("connected", 60) == [] and site.run("disconnected", 10) == []
    assert site.run("connected", 60) == [] and site.status() == [OK]


@every_phase
@pytest.mark.parametrize("down, up", [(5, 25), (10, 50)])
def test_a_dropping_feed_is_announced_when_due_whenever_the_checks_fall(site, down, up):
    for _ in range(20):
        site.run("disconnected", down, 5)
        site.run("connected", up, 5)
    assert site.announced == [(FEED_DOWN, 300)]


@every_phase
def test_a_feed_that_drops_again_after_60s_is_back_when_due_whenever_the_checks_fall(site):
    site.run("disconnected", 310, 5)
    for _ in range(20):
        site.run("connected", 65, 5)
        site.run("disconnected", 5, 5)
    assert site.announced == [(FEED_DOWN, 300), (OK, 370)]


def test_a_feed_connected_for_60s_was_only_briefly_down(site):
    for _ in range(10):
        assert site.run("disconnected", 290) == [] and site.run("connected", 70) == []
    assert site.run("disconnected", 300) == [] and site.status("disconnected") == [FEED_DOWN]


def test_a_drop_between_checks_still_breaks_the_connection(site):
    site.run("disconnected", 310)
    site.run("connected", 50)
    site.watch.heard(parse_status(status(health={"beam": "disconnected"})))  # and back before the next check
    assert site.run("connected", 60) == [] and site.status() == [OK]


def test_a_feed_is_not_announced_while_connected(site):
    site.run("disconnected", 290)
    assert site.run("connected", 50) == []  # past 300s since it went down
    assert site.status("disconnected") == [FEED_DOWN]


def test_silence_does_not_make_a_feed_up(site):
    site.run("disconnected", 310)
    assert site.status("connected") == site.wait(80) == []  # one status, however long ago
    assert site.status("connected") == [OK]  # two, with no more than an ordinary wait between them


def test_a_gap_breaks_the_connection(site):
    site.run("disconnected", 310)
    site.run("connected", 50)  # the last 10s before the end of this
    assert site.wait(80) == [] and site.run("connected", 60) == [] and site.status() == [OK]


@every_second
def test_silence_does_not_make_a_feed_down(site):
    site.run("disconnected", 290)
    assert site.wait(289) == [] and site.wait(1) == [OFFLINE]


def test_a_gap_short_of_offline_leaves_the_feed_down_since_it_went(site):
    site.run("disconnected", 100)
    assert site.wait(200) == [] and site.status("disconnected") == [FEED_DOWN]


def test_a_monitor_that_says_down_once_and_stops_is_only_offline(site):
    site.status("disconnected")
    assert site.wait(1000) == [OFFLINE]


def test_a_long_interval_needs_its_offline_limit_of_the_feed_down(site):
    """One sample every 600s: down for as long as three of them take."""
    for _ in range(3):  # a single sample is no alert
        assert site.run("disconnected", 600, 600, 600) == [] and site.run("connected", 1200, 600, 600) == []
    assert site.run("disconnected", 1800, 600, 600) == [] and site.status("disconnected", 600) == [FEED_DOWN]
    assert site.wait(599) == site.status("connected", 600) == site.wait(599) == []
    assert site.status("connected", 600) == [OK]


@pytest.mark.parametrize("feed", NEITHER)
def test_neither_up_nor_down_is_no_alert_and_no_all_clear_for_the_feed(site, feed):
    assert site.run(feed, 2000) == site.run("disconnected", 290) == site.run(feed, 1000) == []
    assert site.status("disconnected") == [FEED_DOWN]  # it was never back
    assert site.run(feed, 1000) == []
    assert site.run("connected", 60) == [] and site.status() == [OK]


@pytest.mark.parametrize("feed", NEITHER)
def test_back_without_a_feed_is_an_all_clear_once_it_has_stayed_so(site, feed):
    site.status(feed)
    assert site.wait(330) == [OFFLINE]
    assert site.run(feed, 300) == [] and site.status(feed) == [OK]
    assert site.run(feed, 1000) == []


def test_back_without_a_feed_isnt_judged_by_silence(site):
    site.status("unknown")
    site.wait(330)
    site.run("unknown", 290)
    assert site.wait(200) == []


@pytest.mark.parametrize("feed", ["unknown", "connected"])
def test_a_crash_looping_monitor_is_not_back(site, feed):
    site.status(feed)
    site.wait(330)
    for _ in range(20):
        assert site.run(feed, 50) == [] and site.wait(80) == []  # a gap of 90s
    assert site.run("unknown", 10) == site.run("connected", 50) == site.run("unknown", 290) == []


def test_an_ordinary_wait_is_no_gap(site):
    site.status("unknown")
    site.wait(330)
    assert site.run("unknown", 356, 89) == [] and site.status("unknown") == [OK]


def test_back_with_a_long_interval_is_an_all_clear(site):
    """The gap that starts again is 3 of the monitor's own intervals."""
    site.status("unknown", 200)
    assert site.wait(630) == [OFFLINE]
    assert site.run("unknown", 400, 200, 200) == [] and site.status("unknown", 200) == [OK]


def test_from_feed_down_to_offline_and_back(site):
    site.run("disconnected", 310)
    assert site.wait(1000) == [OFFLINE]
    assert site.run("connected", 400) == [OK]


@pytest.mark.parametrize("before", ["connected", "disconnected"])
def test_back_with_the_feed_down_is_never_an_all_clear(site, before):
    site.status(before)
    assert site.wait(1000) == [OFFLINE]
    assert site.run("unknown", 20) == []  # starting
    assert site.run("disconnected", 300) == [] and site.status("disconnected") == [FEED_DOWN]
    assert site.run("connected", 400) == [OK]


def test_back_with_the_feed_down_then_unknown_is_no_all_clear(site):
    site.status()
    site.wait(330)
    assert site.status("disconnected") == site.run("unknown", 1000) == []
    assert site.run("connected", 400) == [OK]


def test_back_starting_then_connected_is_one_all_clear(site):
    site.status()
    site.wait(330)
    assert site.run("unknown", 20) == site.run("connected", 60) == []
    assert site.run("connected", 400) == [OK]


def test_no_status_ever_is_no_alert(site):
    assert site.wait(5000) == []
    site.restart()
    assert site.wait(5000) == []


@every_second
def test_a_restart_while_ok(site):
    site.status()
    site.wait(200)
    site.now += 5000  # the site was down for longer than the limit
    site.restart()
    assert site.wait(299) == [] and site.wait(1) == [OFFLINE]


def test_a_restart_counts_the_feed_from_the_next_status(site):
    site.run("disconnected", 290)
    site.restart()
    assert site.wait(20) == []
    assert site.run("disconnected", 300) == [] and site.status("disconnected") == [FEED_DOWN]


@pytest.mark.parametrize("feed, seconds", [("connected", 60), ("unknown", 300)])
def test_a_restart_while_offline(site, feed, seconds):
    site.status()
    site.wait(330)
    site.restart()
    assert site.wait(1000) == []
    site.restart()
    assert site.wait(50) == site.run(feed, seconds) == [] and site.status(feed) == [OK]


def test_a_restart_while_the_feed_is_down(site):
    site.run("disconnected", 310)
    site.restart()
    assert site.wait(80) == site.run("unknown", 1000) == site.run("disconnected", 1000) == []
    site.restart()
    assert site.run("connected", 60) == [] and site.status() == [OK]
    site.restart()
    assert site.run("connected", 1000) == []


@every_second
def test_a_restart_while_the_feed_is_down_then_silence(site):
    site.run("disconnected", 310)
    site.restart()
    assert site.wait(299) == [] and site.wait(1) == [OFFLINE]


def test_what_the_notifications_say(site, monkeypatch):
    monkeypatch.setattr(watch, "_when", lambda ts: f"<{ts:.0f}>")
    site.status()
    site.wait(330)
    monkeypatch.setattr(watch.time, "time", lambda: 5.0)  # when the feed is first down
    site.run("disconnected", 310)
    site.run("connected", 70)
    offline, feed_down, clear = site.sent
    assert offline["text"] == ("Nothing has come from the beam monitor since <1000000>. No beam, experiment, MCR news or "
                               "daily summary notifications are being sent until it's back.")
    assert "since <5>. No beam or experiment notifications" in feed_down["text"]
    assert "being sent again" in clear["text"]
    assert [(n["severity"], push_urgency(n)) for n in site.sent] == [("warning", "high")] * 2 + [("good", "normal")]
    assert site.store.feed(10) == [clear, feed_down, offline] and {n["topic"] for n in site.sent} == {"Monitor"}
    assert len({n["id"] for n in site.sent}) == 3 and set(offline) == set(payload()) - {"v"} | {"monitor_version"}


def test_the_time_names_its_zone():
    assert watch._when(0).startswith(("01 Jan", "31 Dec")) and len(watch._when(0).split()) == 4


@every_second
def test_a_notification_that_cant_be_stored_is_tried_again(site):
    site.status()
    with patch.object(site.store, "add_notification", side_effect=sqlite3.OperationalError("locked")):
        with pytest.raises(sqlite3.OperationalError):
            site.wait(300)
    assert site.sent == [] and site.wait(1) == [OFFLINE]


async def test_a_status_is_accepted_though_its_alert_cant_be_stored_yet(site, aiohttp_client, caplog, monkeypatch):
    monkeypatch.setattr("push_site.app.over_ingest_socket", lambda request: True)  # the test client talks TCP
    app = create_app(site.config, site.store, site.announce, "BPublicKey")
    app[WATCH] = site.watch
    client = await aiohttp_client(app)
    assert site.run("disconnected", 300) == []
    with patch.object(site.store, "add_notification", side_effect=sqlite3.OperationalError("locked")) as add:
        for second in range(30, 60, 5):
            sent = signed(status(health={"beam": "disconnected"}, generated_at=f"2026-10-13T10:32:{second}+00:00"))
            assert (await client.post("/ingest/status", **sent)).status == 204
        assert add.call_count == 1  # the rest is left to run(), as each try may block
        site.watch._check_safely()
        assert add.call_count == 2
    assert site.sent == [] and caplog.text.count("Checking on the monitor failed") == 1
    site.watch._check_safely()
    assert site.announced == [(FEED_DOWN, 300)] and not site.watch._check_failed


def test_the_state_and_its_notification_are_saved_together(site):
    site.store.db.execute("DROP TABLE monitor_state")
    with pytest.raises(sqlite3.OperationalError):
        site.store.add_notification({"id": "a", "topic": "Monitor"}, 10, 7, monitor_state=OFFLINE)
    assert site.store.feed(10) == []


async def test_an_error_doesnt_stop_later_checks(site, caplog, monkeypatch):
    monkeypatch.setattr(watch, "CHECK_INTERVAL", 0)
    checked = asyncio.Event()
    calls = [lambda: 1 / 0, checked.set]
    site.watch.check = lambda: calls.pop(0)() if calls else None
    task = asyncio.create_task(site.watch.run())
    await asyncio.wait_for(checked.wait(), 2)
    task.cancel()
    assert "Checking on the monitor failed" in caplog.text


async def test_it_checks_within_about_30s_of_an_alert_being_due(site, monkeypatch):
    slept = []

    async def sleep(seconds):
        if site.sent or len(slept) > 400:
            raise asyncio.CancelledError
        slept.append(seconds)
        site.now += seconds
    site.status()
    site.wait(54)  # so that no check falls when it's due
    due = site.now + 245
    monkeypatch.setattr(watch.asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        await site.watch.run()
    assert due <= site.now <= due + 30 and min(slept) >= 1  # nor does it spin


def test_a_clock_change_doesnt_count_as_time(site):
    app = create_app(site.config, site.store, site.sent.append, "BPublicKey")
    assert app[WATCH]._clock is time.monotonic


async def test_the_site_watches_the_monitor_and_pushes(tmp_path, aiohttp_client, monkeypatch):
    """The whole site: a status over /ingest/status, silence, a push, and a clean stop."""
    monkeypatch.setattr("push_site.app.over_ingest_socket", lambda request: True)  # the test client talks TCP
    monkeypatch.setattr(watch, "OFFLINE_AFTER", 0)
    monkeypatch.setattr(watch, "STALE_INTERVALS", 0.05)
    monkeypatch.setattr(watch, "FEED_UP_AFTER", 0)
    monkeypatch.setattr(watch, "CHECK_INTERVAL", 0.01)
    generate_vapid_key(tmp_path / "vapid.pem")
    store = Store(tmp_path / "push.db")
    add_device(store, "https://fcm.googleapis.com/a", topics=["Monitor"])
    sent = asyncio.Queue()
    with patch.object(push, "webpush_async", new=AsyncMock(side_effect=lambda *a, **k: sent.put_nowait((a, k)))):
        client = await aiohttp_client(build_app(make_config(tmp_path), store))
        await asyncio.sleep(0.05)
        assert sent.empty()  # no status yet
        assert (await client.post("/ingest/status", **signed(status(interval_s=1)))).status == 204
        args, kwargs = await asyncio.wait_for(sent.get(), 2)
        assert "Monitor offline" in args[1] and kwargs["headers"] == {"Urgency": "high", "Topic": "Monitor"}
        newer = status(interval_s=60, generated_at="2026-10-13T10:32:30+00:00")
        assert (await client.post("/ingest/status", **signed(newer))).status == 204
        args, kwargs = await asyncio.wait_for(sent.get(), 2)
        assert "Monitor working again" in args[1] and kwargs["headers"] == {"Urgency": "normal", "Topic": "Monitor"}
        await client.close()
    assert not [t for t in asyncio.all_tasks() if "Watch.run" in repr(t)]
    store.close()

