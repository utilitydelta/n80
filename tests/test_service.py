"""launchd is the thing under test, so most of these talk to the real one, under labels and folders of their own."""

import json
import os
import plistlib
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from n80 import cli, machine, service

mac = pytest.mark.skipif(not machine.MAC, reason="launchd")
SANDBOX = ["sandbox-exec", "-p", '(version 1)(allow default)(deny file-write* (subpath "/nowhere"))']


@pytest.fixture
def state(monkeypatch, tmp_path):
    with tempfile.TemporaryDirectory(dir="/tmp") as folder:  # Short, for the socket.
        state = Path(folder).resolve()
        (state / "config.toml").write_text("[repos]\n")
        for name, value in {"N80_STATE": state, "N80_CONFIG": state / "config.toml", "N80_IDLE_SECONDS": "1"}.items():
            monkeypatch.setenv(name, str(value))
        monkeypatch.setattr(service, "AGENTS", tmp_path / "agents")
        monkeypatch.setattr(service, "DAEMON", f"n80-test-{os.getpid()}.n80d")
        monkeypatch.setattr(service, "SYNC", f"n80-test-{os.getpid()}.sync")
        yield state
        service.uninstall()


def status(*sandbox):
    run = subprocess.run([*sandbox, sys.executable, "-m", "n80.cli", "status", "--json"], capture_output=True, text=True, timeout=60)
    return json.loads(run.stdout)["pid"] if run.returncode == 0 else run.stderr


def parent(pid):
    return int(subprocess.run(["ps", "-o", "ppid=", "-p", str(pid)], capture_output=True, text=True).stdout)


def wait_until_gone(pid):
    for _ in range(100):
        if subprocess.run(["kill", "-0", str(pid)], capture_output=True).returncode:
            return
        time.sleep(0.1)
    pytest.fail(f"{pid} is still running")


@mac
def test_launchd_starts_n80d_for_a_caller_in_a_sandbox(state):
    assert "sandbox" in status(*SANDBOX), "this sandbox stops nothing, so the test proves nothing"
    service.install()
    first = status(*SANDBOX)
    assert parent(first) == 1
    wait_until_gone(first)  # Idle.
    assert (state / "n80d.sock").exists()
    assert status(*SANDBOX) != first


@mac
def test_after_a_kill_launchd_starts_the_next_one_and_the_client_does_not(state, monkeypatch):
    monkeypatch.setenv("N80_IDLE_SECONDS", "30")
    service.install()
    monkeypatch.setattr(machine, "launch", lambda *a: pytest.fail("a second n80d would take the socket from launchd"))
    first = cli.request({"command": "status"})["pid"]
    os.kill(first, signal.SIGKILL)
    second = cli.request({"command": "status"})["pid"]
    assert second != first and parent(second) == 1


@mac
def test_install_replaces_an_n80d_that_a_caller_started_and_can_be_repeated(state, monkeypatch):
    monkeypatch.setenv("N80_IDLE_SECONDS", "30")
    first = status()
    assert not (state / "n80d.sock").stat().st_mode & 0o077
    service.install()
    wait_until_gone(first)
    second = status()
    service.install()
    third = status()
    assert len({first, second, third}) == 3 and parent(third) == 1
    assert not (state / "n80d.sock").stat().st_mode & 0o077


@mac
def test_uninstall_leaves_nothing_and_the_client_starts_n80d_again(state):
    service.install()
    pid = status()
    service.uninstall()
    wait_until_gone(pid)
    assert not service.installed(state) and not list(service.AGENTS.iterdir())
    assert isinstance(status(), int)


def test_a_service_for_one_state_folder_says_nothing_about_another(monkeypatch, tmp_path):
    """Or a caller with an N80_STATE of its own would wait for a launchd that will never come."""
    monkeypatch.setattr(machine, "MAC", True)
    monkeypatch.setattr(service, "AGENTS", tmp_path)
    assert not service.installed(tmp_path / "a")
    (tmp_path / f"{service.DAEMON}.plist").write_bytes(plistlib.dumps(service.jobs(tmp_path / "a & b")[service.DAEMON]))
    assert service.installed(tmp_path / "a & b") and not service.installed(tmp_path / "a")


def test_the_jobs_know_the_callers_path_and_keep_tokens_out(monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", "/somewhere/with/c80")
    monkeypatch.setenv("HF_TOKEN", "secret")
    for job in service.jobs(tmp_path).values():
        assert job["EnvironmentVariables"]["PATH"] == "/somewhere/with/c80" and job["EnvironmentVariables"]["N80_STATE"] == str(tmp_path)
        assert "secret" not in str(job)


def test_elsewhere_it_is_refused(monkeypatch, capsys):
    monkeypatch.setattr(machine, "MAC", False)
    monkeypatch.setattr(sys, "argv", ["n80", "service", "install"])
    assert cli.main() == 2 and "only for a Mac" in capsys.readouterr().err
