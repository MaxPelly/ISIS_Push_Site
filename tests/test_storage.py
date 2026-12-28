import hashlib
import json
import sqlite3
import stat
import threading

import pytest

from push_site import storage
from push_site.storage import DEVICE_IDLE_LIMIT, MIGRATIONS, SCHEMA, Store


def test_db_file_is_owner_only(tmp_path, store):
    assert stat.S_IMODE((tmp_path / "push.db").stat().st_mode) == 0o600


def test_add_ignores_repeated_ids(store):
    assert store.add_notification({"id": "a", "title": "A"}, 10, 7, now=1)
    assert not store.add_notification({"id": "a", "title": "changed"}, 10, 7, now=2)
    assert store.feed(10) == [{"id": "a", "title": "A"}]


def test_feed_is_newest_first_and_pruned_by_count_and_age(store):
    day = 86400
    for i in range(5):
        store.add_notification({"id": str(i), "topic": "TS1"}, per_kind=3, max_days=7, now=i)
    assert [n["id"] for n in store.feed(10)] == ["4", "3", "2"]
    assert [n["id"] for n in store.feed(2)] == ["4", "3"]
    store.add_notification({"id": "late", "topic": "TS1"}, per_kind=3, max_days=1, now=4 + day + 1)
    assert [n["id"] for n in store.feed(10)] == ["late"]


def test_feed_keeps_the_newest_of_each_kind(store):
    """A burst of beam cards doesn't push MCR news, summaries or experiments out."""
    sent = [("mcr", "MCR"), ("sum", "Summary"), ("pearl", "PEARL"), ("wish", "WISH")]
    sent += [(f"beam{i}", ("TS1", "TS2", "Muons")[i % 3]) for i in range(10)]
    sent += [("mcr2", "MCR"), ("mcr3", "MCR")]
    sent.insert(0, ("monitor", "Monitor"))
    for i, (id_, topic) in enumerate(sent):
        store.add_notification({"id": id_, "topic": topic}, per_kind=2, max_days=7, now=i)
    # TS1, TS2 and Muons share the beam kind; instruments share the experiment kind.
    assert [n["id"] for n in store.feed(100)] == ["mcr3", "mcr2", "beam9", "beam8", "wish", "pearl", "sum", "monitor"]


def test_invite_redeems_for_its_uses_then_stops(store):
    invite = store.create_invite("Max's phone", uses=2, ttl=60, now=0)
    first, second = store.redeem_invite(invite, now=1), store.redeem_invite(invite, now=2)
    assert first and second and first != second
    assert store.redeem_invite(invite, now=3) is None
    assert [d["label"] for d in store.devices(now=3)] == ["Max's phone #1", "Max's phone #2"]
    assert store.db.execute("SELECT COUNT(*) FROM invites").fetchone()[0] == 0  # used up and removed


def test_an_invite_cancelled_while_its_being_redeemed_lets_nobody_in(tmp_path, store):
    invite = store.create_invite("a", uses=2, ttl=60)
    other = Store(tmp_path / "push.db")  # as `isis-push cancel` opens
    cancelled = []

    def cancel(statement):  # just before the write transaction starts, the last moment another can commit
        if statement.startswith("BEGIN"):
            cancelled.append(other.cancel_invite(other.invites()[0]["id"]))
    store.db.set_trace_callback(cancel)
    token = store.redeem_invite(invite)
    store.db.set_trace_callback(None)
    other.close()
    assert cancelled == ["a"]
    assert token is None and store.devices() == []


