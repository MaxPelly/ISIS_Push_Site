"""The site against what the monitor really sends (see make_monitor_payloads.py)."""
import json
from pathlib import Path

import pytest

from push_site.app import parse_notification
from push_site.push import push_headers, push_urgency
from push_site.status import parse_status

SENT = json.loads(Path(__file__).with_name("monitor_payloads.json").read_text())
HIGH = {"beam off", "beam lower", "beam back on", "muons back on", "diamond off", "collection stalled", "MCR news"}


@pytest.mark.parametrize("name", SENT["notifications"])
def test_every_notification_is_taken_whole_with_the_right_urgency(name):
    sent = SENT["notifications"][name]
    taken = parse_notification(sent)
    assert taken == {key: value for key, value in sent.items() if key != "v"}
    urgency = "high" if name in HIGH else "normal"
    assert taken.pop("urgency") == urgency
    assert push_urgency(taken) == urgency  # as from a monitor before 2.2.0, which doesn't say


def test_diamonds_card_replaces_one_still_waiting():
    assert push_headers(SENT["notifications"]["diamond off"]) == {"Urgency": "high", "Topic": "Diamond"}


def test_the_status_is_taken_whole():
    status = parse_status(SENT["status"])
    assert status == SENT["status"]
    assert [(b["name"], b["unit"]) for b in status["beams"]][2:] == [("Muons", "µA"), ("Diamond", "mA")]
    assert (status["beams"][3]["current"], status["health"]["diamond"]) == (300.1, "connected")
    assert [b["mode"] for b in status["beams"]] == [None, None, None, "User"]
