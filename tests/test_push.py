import asyncio
import json
import os
import re
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import http_ece
import pytest
from aiohttp import web
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from py_vapid import Vapid02
from pywebpush import WebPushException

from push_site import push
from push_site.__main__ import build_app
from push_site.app import parse_notification
from push_site.config import ConfigError
from push_site.prefs import DEFAULT_PREFS
from push_site.push import Pusher, push_payload
from push_site.storage import DEVICE_IDLE_LIMIT, Store
from tests.helpers import add_device, b64, make_config, payload, signed

SUBJECT = "mailto:admin@example.org"


@pytest.fixture
def vapid():
    key = Vapid02()
    key.generate_keys()
    return key


def notification(**overrides):
    return {k: v for k, v in payload(**overrides).items() if k != "v"}


def test_push_payload_is_small_and_truncated():
    data = json.loads(push_payload(notification(text="x" * 1000, title="t" * 200)))
    assert data["id"] == "0f0e-1" and data["severity"] == "attention"
    assert len(data["title"]) == 120 and data["title"].startswith("🔴 ")
    assert len(data["body"]) == 300 and data["body"].endswith("…")
    assert json.loads(push_payload(notification(text="short")))["body"] == "short"
    # Multi-byte text stays well under Web Push's 4 KB (about 3993 bytes of plaintext).
    assert len(push_payload(notification(title="😀" * 500, text="😀" * 1000, emoji="😀")).encode()) < 2000


async def test_fan_out_sends_only_to_matching_devices(store, vapid):
    add_device(store, "https://fcm.googleapis.com/a", topics=["TS1"])
    add_device(store, "https://fcm.googleapis.com/b", topics=["TS2"])
    pusher = Pusher(store, vapid, SUBJECT)
    with patch.object(push, "webpush_async", new=AsyncMock()) as send:
        await pusher.fan_out(MagicMock(), notification())
    send.assert_awaited_once()
    args, kwargs = send.await_args
    assert args[0]["endpoint"] == "https://fcm.googleapis.com/a"
    assert kwargs["headers"] == {"Urgency": "high", "Topic": "TS1"}  # attention
    assert kwargs["vapid_claims"] == {"sub": SUBJECT}
    assert kwargs["timeout"] == push.SEND_TIMEOUT and kwargs["ttl"] == push.TTL


async def test_only_a_device_that_opted_in_is_pushed_diamonds(store, vapid):
    for name, topics in (("new", DEFAULT_PREFS["topics"]), ("in", [*DEFAULT_PREFS["topics"], "Diamond"])):
        add_device(store, f"https://fcm.googleapis.com/{name}", topics=topics)
    pusher = Pusher(store, vapid, SUBJECT)
    with patch.object(push, "webpush_async", new=AsyncMock()) as send:
        await pusher.fan_out(MagicMock(), notification(topic="Diamond"))
    assert [c.args[0]["endpoint"] for c in send.await_args_list] == ["https://fcm.googleapis.com/in"]


async def test_each_push_gets_its_own_claims(store, vapid):
    for name in "ab":
        add_device(store, f"https://fcm.googleapis.com/{name}")
    pusher = Pusher(store, vapid, SUBJECT)
    with patch.object(push, "webpush_async", new=AsyncMock()) as send:
        await pusher.fan_out(MagicMock(), notification(severity="info"))
    claims = [c.kwargs["vapid_claims"] for c in send.await_args_list]
    assert len(claims) == 2 and claims[0] is not claims[1]
    assert send.await_args.kwargs["headers"] == {"Urgency": "normal", "Topic": "TS1"}


async def test_one_devices_bad_prefs_dont_stop_the_others(store, vapid, caplog):
    bad = add_device(store, "https://fcm.googleapis.com/a",
                     quiet={"start": "22:00", "end": "07:00", "timezone": "Gone/Zone", "warnings_only": False})
    add_device(store, "https://fcm.googleapis.com/b")
    with patch.object(push, "webpush_async", new=AsyncMock()) as send:
        await Pusher(store, vapid, SUBJECT).fan_out(MagicMock(), notification(severity="info"))
    assert [c.args[0]["endpoint"] for c in send.await_args_list] == ["https://fcm.googleapis.com/b"]
    assert f"Skipping device {bad}" in caplog.text


