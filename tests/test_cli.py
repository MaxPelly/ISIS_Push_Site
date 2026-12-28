import os
import re
import sqlite3
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from push_site import push
from push_site.__main__ import main
from push_site.config import ConfigError
from push_site.push import load_vapid_key, public_key
from push_site.storage import Store


@pytest.fixture(autouse=True)
def not_root(monkeypatch):
    """The commands refuse to run as root, which the tests may be run as."""
    monkeypatch.setattr("os.geteuid", lambda: 1000)


@pytest.fixture
def ini(tmp_path, monkeypatch):
    """No secret: only serving needs it, not the admin commands."""
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    path = tmp_path / "push_site.ini"
    path.write_text("[SERVER]\npublic_origin = https://push.example.org\n[SECRETS]\n"
                    "vapid_subject = mailto:admin@example.org\n"
                    f"[STORAGE]\ndb_path = {tmp_path / 'push.db'}\n")
    return path


def test_invite_devices_and_revoke(ini, tmp_path, capsys):
    main(["invite", str(ini), "--label", "Max's phone", "--uses", "2", "--days", "1.5"])
    out = capsys.readouterr().out
    assert "usable 2 times within 1.5 days" in out
    link = out.strip().splitlines()[-1]
    assert link.startswith("https://push.example.org/#invite=")

    store = Store(tmp_path / "push.db")
    assert store.redeem_invite(link.split("#invite=")[1])
    store.close()

    main(["devices", str(ini)])
    assert "   1  Max's phone #1  (push off, 6 topics, added " in capsys.readouterr().out
    with pytest.raises(SystemExit, match="is \"Max's phone #1\", not 'Other'; it wasn't revoked"):
        main(["revoke", str(ini), "1", "--label", "Other"])
    main(["revoke", str(ini), "1", "--label", "Max's phone #1"])
    assert "Device 1 (Max's phone #1) revoked" in capsys.readouterr().out
    with pytest.raises(SystemExit, match="No device 1"):
        main(["revoke", str(ini), "1"])
    main(["devices", str(ini)])
    assert "No devices." in capsys.readouterr().out


def test_link_only_prints_nothing_else(ini, capsys):
    main(["invite", str(ini), "--label", "a", "--link-only"])
    assert re.fullmatch(r"https://push\.example\.org/#invite=[\w-]{43}\n", capsys.readouterr().out)


def test_invites_and_cancel(ini, capsys):
    main(["invites", str(ini)])
    assert capsys.readouterr().out == "No unused invites.\n"
    main(["invite", str(ini), "--label", "Group A", "--uses", "2"])
    capsys.readouterr()
    main(["invites", str(ini)])
    out = capsys.readouterr().out
    assert re.fullmatch(r"[0-9a-f]{8}  Group A  \(2 uses left, expires .*\)\n", out)
    main(["cancel", str(ini), out[:8].upper()])
    assert f"Invite {out[:8]} (Group A) cancelled" in capsys.readouterr().out
    with pytest.raises(SystemExit, match="No unused invite"):
        main(["cancel", str(ini), out[:8]])


@pytest.mark.parametrize("invite_id", ["%", "1a2b3c4", "1a2b3c4d5", "1a2b3c4g", ""])
def test_cancel_only_takes_whole_ids(ini, capsys, invite_id):
    with pytest.raises(SystemExit) as exc:
        main(["cancel", str(ini), invite_id])
    assert exc.value.code == 2 and "must be 8 characters" in capsys.readouterr().err


def test_revoke_wont_delete_a_device_given_the_id_since(ini, tmp_path, monkeypatch):
    store = Store(tmp_path / "push.db")
    store.redeem_invite(store.create_invite("Old", uses=1, ttl=60))
    read_label = Store.device_label

    def then_reused(self, device_id):
        label = read_label(self, device_id)
        store.delete_device(device_id)
        store.redeem_invite(store.create_invite("New", uses=1, ttl=60))
        return label
    monkeypatch.setattr(Store, "device_label", then_reused)
    with pytest.raises(SystemExit, match="Device 1 is no longer 'Old'; it wasn't revoked"):
        main(["revoke", str(ini), "1"])
    assert [(d["id"], d["label"]) for d in store.devices()] == [(1, "New")]
    store.close()


