import json
import os
import queue
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

from n80 import config, daemon, entries, machine
from n80.config import Config, Repo
from rig import LONG, Embedder, ask as asked, embed, make_index, make_repo, paths, write


def test_over_the_memory_limit_n80d_dies_alone():
    code = ("from types import SimpleNamespace; from n80 import daemon, machine; machine.FOOTPRINT_LIMIT = 1; "
            "w = daemon.Embedder(); w.model = SimpleNamespace(embed=lambda t: [[0.0]]); w.embed(['x']); print('survived')")
    run = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert (run.returncode, run.stdout) == (70, "")
    assert "over the limit" in run.stderr


@pytest.fixture
def served():
    """The accept loop with nobody draining the queue, as when the worker is stuck in a long batch."""
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        listener = socket.socket(socket.AF_UNIX)
        listener.bind(f"{tmp}/s")
        listener.listen(64)
        waiting = queue.PriorityQueue(2)
        threading.Thread(target=daemon.accept, args=(listener, waiting), daemon=True).start()

        def ask(line: bytes) -> socket.socket:
            s = socket.socket(socket.AF_UNIX)
            s.settimeout(5)
            s.connect(f"{tmp}/s")
            s.sendall(line + b"\n")
            return s

        yield ask, waiting
        listener.close()


def test_a_full_queue_answers_busy_at_once_and_searches_go_ahead_of_syncs(served):
    ask, waiting = served
    held = [ask(b'{"command": "sync"}')]
    while waiting.qsize() < 1:
        pass
    held.append(ask(b'{"command": "search"}'))
    while waiting.qsize() < 2:
        pass
    assert json.loads(ask(b'{"command": "search"}').recv(1000)) == {"error": "busy", "unavailable": True}
    assert [waiting.get()[3]["command"] for _ in range(2)] == ["search", "sync"]


@pytest.mark.parametrize("line", [b"not json", b"[]", b"{}"])
def test_a_bad_request_gets_an_error_and_the_next_caller_is_still_served(served, line):
    ask, waiting = served
    assert "bad request" in json.loads(ask(line).recv(1000))["error"]
    kept = ask(b'{"command": "status"}')
    assert waiting.get(timeout=5)[3]["command"] == "status"
    kept.close()


def test_repo_names(tmp_path):
    outer, inner = Repo("outer", tmp_path, [], [], []), Repo("inner", tmp_path / "in", [], [], [])
    worker = daemon.Worker(Config({"outer": outer, "inner": inner}), None, None)
    assert worker.repos([], str(tmp_path / "in/deep")) == [inner]
    assert worker.repos(["outer"], "/") == [outer]
    with pytest.raises(daemon.Refused, match="unknown repo nope. Valid: inner, outer"):
        worker.repos(["outer", "nope"], "/")
    with pytest.raises(daemon.Refused, match="name one with --in"):
        worker.repos([], "/")


def test_the_example_config_loads(monkeypatch):
    monkeypatch.setenv("N80_CONFIG", str(Path(__file__).parent.parent / "config.example.toml"))
    repos = config.load().repos
    assert repos["my-service"].code == [".rs"]
    assert repos["notes"].root == Path(os.path.expanduser("~/notes"))


@pytest.mark.parametrize("name, failures, finishes", [("a blip", 1, True), ("gone for good", 99, False)])
def test_background_indexing_retries_then_gives_up_so_n80d_can_go_idle(tmp_path, name, failures, finishes):
    left = [failures]

    def flaky(texts):
        if left[0]:
            left[0] -= 1
            raise ConnectionError("refused")
        return embed(texts)
    repo = make_repo(tmp_path / "notes")
    write(repo, "one.md", "hello")
    index = make_index(tmp_path, embed=flaky)
    worker = daemon.Worker(Config({"notes": repo}), Embedder(), index)
    worker.sync({"repos": [], "cwd": "/"})
    clock, waits = 0.0, []
    while (wait := worker.work(clock)) is not None:
        waits.append(wait)
        clock += wait
        assert len(waits) < 100, name
    assert index.counts("notes") == ((1, 1) if finishes else (0, 0)), name
    assert sum(w > 0 for w in waits) == (1 if finishes else daemon.RETRIES), name
    assert bool(worker.faults) != finishes, name


