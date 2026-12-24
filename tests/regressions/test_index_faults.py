"""Faults once found where the index and the disk disagreed. Each test states what must hold."""

import hashlib
import shutil
import subprocess
import time
from types import SimpleNamespace

import pytest

from n80 import daemon, entries, files, index as index_module, profile
from n80.config import Config, Repo
from n80.index import Catchup, Index

LONG = "".join(f"line {i} of the log\n" for i in range(3000))


def embed(texts):
    return [[b / 255 for b in hashlib.sha256(t.strip().encode()).digest()] * (profile.VECTOR_SIZE // 32) for t in texts]


class Embedder:
    model = SimpleNamespace(device="fake")

    def load(self):
        return self.model

    def embed(self, texts):
        return embed([t.removeprefix(profile.SEARCH_PREFIX) for t in texts])


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "notes"
    subprocess.run(["git", "init", "-q", root], check=True)
    return Repo("notes", root, [".md"], [], [".rs"])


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


def catch_up(index, repo):
    c = Catchup(index, repo)
    c.look()
    while c.step():
        pass


def drain(worker):
    clock = 0.0
    while (wait := worker.work(clock)) is not None:
        clock += wait


def restart(folder, repo):
    """A new n80d on the file that the last one left."""
    index = Index(folder, embed)
    return index, daemon.Worker(Config({"notes": repo}), Embedder(), index)


def test_a_file_deleted_after_a_crash_part_way_through_it_is_not_found(repo, index, tmp_path):
    (repo.root / "long.md").write_text(LONG)
    killed = Catchup(index, repo)
    killed.look()
    killed.step()  # The first batch is done, then n80d is killed.
    assert list(killed.partial) == ["long.md"]
    (repo.root / "long.md").unlink()
    index.db.close()
    _, worker = restart(tmp_path, repo)
    answer = worker.answer(ask("anything"))
    assert (paths(answer), answer["notes"]) == ([], [])


@pytest.mark.parametrize("name", ["before the old version is deleted", "after the new record is written, before its entries"])
def test_a_kill_inside_the_swap_leaves_the_old_version_whole(repo, index, tmp_path, monkeypatch, name):
    old, new = "old words\n" + LONG, "new words here"
    (repo.root / "one.md").write_text(old)
    catch_up(index, repo)
    (repo.root / "one.md").write_text(new)
    left = tmp_path / "left"

    def killed(*a):
        left.mkdir()
        for file in tmp_path.glob("*.db*"):  # With its -wal: what the next n80d would find.
            shutil.copy(file, left)
        raise KeyboardInterrupt
    with monkeypatch.context() as m:
        m.setattr(*((index, "_delete") if "old" in name else (index_module.uuid, "uuid5")), killed)
        with pytest.raises(KeyboardInterrupt):
            catch_up(index, repo)
    want = [c.text for c in entries.split(old)]
    for found in (index, Index(left, embed)):  # The one that lived through it, in case it was only an error, and the next one.
        assert [t for (t,) in found.db.execute("SELECT text FROM entries ORDER BY n")] == want
        assert found.counts("notes") == (1, len(want))
        assert found.pending(repo) == ([], ["one.md"])
    _, worker = restart(left, repo)
    (repo.root / "one.md").unlink()
    answer = worker.answer(ask("old words"))
    assert (paths(answer), answer["notes"]) == ([], [])


def test_without_a_crash_a_file_deleted_while_it_is_being_indexed_is_not_found(repo, worker, monkeypatch):
    monkeypatch.setattr(daemon, "REFRESH_SECONDS", 0.0)
    (repo.root / "other.md").write_text(LONG)  # Keeps the background busy once long.md has left.
    time.sleep(0.01)
    (repo.root / "long.md").write_text(LONG)
    worker.answer(ask("x"))
    assert list(worker.catchups["notes"].partial) == ["long.md"]
    (repo.root / "long.md").unlink()
    assert "long.md" not in paths(worker.answer(ask("x")))
    worker.work(0.0)
    assert "long.md" not in paths(worker.answer(ask("x")))


def test_what_a_search_left_over_while_a_sync_was_running_is_indexed_in_the_background(repo, index, worker, monkeypatch):
    monkeypatch.setattr(daemon, "REFRESH_SECONDS", 0.0)
    (repo.root / "long.md").write_text(LONG)
    worker.answer(ask("x"))
    assert list(worker.catchups["notes"].partial) == ["long.md"]
    for name in ("a.md", "b.md", "c.md"):
        (repo.root / name).write_text(name + LONG)
    assert "not indexed yet" in worker.answer(ask("x"))["notes"][0]
    drain(worker)
    assert index.pending(repo).changed == []


def test_one_unreadable_file_does_not_stop_the_rest_of_the_repo(repo, index, worker):
    (repo.root / "older.md").write_text("the older note")
    (repo.root / "secret.md").write_text("x")
    (repo.root / "secret.md").chmod(0)
    drain_from = worker.sync({"repos": ["notes"], "cwd": "/"})
    assert drain_from == {"queued": ["notes"]}
    drain(worker)
    assert "older.md" in paths(worker.answer(ask("the older note")))


def test_a_c80_failure_does_not_stop_the_markdown(repo, index, worker, monkeypatch, tmp_path):
    (repo.root / "older.md").write_text("the older note")
    time.sleep(0.01)
    (repo.root / "newer.rs").write_text("/// D.\npub fn a() {}\n")
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin/c80").write_text("#!/bin/sh\necho 0.9.0\n")
    (tmp_path / "bin/c80").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}/bin:/usr/bin:/bin")
    # In the background, because a search for text never calls c80.
    worker.sync({"repos": ["notes"], "cwd": "/"})
    drain(worker)
    assert index.pending(repo) == ([], ["newer.rs"])
    assert paths(worker.answer(ask("the older note"))) == ["older.md"]


def test_a_code_file_deleted_during_a_long_background_run_does_not_abort_it(repo, index):
    for name in ("a.rs", "b.rs"):
        (repo.root / name).write_text("/// D.\npub fn a() {}\n")
    time.sleep(0.01)
    (repo.root / "long.md").write_text(LONG)
    background = Catchup(index, repo)
    background.look()
    background.step()
    assert (list(background.partial), "a.rs" in background.todo) == (["long.md"], True)
    (repo.root / "a.rs").unlink()
    while background.step():
        pass
    assert index.pending(repo) == ([], [])


def test_a_code_file_whose_name_starts_with_a_dash_is_indexed(repo, index):
    (repo.root / "-x.rs").write_text("/// D.\npub fn a() {}\n")
    catch_up(index, repo)
    assert index.pending(repo).changed == []


def test_a_slow_c80_does_not_hold_a_search_past_the_budget(repo, worker, monkeypatch, tmp_path):
    (repo.root / "a.rs").write_text("/// D.\npub fn a() {}\n")
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin/c80").write_text("#!/bin/sh\n[ \"$1\" = --version ] && echo 0.11.0 && exit\nexec sleep 8\n")
    (tmp_path / "bin/c80").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}/bin:/usr/bin:/bin")
    monkeypatch.setattr(daemon, "REFRESH_SECONDS", 1.0)
    monkeypatch.setattr(entries, "C80_SECONDS", 1)
    began = time.monotonic()
    answer = worker.answer(ask("x", kind="code"))
    assert time.monotonic() - began < 4
    assert "error" not in answer and answer["notes"], answer


