"""The aiohttp application."""
import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import logging
import re
import socket
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlsplit

from aiohttp import web
from aiohttp.web_protocol import RequestPayloadError
from cryptography.hazmat.primitives.asymmetric import ec

from push_site import __version__
from push_site.config import Config
from push_site.prefs import (
    BASE_TOPICS,
    KIND_COUNT,
    MAX_TOPIC_LENGTH,
    MONITOR_TOPIC,
    OPT_IN_TOPICS,
    URGENCIES,
    parse_prefs,
    parse_topics,
    topic_info,
)
from push_site.status import parse_status
from push_site.storage import DEVICE_IDLE_LIMIT, Store
from push_site.watch import STALE_INTERVALS, Watch

logger = logging.getLogger(__name__)

# Every request this site accepts is small; MCR news text is the largest
# thing the monitor sends.
MAX_BODY = 64 * 1024
MAX_CLOCK_SKEW = 60  # seconds an ingest request's X-Timestamp may be off by
SEVERITIES = ("info", "good", "warning", "attention")
_ID_RE = re.compile(r"[0-9a-f-]{1,64}")  # the monitor sends uuid4s; ids also end up in URLs
_VERSION_RE = re.compile(r"[0-9A-Za-z.+-]{0,32}")  # the monitor's version
_TEXT_FIELDS = ("title", "text", "emoji", "url_label", "topic")

STATIC = Path(__file__).parent / "static"

# __Host- makes browsers insist on Secure, Path=/ and no Domain.
COOKIE = "__Host-device"
SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; object-src 'none'; base-uri 'none'; "
        "form-action 'self'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    # Not no-referrer: browsers then send "Origin: null" on the site's own
    # POSTs, failing same_origin_guard. Invite links keep their token in
    # the #fragment, which is never sent as a referrer.
    "Referrer-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",  # none are used
}

TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{43}")  # secrets.token_urlsafe(32), as invites and devices use

# Hosts of the browsers' push services; subscriptions elsewhere are refused,
# so the site can't be made to send requests to arbitrary servers.
PUSH_SERVICE_HOSTS = ("fcm.googleapis.com", ".push.apple.com", ".push.services.mozilla.com", ".notify.windows.com")
_KEY_RE = re.compile(r"[A-Za-z0-9_-]+={0,2}")
_HOST_RE = re.compile(r"[a-z0-9.-]+")

CONFIG = web.AppKey("config", Config)
VAPID_PUBLIC_KEY = web.AppKey("vapid_public_key", str)
INDEX = web.AppKey("index", str)  # index.html, with {{assets}} filled in
STORE = web.AppKey("store", Store)
# Called with each newly stored notification (fan-out to push subscribers);
# it must not block or raise, since the notification is already stored.
ON_NOTIFICATION = web.AppKey("on_notification", Callable[[dict], None])
WATCH = web.AppKey("watch", Watch)
# The last status rejection warned of, so a monitor resending the same bad status every few seconds warns once.
STATUS_REJECTED = web.AppKey("status_rejected", dict)
# How many refused invites aren't logged yet, and the timer until they may be: anyone can send them, so
# they mustn't flood the log.
INVITES_REFUSED = web.AppKey("invites_refused", dict)
REFUSED_LOG_INTERVAL = 60  # seconds