def test_a_waiting_search_is_answered_after_at_most_one_batch(monkeypatch):
    waiting, did, replies = queue.PriorityQueue(), [], []

    class Busy:
        def work(self, now):
            did.append("batch")
            if len(did) == 3:
                waiting.put((0, 0, "caller", {"command": "search"}))
            return 0.0 if len(did) < 9 else None

        def answer(self, ask):
            did.append(ask["command"])
            return {}

    monkeypatch.setenv("N80_IDLE_SECONDS", "0")
    monkeypatch.setattr(daemon, "reply", lambda connection, body: replies.append(connection))
    daemon.serve(Busy(), waiting, daemon.config_version())
    assert did[:5] == ["batch"] * 3 + ["search", "batch"]
    assert replies == ["caller"]


def test_a_n80d_that_cannot_start_tells_its_caller_why_and_quickly(monkeypatch, tmp_path):
    with tempfile.TemporaryDirectory(dir="/tmp") as state:
        monkeypatch.setenv("N80_STATE", state)
        monkeypatch.setenv("N80_CONFIG", str(tmp_path / "missing.toml"))
        began = time.monotonic()
        run = subprocess.run([Path(sys.executable).parent / "n80", "status"], capture_output=True, text=True)
        assert run.returncode == 75
        assert "missing.toml" in run.stderr and "use rg" in run.stderr
        assert time.monotonic() - began < 10


class Answers:
    """serve() with a list of requests instead of sockets."""

    def __init__(self, monkeypatch):
        self.waiting, self.replies = queue.PriorityQueue(), []
        monkeypatch.setenv("N80_IDLE_SECONDS", "0")
        monkeypatch.setattr(daemon, "reply", lambda connection, body: self.replies.append(body))

    def serve(self, worker, loaded, *asks):
        for n, request in enumerate(asks):
            self.waiting.put((0, n, None, request))
        daemon.serve(worker, self.waiting, loaded)
        return self.replies


def test_each_caller_is_answered_from_their_own_config_and_a_broken_one_recovers(monkeypatch, tmp_path):
    repos = {n: make_repo(tmp_path / n, n) for n in ("one", "two")}
    for r in repos.values():
        write(r, "a.md", f"hello {r.name}")
        (tmp_path / f"{r.name}.toml").write_text(f'[repos.{r.name}]\npath = "{r.root}"\nextensions = [".md"]\n')
    (tmp_path / "broken.toml").write_text("[repos")
    monkeypatch.setenv("N80_CONFIG", str(tmp_path / "one.toml"))
    worker, loaded = daemon.Worker(config.load(), Embedder(), make_index(tmp_path)), daemon.config_version()
    one, two, broken = (asked("hello", config=str(tmp_path / f"{n}.toml"), repos=[n]) for n in ("one", "two", "broken"))
    replies = Answers(monkeypatch).serve(worker, loaded, one, two, broken, two, one)
    assert [paths(replies[n]) for n in (0, 1, 3, 4)] == [["a.md"]] * 4
    assert replies[2]["unavailable"] and "new config cannot be used" in replies[2]["error"]


def test_callers_who_take_turns_with_two_configs_lose_no_work(monkeypatch, tmp_path):
    seen, repos = [], {n: make_repo(tmp_path / n, n) for n in ("one", "two")}
    write(repos["one"], "long.md", LONG)
    write(repos["two"], "a.md", "hello")
    index = make_index(tmp_path, lambda texts: seen.extend(texts) or embed(texts))
    monkeypatch.setattr(daemon, "REFRESH_SECONDS", 0.0)
    worker = daemon.Worker(Config({"one": repos["one"]}), Embedder(), index)
    for _ in range(3):
        worker.configure(Config({"one": repos["one"]}))
        worker.answer(asked("x", repos=["one"]))
        worker.configure(Config({"two": repos["two"]}))
        worker.answer(asked("x", repos=["two"]))
    worker.configure(Config({"one": repos["one"]}))
    while worker.work(0.0) is not None:
        pass
    assert index.counts("one")[0] == 1
    assert len(seen) == len(set(seen)), "some of it was embedded twice"


