"""Per-device notification preferences: topics and quiet hours."""
from datetime import datetime
from datetime import time as dtime
from typing import Optional
from zoneinfo import ZoneInfo

MONITOR_TOPIC = "Monitor"  # the site's own notifications about the monitor (see watch.py)
# The fixed topics, in the page's order: each one's label and kind.
# Any other topic is an instrument's.
_TOPICS = {
    "TS1": ("TS1 beam", "beam"),
    "TS2": ("TS2 beam", "beam"),
    "Muons": ("Muon beam", "beam"),
    "Diamond": ("Diamond beam", "beam"),
    "MCR": ("MCR news", "mcr"),
    "Summary": ("Daily beam summary", "summary"),
    MONITOR_TOPIC: ("Monitor problems", "monitor"),
}
BASE_TOPICS = tuple(_TOPICS)
# Off until a device chooses them, and only offered once the monitor has sent one
OPT_IN_TOPICS = ("Diamond",)
BEAM_TOPICS = tuple(topic for topic, (_, kind) in _TOPICS.items() if kind == "beam")
DEFAULT_PREFS = {"topics": [t for t in BASE_TOPICS if t not in OPT_IN_TOPICS], "quiet": None}
# The feed keeps the newest notifications of each kind separately, so a burst
# of beam cards can't push the rest out.
FEED_KINDS = {topic: kind for topic, (_, kind) in _TOPICS.items()}
OTHER_KIND = "experiment"
KIND_COUNT = len({*FEED_KINDS.values(), OTHER_KIND})
MAX_TOPIC_LENGTH = 64  # characters
MAX_TOPICS = 200
URGENCIES = ("normal", "high")  # Web Push urgencies the monitor may ask for
URGENT_SEVERITIES = ("warning", "attention")  # still sent in quiet hours set to warnings_only


def topic_info(topic: str) -> dict:
    """A topic as /api/topics gives it to the page."""
    label, _ = _TOPICS.get(topic, (f"{topic} runs", OTHER_KIND))
    return {"id": topic, "label": label, "instrument": topic not in _TOPICS}


def _hhmm(value: object) -> dtime:
    if not (isinstance(value, str) and len(value) == 5 and value[2] == ":"
            and (value[:2] + value[3:]).isascii() and (value[:2] + value[3:]).isdigit()):
        raise ValueError("times must be HH:MM")
    return dtime(int(value[:2]), int(value[3:]))


def parse_topics(value: object, what: str = "topics") -> list:
    if not (isinstance(value, list) and len(value) <= MAX_TOPICS
            and all(isinstance(t, str) and 0 < len(t) <= MAX_TOPIC_LENGTH for t in value)):
        raise ValueError(f"bad {what}")
    return sorted(set(value))


def parse_prefs(data: object) -> dict:
    """Validated preferences from a client; raises ValueError if they don't fit.

    {"topics": [names], "quiet": null or {"start": "HH:MM", "end": "HH:MM",
     "timezone": IANA name, "warnings_only": bool,
     "monitor": bool, whether Monitor notifications are still sent; optional, on without it}}
    """
    if not isinstance(data, dict):
        raise ValueError("expected an object")
    topics = parse_topics(data.get("topics"))
    quiet = data.get("quiet")
    if quiet is not None:
        if not (isinstance(quiet, dict) and isinstance(quiet.get("warnings_only"), bool)
                and isinstance(quiet.get("monitor", True), bool)):
            raise ValueError("bad quiet hours")
        if _hhmm(quiet.get("start")) == _hhmm(quiet.get("end")):
            raise ValueError("quiet hours must start and end at different times")
        try:
            ZoneInfo(quiet.get("timezone"))
        except (TypeError, ValueError, KeyError, OSError):  # ZoneInfoNotFoundError is a KeyError
            raise ValueError("unknown timezone") from None
        quiet = {key: quiet[key] for key in ("start", "end", "timezone", "warnings_only", "monitor") if key in quiet}
    return {"topics": topics, "quiet": quiet}


def wants(prefs: dict, notification: dict, now: Optional[datetime] = None) -> bool:
    """Whether a device with these preferences should be pushed this notification now."""
    if notification["topic"] not in prefs["topics"]:
        return False
    quiet = prefs["quiet"]
    if not quiet:
        return True
    if notification["topic"] == MONITOR_TOPIC:
        still_sent = quiet.get("monitor", True)
    else:
        still_sent = quiet["warnings_only"] and notification["severity"] in URGENT_SEVERITIES
    if still_sent:
        return True
    tz = ZoneInfo(quiet["timezone"])
    local = (now or datetime.now(tz)).astimezone(tz).time()
    start, end = _hhmm(quiet["start"]), _hhmm(quiet["end"])
    in_quiet = start <= local < end if start < end else (local >= start or local < end)  # e.g. 22:00-07:00
    return not in_quiet