def parse_notification(data: object) -> dict:
    """The fields this site uses from an ingested payload (version 1),
    type-checked; raises ValueError if it doesn't fit."""
    if not isinstance(data, dict) or data.get("v") != 1:
        raise ValueError("expected a version 1 payload")
    n = {"id": data.get("id")}
    if not isinstance(n["id"], str) or not _ID_RE.fullmatch(n["id"]):
        raise ValueError("bad id")
    for key in _TEXT_FIELDS:
        value = data.get(key, "")
        if not isinstance(value, str):
            raise ValueError(f"bad {key}")
        n[key] = value
    if len(n["topic"]) > MAX_TOPIC_LENGTH or n["topic"] == MONITOR_TOPIC:  # which only the site itself sends
        raise ValueError("bad topic")
    n["severity"] = data.get("severity")
    if n["severity"] not in SEVERITIES:
        raise ValueError("bad severity")
    facts = data.get("facts", [])
    if not (isinstance(facts, list) and all(
        isinstance(f, list) and len(f) == 2 and all(isinstance(x, str) for x in f) for f in facts
    )):
        raise ValueError("bad facts")
    n["facts"] = facts
    # Only web links, so a feed entry can never hold e.g. a javascript: URL.
    url = data.get("url")
    if url is not None and not (isinstance(url, str) and url.startswith(("https://", "http://"))):
        raise ValueError("bad url")
    n["url"] = url
    timestamp = data.get("timestamp")
    if timestamp is not None and not isinstance(timestamp, str):
        raise ValueError("bad timestamp")
    n["timestamp"] = timestamp
    n["monitor_version"] = data.get("monitor_version", "")
    if not (isinstance(n["monitor_version"], str) and _VERSION_RE.fullmatch(n["monitor_version"])):
        raise ValueError("bad monitor_version")
    # Optional, and ignored unless it's known: refusing it would lose the notification.
    if data.get("urgency") in URGENCIES:
        n["urgency"] = data["urgency"]
    json.dumps(n, ensure_ascii=False).encode()  # UnicodeEncodeError (a ValueError) on lone surrogates
    return n