def test_a_tracked_name_that_is_not_utf8_does_not_stop_the_listing(repo):
    (repo.root / "ok.md").write_text("fine")
    blob = subprocess.run(["git", "-C", repo.root, "hash-object", "-w", "ok.md"], capture_output=True, text=True).stdout.strip()
    subprocess.run([b"git", b"-C", str(repo.root).encode(), b"update-index", b"--add", b"--cacheinfo", f"100644,{blob},".encode() + b"caf\xe9.md"], check=True)
    assert "ok.md" in files.listing(repo.root, [".md"])


def test_a_note_in_a_nested_repo_is_found_or_the_caller_is_told(repo, worker):
    subprocess.run(["git", "init", "-q", repo.root / "inner"], check=True)
    (repo.root / "inner/n.md").write_text("nested words")
    answer = worker.answer(ask("nested words", repos=[], cwd=str(repo.root / "inner")))
    assert "error" in answer or answer["notes"] or paths(answer) == ["inner/n.md"]


@pytest.mark.parametrize("under", ["docs", "docs/", "./docs", "docs/."])
def test_under_takes_a_folder_however_it_is_spelled(repo, worker, under):
    (repo.root / "docs").mkdir()
    (repo.root / "docs/a.md").write_text("hello")
    assert paths(worker.answer(ask("hello", under=under))) == ["docs/a.md"]


def test_the_innermost_repo_wins_when_its_configured_path_is_a_short_symlink(tmp_path):
    (tmp_path / "a/b/c/inner").mkdir(parents=True)
    (tmp_path / "s").symlink_to(tmp_path / "a/b/c/inner")
    outer, inner = (Repo(n, p, [], [], []) for n, p in (("outer", tmp_path / "a/b/c"), ("inner", tmp_path / "s")))
    found = daemon.Worker(Config({"outer": outer, "inner": inner}), None, None).repos([], str(tmp_path / "a/b/c/inner"))
    assert [r.name for r in found] == ["inner"]


def test_an_embed_that_runs_out_of_memory_still_checks_the_limit(monkeypatch):
    """Measured with the real model: a 120,000 character entry raised MPS out of memory at a 5.43 GB footprint, limit 4.5."""
    def out_of_memory(texts):
        raise RuntimeError("MPS backend out of memory")
    monkeypatch.setattr(daemon.machine, "footprint", lambda pid: (5_430_000_000, 5_440_000_000))
    monkeypatch.setattr(daemon.os, "_exit", lambda code: (_ for _ in ()).throw(SystemExit(code)))
    embedder = daemon.Embedder()
    embedder.model = SimpleNamespace(embed=out_of_memory)
    with pytest.raises(SystemExit):
        embedder.embed(["x"])