def test_what_was_queued_survives_an_edit_to_that_repo(tmp_path):
    repo = make_repo(tmp_path / "notes")
    write(repo, "a.md", "hello")
    index = make_index(tmp_path)
    worker = daemon.Worker(Config({"notes": repo}), Embedder(), index)
    worker.sync({"repos": ["notes"], "cwd": "/"})
    worker.configure(Config({"notes": repo._replace(exclude=["archive/**"])}))
    while worker.work(0.0) is not None:
        pass
    assert index.counts("notes") == (1, 1)


@pytest.mark.parametrize("under, code", [("archive", False), ("checkout", False), ("docs", True)])
def test_a_folder_with_nothing_indexed_is_refused_not_empty(tmp_path, under, code):
    repo = make_repo(tmp_path / "notes", exclude=["archive/**"], code=[".rs"])
    for folder in ("archive", "docs"):
        write(repo, f"{folder}/a.md", "hello")
    make_repo(repo.root / "checkout")
    write(repo, "checkout/a.md", "hello")
    worker = daemon.Worker(Config({"notes": repo}), Embedder(), make_index(tmp_path))
    answer = worker.answer(asked("hello", under=under, kind="code" if code else "text"))
    assert "is indexed under" in answer["error"] and "unavailable" not in answer
    assert paths(worker.answer(asked("hello", under="docs"))) == ["docs/a.md"]


def test_status_counts_what_is_gone_and_blames_only_files_as_they_are_now(monkeypatch, tmp_path):
    from n80 import index as index_module
    monkeypatch.setattr(index_module, "MAX_BYTES", 10)
    repo = make_repo(tmp_path / "notes")
    for name in ("a.md", "b.md"):
        write(repo, name, "hello")
    write(repo, "big.md", "far too large")
    worker = daemon.Worker(Config({"notes": repo}), Embedder(), make_index(tmp_path))

    def row():
        [found] = worker.answer({"command": "status"})["repos"]
        return found["files"], found["pending"], "big.md: larger than" in found["fault"]
    worker.answer(asked("x"))
    assert row() == (2, 0, True)
    (repo.root / "b.md").unlink()
    assert row() == (2, 1, True)
    write(repo, "big.md", "small")
    assert row() == (2, 2, False)


@pytest.mark.parametrize("change, reason", [
    ({"query": " "}, "query is empty"), ({"limit": 0}, "-k must be"), ({"repos": ["", ""]}, "unknown repo"),
    ({"repos": ["code"]}, "only code"), ({"kind": "code"}, "no code is indexed for notes"),
    ({"repos": ["notes", "code2"], "under": "docs", "extension": "txt"}, "no .txt files"), ({"repos": [], "cwd": ""}, "a deleted folder")])
def test_a_wrong_request_is_refused_with_the_reason(tmp_path, change, reason):
    repos = {"notes": make_repo(tmp_path / "notes"), "code": make_repo(tmp_path / "code", "code", extensions=(), code=(".rs",)),
             "code2": make_repo(tmp_path / "code2", "code2", extensions=(".txt",))}
    write(repos["notes"], "docs/a.md", "hello")
    worker = daemon.Worker(Config(repos), Embedder(), make_index(tmp_path))
    answer = worker.answer(asked("hello") | change)
    assert reason in answer["error"] and "unavailable" not in answer


