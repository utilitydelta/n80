"""Rig for the black-box suite: the real `n80` command with the real model.

    .venv/bin/python -m pytest tests/oracle -p no:cacheprovider

Every rig owns a state folder under /tmp and a config, and removes only those.
A daemon holds about 3 GB, so a rig is stopped before the next starts.
"""
import json
import os
import re
import secrets
import shutil
import signal
import sqlite3
import subprocess
import time
from pathlib import Path

import pytest

N80 = Path(__file__).resolve().parents[2] / ".venv" / "bin" / "n80"
INDEX = "harrier06_v1.db"


def wait_for(check, timeout, what, every=0.1):
    end = time.monotonic() + timeout
    while True:
        value = check()
        if value:
            return value
        assert time.monotonic() < end, f"timed out after {timeout}s waiting for {what}"
        time.sleep(every)


def git(folder, *args):
    subprocess.run(
        ["git", "-c", "user.name=oracle", "-c", "user.email=oracle@example.invalid", *args],
        cwd=folder, check=True, capture_output=True, env=clean_env())


def clean_env():
    return {k: v for k, v in os.environ.items() if not k.startswith(("N80_", "GIT_"))}


class Rig:
    def __init__(self, name, idle=120):
        self.root = Path(f"/tmp/n80o_{name}_{secrets.token_hex(3)}")
        self.root.mkdir()
        self.state = self.root / "s"
        self.config = self.root / "c.toml"
        self.idle = idle
        self.repos = {}

    # corpus

    def repo(self, name, folder=None, **options):
        folder = self.root / (folder or name)
        folder.mkdir(exist_ok=True)
        git(folder, "init", "-q")
        self.repos[name] = (folder, options)
        self.write_config()
        return folder

    def write_config(self):
        lines = []
        for name, (folder, options) in self.repos.items():
            lines += [f"[repos.{name}]", f"path = {json.dumps(str(folder))}"]
            lines += [f"{k} = {json.dumps(v)}" for k, v in options.items()]
        self.config.write_text("\n".join(lines) + "\n")

    # the command

    def env(self, **more):
        return clean_env() | {"N80_STATE": str(self.state), "N80_CONFIG": str(self.config),
                              "N80_IDLE_SECONDS": str(self.idle)} | more

    def start(self, *args, cwd="/", **env):
        return subprocess.Popen([str(N80), *map(str, args)], cwd=cwd, env=self.env(**env), text=True,
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def run(self, *args, cwd="/", timeout=60, **env):
        p = self.start(*args, cwd=cwd, **env)
        try:
            out, err = p.communicate(timeout=timeout)
        finally:
            p.kill()
        return subprocess.CompletedProcess(args, p.returncode, out, err)

    def ok(self, *args, **kw):
        p = self.run(*args, **kw)
        assert p.returncode == 0, f"n80 {args} exited {p.returncode}\n{p.stdout}\n{p.stderr}"
        return p.stdout

    def search(self, query, *args, **kw):
        return json.loads(self.ok("search", query, "--json", *args, **kw))

    def status(self, **kw):
        answer = json.loads(self.ok("status", "--json", **kw))
        return answer, {r["repo"]: r for r in answer["repos"]}

    def refused(self, *args, **kw):
        """The request was wrong: exit 2, nothing on stdout, a reason on stderr, no traceback."""
        p = self.run(*args, **kw)
        assert p.returncode == 2, f"n80 {args} exited {p.returncode}, not 2\n{p.stdout}\n{p.stderr}"
        assert p.stdout == "" and p.stderr.strip(), (p.stdout, p.stderr)
        assert "Traceback" not in p.stderr, p.stderr
        return p.stderr

    def fresh(self, repo, check, what, timeout=15):
        """The freshness contract. `check` gets {path: hit}. It must hold in the first answer
        that carries no note, and an answer without a note must arrive."""
        end = time.monotonic() + timeout
        while True:
            answer = self.search("anything at all", "--in", repo, "-k", "200")
            hits = {h["path"]: h for h in answer["hits"]}
            if not answer["notes"]:
                assert check(hits), f"no note, yet the answer is not the disk ({what}): " + repr(
                    {p: h["text"][:60] for p, h in hits.items()})
                return hits
            assert time.monotonic() < end, f"{what}: still noted after {timeout}s: {answer['notes']}"
            time.sleep(0.3)

    # what is really there

    @property
    def index(self):
        return self.state / INDEX

    def rows(self):
        """(files, entries) in one snapshot, read beside the daemon without writing."""
        if not self.index.exists():
            return [], []
        db = sqlite3.connect(f"file:{self.index}?mode=ro", uri=True, timeout=20, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("BEGIN")
            tables = {r["name"] for r in db.execute("SELECT name FROM sqlite_master")}
            if not {"files", "entries"} <= tables:
                return [], []  # a daemon is creating it
            return ([dict(r) for r in db.execute("SELECT repo, path FROM files")],
                    [dict(r) for r in db.execute(
                        "SELECT repo, path, n, key, line, title, text FROM entries ORDER BY repo, path, n")])
        finally:
            db.close()

    def entries(self, repo=None):
        return [e for e in self.rows()[1] if repo in (None, e["repo"])]

    def family(self):
        """{pid: parent} of daemons whose environment names this state folder, and no others."""
        listing = subprocess.run(["ps", "axeww", "-o", "pid=,ppid=,command="], capture_output=True, check=True)
        mine = re.compile(rf"N80_STATE={re.escape(str(self.state))}(\s|$)")
        return {int(line.split()[0]): int(line.split()[1])
                for line in listing.stdout.decode(errors="replace").splitlines()
                if "-m n80.daemon" in line and mine.search(line)}

    def daemons(self):
        """A child of a daemon is its own fork on the way to running git, not a second daemon."""
        family = self.family()
        return [pid for pid, parent in family.items() if parent not in family]

    def kill(self, sig=signal.SIGKILL):
        pids = self.daemons()
        for pid in pids:
            os.kill(pid, sig)
        wait_for(lambda: not self.daemons(), 15, "my daemon to die")
        return pids

    def close(self):
        self.kill()
        shutil.rmtree(self.root)


@pytest.fixture(scope="module")
def rigs():
    """rigs(name) stops the module's previous daemon, then hands out a new rig."""
    made = []

    def make(name, **kw):
        for old in made:
            old.kill()
        made.append(Rig(name, **kw))
        return made[-1]

    yield make
    for rig in made:
        rig.close()
