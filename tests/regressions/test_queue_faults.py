"""Faults once found in the one work queue per repo. Each test states what must hold."""

import queue
import random
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from n80 import config, daemon, entries, files  # noqa: E402
from n80.config import Config, Repo  # noqa: E402
from rig import LONG, Embedder, ask, embed, make_index, make_repo, paths, stored_text, write  # noqa: E402

STATUS = {"command": "status"}


def fake_code_entries(root, names):
    """One symbol per line. A file that says `poison` fails every call it is part of."""
    text = {n: (root / n).read_text() for n in names}
    if any("poison" in t for t in text.values()):
        raise entries.ExtractionFailed("c80 took over 10s")
    return {n: [entries.Entry("code", i, line, line, "") for i, line in enumerate(t.splitlines(), 1)] for n, t in text.items()}


@pytest.fixture
def c80(monkeypatch):
    monkeypatch.setattr(entries, "check_c80", lambda: None)
    monkeypatch.setattr(entries, "code_entries", fake_code_entries)


def finish(worker):
    clock = steps = 0
    while (wait := worker.work(clock)) is not None:
        clock += wait
        steps += 1
        assert steps < 5000, "never idle"


# A file whose kind changed

@pytest.mark.parametrize("name", ["the background has not reached it", "it cannot be read as code"])
def test_a_file_that_became_code_is_not_found_as_old_text_without_a_note(tmp_path, monkeypatch, c80, name):
    index, notes = make_index(tmp_path), make_repo(tmp_path / "notes", extensions=(".md", ".py"))
    write(notes, "a.py", "the old text")
    daemon.Worker(Config({"notes": notes}), Embedder(), index).answer(ask("the old text"))
    moved = daemon.Worker(Config({"notes": notes._replace(extensions=[".md"], code=[".py"])}), Embedder(), index)
    write(notes, "a.py", "poison" if "cannot" in name else "the new text")
    if "cannot" in name:
        moved.sync({"repos": ["notes"], "cwd": "/"})
        finish(moved)
    answer = moved.answer(ask("the old text"))
    assert answer["notes"] or not answer["hits"], [(h["path"], h["text"]) for h in answer["hits"]]


# Config reload

def served(monkeypatch, worker, *asks):
    """serve() from the config of the first request, with requests that arrive in order."""
    waiting, replies = queue.PriorityQueue(), []
    monkeypatch.setenv("N80_IDLE_SECONDS", "0")
    monkeypatch.setenv("N80_CONFIG", asks[0]["config"])
    monkeypatch.setattr(daemon, "reply", lambda connection, body: replies.append(body))
    for n, request in enumerate(asks):
        waiting.put((0, n, None, request))
    worker.configure(config.load())
    daemon.serve(worker, waiting, daemon.config_version())
    return replies


def save(path, repo):
    path.write_text(f'[repos.{repo.name}]\npath = "{repo.root}"\nextensions = [".md"]\n')
    return str(path)


@pytest.mark.parametrize("name", ["who is followed by one with the first config", "who is the last"])
def test_a_sync_reported_queued_survives_a_caller_with_another_config(monkeypatch, tmp_path, name):
    one, two = (make_repo(tmp_path / n, n) for n in ("one", "two"))
    write(one, "a.md", "hello")
    index = make_index(tmp_path)
    mine, theirs = save(tmp_path / "one.toml", one), save(tmp_path / "two.toml", two)
    asks = [{"command": "sync", "repos": ["one"], "cwd": "/", "config": mine}, STATUS | {"config": theirs}, STATUS | {"config": mine}]
    replies = served(monkeypatch, daemon.Worker(Config({}), Embedder(), index), *asks[:2 if "last" in name else 3])
    assert replies[0] == {"queued": ["one"]}
    assert index.counts("one") == (1, 1), "n80d went idle with the sync undone"


def test_a_long_file_is_finished_though_two_configs_take_turns(monkeypatch, tmp_path):
    monkeypatch.setattr(daemon, "REFRESH_SECONDS", 0.0)
    notes, seen = make_repo(tmp_path / "notes"), []
    write(notes, "long.md", LONG)
    index = make_index(tmp_path, embed=lambda texts: seen.extend(texts) or embed(texts))
    configs = [save(tmp_path / f"{n}.toml", notes) for n in ("one", "two")]
    served(monkeypatch, daemon.Worker(Config({}), Embedder(), index), *(ask("x", config=configs[n % 2]) for n in range(6)))
    assert len(seen) == len(set(seen)), f"{len(seen) - len(set(seen))} of {len(seen)} embeds were repeats"