def test_stray_spaces_in_labels_are_ignored(ini, tmp_path, capsys):
    main(["invite", str(ini), "--label", " Phone "])
    assert "Invite for 'Phone'," in capsys.readouterr().out
    store = Store(tmp_path / "push.db")
    for _ in range(2):
        store.redeem_invite(store.create_invite("Alex ", uses=2, ttl=60))  # as 2.0.2 stored it: "Alex  #1"
    store.redeem_invite(store.create_invite("Alex ", uses=1, ttl=60))
    store.close()
    main(["revoke", str(ini), "1", "--label", "Alex  #1"])
    main(["revoke", str(ini), "2", "--label", " Alex #1 "])
    main(["revoke", str(ini), "3", "--label", "Alex"])


@pytest.mark.parametrize("command", ["revoke", "test"])
@pytest.mark.parametrize("device_id", ["0", "-1", str(2**63), "x"])
def test_impossible_device_ids_are_refused(ini, capsys, command, device_id):
    with pytest.raises(SystemExit) as exc:
        main([command, str(ini), device_id])
    assert exc.value.code == 2 and "must be an id, as `devices` shows" in capsys.readouterr().err


def test_the_largest_device_id_is_only_unknown(ini):
    with pytest.raises(SystemExit, match=f"No device {2**63 - 1}"):
        main(["revoke", str(ini), str(2**63 - 1)])


def test_a_locked_database_is_reported_in_one_line(ini, tmp_path, monkeypatch):
    Store(tmp_path / "push.db").close()
    db = sqlite3.connect(tmp_path / "push.db")
    db.execute("BEGIN IMMEDIATE")
    with pytest.raises(SystemExit, match="^Database error: database is locked$"):
        main(["invite", str(ini), "--label", "a"])
    db.close()

    def locked(config, store):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr("push_site.__main__.read_ingest_secret", lambda config: b"")
    monkeypatch.setattr("push_site.__main__.serve", locked)
    with pytest.raises(sqlite3.OperationalError):  # the site's log keeps the traceback
        main(["serve", str(ini)])


def test_devices_shows_each_ones_own_push_and_topics(ini, tmp_path, capsys):
    store = Store(tmp_path / "push.db")
    for label in "abc":
        store.redeem_invite(store.create_invite(label, uses=1, ttl=60))
    store.set_subscription(2, "https://fcm.googleapis.com/b", "p", "a")
    store.set_prefs(3, {"topics": ["TS1"], "quiet": None})
    store.close()
    main(["devices", str(ini)])
    out = capsys.readouterr().out
    assert re.findall(r"^ +(\d)  \w  \((push \w+, \d topics?), ", out, re.M) == [
        ("1", "push off, 6 topics"), ("2", "push on, 6 topics"), ("3", "push off, 1 topic")]
    assert "fcm" not in out


def test_the_wrapper_runs_every_admin_command(tmp_path, capsys):
    """deploy/isis-push, with stubs for the site's Python and `id`."""
    with pytest.raises(SystemExit):
        main(["--help"])
    commands = re.search(r"\{(.+?)\}", capsys.readouterr().out)[1].split(",")
    assert "invite" in commands
    wrapper = tmp_path / "isis-push"
    source = (Path(__file__).parents[1] / "deploy" / "isis-push").read_text()
    wrapper.write_text(source.replace("site=/opt/isis-push-site", f"site='{tmp_path}'"))
    for stub, script in ((".venv/bin/python", 'echo "$@"'), ("bin/id", "echo isis-push")):
        (tmp_path / stub).parent.mkdir(parents=True)
        (tmp_path / stub).write_text(f"#!/bin/sh\n{script}\n")
        (tmp_path / stub).chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}"}
    for command in commands:
        run = subprocess.run(["sh", str(wrapper), command, "an arg"], env=env, capture_output=True, text=True)
        if command == "serve":  # systemd's
            assert run.returncode == 2 and "usage" in run.stderr
        else:
            assert run.stdout == f"-m push_site {command} /etc/isis-push-site/push_site.ini an arg\n", run.stderr