async def test_signed_out_devices_get_nothing(store, vapid):
    add_device(store, "https://fcm.googleapis.com/a")
    store.db.execute("UPDATE devices SET last_seen = last_seen - ?", (DEVICE_IDLE_LIMIT,))
    store.db.commit()
    with patch.object(push, "webpush_async", new=AsyncMock()) as send:
        await Pusher(store, vapid, SUBJECT).fan_out(MagicMock(), notification())
    send.assert_not_awaited()


@pytest.mark.parametrize("status, kept", [(410, False), (404, False), (500, True), (413, True)])
async def test_gone_subscriptions_are_removed(store, vapid, caplog, status, kept):
    add_device(store, "https://fcm.googleapis.com/secret-endpoint")
    error = WebPushException("failed", response=MagicMock(status=status))
    with patch.object(push, "webpush_async", new=AsyncMock(side_effect=error)):
        await Pusher(store, vapid, SUBJECT).fan_out(MagicMock(), notification())
    assert bool(store.push_targets()) is kept
    assert "secret-endpoint" not in caplog.text


async def test_a_reclaimed_endpoint_survives_its_old_devices_refusal(store, vapid):
    """The browser signs in again as a new device while a push to its old
    one is in flight: the old one's 410 mustn't delete the new subscription."""
    endpoint = "https://fcm.googleapis.com/x"
    add_device(store, endpoint)

    async def send(*args, **kwargs):
        new = add_device(store, endpoint)
        send.new = new
        raise WebPushException("gone", response=MagicMock(status=410))
    with patch.object(push, "webpush_async", new=send):
        await Pusher(store, vapid, SUBJECT).fan_out(MagicMock(), notification())
    assert [t["device_id"] for t in store.push_targets()] == [send.new]


@pytest.mark.parametrize("statuses, kept", [
    ([403] * push.MAX_REFUSALS, False),
    ([403] * (push.MAX_REFUSALS - 1), True),
    ([403] * (push.MAX_REFUSALS - 1) + [None] + [403], True),  # a success resets the count
    ([403] * (push.MAX_REFUSALS - 1) + [503] + [403], True),  # so does a server error
    ([429] * push.MAX_REFUSALS, True),  # rate limited isn't refused
])
async def test_repeatedly_refused_subscriptions_are_removed(store, vapid, statuses, kept):
    add_device(store, "https://fcm.googleapis.com/x")
    pusher = Pusher(store, vapid, SUBJECT)
    for status in statuses:
        error = status and WebPushException("failed", response=MagicMock(status=status))
        with patch.object(push, "webpush_async", new=AsyncMock(side_effect=error)):
            await pusher.fan_out(MagicMock(), notification())
    assert bool(store.push_targets()) is kept


@pytest.mark.parametrize("statuses, counted", [
    ([403, 403], [False, False]),  # every device refused the same way: the site's fault
    ([403] * 5, [False] * 5),
    ([401] * 4 + [None], [False] * 4 + [False]),  # 80% from 5 devices
    ([403] + [None] * 4, [True] + [False] * 4),  # one device refused
    ([403, 400], [True, True]),  # not the same refusal
    ([404, 404], [False, False]),  # gone, so deleted instead
    ([413, 413], [False, False]),  # too large is never the device's fault
    ([413], [False]),
])
async def test_site_wide_refusals_arent_held_against_devices(store, vapid, caplog, statuses, counted):
    devices = [add_device(store, f"https://fcm.googleapis.com/{i}") for i in range(len(statuses))]
    pusher = Pusher(store, vapid, SUBJECT)
    errors = [s and WebPushException("failed", response=MagicMock(status=s)) for s in statuses]
    with patch.object(push, "webpush_async", new=AsyncMock(side_effect=errors)):
        await pusher.fan_out(MagicMock(), notification())
    endpoints = [f"https://fcm.googleapis.com/{i}" for i in range(len(devices))]
    assert [e in pusher._refusals for e in endpoints] == counted
    site_fault = statuses[0] in (401, 403) and not any(counted)
    assert ("check the VAPID key" in caplog.text) is site_fault
    assert len([r for r in caplog.records if r.levelname == "ERROR"]) == site_fault


async def test_a_refusal_is_logged_once(store, vapid, caplog):
    add_device(store, "https://fcm.googleapis.com/secret-endpoint")
    refused = WebPushException("secret-endpoint", response=MagicMock(status=500))
    with patch.object(push, "webpush_async", new=AsyncMock(side_effect=refused)):
        await Pusher(store, vapid, SUBJECT).fan_out(MagicMock(), notification())
    (record,) = [r for r in caplog.records if r.levelname == "WARNING"]
    assert "HTTP 500" in record.message and "secret" not in caplog.text