# One file that c80 answers "not ok" for

def test_a_file_c80_leaves_out_does_not_hold_back_the_good_ones_read_with_it(tmp_path, monkeypatch, c80):
    monkeypatch.setattr(entries, "code_entries", lambda root, names: fake_code_entries(root, [n for n in names if n != "bad.rs"]))
    notes = make_repo(tmp_path / "notes", code=(".rs",))
    for n in range(5):
        write(notes, f"{n}.rs", f"good {n}")
    write(notes, "bad.rs", "x")
    worker = daemon.Worker(Config({"notes": notes}), Embedder(), make_index(tmp_path))
    answer = worker.answer(ask("x", kind="code"))
    assert paths(answer) == [f"{n}.rs" for n in range(5)], answer["notes"]


def test_code_edited_after_it_was_read_ahead_is_not_recorded_as_current(tmp_path, c80):
    """The random tests do not notice if `_open` records the new signature with the old text."""
    notes, index = make_repo(tmp_path / "notes", code=(".rs",)), make_index(tmp_path)
    for name in ("b.rs", "a.rs"):
        write(notes, name, f"old {name}")
    worker = daemon.Worker(Config({"notes": notes}), Embedder(), index)
    worker.sync({"repos": ["notes"], "cwd": "/"})
    worker.work(0.0)
    [waiting] = worker.catchups["notes"].read
    write(notes, waiting, "the new text")
    finish(worker)
    answer = worker.answer(ask("x", kind="code"))
    assert (stored_text(index, notes)[waiting], answer["notes"]) == (["the new text"], [])


def test_text_edited_while_it_is_read_is_not_recorded_as_current(tmp_path, monkeypatch):
    """No other test notices if the signature is taken after the read."""
    notes, index, real = make_repo(tmp_path / "notes"), make_index(tmp_path), entries.text_entries
    write(notes, "a.md", "old")

    def read_then_edited(root, name):
        found = real(root, name)
        if found[0].text == "old":
            write(notes, "a.md", "the new text")
        return found
    monkeypatch.setattr(entries, "text_entries", read_then_edited)
    worker = daemon.Worker(Config({"notes": notes}), Embedder(), index)
    worker.answer(ask("x"))
    answer = worker.answer(ask("x"))
    assert ([h["text"] for h in answer["hits"]], answer["notes"]) == (["the new text"], [])


# Faults and retries across searches

def test_searches_during_a_short_outage_do_not_use_up_the_retries_of_a_queued_sync(tmp_path):
    down = [True]

    def flaky(texts):
        if down[0]:
            raise ConnectionError("refused")
        return embed(texts)
    notes, index = make_repo(tmp_path / "notes"), make_index(tmp_path, embed=flaky)
    write(notes, "a.md", "hello")
    worker = daemon.Worker(Config({"notes": notes}), Embedder(), index)
    assert worker.answer({"command": "sync", "repos": ["notes"], "cwd": "/"}) == {"queued": ["notes"]}
    for _ in range(daemon.RETRIES + 1):  # Several agents at once, all within a second.
        worker.answer(ask("x"))
    down[0] = False
    finish(worker)
    assert index.counts("notes") == (1, 1), "given up long before the retries would have run out"


def test_an_old_code_fault_does_not_turn_an_empty_folder_into_no_results(tmp_path, monkeypatch):
    def missing():
        raise entries.C80Unusable("c80 is missing")
    monkeypatch.setattr(entries, "check_c80", missing)
    notes = make_repo(tmp_path / "notes", code=(".rs",))
    write(notes, "a.rs", "x")
    write(notes, "a.md", "hello")
    (notes.root / "empty").mkdir()
    worker = daemon.Worker(Config({"notes": notes}), Embedder(), make_index(tmp_path))
    before = worker.answer(ask("hello", under="empty"))
    assert "is indexed under" in before["error"]
    worker.answer(ask("x", kind="code"))
    assert worker.answer(ask("hello", under="empty")) == before