def test_test_push(ini, tmp_path, capsys):
    main(["vapid", str(ini)])
    with pytest.raises(SystemExit, match="No device 1"):
        main(["test", str(ini), "1"])
    store = Store(tmp_path / "push.db")
    store.redeem_invite(store.create_invite("Phone", uses=1, ttl=60))
    with pytest.raises(SystemExit, match=r"Notifications are off on device 1 \(Phone\)"):
        main(["test", str(ini), "1"])
    store.redeem_invite(store.create_invite("Tablet", uses=1, ttl=60))
    for device_id in (1, 2):
        store.set_subscription(device_id, f"https://fcm.googleapis.com/{device_id}", "p", "a")
    store.close()
    for device_id, label in ((1, "Phone"), (2, "Tablet")):
        with patch.object(push, "webpush_async", new=AsyncMock()) as send:
            main(["test", str(ini), str(device_id)])
        send.assert_awaited_once()
        assert send.await_args.args[0]["endpoint"] == f"https://fcm.googleapis.com/{device_id}"
        assert f"accepted a test push to device {device_id} ({label})" in capsys.readouterr().out
    with patch.object(push, "webpush_async", new=AsyncMock(side_effect=TimeoutError)):
        with pytest.raises(SystemExit, match="failed: TimeoutError"):
            main(["test", str(ini), "1"])


@pytest.mark.parametrize("label", ["", " ", "a\nb", "a\x1b[2J", "a\u2028b", "a\udcff", "a" * 101,
                                   *(f"a{chr(c)}b" for c in (0x61c, 0x200e, 0x200f, *range(0x202a, 0x202f), *range(0x2066, 0x206a)))])
def test_labels_are_one_short_line_of_text(ini, capsys, label):
    with pytest.raises(SystemExit):
        main(["invite", str(ini), "--label", label])
    assert "must be one line of at most 100 characters" in capsys.readouterr().err


def test_labels_may_be_emoji(ini):
    main(["invite", str(ini), "--label", "👩‍💻 Zoë’s phone"])


def test_labels_may_be_100_characters(ini):
    main(["invite", str(ini), "--label", " " + "a" * 100 + " "])


@pytest.mark.parametrize("args", [["--uses", "0"], ["--days", "-1"], ["--days", "nan"], []])
def test_invite_arguments_are_checked(ini, args):
    with pytest.raises(SystemExit):
        main(["invite", str(ini), *args] + (["--label", "x"] if args else []))


def test_config_error_is_reported(tmp_path):
    with pytest.raises(SystemExit, match="Configuration error"):
        main(["devices", str(tmp_path / "missing.ini")])


def test_refuses_to_run_as_root(ini, monkeypatch):
    monkeypatch.setattr("os.geteuid", lambda: 0)
    with pytest.raises(SystemExit, match="not root"):
        main(["devices", str(ini)])


def test_vapid_creates_a_private_key_once(ini, tmp_path, capsys):
    main(["vapid", str(ini)])
    key_file = tmp_path / "vapid.pem"
    assert oct(key_file.stat().st_mode & 0o777) == "0o600"
    public = capsys.readouterr().out.strip().splitlines()[-1]
    assert public == public_key(load_vapid_key(key_file))
    assert len(public) == 87  # base64url of a 65-byte uncompressed P-256 point
    with pytest.raises(SystemExit, match="already exists"):
        main(["vapid", str(ini)])


def test_bad_vapid_key_is_a_config_error(tmp_path):
    (tmp_path / "bad.pem").write_text("nope")
    with pytest.raises(ConfigError, match="not a valid VAPID key"):
        load_vapid_key(tmp_path / "bad.pem")
    with pytest.raises(ConfigError, match="python -m push_site vapid"):
        load_vapid_key(tmp_path / "missing.pem")


def test_vapid_doesnt_open_the_database(ini, tmp_path, monkeypatch):
    """It's run by the directory's owner, who can't enter the site user's data/."""
    monkeypatch.setattr("push_site.__main__.Store", lambda path: pytest.fail("opened the database"))
    main(["vapid", str(ini)])
    assert (tmp_path / "vapid.pem").exists()