def test_an_invite_redeemed_from_many_connections_at_once_isnt_overused(tmp_path, store):
    invite = store.create_invite("a", uses=5, ttl=60)
    start, tokens = threading.Barrier(8, timeout=30), []

    def redeem():
        own = Store(tmp_path / "push.db")
        own.db.execute("PRAGMA busy_timeout = 30000")
        start.wait()
        tokens.append(own.redeem_invite(invite))
        own.close()
    threads = [threading.Thread(target=redeem) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(tokens) == 8 and tokens.count(None) == 3
    assert [d["label"] for d in store.devices()] == [f"a #{n}" for n in range(1, 6)]


def test_a_device_with_an_invite_to_itself_isnt_numbered(store):
    store.redeem_invite(store.create_invite("Max's phone", uses=1, ttl=60))
    assert [d["label"] for d in store.devices()] == ["Max's phone"]


def test_invites_are_listed_and_cancelled_by_id(store):
    store.create_invite("expired", uses=1, ttl=10, now=0)
    store.db.execute("UPDATE invites SET expires_at = 10")  # (creating another would delete it)
    later = store.create_invite("later", uses=1, ttl=90, now=5)
    sooner = store.create_invite("sooner", uses=3, ttl=60, now=5)
    store.redeem_invite(sooner, now=6)
    listed = store.invites(now=20)
    assert [(i["label"], i["uses_left"], i["expires_at"]) for i in listed] == [("sooner", 2, 65), ("later", 1, 95)]
    assert all(len(i["id"]) == 8 and i["id"] not in sooner + later for i in listed)

    expired = hashlib.sha256(b"expired").hexdigest()
    store.db.execute("INSERT INTO invites (token_hash, label, uses_left, expires_at) VALUES (?, 'expired', 1, 20)", (expired,))
    assert store.cancel_invite(expired[:8], now=20) is None
    assert store.cancel_invite(expired[:8], now=19) == "expired"

    assert store.cancel_invite(listed[0]["id"], now=20) == "sooner"
    assert store.cancel_invite(listed[0]["id"], now=20) is None
    assert store.redeem_invite(sooner, now=21) is None and store.redeem_invite(later, now=21)


def test_expired_or_unknown_invites_do_nothing(store):
    invite = store.create_invite("a", uses=1, ttl=60, now=0)
    assert store.redeem_invite(invite, now=60) is None
    assert store.redeem_invite("not-an-invite", now=1) is None
    assert store.devices() == []
    store.create_invite("b", uses=1, ttl=60, now=61)  # also clears out the expired one
    assert store.db.execute("SELECT COUNT(*) FROM invites").fetchone()[0] == 1


def test_tokens_are_stored_hashed(store):
    invite = store.create_invite("a", uses=1, ttl=60)
    token = store.redeem_invite(invite)
    dump = "\n".join(store.db.iterdump())
    assert invite not in dump and token not in dump


def test_device_lookup_tracks_last_seen_and_expires_when_idle(store):
    invite = store.create_invite("a", uses=1, ttl=60, now=0)
    token = store.redeem_invite(invite, now=0)
    device_id = store.device_for_token(token, now=10)
    assert device_id is not None
    assert store.devices(now=10)[0]["last_seen"] == 0  # not rewritten within the hour
    assert store.device_for_token(token, now=7200) == device_id
    assert store.devices(now=7200)[0]["last_seen"] == 7200
    assert store.device_for_token(token, now=7200 + DEVICE_IDLE_LIMIT) is None
    assert store.device_for_token("wrong", now=7200) is None
    # Idle devices are deleted when listed (or when an invite is made).
    assert store.devices(now=7200 + DEVICE_IDLE_LIMIT) == []


def test_delete_device(store):
    store.redeem_invite(store.create_invite("a", uses=1, ttl=60))
    device_id = store.devices()[0]["id"]
    assert not store.delete_device(device_id, "b")
    assert store.delete_device(device_id, "a")
    store.redeem_invite(store.create_invite("b", uses=1, ttl=60))
    assert store.devices()[0]["id"] == device_id  # reused
    assert store.delete_device(device_id)
    assert not store.delete_device(device_id)
    assert store.devices() == []


def test_the_status_is_saved_at_most_once_a_minute_and_on_close(tmp_path, store):
    from tests.helpers import status

    def saved():
        row = store.db.execute("SELECT payload FROM status").fetchone()
        return json.loads(row["payload"])["generated_at"] if row else None

    times = [f"2026-10-13T10:31:{s:02d}+00:00" for s in (0, 5, 10)]
    assert store.set_status(status(generated_at=times[0]), now=100) and saved() == times[0]
    assert store.set_status(status(generated_at=times[1]), now=105)
    assert saved() == times[0] and store.status()[0]["generated_at"] == times[1]  # served from memory
    assert not store.set_status(status(generated_at=times[0]), now=106)  # not newer than the one in memory
    assert store.set_status(status(generated_at=times[2]), now=160) and saved() == times[2]  # a minute on
    store.set_status(status(generated_at="2026-10-13T10:32:00+00:00"), now=170)
    store.close()
    from push_site.storage import Store
    reopened = Store(tmp_path / "push.db")  # the last was saved on close
    assert reopened.status()[0]["generated_at"] == "2026-10-13T10:32:00+00:00"
    reopened.close()


def test_a_status_that_cant_be_saved_is_still_taken_and_tried_again_a_minute_on(tmp_path, store, caplog):
    from tests.helpers import status
    store.db.close()
    store.db = sqlite3.connect(f"file:{tmp_path / 'push.db'}?mode=ro", uri=True)  # e.g. a full or read-only disk
    for now in (100, 105, 160):
        assert store.set_status(status(generated_at=f"2026-10-13T10:{now // 60:02d}:{now % 60:02d}+00:00"), now=now)
    assert caplog.text.count("Couldn't save the status") == 1
    assert store._status_saved_at == 160  # tried again a minute on, not at 105
    store.close()  # still unsaved, and closed regardless
    assert "latest status wasn't saved" in caplog.text
    with pytest.raises(sqlite3.ProgrammingError):
        store.db.execute("SELECT 1")


def test_saving_the_status_again_once_the_database_is_writable(tmp_path, store, caplog):
    from push_site.storage import Store
    from tests.helpers import status
    caplog.set_level("INFO")
    writable, store.db = store.db, sqlite3.connect(f"file:{tmp_path / 'push.db'}?mode=ro", uri=True)
    store.set_status(status(generated_at="2026-10-13T10:01:40+00:00"), now=100)
    store.db.close()
    store.db = writable
    store.set_status(status(generated_at="2026-10-13T10:03:40+00:00"), now=220)
    assert "Saved the status again" in caplog.text
    store.close()
    reopened = Store(tmp_path / "push.db")
    assert reopened.status()[0]["generated_at"] == "2026-10-13T10:03:40+00:00"
    reopened.close()


def test_an_old_database_is_migrated_once_keeping_its_data(tmp_path):
    """From 2.0.2, whose tables are SCHEMA's."""
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.executescript(SCHEMA)
    old.execute("INSERT INTO invites VALUES (?, 'Group A', 2, 1e12)", (hashlib.sha256(b"token").hexdigest(),))
    old.commit()
    for _ in range(2):  # the second time there's nothing to do
        store = Store(path)
        assert store.db.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)
        store.close()
    # 2.0.2 names the columns it writes, so it still works after a rollback.
    old.execute("INSERT INTO invites (token_hash, label, uses_left, expires_at) VALUES ('x', 'b', 1, 1e12)")
    old.commit()
    old.close()
    store = Store(path)
    store.redeem_invite("token")
    assert [d["label"] for d in store.devices()] == ["Group A #1"]
    store.close()