@pytest.mark.parametrize("name", ["mended", "deleted"])
def test_status_does_not_blame_a_file_that_has_changed_since(tmp_path, monkeypatch, name):
    from n80 import index as index_module
    monkeypatch.setattr(index_module, "MAX_BYTES", 10)
    notes = make_repo(tmp_path / "notes")
    write(notes, "big.md", "x" * 20)
    worker = daemon.Worker(Config({"notes": notes}), Embedder(), make_index(tmp_path))
    worker.answer(ask("x"))
    write(notes, "big.md", "ok") if name == "mended" else (notes.root / "big.md").unlink()
    [row] = worker.answer(STATUS)["repos"]
    assert (row["pending"], row["fault"]) == (1 if name == "mended" else 0, "")


# Every order at once

@pytest.mark.parametrize("seed", range(40))
def test_an_answer_without_a_note_matches_the_disk_through_failures_and_reloads(tmp_path, monkeypatch, c80, seed):
    """Two repos. Edits, deletes, ignores, kills, embed failures, and reloads that change what counts as code."""
    rnd, broken, checked = random.Random(seed), [False], 0

    def flaky(texts):
        if broken[0] and rnd.random() < 0.5:
            raise ConnectionError("refused")
        return embed(texts)
    monkeypatch.setattr(daemon, "REFRESH_SECONDS", rnd.choice([0.0, 0.02, 0.2]))
    index = make_index(tmp_path, embed=flaky)
    repos = {n: make_repo(tmp_path / n, n, extensions=(".md", ".py"), code=(".rs",)) for n in ("one", "two")}
    worker = daemon.Worker(Config(repos), Embedder(), index)

    def expected(repo, kind):
        found = {}
        for path in files.listing(repo.root, repo.extensions if kind == "text" else repo.code):
            text = (repo.root / path).read_text()
            found[path] = [e.text for e in entries.text_entries(repo.root, path)] if kind == "text" else text.splitlines()
        return {p: t for p, t in found.items() if t}

    def check(hits, repo, kind, bad=()):
        want = {p: t for p, t in expected(repo, kind).items() if p not in bad}
        assert {h["path"] for h in hits if h["repo"] == repo.name} - set(bad) == set(want)
        stored = stored_text(index, repo)
        assert {p: stored[p] for p in want} == want
        # What is searched in memory is what is on disk.
        assert {p: len(f.vectors) for p, f in index.files[repo.name].items() if len(f.vectors)} == {p: len(t) for p, t in stored.items()}

    for n in range(80):
        repo = repos[rnd.choice(["one", "two"])]
        path, dice = f"{rnd.choice('ab')}/{rnd.randint(0, 3)}{rnd.choice(['.md', '.rs', '.py'])}", rnd.random()
        broken[0] = rnd.random() < 0.2
        if dice < 0.35:
            write(repo, path, f"version {n}\n" + rnd.choice(["", "", "poison\n", "".join(f"pad {n} {i}\n" for i in range(rnd.randint(20, 900)))]))
        elif dice < 0.43:
            (repo.root / path).unlink(missing_ok=True)
        elif dice < 0.48:
            write(repo, ".gitignore", rnd.choice(["", "a/1.md\n", "b/\n"]))
        elif dice < 0.65:
            worker.work(0.0)
        elif dice < 0.70:
            index.db.close()
            index = make_index(tmp_path, embed=flaky)  # Killed, and started again from the disk.
            worker = daemon.Worker(Config(repos), Embedder(), index)
        elif dice < 0.76:
            py_is_code = rnd.random() < 0.5
            repos = {k: Repo(k, r.root, [".md"] if py_is_code else [".md", ".py"], [], [".rs", ".py"] if py_is_code else [".rs"]) for k, r in repos.items()}
            worker.configure(Config(repos))
        else:
            kind, names = rnd.choice(["text", "code"]), rnd.choice([["one"], ["two"], ["one", "two"]])
            answer = worker.answer(ask("version", kind=kind, repos=names, limit=100_000))
            if answer.get("unavailable"):
                assert "refused" in answer["error"], answer
            elif not answer["notes"]:
                checked += 1
                for name in names:
                    check(answer["hits"], repos[name], kind)
    broken[0] = False
    worker.sync({"repos": [], "cwd": "/"})
    finish(worker)
    for repo in repos.values():
        bad = set(worker.catchups[repo.name].failed)
        assert bad == {p for p, t in expected(repo, "code").items() if any("poison" in line for line in t)}
        assert set(index.pending(repo).changed) == bad and not index.pending(repo).gone
        for kind in ("text", "code"):
            check(worker.answer(ask("version", kind=kind, repos=[repo.name], limit=100_000))["hits"], repo, kind, bad)
    assert checked, "no answer came without a note, so nothing was compared"