def _signature_ok(secret: bytes, timestamp: str, signature: str, body: bytes) -> bool:
    # Plain digits only: int() would also take e.g. "+1_0" or a huge number.
    if not (timestamp.isascii() and timestamp.isdigit() and len(timestamp) <= 12):
        return False
    if abs(time.time() - int(timestamp)) > MAX_CLOCK_SKEW or not signature.isascii():
        return False
    expected = hmac.new(secret, timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def over_ingest_socket(request: web.Request) -> bool:
    """Whether the request came over the ingest socket, which only the
    monitor can reach, rather than the public listener."""
    sock = request.transport.get_extra_info("socket") if request.transport else None
    return sock is not None and sock.family == socket.AF_UNIX


async def _authorised_ingest(request: web.Request) -> bytes:
    """The body of a signed request from the monitor daemon over the ingest
    socket. On the public listener /ingest* doesn't exist (and the reverse
    proxy should refuse it as well)."""
    if not over_ingest_socket(request):
        raise web.HTTPNotFound()
    body = await _read_body(request)
    headers = request.headers
    secret = request.app[CONFIG].ingest_secret
    if not _signature_ok(secret, headers.get("X-Timestamp", ""), headers.get("X-Signature", ""), body):
        logger.warning("Rejected an ingest request with a bad or stale signature")
        raise web.HTTPUnauthorized()
    return body


async def ingest(request: web.Request) -> web.Response:
    """Take a signed notification from the monitor daemon."""
    config = request.app[CONFIG]
    body = await _authorised_ingest(request)
    try:
        notification = parse_notification(json.loads(body))
    except (ValueError, RecursionError) as exc:  # including JSONDecodeError and UnicodeDecodeError
        logger.warning(f"Rejected an ingest payload: {exc}")
        raise web.HTTPBadRequest(text=str(exc)) from None
    if request.app[STORE].add_notification(notification, config.feed_items_per_kind, config.feed_max_days):
        request.app[ON_NOTIFICATION](notification)
    return web.Response(status=204)


async def ingest_status(request: web.Request) -> web.Response:
    """Take the monitor's signed status (see status.py) and keep it, if it's the newest."""
    body = await _authorised_ingest(request)
    try:
        status = parse_status(json.loads(body))
        if datetime.fromisoformat(status["generated_at"]).timestamp() > time.time() + MAX_CLOCK_SKEW:
            # Kept, it would hold back every status until the monitor's clock caught up with it.
            raise ValueError("generated_at is in the future")
    except (ValueError, RecursionError) as exc:
        rejected = request.app[STATUS_REJECTED]
        log = logger.debug if rejected.get("reason") == str(exc) else logger.warning
        rejected["reason"] = str(exc)
        log(f"Rejected a status payload: {exc}")
        raise web.HTTPBadRequest(text=str(exc)) from None
    request.app[STATUS_REJECTED].clear()
    if not request.app[STORE].set_status(status):
        logger.debug("Ignored a status no newer than the one kept")
        raise web.HTTPConflict()
    request.app[WATCH].heard(status)
    return web.Response(status=204)


@web.middleware
async def database_busy(request: web.Request, handler):
    """503 rather than 500 while the database is locked for longer than its
    busy timeout, e.g. by an admin command. Any other database error (a
    read-only or full disk, say) stays a 500 with its traceback."""
    try:
        return await handler(request)
    except sqlite3.OperationalError as exc:
        if getattr(exc, "sqlite_errorcode", 0) & 0xFF not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise
        logger.warning(f"Database busy on {request.method} {request.path}: {exc}")
        raise web.HTTPServiceUnavailable(text="busy, try again", headers={"Retry-After": "2"}) from None


@web.middleware
async def same_origin_guard(request: web.Request, handler):
    """Every /api/ request that changes something must come from the site's
    own pages (Origin) as JSON, which a cross-site form can't send."""
    if request.path.startswith("/api/") and request.method not in ("GET", "HEAD") and (
        request.headers.get("Origin") != request.app[CONFIG].public_origin
        or request.content_type != "application/json"
    ):
        raise web.HTTPForbidden()
    return await handler(request)


def signed_in(handler):
    """For handlers that need a device cookie: called as handler(request, device_id)."""
    async def check_cookie(request: web.Request) -> web.StreamResponse:
        token = request.cookies.get(COOKIE, "")
        device_id = request.app[STORE].device_for_token(token) if TOKEN_RE.fullmatch(token) else None
        if device_id is None:
            raise web.HTTPUnauthorized()
        return await handler(request, device_id)
    return check_cookie


async def _add_security_headers(request: web.Request, response: web.StreamResponse) -> None:
    response.headers.update(SECURITY_HEADERS)
    if request.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    elif request.path.startswith("/static/"):
        # Revalidated (cheaply, by ETag) on every load, so phones pick up a new version at once.
        response.headers["Cache-Control"] = "no-cache"


async def _read_body(request: web.Request) -> bytes:
    try:
        return await request.read()
    except RequestPayloadError:  # e.g. a body that doesn't match its Content-Encoding
        raise web.HTTPBadRequest() from None


async def _json_object(request: web.Request) -> dict:
    try:
        data = json.loads(await _read_body(request))
    except (ValueError, RecursionError):
        data = None
    if not isinstance(data, dict):
        raise web.HTTPBadRequest(text="expected a JSON object")
    return data


def _set_device_cookie(response: web.Response, token: str) -> None:
    response.set_cookie(COOKIE, token, max_age=DEVICE_IDLE_LIMIT, path="/",
                        secure=True, httponly=True, samesite="Strict")


def _count_refused_invite(app: web.Application) -> None:
    refused = app[INVITES_REFUSED]
    refused["count"] += 1
    if refused["timer"] is None:
        _log_refused_invites(refused)


def _log_refused_invites(refused: dict) -> None:
    """Log the refused invites not logged yet. If there are any, the next are
    only counted until REFUSED_LOG_INTERVAL later, when this runs again."""
    refused["timer"] = None
    if refused["count"]:
        logger.warning(f"Refused {refused['count']} invalid, used up or expired invite(s) since last logged")
        refused["count"] = 0
        refused["timer"] = asyncio.get_running_loop().call_later(REFUSED_LOG_INTERVAL, _log_refused_invites, refused)


async def _log_last_refused_invites(app: web.Application) -> None:
    """At shutdown, log the rest without waiting."""
    refused = app[INVITES_REFUSED]
    if refused["timer"]:
        refused["timer"].cancel()
        _log_refused_invites(refused)
    if refused["timer"]:  # set again by logging
        refused["timer"].cancel()


async def redeem(request: web.Request) -> web.Response:
    """Swap an invite (from the #invite= part of an invite link, which never
    reaches the server's logs) for a device cookie."""
    invite = (await _json_object(request)).get("invite")
    store = request.app[STORE]
    token = store.redeem_invite(invite) if isinstance(invite, str) and TOKEN_RE.fullmatch(invite) else None
    if token is None:
        _count_refused_invite(request.app)
        raise web.HTTPForbidden(text="This invite is invalid, used up or expired.")
    device_id = store.device_for_token(token)
    logger.info(f"Device {device_id} joined: {store.device_label(device_id)!r}")
    response = web.json_response({"ok": True})
    _set_device_cookie(response, token)
    return response


@signed_in
async def me(request: web.Request, device_id: int) -> web.Response:
    response = web.json_response({"label": request.app[STORE].device_label(device_id), "version": __version__})
    # Renewed whenever the app opens, so only a year of disuse signs a device out.
    _set_device_cookie(response, request.cookies[COOKIE])
    return response


@signed_in
async def forget_me(request: web.Request, device_id: int) -> web.Response:
    request.app[STORE].delete_device(device_id)
    response = web.Response(status=204)
    response.del_cookie(COOKIE, path="/", secure=True, httponly=True, samesite="Strict")
    return response


@signed_in
async def vapid_key(request: web.Request, device_id: int) -> web.Response:
    return web.json_response({"key": request.app[VAPID_PUBLIC_KEY]})


def push_endpoint_ok(endpoint: object) -> bool:
    if not isinstance(endpoint, str) or len(endpoint) > 1024:
        return False
    try:
        url = urlsplit(endpoint)
        port = url.port
    except ValueError:
        return False
    host = url.hostname or ""
    return (url.scheme == "https" and bool(_HOST_RE.fullmatch(host)) and "@" not in url.netloc
            and port in (None, 443) and not url.netloc.endswith(":")
            and any(host == h or (h.startswith(".") and host.endswith(h)) for h in PUSH_SERVICE_HOSTS))


def _decode_key(value: object) -> Optional[bytes]:
    if not (isinstance(value, str) and len(value) <= 100 and _KEY_RE.fullmatch(value)):
        return None
    try:
        return base64.urlsafe_b64decode(value.rstrip("=") + "=" * (-len(value.rstrip("=")) % 4))
    except (binascii.Error, ValueError):
        return None


def keys_ok(p256dh: object, auth: object) -> bool:
    """Whether a subscription's keys can be encrypted to: a P-256 point and a 16-byte secret."""
    point, secret = _decode_key(p256dh), _decode_key(auth)
    if point is None or secret is None or len(secret) != 16:
        return False
    try:
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), point)
    except ValueError:
        return False
    return True


