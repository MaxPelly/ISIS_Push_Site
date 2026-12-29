"""Command line: `python -m push_site <command> push_site.ini ...`.

Run the admin commands on the server as the site's user; there's no admin
web interface.
"""
import argparse
import asyncio
import json
import logging
import os
import re
import socket
import sqlite3
import stat
import unicodedata
from datetime import datetime
from pathlib import Path

from aiohttp import web

from push_site import __version__
from push_site.app import WATCH, create_app
from push_site.config import ConfigError, load_config, read_ingest_secret
from push_site.push import Pusher, generate_vapid_key, load_vapid_key, public_key
from push_site.storage import INVITE_ID_LENGTH, Store

MAX_LABEL = 100  # characters
# They reorder the text around them, so a label could pass for another.
BIDI_CONTROLS = re.compile("[\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]")


def build_app(config, store: Store) -> web.Application:
    """The app with its push worker and its watch on the monitor running alongside it."""
    vapid = load_vapid_key(Path(config.vapid_key_file))
    pusher = Pusher(store, vapid, config.vapid_subject)
    app = create_app(config, store, pusher.enqueue, public_key(vapid))

    async def run_tasks(app):
        # Each catches and logs every error itself.
        tasks = [asyncio.create_task(pusher.run()), asyncio.create_task(app[WATCH].run())]
        yield
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    app.cleanup_ctx.append(run_tasks)
    return app


def ingest_socket(path: Path) -> socket.socket:
    """The ingest socket, readable and writable by the site's group, which
    the monitor's user belongs to; the systemd unit sets that group."""
    try:
        mode = path.lstat().st_mode  # (a symlink isn't followed, nor replaced)
    except FileNotFoundError:
        mode = None
    if mode is not None and not stat.S_ISSOCK(mode):
        raise ConfigError(f"[SERVER] ingest_socket {path} is a file, not a socket; it won't be replaced")
    path.unlink(missing_ok=True)  # left by a crash
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.bind(str(path))
        os.chmod(path, 0o660)  # before listening, so nothing connects before it's set
    except OSError as exc:  # e.g. a read-only or missing directory, or a path too long
        sock.close()
        raise ConfigError(f"[SERVER] ingest_socket {path} can't be created: {exc}") from None
    return sock


def serve(config, store: Store) -> None:
    logging.getLogger(__name__).info("ISIS Push Site v%s", __version__)
    # The public listener for the reverse proxy, and the monitor's ingest socket.
    # No access log: the reverse proxy keeps one.
    web.run_app(build_app(config, store), host=config.host, port=config.port,
                sock=ingest_socket(Path(config.ingest_socket)), access_log=None, print=None)


def invite(config, store: Store, args) -> None:
    token = store.create_invite(args.label, args.uses, args.days * 86400)
    link = f"{config.public_origin}/#invite={token}"
    if args.link_only:
        print(link)
        return
    uses = "once" if args.uses == 1 else f"{args.uses} times"
    print(f"Invite for {args.label!r}, usable {uses} within {args.days:g} days:")
    print(link)


def invites(config, store: Store, args) -> None:
    rows = store.invites()
    if not rows:
        print("No unused invites.")
    for row in rows:
        print(f"{row['id']}  {row['label']}  ({_count(row['uses_left'], 'use')} left, expires {_when(row['expires_at'])})")


def cancel(config, store: Store, args) -> None:
    label = store.cancel_invite(args.invite_id)
    if label is None:
        raise SystemExit(f"No unused invite {args.invite_id}.")
    print(f"Invite {args.invite_id} ({label}) cancelled. Devices that already joined with it stay signed in.")


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}{'s' * (number != 1)}"


