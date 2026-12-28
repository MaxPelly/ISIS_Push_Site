"""The watch on the monitor, with a clock the tests move."""
import asyncio
import sqlite3
from unittest.mock import AsyncMock, patch

import pytest

from push_site import push, watch
from push_site.__main__ import build_app
from push_site.push import generate_vapid_key, push_urgency
from push_site.status import parse_status
from push_site.storage import Store
from push_site.watch import FEED_DOWN, OFFLINE, OK, Watch
from tests.helpers import make_config, payload, signed, status
from tests.test_push import add_device

TITLES = {OFFLINE: "Monitor offline", FEED_DOWN: "Monitor has no beam data", OK: "Monitor working again"}


class Site:
    """The watch and its store, checked every second as the clock moves on."""

    def __init__(self, tmp_path):
        self.path, self.config, self.now, self.sent = tmp_path / "push.db", make_config(tmp_path), 1e6, []
        self.store = None
        self.restart()

    def restart(self):
        if self.store:
            self.store.close()
        self.store = Store(self.path)
        self.watch = Watch(self.config, self.store, self.sent.append, clock=lambda: self.now)

    def status(self, feed="connected", interval_s=30):
        """One status, and what's announced within a second of it."""
        health = {"mcr": "connected"} if feed is None else {"beam": feed, "mcr": "connected"}
        taken = parse_status(status(health=health, interval_s=interval_s))
        self.store._status, self.store._status_unsaved = (taken, self.now, self.now), True
        self.watch.heard(taken)
        return self.wait(1)

    def wait(self, seconds):
        """What's announced as time passes without a status."""
        before = len(self.sent)
        for _ in range(int(seconds)):
            self.now += 1
            self.watch.check()
        return [next(state for state, title in TITLES.items() if n["title"] == title) for n in self.sent[before:]]

    def run(self, feed, seconds):
        """What's announced over `seconds` of a status every 10."""
        return [state for _ in range(seconds // 10) for state in self.status(feed) + self.wait(9)]


@pytest.fixture
def site(tmp_path):
    site = Site(tmp_path)
    yield site
    site.store.close()


def test_offline_after_300s_and_one_all_clear(site):
    assert site.status() == []
    assert site.wait(298) == [] and site.wait(1) == [OFFLINE]
    assert site.wait(10_000) == []
    assert site.status() == [OK]
    assert site.run("connected", 1000) == []


def test_offline_waits_for_three_of_a_long_interval(site):
    site.status(interval_s=200)
    assert site.wait(598) == [] and site.wait(1) == [OFFLINE]
    site.status(interval_s=200)
    site.restart()  # which takes the interval from the status it kept
    assert site.wait(599) == [] and site.wait(1) == [OFFLINE]


@pytest.mark.parametrize("feed", ["disconnected", "error", "reconnecting"])
def test_feed_down_after_300s_and_one_all_clear(site, feed):
    assert site.run("connected", 100) == []
    assert site.run(feed, 290) == site.status(feed) == site.wait(8) == []
    assert site.wait(1) == [FEED_DOWN]
    assert site.run(feed, 1000) == []
    assert site.status("connected") == [OK]
    assert site.run("connected", 1000) == []


def test_only_connected_ends_the_feed_being_down(site):
    for feed in ("disconnected", "error", "reconnecting", "unknown", None):
        assert site.run(feed, 50) == []
    assert site.run("disconnected", 50) == [FEED_DOWN]
    assert site.run("unknown", 1000) == site.run(None, 1000) == []  # nor the alert
    assert site.status("connected") == [OK]


@pytest.mark.parametrize("feed", ["unknown", None, "disabled"])
def test_a_monitor_without_a_feed_is_no_alert(site, feed):
    assert site.run(feed, 2000) == []


def test_a_flapping_feed_starts_again_each_time(site):
    for _ in range(5):
        assert site.run("disconnected", 290) == [] and site.run("connected", 10) == []


def test_a_brief_connection_between_checks_counts(site):
    site.run("disconnected", 290)
    site.watch.heard(parse_status(status(health={"beam": "connected"})))
    assert site.run("disconnected", 290) == [] and site.run("disconnected", 10) == [FEED_DOWN]
    site.watch.heard(parse_status(status(health={"beam": "connected"})))  # and gone again before the next check
    assert site.run("disconnected", 1000) == []  # no all-clear while it's down, nor the same alert again


def test_from_feed_down_to_offline_and_back(site):
    site.run("disconnected", 310)
    assert site.wait(1000) == [OFFLINE]
    assert site.status("connected") == [OK]
    assert site.run("connected", 1000) == []


def test_offline_comes_first(site):
    """With the feed down for as long, only offline is announced."""
    site.status("disconnected")
    assert site.wait(1000) == [OFFLINE]


@pytest.mark.parametrize("before", ["connected", "disconnected"])
def test_back_with_the_feed_down_is_never_an_all_clear(site, before):
    site.status(before)
    assert site.wait(1000) == [OFFLINE]
    assert site.run("unknown", 20) == []  # starting
    assert site.run("disconnected", 290) == [] and site.run("disconnected", 10) == [FEED_DOWN]
    assert site.status("connected") == [OK]


def test_back_starting_then_connected_is_one_all_clear(site):
    site.status()
    site.wait(300)
    assert site.run("unknown", 20) == [] and site.run("connected", 400) == [OK]


def test_back_without_a_feed_is_an_all_clear_once_it_has_stayed_so(site):
    site.status("unknown")
    assert site.wait(300) == [OFFLINE]
    assert site.run("unknown", 290) == [] and site.run("unknown", 10) == [OK]
    assert site.run("unknown", 1000) == []


def test_no_status_ever_is_no_alert(site):
    assert site.wait(5000) == []
    site.restart()
    assert site.wait(5000) == []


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
    assert site.run("disconnected", 290) == [] and site.run("disconnected", 10) == [FEED_DOWN]


def test_a_restart_while_offline(site):
    site.status()
    site.wait(300)
    site.restart()
    assert site.wait(1000) == []
    site.restart()
    assert site.run("connected", 400) == [OK]


def test_a_restart_while_the_feed_is_down(site):
    site.run("disconnected", 310)
    site.restart()
    assert site.wait(100) == [] and site.run("unknown", 1000) == [] and site.run("disconnected", 1000) == []
    site.restart()
    assert site.status("connected") == [OK]
    site.restart()
    assert site.run("connected", 1000) == []


def test_a_restart_while_the_feed_is_down_then_silence(site):
    site.run("disconnected", 310)
    site.restart()
    assert site.wait(299) == [] and site.wait(1) == [OFFLINE]


def test_what_the_notifications_say(site, monkeypatch):
    monkeypatch.setattr(watch, "_when", lambda ts: f"<{ts:.0f}>")
    site.status()
    site.wait(300)
    monkeypatch.setattr(watch.time, "time", lambda: 5.0)  # when the feed is first down
    site.run("disconnected", 310)
    site.status("connected")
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


def test_a_notification_that_cant_be_stored_is_tried_again(site):
    site.status()
    with patch.object(site.store, "add_notification", side_effect=sqlite3.OperationalError("locked")):
        with pytest.raises(sqlite3.OperationalError):
            site.wait(300)
    assert site.sent == [] and site.wait(1) == [OFFLINE]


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


async def test_the_site_watches_the_monitor_and_pushes(tmp_path, aiohttp_client, monkeypatch):
    """The whole site: a status over /ingest/status, silence, a push, and a clean stop."""
    monkeypatch.setattr("push_site.app.over_ingest_socket", lambda request: True)  # the test client talks TCP
    monkeypatch.setattr(watch, "OFFLINE_AFTER", 0)
    monkeypatch.setattr(watch, "STALE_INTERVALS", 0.05)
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