def test_sync_of_a_repo_that_is_not_here_says_so(tmp_path):
    worker = daemon.Worker(Config({"notes": Repo("notes", tmp_path / "nowhere", [".md"], [], [])}), Embedder(), make_index(tmp_path))
    assert "does not exist on this machine" in worker.answer({"command": "sync", "repos": ["notes"], "cwd": "/"})["error"]
    assert worker.answer({"command": "sync", "repos": [], "cwd": "/"}) == {"queued": []}


def test_an_empty_variable_is_an_unset_one(monkeypatch, tmp_path):
    from n80 import cli
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("N80_STATE", "")
    monkeypatch.setenv("N80_CONFIG", "")
    monkeypatch.setattr(sys, "argv", ["n80", "status"])
    seen = []
    monkeypatch.setattr(cli, "request", lambda request: seen.append((request["config"], "N80_STATE" in os.environ)) or {"error": "stop here"})
    assert cli.main() == 2
    assert seen == [(os.path.expanduser("~/.config/n80/config.toml"), False)]


def test_show_does_not_print_from_a_repo_that_left_the_config(tmp_path):
    repo = make_repo(tmp_path / "notes")
    write(repo, "a.md", "hello")
    worker = daemon.Worker(Config({"notes": repo}), Embedder(), make_index(tmp_path))
    [hit] = worker.answer(asked("hello"))["hits"]
    assert worker.answer({"command": "show", "key": hit["key"]})["hit"]["text"] == "hello"
    worker.configure(Config({}))
    assert "no entry" in worker.answer({"command": "show", "key": hit["key"]})["error"]


def test_on_linux_n80d_is_started_with_the_callers_settings(monkeypatch, tmp_path):
    """systemd starts it with an environment of its own. What is not handed over is lost, and n80d would read other files."""
    (tmp_path / "systemd-run").write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > {tmp_path}/given\n')
    (tmp_path / "systemd-run").chmod(0o755)
    given = {"N80_CONFIG": "/a/config.toml", "N80_STATE": "/a/state", "N80_IDLE_SECONDS": "7", "CUDA_VISIBLE_DEVICES": "1",
             "HF_HOME": "/a/models", "https_proxy": "http://proxy", "PATH": f"{tmp_path}:/usr/bin:/bin"}
    for name, value in given.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("HF_TOKEN", "secret")
    monkeypatch.setattr(machine, "MAC", False)
    machine.launch(["python", "-m", "n80.daemon"], tmp_path / "log")
    lines = (tmp_path / "given").read_text().splitlines()
    assert {f"--setenv={k}={v}" for k, v in given.items()} <= set(lines)
    assert lines[-3:] == ["python", "-m", "n80.daemon"]
    assert "secret" not in "".join(lines), "every user of the machine can read a command line"
    assert (tmp_path / "log").stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("mode, refused", [(0o700, False), (0o755, False), (0o775, True), (0o777, True)])
def test_a_state_folder_others_can_write_to_is_refused(tmp_path, monkeypatch, mode, refused):
    """They could put their own socket or log there."""
    (tmp_path / "state").mkdir()
    (tmp_path / "state").chmod(mode)
    monkeypatch.setenv("N80_STATE", str(tmp_path / "state"))
    if refused:
        with pytest.raises(PermissionError, match="chmod 700"):
            config.state_dir()
    else:
        assert config.state_dir() == tmp_path / "state"


def test_a_state_folder_of_somebody_else_is_refused(monkeypatch):
    monkeypatch.setenv("N80_STATE", "/usr")
    with pytest.raises(PermissionError, match="/usr"):
        config.state_dir()


@pytest.fixture
def tested_code(tmp_path, monkeypatch):
    """a.rs holds two real functions and one test, b_test.rs one test. The real ones match "seal" less well."""
    repo = make_repo(tmp_path / "notes", code=[".rs"])
    write(repo, "a.rs", "fn real()\nfn other()\ntest seal")
    write(repo, "b_test.rs", "test seal")
    monkeypatch.setattr(entries, "check_c80", lambda: None)
    monkeypatch.setattr(entries, "marks_tests", lambda: True)
    monkeypatch.setattr(entries, "code_entries", lambda root, names: {
        n: [entries.Entry("code", i, line, line, "", line.startswith("test")) for i, line in enumerate((root / n).read_text().splitlines(), 1)] for n in names})
    return daemon.Worker(Config({"notes": repo}), Embedder(), make_index(tmp_path))