def _when(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


def devices(config, store: Store, args) -> None:
    rows = store.devices()
    if not rows:
        print("No devices.")
    for row in rows:
        push = f"push {'on' if row['push'] else 'off'}, {_count(len(json.loads(row['prefs'])['topics']), 'topic')}"
        print(f"{row['id']:>4}  {row['label']}  ({push}, added {_when(row['created_at'])}, last seen {_when(row['last_seen'])})")


def revoke(config, store: Store, args) -> None:
    label = _label_of(store, args.device_id)
    # A new device can be given a revoked one's id, so one picked from an old list may not be the one meant.
    # Compared by word, as a label may have been stored with stray spaces.
    if args.label is not None and args.label.split() != label.split():
        raise SystemExit(f"Device {args.device_id} is {label!r}, not {args.label!r}; it wasn't revoked.")
    if not store.delete_device(args.device_id, label):  # the site or another command got there first
        raise SystemExit(f"Device {args.device_id} is no longer {label!r}; it wasn't revoked.")
    print(f"Device {args.device_id} ({label}) revoked.")


def _label_of(store: Store, device_id: int) -> str:
    label = store.device_label(device_id)
    if label is None:
        raise SystemExit(f"No device {device_id}.")
    return label


def test_push(config, store: Store, args) -> None:
    device = f"device {args.device_id} ({_label_of(store, args.device_id)})"
    target = next((t for t in store.push_targets() if t["device_id"] == args.device_id), None)
    if target is None:
        raise SystemExit(f"Notifications are off on {device}: turn them on in the app.")
    pusher = Pusher(store, load_vapid_key(Path(config.vapid_key_file)), config.vapid_subject)
    if error := asyncio.run(pusher.send_test(target)):
        raise SystemExit(f"The test push to {device} failed: {error}.")
    print(f"The push service accepted a test push to {device}; it should show within a few seconds if the device is online.")


def vapid(config) -> None:
    key = generate_vapid_key(Path(config.vapid_key_file))
    print(f"Created {config.vapid_key_file}; keep it private. Public key:\n{public_key(key)}")


def _positive(kind):
    def parse(value: str):
        number = kind(value)
        if not 0 < number <= 10_000:
            raise argparse.ArgumentTypeError("must be between 0 and 10000")
        return number
    return parse


def _device_id(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        number = 0
    if not 0 < number < 2**63:  # SQLite's largest integer
        raise argparse.ArgumentTypeError("must be an id, as `devices` shows")
    return number


def _label(value: str) -> str:
    """One line of text: the lists show one device or invite a line. Without
    the space a phone's keyboard adds after a word."""
    label = value.strip()
    if (not 0 < len(label) <= MAX_LABEL or BIDI_CONTROLS.search(value)
            or any(unicodedata.category(c) in ("Cc", "Cs", "Zl", "Zp") for c in value)):
        raise argparse.ArgumentTypeError(
            f"must be one line of at most {MAX_LABEL} characters, without bidirectional control characters")
    return label


def _invite_id(value: str) -> str:
    if not re.fullmatch(rf"[0-9a-f]{{{INVITE_ID_LENGTH}}}", value.lower()):
        raise argparse.ArgumentTypeError(f"must be {INVITE_ID_LENGTH} characters, as `invites` shows")
    return value.lower()


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(prog="python -m push_site")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    subparsers = parser.add_subparsers(dest="command", required=True)

    def command(name: str, help: str) -> argparse.ArgumentParser:
        sub = subparsers.add_parser(name, help=help)
        sub.add_argument("config", type=Path, help="path to push_site.ini")
        return sub

    command("serve", "run the web server")
    sub = command("invite", "print a new invite link")
    sub.add_argument("--label", type=_label, required=True, help=f"who or what it's for, shown by `devices` (at most {MAX_LABEL} characters)")
    sub.add_argument("--uses", type=_positive(int), default=1, help="how many devices may use it (default 1)")
    sub.add_argument("--days", type=_positive(float), default=7, help="how long it's valid for (default 7)")
    sub.add_argument("--link-only", action="store_true", help="print only the link, e.g. for a script to share")
    command("invites", "list invites that can still be used")
    command("cancel", "cancel an invite").add_argument("invite_id", type=_invite_id, help="its id, from `invites`")
    command("devices", "list signed-in devices")
    sub = command("revoke", "sign a device out and drop its subscription")
    sub.add_argument("device_id", type=_device_id, help="its id, from `devices`")
    sub.add_argument("--label", help="only if this is the device's label, in case its id has been reused")
    command("test", "send a device a test notification").add_argument("device_id", type=_device_id, help="its id, from `devices`")
    command("vapid", "create the site's VAPID key (once, before the first serve)")
    args = parser.parse_args(argv)
    if os.geteuid() == 0:
        # Files it created would be root's, and the site couldn't write them.
        raise SystemExit("Run this as the user the site runs as, not root.")

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        config = load_config(args.config)
        if args.command == "serve":
            config.ingest_secret = read_ingest_secret(config)
        if args.command == "vapid":  # needs no database
            return vapid(config)
        store = Store(Path(config.db_path))
        try:
            if args.command == "serve":
                serve(config, store)
            else:
                handlers = {"invite": invite, "invites": invites, "cancel": cancel,
                            "devices": devices, "revoke": revoke, "test": test_push}
                handlers[args.command](config, store, args)
        finally:
            store.close()
    except ConfigError as exc:
        raise SystemExit(f"Configuration error: {exc}") from None
    except sqlite3.OperationalError as exc:  # e.g. locked for longer than the busy timeout
        if args.command == "serve":
            raise
        raise SystemExit(f"Database error: {exc}") from None


if __name__ == "__main__":
    main()