@signed_in
async def put_subscription(request: web.Request, device_id: int) -> web.Response:
    """Save the browser's PushSubscription (as from its toJSON())."""
    data = await _json_object(request)
    keys = data.get("keys") if isinstance(data.get("keys"), dict) else {}
    if not (push_endpoint_ok(data.get("endpoint")) and keys_ok(keys.get("p256dh"), keys.get("auth"))):
        raise web.HTTPBadRequest(text="not a push subscription from a supported browser")
    request.app[STORE].set_subscription(device_id, data["endpoint"], keys["p256dh"], keys["auth"])
    return web.Response(status=204)


@signed_in
async def delete_subscription(request: web.Request, device_id: int) -> web.Response:
    request.app[STORE].delete_subscription(device_id)
    return web.Response(status=204)


@signed_in
async def get_prefs(request: web.Request, device_id: int) -> web.Response:
    return web.json_response(request.app[STORE].prefs(device_id))


@signed_in
async def put_prefs(request: web.Request, device_id: int) -> web.Response:
    """Save the preferences, and with them `offered`, the topics the page showed."""
    data, store = await _json_object(request), request.app[STORE]
    try:
        prefs, offered = parse_prefs(data), parse_topics(data.get("offered", []), "offered topics")
    except ValueError as exc:
        raise web.HTTPBadRequest(text=str(exc)) from None
    # Those the page didn't show, e.g. as it was opened before they were offered: the device
    # didn't choose, so each is kept as it was, on or off.
    unseen = {MONITOR_TOPIC, *OPT_IN_TOPICS}.difference(offered)
    kept = unseen.intersection(store.prefs(device_id)["topics"])
    prefs["topics"] = sorted({*prefs["topics"]} - unseen | kept)
    store.set_prefs(device_id, prefs)
    return web.Response(status=204)