async def test_a_site_fault_isnt_held_against_a_lone_subscriber(store, vapid):
    """Once every device is refused alike, a push to just one device refused the
    same way isn't counted either, until a push succeeds again."""
    for name in "ab":
        add_device(store, f"https://fcm.googleapis.com/{name}", topics=["TS1", name])
    pusher = Pusher(store, vapid, SUBJECT)
    refused = WebPushException("failed", response=MagicMock(status=403))
    with patch.object(push, "webpush_async", new=AsyncMock(side_effect=refused)):
        await pusher.fan_out(MagicMock(), notification(topic="TS1"))
        for _ in range(push.MAX_REFUSALS):
            await pusher.fan_out(MagicMock(), notification(topic="a"))
    assert len(store.push_targets()) == 2 and not pusher._refusals
    with patch.object(push, "webpush_async", new=AsyncMock(side_effect=[None, refused])):
        await pusher.fan_out(MagicMock(), notification(topic="b"))  # fixed
        await pusher.fan_out(MagicMock(), notification(topic="a"))
    assert pusher._refusals == {"https://fcm.googleapis.com/a": 1}


@pytest.mark.parametrize("error", [aiohttp.ClientConnectionError("secret"), UnicodeError("label too long: secret")])
async def test_network_errors_are_logged_and_other_devices_still_get_theirs(store, vapid, caplog, error):
    for name in "ab":
        add_device(store, f"https://fcm.googleapis.com/{name}")
    send = AsyncMock(side_effect=[error, None])
    with patch.object(push, "webpush_async", new=send):
        await Pusher(store, vapid, SUBJECT).fan_out(MagicMock(), notification())
    assert send.await_count == 2
    assert f"failed: {type(error).__name__}" in caplog.text and "secret" not in caplog.text


def test_subject_is_checked_up_front(store, vapid):
    with pytest.raises(ConfigError, match="vapid_subject"):
        Pusher(store, vapid, "mailto:nobody")


async def test_full_queue_drops_the_oldest(store, vapid, caplog):
    with patch.object(push, "QUEUE_SIZE", 2):
        pusher = Pusher(store, vapid, SUBJECT)
    for i in range(3):
        pusher.enqueue(notification(id=str(i)))
    assert [pusher._queue.get_nowait()["id"] for _ in range(2)] == ["1", "2"]
    assert "dropped notification 0" in caplog.text


async def test_worker_survives_a_failing_notification(store, vapid, caplog):
    pusher = Pusher(store, vapid, SUBJECT)
    done = asyncio.Event()
    calls = []

    async def fan_out(session, n):
        calls.append(n["id"])
        if n["id"] == "1":
            raise RuntimeError("boom")
        done.set()
    pusher.fan_out = fan_out
    pusher.enqueue(notification(id="1"))
    pusher.enqueue(notification(id="2"))
    task = asyncio.create_task(pusher.run())
    await asyncio.wait_for(done.wait(), 2)
    task.cancel()
    assert calls == ["1", "2"]
    assert "Pushing notification 1 failed" in caplog.text


async def test_real_push_is_encrypted_for_the_browser(store, vapid, aiohttp_server):
    """End to end against a fake push service: VAPID-signed, aes128gcm
    encrypted to the subscription's keys, and decryptable by the browser."""
    browser_key = ec.generate_private_key(ec.SECP256R1())
    p256dh = b64(browser_key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint))
    auth = os.urandom(16)
    requests = []

    async def push_service(request):
        requests.append((request.headers.copy(), await request.read()))  # case-insensitive
        return web.Response(status=201)
    app = web.Application()
    app.router.add_post("/push/abc", push_service)
    server = await aiohttp_server(app)

    token = store.redeem_invite(store.create_invite("x", uses=1, ttl=60))
    store.set_subscription(store.device_for_token(token), str(server.make_url("/push/abc")), p256dh, b64(auth))
    async with aiohttp.ClientSession() as session:
        await Pusher(store, vapid, SUBJECT).fan_out(session, notification())

    (headers, body), = requests
    assert headers["Content-Encoding"] == "aes128gcm"
    assert headers["Authorization"].startswith("vapid t=")
    assert (headers["TTL"], headers["Urgency"], headers["Topic"]) == (str(push.TTL), "high", "TS1")
    plain = http_ece.decrypt(body, private_key=browser_key, auth_secret=auth, version="aes128gcm")
    assert json.loads(plain)["title"] == "🔴 TS1 ⬇️ high → off"