def test_devices_from_2_1_0_get_the_monitor_topic_once(tmp_path, monkeypatch):
    path = tmp_path / "push.db"
    monkeypatch.setattr(storage, "MIGRATIONS", MIGRATIONS[:1])
    store = Store(path)
    quiet = {"start": "22:00", "end": "07:00", "timezone": "Europe/London", "warnings_only": True}
    before = [{"topics": ["MCR", "TS1"], "quiet": quiet}, {"topics": [], "quiet": None},
              {"topics": ["Monitor", "TS1"], "quiet": None}]
    for prefs in before:
        token = store.redeem_invite(store.create_invite("a", uses=1, ttl=60))
        store.set_prefs(store.device_for_token(token), prefs)
    store.close()
    monkeypatch.setattr(storage, "MIGRATIONS", MIGRATIONS)
    store = Store(path)
    assert [store.prefs(i) for i in (1, 2, 3)] == [
        {"topics": ["MCR", "TS1", "Monitor"], "quiet": quiet}, {"topics": ["Monitor"], "quiet": None}, before[2]]
    assert store.monitor_state() == "ok"
    store.set_prefs(1, before[0])  # switched off
    store.close()
    store = Store(path)
    assert store.prefs(1) == before[0]
    store.close()


def test_only_the_migrations_a_database_hasnt_had_are_run(tmp_path, monkeypatch):
    path = tmp_path / "push.db"
    monkeypatch.setattr(storage, "MIGRATIONS", MIGRATIONS[:1])
    store = Store(path)
    invite = store.create_invite("a", uses=2, ttl=60)
    store.redeem_invite(invite)
    store.close()
    monkeypatch.setattr(storage, "MIGRATIONS", (MIGRATIONS[0], "ALTER TABLE devices ADD COLUMN a TEXT DEFAULT 'new'"))
    store = Store(path)
    assert store.db.execute("PRAGMA user_version").fetchone()[0] == 2
    assert store.db.execute("SELECT a FROM devices").fetchone()[0] == "new"
    store.redeem_invite(invite)
    assert [d["label"] for d in store.devices()] == ["a #1", "a #2"]
    store.close()


def test_a_failed_migration_changes_nothing(tmp_path, monkeypatch):
    path = tmp_path / "push.db"
    Store(path).close()
    monkeypatch.setattr(storage, "MIGRATIONS", (*MIGRATIONS, "ALTER TABLE devices ADD COLUMN a TEXT", "nonsense"))
    with pytest.raises(sqlite3.OperationalError):
        Store(path)
    db = sqlite3.connect(path)
    assert db.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)
    assert "a" not in [column[1] for column in db.execute("PRAGMA table_info(devices)")]
    db.close()
