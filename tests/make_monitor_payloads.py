"""Writes monitor_payloads.json: what the monitor really sends, for
test_monitor_payloads.py to put through this site's parsers.

Run it with the Python of an environment that has the monitor installed, when
the monitor's messages or status change:
    /path/to/ISIS_Beam_Monitor/.venv/bin/python tests/make_monitor_payloads.py
"""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from isis_monitor import messages
from isis_monitor.config import DEFAULT_BEAMS, DIAMOND_BEAM
from isis_monitor.daemon_state import DaemonState
from isis_monitor.notifiers import WebhookNotifier
from isis_monitor.status import build

NOW = datetime(2026, 12, 28, 9, 30, tzinfo=timezone.utc)
HOUR = timedelta(hours=1)


def beam(name, before, after):
    return messages.beam_change(name, prev_state=before, new_state=after, beam_val=150.0, prev_val=0.0,
                                high_threshold=140.0, time_in_prev_state=2 * HOUR, time_now=NOW)


NOTIFICATIONS = {
    "beam off": beam("TS1", "high", "off"),
    "beam lower": beam("TS2", "high", "low"),
    "beam back on": beam("TS1", "off", "high"),
    "muons back on": beam("Muons", "off", "low"),
    "beam higher": beam("TS1", "low", "high"),
    "monitor online": messages.startup_status("TS1", state="high", beam_val=150.0, time_now=NOW),
    "run started": messages.run_started("PEARL", run_number="127921", new_run_name="Sample “A” 300 K", time_now=NOW,
                                        target=130, prev_run_name="Sample", prev_duration=HOUR, prev_counts=99.5),
    "run restarted": messages.run_restarted("PEARL", run_number="127921", run_name="Sample 310 K", time_now=NOW),
    "run finishing": messages.run_finishing("PEARL", run_name="Sample", counts_collected=120, counts_target=130,
                                            rate_per_second=0.04, instrument_state="high", time_now=NOW),
    "collection stalled": messages.collection_stalled("PEARL", beam_target="TS1", stalled_for=HOUR, time_now=NOW),
    "collection resumed": messages.collection_resumed("PEARL", stalled_for=HOUR, time_now=NOW),
    "MCR news": messages.mcr_news("TS1 beam restored.", time_now=NOW, url="https://example.org/mcr"),
    "daily summary": messages.combined_daily_summary({
        "TS1": dict(uptime_pct=95, trips=2, longest_on_streak=9 * HOUR, sparkline="▁▇█",
                    instrument_runs={"PEARL": (3, 300.0)}, coverage_pct=100),
        "TS2": dict(uptime_pct=0, trips=0, longest_on_streak=0 * HOUR, sparkline="", instrument_runs={}, coverage_pct=0),
    }, {
        "Diamond": dict(uptime_pct=99, trips=1, longest_on_streak=20 * HOUR, sparkline="▇", instrument_runs={},
                        coverage_pct=100),
    }, time_now=NOW),
    "experiment finished": messages.experiment_finished("PEARL", rb_number="2610403", runs=4, uah=400.0,
                                                        duration=40 * HOUR, partial=True, time_now=NOW),
    "diamond off": messages.beam_change("Diamond", prev_state="high", new_state="off", beam_val=0.2, prev_val=300.1,
                                        high_threshold=240.0, time_in_prev_state=2 * HOUR, time_now=NOW, unit="mA"),
}


def status() -> dict:
    state = DaemonState(["PEARL", "WISH"], beams=(*DEFAULT_BEAMS, DIAMOND_BEAM))
    for minutes in range(600, 0, -10):
        state.append_beam_sample("TS1", 150.0, "high", NOW - timedelta(minutes=minutes))
    state.update_beam_state("TS1", 150.0, "high")
    state.update_health("diamond", "connected")
    state.update_beam_state("Diamond", 300.1, "high")
    state.beam_modes["Diamond"] = "User"
    state.update_mcr_news("TS1 beam restored.")
    state.mcr_news_at = NOW
    state.update_health("beam", "reconnecting")
    state.instruments = lambda: {
        "PEARL": {"run_state": "RUNNING", "counts": 65.2, "beam_target": "TS1", "run_number": "127921",
                  "run_name": "Sample “A” 300 K", "target": 130.0, "auto": True, "rb_number": "2610403",
                  "run_started_at": (NOW - HOUR).isoformat()},
        "WISH": {},  # nothing read yet
    }
    return build(state, {"TS1": NOW - HOUR, "Diamond": NOW - HOUR}, 30.0, NOW)


if __name__ == "__main__":
    notifier = WebhookNotifier("http://localhost/ingest", b"")
    payloads = {name: {**notifier._create_payload(n, ""), "id": f"{i:x}"}
                for i, (name, n) in enumerate(NOTIFICATIONS.items())}
    path = Path(__file__).with_name("monitor_payloads.json")
    lines = [f"{json.dumps(name)}: {json.dumps(sent, ensure_ascii=False)}" for name, sent in payloads.items()]
    path.write_text("{\"notifications\": {\n" + ",\n".join(lines) + "\n},\n"  # a line each, for readable diffs
                    f"\"status\": {json.dumps(status(), ensure_ascii=False)}}}\n")
