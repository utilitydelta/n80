"""On a Mac, hand n80d to launchd. It holds the socket and starts n80d when somebody connects, so an agent in a
sandbox never has to. A second job asks for changed files to be indexed every few minutes."""

import fcntl
import os
import plistlib
import signal
import subprocess
import sys
import time
from pathlib import Path

from n80 import config, machine

AGENTS = Path("~/Library/LaunchAgents").expanduser()
DAEMON, SYNC = "io.github.utilitydelta.n80d", "io.github.utilitydelta.n80-sync"
SYNC_SECONDS = 15 * 60
SOCKET = "n80d"  # What n80d asks launchd for.


class Failed(Exception):
    pass


def _file(label: str) -> Path:
    return AGENTS / f"{label}.plist"


def installed(state: Path) -> bool:
    """Whether launchd holds the socket in this state folder."""
    if not machine.MAC or not _file(DAEMON).exists():
        return False
    job = plistlib.loads(_file(DAEMON).read_bytes())
    return job["Sockets"][SOCKET]["SockPathName"] == str(state.absolute() / "n80d.sock")


def jobs(state: Path) -> dict[str, dict]:
    log = str(state / "n80d.log")
    # launchd's own PATH has neither c80 nor a git from Homebrew.
    common = {"EnvironmentVariables": machine.handed_over() | {"N80_STATE": str(state)}, "StandardErrorPath": log}
    return {
        DAEMON: common | {
            "Label": DAEMON, "ProgramArguments": [sys.executable, "-m", "n80.daemon"],
            "Sockets": {SOCKET: {"SockPathName": str(state / "n80d.sock"), "SockPathMode": 0o600}},
            "ProcessType": "Interactive",  # Somebody is waiting for the answer. The default is throttled.
            "ThrottleInterval": 1},
        SYNC: common | {
            "Label": SYNC, "ProgramArguments": [sys.executable, "-m", "n80.cli", "sync", "--changed"],
            "StartInterval": SYNC_SECONDS, "ProcessType": "Background"},
    }


def _launchctl(*arguments: str) -> subprocess.CompletedProcess:
    return subprocess.run(["launchctl", *arguments], capture_output=True, text=True)


def _domain() -> str:
    return f"gui/{os.getuid()}"


def _unload():
    for label in (SYNC, DAEMON):
        _launchctl("bootout", f"{_domain()}/{label}")


def _stop_running(state: Path):
    """An n80d that a caller started holds the lock, and launchd's would wait for it."""
    with open(state / "n80d.lock", "a+") as lock:
        for attempt in range(100):
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except BlockingIOError:
                pass
            if attempt == 0:
                lock.seek(0)
                if pid := lock.read().strip():  # Written by whoever holds the lock now, so it cannot be somebody else's.
                    os.kill(int(pid), signal.SIGTERM)
            time.sleep(0.1)
    raise Failed("a running n80d did not stop. Try again when `n80 status` shows a new one, or stop it yourself")


def install():
    if not machine.MAC:
        raise Failed("only for a Mac. On Linux n80d is started through systemd already, and a timer can run `n80 sync --changed`")
    state = config.state_dir().absolute()
    _unload()
    _stop_running(state)
    AGENTS.mkdir(parents=True, exist_ok=True)
    for label, job in jobs(state).items():
        _file(label).write_bytes(plistlib.dumps(job))
        _file(label).chmod(0o600)
        for _ in range(20):  # launchd may still be taking the old one down.
            if not (run := _launchctl("bootstrap", _domain(), str(_file(label)))).returncode:
                break
            time.sleep(0.25)
        else:
            uninstall()
            raise Failed(f"launchctl: {run.stderr.strip()}")
    for _ in range(50):  # launchd says yes before the socket is there.
        if (state / "n80d.sock").exists():
            return
        time.sleep(0.1)
    uninstall()
    raise Failed("launchd did not open the socket")


def uninstall():
    if machine.MAC:
        _unload()
        for label in (DAEMON, SYNC):
            _file(label).unlink(missing_ok=True)
