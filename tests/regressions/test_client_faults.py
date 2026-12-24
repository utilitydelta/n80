"""Faults once found in the client, the accept loop and the launch. Each test states what must hold."""

import json
import os
import queue
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from n80 import cli, config, daemon, machine

ROOT = Path(__file__).parent.parent.parent


@pytest.fixture
def state(monkeypatch):
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        monkeypatch.setenv("N80_STATE", tmp)
        monkeypatch.setattr(cli, "START_SECONDS", 10)
        monkeypatch.setattr(sys, "argv", ["n80", "search", "x", "--in", "notes"])
        yield Path(tmp)


def serve(state, handle):
    """A stand-in for n80d: `handle(connection)` for every caller."""
    path = state / "n80d.sock"
    path.unlink(missing_ok=True)
    listener = socket.socket(socket.AF_UNIX)
    listener.bind(str(path))
    listener.listen(8)

    def loop():
        while True:
            connection, _ = listener.accept()
            with connection:
                connection.makefile("rb").readline()
                handle(connection)
    threading.Thread(target=loop, daemon=True).start()


def test_a_fault_inside_n80d_is_not_reported_as_a_wrong_request(state, monkeypatch):
    class BrokenIndex:
        def show(self, key):
            raise OSError("disk I/O error")
    worker = daemon.Worker(config.Config({}), None, BrokenIndex())
    monkeypatch.setattr(sys, "argv", ["n80", "show", "abc"])
    monkeypatch.setattr(cli, "request", worker.answer)
    assert cli.main() == 75


def test_a_request_that_kills_n80d_is_not_sent_again_and_again(state, monkeypatch):
    deaths, launches = [], []

    def launch(command, log):
        launches.append(1)

        def die(connection):
            deaths.append(1)
            (state / "n80d.sock").unlink(missing_ok=True)
        serve(state, die)
    monkeypatch.setattr(machine, "launch", launch)
    assert cli.main() == 75
    assert len(deaths) <= 2, f"killed {len(deaths)} daemons in {cli.START_SECONDS}s"


def test_a_reply_cut_short_by_a_kill_is_not_a_traceback(state, monkeypatch):
    serve(state, lambda c: c.sendall(b'{"hits": [{"sco'))
    monkeypatch.setattr(machine, "launch", lambda *a: None)
    assert cli.main() in (0, 75)


def test_a_socket_the_sandbox_blocks_means_not_available(state, monkeypatch):
    serve(state, lambda c: None)
    (state / "n80d.sock").chmod(0)
    assert cli.main() == 75


def test_a_state_path_too_long_for_a_socket_means_not_available(monkeypatch, tmp_path):
    monkeypatch.setenv("N80_STATE", str(tmp_path / ("x" * 100)))
    monkeypatch.setattr(sys, "argv", ["n80", "status"])
    assert cli.main() == 75


def test_a_relative_state_folder_is_the_same_folder_for_n80_and_n80d(state, monkeypatch):
    """launch() starts n80d with its cwd at the repo root, so a relative N80_STATE would name another folder there."""
    monkeypatch.chdir(state)
    monkeypatch.setenv("N80_STATE", "s")
    passed = []

    def launch(command, log):
        passed.append(os.environ["N80_STATE"])
        raise PermissionError("far enough")
    monkeypatch.setattr(machine, "launch", launch)
    cli.main()
    assert [(Path(p).is_absolute(), Path(p).resolve()) for p in passed] == [(True, (state / "s").resolve())]


def test_on_linux_a_systemd_run_that_fails_means_not_available(state, monkeypatch, tmp_path):
    (tmp_path / "systemd-run").write_text("#!/bin/sh\necho 'Failed to connect to bus' >&2\nexit 1\n")
    (tmp_path / "systemd-run").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    monkeypatch.setattr(machine, "MAC", False)
    assert cli.main() == 75


@pytest.fixture
def accepting(state):
    listener = socket.socket(socket.AF_UNIX)
    listener.bind(str(state / "s"))
    listener.listen(64)
    waiting = queue.PriorityQueue(32)
    thread = threading.Thread(target=daemon.accept, args=(listener, waiting), daemon=True)
    thread.start()

    def connect():
        s = socket.socket(socket.AF_UNIX)
        s.settimeout(5)
        s.connect(str(state / "s"))
        return s
    yield connect, waiting, thread
    listener.close()


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_no_request_can_end_the_accept_loop(accepting):
    connect, waiting, thread = accepting
    connect().sendall(b"[" * 200_000 + b"\n")
    thread.join(2)
    assert thread.is_alive()