@pytest.mark.parametrize("tests, expected", [
    ("no", ["fn other()", "fn real()"]), ("only", ["test seal", "test seal"]), (None, ["fn other()", "fn real()", "test seal", "test seal"])])
def test_code_is_filtered_by_whether_it_is_a_test(tested_code, tests, expected):
    hits = tested_code.answer(asked("test seal", kind="code", tests=tests))["hits"]
    assert sorted(h["title"] for h in hits) == expected
    assert all(h["test"] == h["title"].startswith("test") for h in hits)


def test_tests_left_out_do_not_use_up_the_limit(tested_code):
    [best] = tested_code.answer(asked("test seal", kind="code", limit=1))["hits"]
    [real] = tested_code.answer(asked("test seal", kind="code", limit=1, tests="no"))["hits"]
    assert best["test"] and not real["test"]


def test_a_restart_still_knows_the_tests(tested_code, tmp_path):
    tested_code.answer(asked("test seal", kind="code"))
    again = daemon.Worker(tested_code.settings, Embedder(), make_index(tmp_path))
    assert [h["title"] for h in again.answer(asked("test seal", kind="code", tests="only"))["hits"]] == ["test seal"] * 2


def test_a_c80_that_does_not_mark_tests_is_an_error_only_for_the_filters(tested_code, monkeypatch):
    monkeypatch.setattr(entries, "marks_tests", lambda: False)
    assert len(tested_code.answer(asked("test seal", kind="code"))["hits"]) == 4
    for tests in ("no", "only"):
        assert "need a c80 newer than 0.10.0" in tested_code.answer(asked("test seal", kind="code", tests=tests))["error"]


def test_the_config_names_a_c80(tmp_path, monkeypatch):
    (tmp_path / "config.toml").write_text('c80 = "~/built/c80"\n[repos.notes]\npath = "/a"\n')
    monkeypatch.setenv("N80_CONFIG", str(tmp_path / "config.toml"))
    assert config.load().c80 == os.path.expanduser("~/built/c80")


@pytest.fixture
def every_kind(tmp_path, monkeypatch):
    """Two files, each with one symbol of every kind, half of them tests."""
    repo = make_repo(tmp_path / "notes", code=[".rs"])
    write(repo, "a.rs", "function\nmethod\nstruct\nenum\nfield\nconstant")
    write(repo, "tests.rs", "function\nmethod\nstruct\nenum\nfield\nconstant")
    monkeypatch.setattr(entries, "check_c80", lambda: None)
    monkeypatch.setattr(entries, "marks_tests", lambda: True)
    monkeypatch.setattr(entries, "code_entries", lambda root, names: {
        n: [entries.Entry("code", i, w, w, "", n == "tests.rs", w) for i, w in enumerate((root / n).read_text().splitlines(), 1)] for n in names})
    return daemon.Worker(Config({"notes": repo}), Embedder(), make_index(tmp_path))


@pytest.mark.parametrize("asked_for, expected", [
    ("fn", {"function", "method"}), ("function", {"function", "method"}), ("method", {"method"}), ("struct", {"struct"}),
    ("struct,enum", {"struct", "enum"}), (" Struct , ENUM ", {"struct", "enum"}), ("const,prop", {"constant", "field"}), ("trait", set()),
    ("", {"function", "method", "struct", "enum", "field", "constant"})])
def test_code_is_filtered_by_kind(every_kind, asked_for, expected):
    hits = every_kind.answer(asked("struct", kind="code", symbols=asked_for))["hits"]
    assert sorted(h["title"] for h in hits) == sorted([*expected] * 2)
    assert all(h["symbol"] == h["title"] for h in hits)