async def test_ingested_notifications_are_pushed(tmp_path, aiohttp_client, vapid, tcp_ingest):
    (tmp_path / "vapid.pem").write_bytes(vapid.private_pem())
    config = make_config(tmp_path)
    store = Store(tmp_path / "push.db")
    add_device(store, "https://fcm.googleapis.com/a")
    sent = asyncio.Event()
    with patch.object(push, "webpush_async", new=AsyncMock(side_effect=lambda *a, **k: sent.set())):
        client = await aiohttp_client(build_app(config, store))
        assert (await client.post("/ingest", **signed(payload()))).status == 204
        await asyncio.wait_for(sent.wait(), 2)
        await client.close()
    store.close()


@pytest.mark.parametrize("overrides, urgency", [
    ({"severity": "attention", "title": "TS1 ⬇️ high → off"}, "high"),  # beam off
    ({"severity": "good", "title": "TS1 ⬆️ off → low"}, "high"),  # back on
    ({"severity": "good", "title": "Muons ⬆️ off → high", "topic": "Muons"}, "high"),
    ({"severity": "good", "title": "TS1 ⬆️ low → high"}, "normal"),  # on already
    ({"severity": "warning", "title": "TS2 ⬇️ high → low", "topic": "TS2"}, "high"),
    ({"severity": "good", "title": "MCR news", "topic": "MCR"}, "high"),  # all MCR news
    ({"severity": "info", "title": "MCR news", "topic": "MCR"}, "high"),
    ({"severity": "good", "title": "PEARL: Run finished", "topic": "PEARL"}, "normal"),
    ({"severity": "info", "title": "Daily summary: TS1 off → on", "topic": "Summary"}, "normal"),  # not a beam card
])
def test_push_urgency(overrides, urgency):
    assert push.push_urgency(notification(**overrides)) == urgency


@pytest.mark.parametrize("topic, header", [
    ("TS1", "TS1"), ("TS2", "TS2"), ("Muons", "Muons"), ("Diamond", "Diamond"), ("Monitor", "Monitor"),
    ("MCR", None), ("Summary", None), ("PEARL", None), ("", None),
])
def test_only_a_state_has_a_topic_header(topic, header):
    headers = push.push_headers(notification(topic=topic))
    assert headers.get("Topic") == header
    assert header is None or re.fullmatch(r"[A-Za-z0-9_-]{1,32}", header)  # as RFC 8030 has it


def test_the_monitors_own_urgency_comes_first():
    assert push.push_urgency(notification(severity="attention", urgency="normal")) == "normal"
    assert push.push_urgency(notification(severity="info", title="x", urgency="high")) == "high"


@pytest.mark.parametrize("failure, error", [
    (None, None),
    (WebPushException("gone", response=MagicMock(status=410)), "HTTP 410: it has unsubscribed"),
    (WebPushException("not found", response=MagicMock(status=404)), "HTTP 404: it has unsubscribed"),
    (WebPushException("bad key", response=MagicMock(status=403)), "HTTP 403"),
    (WebPushException("secret"), "WebPushException"),
    (aiohttp.ClientConnectionError("https://fcm.googleapis.com/secret"), "ClientConnectionError"),
    (UnicodeError("label too long: secret"), "UnicodeError"),
])
async def test_a_test_push_reports_what_happened(store, vapid, failure, error):
    add_device(store, "https://fcm.googleapis.com/a", topics=[])  # sent whatever its topics
    with patch.object(push, "webpush_async", new=AsyncMock(side_effect=failure)) as send:
        result = await Pusher(store, vapid, SUBJECT).send_test(store.push_targets()[0])
    assert json.loads(send.await_args.args[1])["title"] == "🔔 Test notification"
    assert send.await_args.kwargs["headers"] == {"Urgency": "high"}
    assert result == error if error is None else result.startswith(error) and "secret" not in result
    assert bool(store.push_targets()) == ("unsubscribed" not in (error or ""))  # dropped only once it has gone


async def test_each_test_push_has_its_own_id(store, vapid):
    add_device(store, "https://fcm.googleapis.com/a")
    pusher = Pusher(store, vapid, SUBJECT)
    with patch.object(push, "webpush_async", new=AsyncMock()) as send:
        for _ in range(2):
            await pusher.send_test(store.push_targets()[0])
    first, second = (json.loads(call.args[1])["id"] for call in send.await_args_list)
    assert first != second  # the service worker's tag, so the second doesn't replace the first
    assert parse_notification(payload(id=first))["id"] == first
