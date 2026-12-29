"""deploy/isis, with stubs for ssh and the server's isis-push and isis-monitor."""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "deploy" / "isis"
# The phone's shell and the server's. fish reads quotes in its own way.
SHELLS = [("dash", "dash"), ("busybox ash", "busybox ash"), ("bash", "bash"), ("dash", "fish --no-config")]
# On CI a missing shell fails its tests, so none is silently left out.
if "CI" not in os.environ:
    SHELLS = [pair for pair in SHELLS if all(shutil.which(shell.split()[0]) for shell in pair)]
LABELS = [
    "Alex's phone", "'", "''a'", "$(id)", "`id`", "$HOME", "a; id", "a && id | id > f", '"', '"$(id)"', "\\", "\\\\", "\\'", "'\\", "a\\n\\",
    r"a'\b\\'c''\'d\\\e",
    "*", "~", "!!", "#1", "-", "-x", "--uses", "--label=a", "  two  spaces ", "\ttab", "Zoë 📱", "it’s",
]


@pytest.fixture(params=SHELLS, ids=" to ".join)
def isis(request, tmp_path):
    """Runs the script. Its result has the host and arguments that arrived, or
    None for each if it never connected, and the command that got them."""
    phone, server = request.param
    server_command = 'printf %s "${0##*/}" > "$OUT/command"\nprintf "%s\\0" "$@" > "$OUT/args"\nexit "${STATUS:-0}"'
    stubs = {
        # As ssh and sshd do: join the arguments and give them to the user's shell.
        "ssh": f'[ "$1" = -t ] || exit 99\nprintf %s "$2" > "$OUT/host"\nshift 2\nexec {server} -c "$*"',
        "isis-push": server_command,
        "isis-monitor": server_command,
    }
    (tmp_path / "bin").mkdir()
    for name, script in stubs.items():
        (tmp_path / "bin" / name).write_text(f"#!/bin/sh\n{script}\n")
        (tmp_path / "bin" / name).chmod(0o755)
    env = {key: value for key, value in os.environ.items() if key != "ISIS_HOST"}
    env |= {"PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}", "OUT": str(tmp_path)}

    def run(*args, typed="", **extra):
        result = subprocess.run([*phone.split(), str(SCRIPT), *args], input=typed.encode(), env=env | extra,
                                cwd=tmp_path, capture_output=True, timeout=10)
        host, command, sent = tmp_path / "host", tmp_path / "command", tmp_path / "args"
        result.host = host.read_text() if host.exists() else None
        result.command = command.read_text() if command.exists() else None
        result.args = sent.read_bytes().decode().split("\0")[:-1] if sent.exists() else None
        return result
    return run


@pytest.mark.parametrize("label", LABELS)
def test_a_typed_label_arrives_as_it_is(isis, label):
    run = isis("invite", "--uses", "2", typed=f"{label}\nnot this\n")
    assert run.args == ["invite", f"--label={label}", "--uses", "2"]
    assert run.stderr == b"Label: " and run.stdout == b""


@pytest.mark.parametrize("label", [*LABELS, "", "two\nlines\n"])
def test_any_argument_arrives_as_it_is(isis, label):
    assert isis("revoke", "3", "--label", label, label).args == ["revoke", "3", "--label", label, label]


@pytest.mark.parametrize("args, sent", [
    (["Test", "phone", "--uses", "2"], ["--label=Test phone", "--uses", "2"]),
    (["Alex's  phone"], ["--label=Alex's  phone"]),
    (["-x", "*", "--link-only"], ["--label=-x *", "--link-only"]),
    (["--label", "Alex's phone"], ["--label", "Alex's phone"]),
    (["--uses", "2", "--label=$(id)"], ["--uses", "2", "--label=$(id)"]),
    (["--help"], ["--help"]),
    (["-h"], ["-h"]),
])
def test_an_invite_label_can_be_given(isis, args, sent):
    run = isis("invite", *args)
    assert run.args == ["invite", *sent]
    assert run.stderr == b""


@pytest.mark.parametrize("args, typed", [([], "\n"), ([], ""), ([], "  \n"), ([""], "a\n"), (["", "--uses", "2"], "a\n")])
def test_an_empty_label_is_refused_before_connecting(isis, args, typed):
    run = isis("invite", *args, typed=typed)
    assert run.returncode == 2 and b"label is empty" in run.stderr
    assert run.host is None


@pytest.mark.parametrize("args", [[], ["-h"], ["--help"]])
def test_usage_is_shown_without_connecting(isis, args):
    run = isis(*args)
    assert run.returncode == 0 and run.stdout.startswith(b"usage: isis ")
    assert b"isis status [--json]\n" in run.stdout and b"isis reconnect\n" in run.stdout
    assert run.host is None


def test_the_host_and_exit_status(isis):
    run = isis("devices", STATUS="3")
    assert (run.host, run.args, run.returncode) == ("isis", ["devices"], 3)
    assert isis("devices", ISIS_HOST="me@other").host == "me@other"


@pytest.mark.parametrize("args", [["status"], ["status", "--json"], ["status", "--help"], ["reconnect"], ["status", *LABELS]])
def test_the_monitors_commands_go_to_isis_monitor(isis, args):
    run = isis(*args, STATUS="3")
    assert (run.command, run.args, run.returncode) == ("isis-monitor", args, 3)


@pytest.mark.parametrize("command", ["invites", "cancel", "devices", "revoke", "test", "vapid", "config", "stop",
                                     "status ", "Status", "xstatus", "reconnects", "--version"])
def test_every_other_command_goes_to_isis_push(isis, command):
    run = isis(command, "status", "reconnect")
    assert (run.command, run.args) == ("isis-push", [command, "status", "reconnect"])


def test_an_invite_goes_to_isis_push(isis):
    run = isis("invite", "status")
    assert (run.command, run.args) == ("isis-push", ["invite", "--label=status"])