def test_kind_and_tests_narrow_together_before_the_limit(every_kind):
    [hit] = every_kind.answer(asked("struct", kind="code", symbols="enum", tests="no", limit=1))["hits"]
    assert (hit["symbol"], hit["path"], hit["test"]) == ("enum", "a.rs", False)


@pytest.mark.parametrize("wrong", ["variant", "struct,", ",", "struct,nope"])
def test_an_unknown_kind_is_refused_with_the_valid_ones(every_kind, wrong):
    error = every_kind.answer(asked("struct", kind="code", symbols=wrong))["error"]
    assert "--kind" in error and "struct" in error and "fn" in error


def test_a_restart_still_knows_the_kinds(every_kind, tmp_path):
    every_kind.answer(asked("struct", kind="code"))
    again = daemon.Worker(every_kind.settings, Embedder(), make_index(tmp_path))
    assert {h["title"] for h in again.answer(asked("struct", kind="code", symbols="fn"))["hits"]} == {"function", "method"}


def test_code_indexed_before_c80_marked_tests_is_read_again_by_the_first_filter(tested_code, tmp_path, monkeypatch):
    """Otherwise --no-tests would go on returning the tests in every file that had not changed since c80 was upgraded."""
    marking = entries.code_entries
    monkeypatch.setattr(entries, "marks_tests", lambda: False)
    monkeypatch.setattr(entries, "code_entries", lambda root, names: {n: [e._replace(test=None) for e in es] for n, es in marking(root, names).items()})
    before = tested_code.answer(asked("test seal", kind="code"))["hits"]
    assert len(before) == 4 and all(h["test"] is None for h in before)

    monkeypatch.setattr(entries, "marks_tests", lambda: True)
    monkeypatch.setattr(entries, "code_entries", marking)
    upgraded = daemon.Worker(tested_code.settings, Embedder(), make_index(tmp_path))
    answer = upgraded.answer(asked("test seal", kind="code", tests="no"))
    assert sorted(h["title"] for h in answer["hits"]) == ["fn other()", "fn real()"] and answer["notes"] == []

    monkeypatch.setattr(entries, "code_entries", lambda *a: pytest.fail("read again though every test is marked"))
    assert len(upgraded.answer(asked("test seal", kind="code", tests="only"))["hits"]) == 2


@pytest.mark.parametrize("restarted", [False, True])
@pytest.mark.parametrize("tests", ["no", "only"])
def test_code_not_yet_read_again_is_left_out_with_a_note(tested_code, tmp_path, monkeypatch, tests, restarted):
    """Nobody knows yet whether it is a test, and a guess would be a silently wrong answer."""
    marking = entries.code_entries
    monkeypatch.setattr(entries, "code_entries", lambda root, names: {n: [e._replace(test=None) for e in es] for n, es in marking(root, names).items()})
    tested_code.answer(asked("test seal", kind="code"))
    monkeypatch.setattr(entries, "code_entries", marking)
    worker = daemon.Worker(tested_code.settings, Embedder(), make_index(tmp_path)) if restarted else tested_code
    monkeypatch.setattr(daemon, "REFRESH_SECONDS", 0)  # One file, then no time for the other.
    answer = worker.answer(asked("test seal", kind="code", tests=tests))
    assert answer["notes"] == ["1 changed files in notes not indexed yet"]
    assert len({h["path"] for h in answer["hits"]}) <= 1 and all(h["test"] is (tests == "only") for h in answer["hits"])


def test_a_mended_config_clears_the_old_fault_and_its_wait(tmp_path):
    good = make_repo(tmp_path / "notes")
    write(good, "a.md", "hello")
    worker = daemon.Worker(Config({"notes": good._replace(root=tmp_path / "wrong")}), Embedder(), make_index(tmp_path))
    worker.catchups["notes"].due = True
    worker.work(0.0)
    assert worker.faults and worker.retries
    worker.configure(Config({"notes": good}))
    assert not worker.faults and worker.work(0.0) == 0.0