# n80d's real main(), with a worker that needs no model and no index.
STUB = """
import sqlite3, sys, time
from types import SimpleNamespace
from n80 import daemon
class Stub(daemon.Worker):
    def answer(self, ask):
        if ask['command'] == 'status': return {'pid': __import__('os').getpid()}
        return super().answer(ask)
daemon.start = lambda settings, state: Stub(settings, None, SimpleNamespace(db=sqlite3.connect(":memory:")))
sys.exit(daemon.main())
"""


def test_a_repo_added_to_the_config_is_known_without_waiting_for_an_idle_exit(state, monkeypatch, tmp_path):
    settings = tmp_path / "config.toml"
    settings.write_text(f'[repos.one]\npath = "{tmp_path}"\n')
    monkeypatch.setenv("N80_CONFIG", str(settings))
    monkeypatch.setenv("N80_IDLE_SECONDS", "3")
    monkeypatch.setattr(machine, "launch", lambda c, log: subprocess.Popen([sys.executable, "-c", STUB], cwd=ROOT))
    assert "pid" in cli.request({"command": "status"})
    settings.write_text(f'[repos.one]\npath = "{tmp_path}"\n[repos.two]\npath = "{tmp_path}/gone"\n')
    answer = cli.request({"command": "sync", "repos": ["two"], "cwd": "/"})
    assert "unknown repo" not in json.dumps(answer), answer


def test_a_sync_that_arrives_as_n80d_goes_idle_is_not_reported_queued_and_dropped(state, monkeypatch, tmp_path):
    repo = config.Repo("notes", tmp_path, [], [], [])
    ran = []

    class OneStep:
        def __init__(self):
            self.due, self.failed = False, {}

        def busy(self):
            return self.due

        def retry_failed(self):
            self.due = True

        def step(self, kind=""):
            self.due = False
            ran.append(repo.name)
            return True

        def stop(self):
            self.due = False

    def start(settings, state):
        worker = daemon.Worker(config.Config({"notes": repo}), SimpleNamespace(load=lambda: None), SimpleNamespace(db=sqlite3.connect(":memory:")))
        worker.catchups = {"notes": OneStep()}
        return worker
    monkeypatch.setattr(daemon, "start", start)
    monkeypatch.setenv("N80_CONFIG", str(tmp_path / "config.toml"))
    monkeypatch.setattr(config, "load", lambda: None)
    monkeypatch.setenv("N80_IDLE_SECONDS", "0.2")
    real, calls, callers = Path.unlink, [], []

    def unlink(path, missing_ok=False):
        calls.append(path)
        if len(calls) == 2:  # The exit path. A caller gets in just before the socket goes.
            s = socket.socket(socket.AF_UNIX)
            s.connect(str(path))
            s.sendall(b'{"command": "sync", "repos": ["notes"], "cwd": "/"}\n')
            callers.append(s)
            time.sleep(0.3)
        real(path, missing_ok=missing_ok)
    monkeypatch.setattr(Path, "unlink", unlink)
    assert daemon.main() == 0
    callers[0].settimeout(5)
    answer = callers[0].recv(1000)
    # No answer is fine: the client asks again, and a new n80d takes it.
    assert not answer or json.loads(answer) != {"queued": ["notes"]} or ran == ["notes"]


@pytest.mark.parametrize("given, kind, told", [(["when is a batch full", "-k", "3"], "text", True), (["search", "when is a batch full", "-k", "3"], "text", False),
                                               (["code", "when is a batch full", "-k", "3"], "code", False)])
def test_a_question_without_a_command_searches_the_notes_and_says_so(monkeypatch, capsys, given, kind, told):
    """It is what an agent tries first when it has not read the skill, and a usage error sent it back to rg."""
    asked = []
    monkeypatch.setattr(sys, "argv", ["n80", *given])
    monkeypatch.setattr(cli, "request", lambda ask: asked.append(ask) or {"hits": [], "notes": []})
    assert cli.main() == 0
    assert (asked[0]["command"], asked[0]["kind"], asked[0]["query"], asked[0]["limit"]) == ("search", kind, "when is a batch full", 3)
    assert ("`n80 code" in capsys.readouterr().out) == told


@pytest.mark.parametrize("given", [["stats"], []])
def test_a_misspelled_command_is_still_an_error(monkeypatch, given):
    monkeypatch.setattr(sys, "argv", ["n80", *given])
    monkeypatch.setattr(cli, "request", lambda ask: pytest.fail("it was sent as a search"))
    with pytest.raises(SystemExit) as e:
        cli.main()
    assert e.value.code == 2
