"""Faults once found in how files are brought up to date. Each test states what must hold."""

import hashlib
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from n80 import cli, daemon, entries, machine, profile
from n80.config import Config, Repo
from n80.index import Index

ROOT = Path(__file__).parent.parent.parent
LONG = "".join(f"line {i} of the log\n" for i in range(3000))


def embed(texts):
    return [[b / 255 for b in hashlib.sha256(t.strip().encode()).digest()] * (profile.VECTOR_SIZE // 32) for t in texts]


class Embedder:
    model = SimpleNamespace(device="fake")

    def load(self):
        return self.model

    def embed(self, texts):
        return embed([t.removeprefix(profile.SEARCH_PREFIX).removeprefix(profile.CODE_PREFIX) for t in texts])


def make_repo(root, name="notes", extensions=(".md",), code=(".rs",)):
    subprocess.run(["git", "init", "-q", root], check=True)
    return Repo(name, root, list(extensions), [], list(code))


@pytest.fixture
def repo(tmp_path):
    return make_repo(tmp_path / "notes")


@pytest.fixture
def index(tmp_path):
    return Index(tmp_path, embed)


@pytest.fixture
def worker(repo, index):
    return daemon.Worker(Config({"notes": repo}), Embedder(), index)


def ask(query, **changes):
    return {"command": "search", "kind": "text", "query": query, "repos": ["notes"], "cwd": "/", "limit": 10, "under": "", "extension": ""} | changes


def paths(answer):
    return sorted(h["path"] for h in answer["hits"])


# The index and the worker

def test_a_file_that_keeps_changing_does_not_keep_n80d_busy_for_ever(repo, index, worker):
    log = repo.root / "live.md"
    log.write_text("start\n")
    real, embeds = index.embed, []

    def embed_while_the_file_grows(texts):
        embeds.append(1)
        with log.open("a") as f:
            f.write("one more line\n")
        return real(texts)
    index.embed = embed_while_the_file_grows
    worker.sync({"repos": ["notes"], "cwd": "/"})
    clock = 0.0
    for _ in range(200):
        if (wait := worker.work(clock)) is None:
            return
        clock += wait
    pytest.fail(f"nobody has asked anything, yet {len(embeds)} embeds later n80d is still not idle")


def test_a_file_ignored_while_it_is_being_indexed_is_not_found(repo, worker, monkeypatch):
    monkeypatch.setattr(daemon, "REFRESH_SECONDS", 0.0)
    (repo.root / "other.md").write_text(LONG)  # Keeps the background busy once long.md has left.
    time.sleep(0.01)
    (repo.root / "long.md").write_text(LONG)
    worker.answer(ask("x"))
    assert list(worker.catchups["notes"].partial) == ["long.md"]
    (repo.root / ".gitignore").write_text("long.md\n")
    assert "long.md" not in paths(worker.answer(ask("x")))
    worker.work(0.0)
    assert "long.md" not in paths(worker.answer(ask("x")))


def test_a_file_ignored_while_it_is_being_indexed_leaves_nothing_after_a_crash(repo, worker, monkeypatch, tmp_path):
    with monkeypatch.context() as m:
        m.setattr(daemon, "REFRESH_SECONDS", 0.0)
        (repo.root / "other.md").write_text(LONG)  # Keeps the background busy once long.md has left.
        time.sleep(0.01)
        (repo.root / "long.md").write_text(LONG)
        worker.answer(ask("x"))
        (repo.root / ".gitignore").write_text("long.md\n")
        worker.answer(ask("x"))
        worker.work(0.0)  # One more batch, then n80d is killed.
    worker.index.db.close()
    index = Index(tmp_path, embed)  # From the disk, as the next n80d would.
    restarted = daemon.Worker(worker.settings, Embedder(), index)
    for _ in range(3):
        answer = restarted.answer(ask("x"))
    assert (paths(answer), answer["notes"], index.pending(repo)) == (["other.md"], [], ([], []))


@pytest.mark.parametrize("kind, finds", [("text", ["note.md"]), ("code", [])])
def test_a_c80_that_times_out_does_not_cost_every_later_search_the_same_wait(repo, worker, monkeypatch, tmp_path, kind, finds):
    (repo.root / "note.md").write_text("hello")
    (repo.root / "a.rs").write_text("/// D.\npub fn a() {}\n")
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin/c80").write_text("#!/bin/sh\n[ \"$1\" = --version ] && echo 0.10.0 && exit\nexec sleep 8\n")
    (tmp_path / "bin/c80").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}/bin:/usr/bin:/bin")
    monkeypatch.setattr(entries, "C80_SECONDS", 1)
    took = []
    for _ in range(4):  # Nothing on disk changes between these.
        began = time.monotonic()
        answer = worker.answer(ask("hello", kind=kind))
        took.append(round(time.monotonic() - began, 1))
        assert paths(answer) == finds
        assert kind == "text" or "notes" in answer["notes"][0], "a search for code has to say what is missing"
        if len(took) == 2:  # The background has its own try at the file. The last two searches come after it.
            while worker.work(0.0) == 0:
                pass
    assert max(took[1:]) < 0.9, took


# --under and --ext

def test_under_in_another_case_is_found_or_refused_but_never_empty(repo, worker):
    (repo.root / "docs").mkdir()
    (repo.root / "docs/a.md").write_text("hello")
    if not (repo.root / "Docs").is_dir():
        pytest.skip("this disk tells Docs from docs")
    answer = worker.answer(ask("hello", under="Docs"))
    assert "error" in answer or paths(answer) == ["docs/a.md"], answer


def two_repos(tmp_path, index):
    repos = {n: make_repo(tmp_path / n, n) for n in ("one", "two")}
    for r in repos.values():
        (r.root / "docs").mkdir()
        (r.root / "docs/a.md").write_text(f"hello {r.name}")
    return repos, daemon.Worker(Config(repos), Embedder(), index)


def test_an_absolute_under_does_not_match_the_same_folder_of_another_repo(tmp_path, index):
    repos, worker = two_repos(tmp_path, index)
    answer = worker.answer(ask("hello", repos=["one", "two"], under=str(repos["one"].root / "docs")))
    assert "error" in answer or [h["file"] for h in answer["hits"]] == ["one/docs/a.md"], [h["file"] for h in answer["hits"]]


def test_a_symlinked_under_in_one_repo_does_not_hide_the_real_folder_in_the_next(tmp_path, index):
    repos, worker = two_repos(tmp_path, index)
    (repos["one"].root / "docs").rename(repos["one"].root / "documentation")
    (repos["one"].root / "docs").symlink_to("documentation")
    answer = worker.answer(ask("hello", repos=["one", "two"], under="docs"))
    assert "error" in answer or "two/docs/a.md" in [h["file"] for h in answer["hits"]], [h["file"] for h in answer["hits"]]


def test_an_extension_configured_in_capitals_can_be_asked_for(tmp_path, index):
    r = make_repo(tmp_path / "caps", extensions=(".MD",))
    (r.root / "A.MD").write_text("hello")
    worker = daemon.Worker(Config({"notes": r}), Embedder(), index)
    assert paths(worker.answer(ask("hello"))) == ["A.MD"]
    answer = worker.answer(ask("hello", extension=".MD"))
    assert "error" not in answer and paths(answer) == ["A.MD"], answer


# The client and the three exits

@pytest.fixture
def state(monkeypatch):
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        monkeypatch.setenv("N80_STATE", tmp)
        monkeypatch.setattr(cli, "START_SECONDS", 10)
        yield Path(tmp)


# n80d's real main(), with a worker that needs no model and no index. An "edit" file means: the config is saved again while an edit of it is being loaded.
STUB = """
import os, sqlite3, sys, time
from pathlib import Path
from types import SimpleNamespace
from n80 import config, daemon
class OneSecond:
    def __init__(self, repo, due): self.repo, self.name, self.due, self.failed, self.steps = repo, repo.name, due, {}, 0
    def retry_failed(self): self.due = True
    def busy(self): return self.due
    def stop(self): self.due = False
    def step(self, kind=''):
        time.sleep(0.05)
        self.steps += 1
        if self.steps == 20:
            self.due = False
            with open(os.environ['N80_STATE'] + '/indexed', 'a') as f: f.write(self.name + '\\n')
        return True
class Stub(daemon.Worker):
    def configure(self, settings):
        edit = Path(os.environ['N80_STATE'] + '/edit')
        if edit.exists():
            edit.unlink()
            later = config.config_path().stat().st_mtime + 5
            os.utime(config.config_path(), (later, later))
        super().configure(settings)  # Decides which repos keep what they had. Only new ones need a stand-in.
        for name, catchup in self.known.items():
            if not isinstance(catchup, OneSecond): self.known[name] = OneSecond(catchup.repo, catchup.due)
        self.catchups = {name: self.known[name] for name in settings.repos}
        with open(os.environ['N80_STATE'] + '/loads', 'a') as f: f.write('x')
    def status(self, ask): return {'pid': os.getpid()}
daemon.start = lambda settings, state: Stub(settings, SimpleNamespace(load=lambda: None), SimpleNamespace(db=sqlite3.connect(':memory:')))
sys.exit(daemon.main())
"""


@pytest.fixture
def real_main(state, monkeypatch, tmp_path):
    settings = tmp_path / "config.toml"
    settings.write_text(f'[repos.one]\npath = "{tmp_path}"\n[repos.two]\npath = "{tmp_path}"\n')
    monkeypatch.setenv("N80_CONFIG", str(settings))
    monkeypatch.setenv("N80_IDLE_SECONDS", "2")
    started = []

    def launch(command, log):
        with open(state / "log", "ab") as out:
            started.append(subprocess.Popen([sys.executable, "-c", STUB], cwd=ROOT, stderr=out))
    monkeypatch.setattr(machine, "launch", launch)
    yield settings
    for p in started:
        p.wait(20)


def test_two_config_edits_are_not_two_deaths(state, real_main):
    first = cli.request({"command": "status"})["pid"]
    os.utime(real_main, (1, 1))
    (state / "edit").touch()  # Saved once more, while the first edit is being loaded.
    assert cli.request({"command": "status"})["pid"] == first
    assert not (state / "edit").exists(), "the first edit was never loaded"
    assert cli.request({"command": "status"})["pid"] == first
    assert (state / "loads").read_text() == "xxx", "the start and both edits"


def test_a_sync_that_was_reported_queued_survives_a_config_edit(state, real_main):
    assert cli.request({"command": "sync", "repos": ["one"], "cwd": "/"}) == {"queued": ["one"]}
    assert not (state / "indexed").exists()  # Still at it.
    os.utime(real_main, (1, 1))
    assert cli.request({"command": "sync", "repos": ["two"], "cwd": "/"}) == {"queued": ["two"]}
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline and len((state / "indexed").read_text().split() if (state / "indexed").exists() else []) < 2:
        time.sleep(0.1)
    assert sorted((state / "indexed").read_text().split()) == ["one", "two"]


def test_a_caller_that_waited_past_the_start_limit_still_gets_the_next_n80d(state, monkeypatch):
    """START_SECONDS is for a n80d that does not come up. Time spent queued in a busy one, which then left, is not that."""
    monkeypatch.setattr(cli, "START_SECONDS", 1)

    def serve(handle):
        (state / "n80d.sock").unlink(missing_ok=True)
        listener = socket.socket(socket.AF_UNIX)
        listener.bind(str(state / "n80d.sock"))
        listener.listen(8)

        def once():
            connection, _ = listener.accept()
            with connection:
                connection.makefile("rb").readline()
                handle(connection)
            listener.close()
        threading.Thread(target=once, daemon=True).start()

    def leaves(connection):
        time.sleep(1.5)
        (state / "n80d.sock").unlink()
    serve(leaves)
    monkeypatch.setattr(machine, "launch", lambda *a: serve(lambda c: c.sendall(json.dumps({"ok": 1}).encode() + b"\n")))
    assert cli.request({"command": "status"}) == {"ok": 1}


def test_a_caller_whose_folder_was_removed_gets_a_contract_exit_code(state, tmp_path):
    gone = tmp_path / "gone"
    gone.mkdir()
    code = f"import os, sys; os.rmdir(os.getcwd()); sys.path.insert(0, {str(ROOT)!r}); from n80 import cli, machine; machine.launch = lambda *a: (_ for _ in ()).throw(PermissionError('no n80d here')); sys.argv = ['n80', 'search', 'x', '--in', 'notes']; sys.exit(cli.main())"
    run = subprocess.run([sys.executable, "-c", code], cwd=gone, capture_output=True, text=True)
    assert run.returncode in (0, 2, 75), run.stderr