@signed_in
async def topics(request: web.Request, device_id: int) -> web.Response:
    """The topics to offer, each with its label: the fixed ones (an opt-in
    one only if it's among the rest), then instruments seen recently, then any
    others this device chose, so saving its preferences doesn't drop them."""
    store = request.app[STORE]
    others = store.topics() + store.prefs(device_id)["topics"]
    fixed = [t for t in BASE_TOPICS if t not in OPT_IN_TOPICS or t in others]
    return web.json_response([topic_info(t) for t in dict.fromkeys(fixed + others)])


@signed_in
async def feed(request: web.Request, device_id: int) -> web.Response:
    """The newest notifications, by default all the site keeps."""
    most = KIND_COUNT * request.app[CONFIG].feed_items_per_kind
    try:
        limit = min(int(request.query.get("limit", most)), most)
    except ValueError:
        raise web.HTTPBadRequest(text="limit must be a number") from None
    return web.json_response(request.app[STORE].feed(limit))


@signed_in
async def get_status(request: web.Request, device_id: int) -> web.Response:
    """The monitor's latest status; stale if none has come for STALE_INTERVALS of its interval."""
    kept = request.app[STORE].status()
    if kept is None:
        return web.json_response({"status": None})
    status, received_at = kept
    age = max(time.time() - received_at, 0.0)  # by the site's clock, as the phone's may differ
    stale = age > STALE_INTERVALS * status["interval_s"]
    return web.json_response({"status": status, "received_at": received_at, "age": age, "stale": stale})


def _file(name: str, content_type: str):
    """A handler serving one static file. no-cache still allows ETag revalidation,
    so a new version is picked up straight away."""
    async def handler(request: web.Request) -> web.FileResponse:
        return web.FileResponse(STATIC / name, headers={"Content-Type": content_type, "Cache-Control": "no-cache"})
    return handler


async def _index(request: web.Request) -> web.Response:
    return web.Response(text=request.app[INDEX], content_type="text/html",
                        headers={"Cache-Control": "no-cache"})


def create_app(config: Config, store: Store, on_notification: Callable[[dict], None],
               vapid_public_key: str) -> web.Application:
    app = web.Application(client_max_size=MAX_BODY, middlewares=[database_busy, same_origin_guard])
    app[CONFIG] = config
    app[STORE] = store
    app[ON_NOTIFICATION] = on_notification
    app[VAPID_PUBLIC_KEY] = vapid_public_key
    # The assets' URLs change whenever they do, so no cache (e.g. a CDN's browser cache
    # TTL overriding no-cache) can keep serving the old ones.
    assets = hashlib.sha256(b"".join((STATIC / name).read_bytes() for name in ("app.js", "app.css")))
    app[INDEX] = (STATIC / "index.html").read_text().replace("{{assets}}", assets.hexdigest()[:12])
    app[WATCH] = Watch(config, store, on_notification)
    app[STATUS_REJECTED] = {}
    app[INVITES_REFUSED] = {"count": 0, "timer": None}
    app.on_cleanup.append(_log_last_refused_invites)
    app.on_response_prepare.append(_add_security_headers)
    app.router.add_post("/ingest", ingest)
    app.router.add_post("/ingest/status", ingest_status)
    app.router.add_post("/api/redeem", redeem)
    app.router.add_get("/api/me", me)
    app.router.add_delete("/api/me", forget_me)
    app.router.add_get("/api/vapid-key", vapid_key)
    app.router.add_put("/api/subscription", put_subscription)
    app.router.add_delete("/api/subscription", delete_subscription)
    app.router.add_get("/api/prefs", get_prefs)
    app.router.add_put("/api/prefs", put_prefs)
    app.router.add_get("/api/topics", topics)
    app.router.add_get("/api/feed", feed)
    app.router.add_get("/api/status", get_status)
    app.router.add_get("/", _index)
    # At the root, so the service worker's scope covers the whole site.
    app.router.add_get("/sw.js", _file("sw.js", "text/javascript; charset=utf-8"))
    app.router.add_get("/manifest.webmanifest", _file("manifest.webmanifest", "application/manifest+json"))
    app.router.add_static("/static/", STATIC)
    return app
