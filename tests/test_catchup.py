"""One cursor per repo. Searches and background work share it, so what one of them did the other never repeats or undoes."""

import random

import pytest

from n80 import daemon, entries, files, index as index_module
from n80.config import Config
from rig import LONG, Embedder, ask, embed, make_index, make_repo, paths, stored_text, write


@pytest.fixture
def repo(tmp_path):
    return make_repo(tmp_path / "notes", code=(".rs",))


@pytest.fixture
def seen():
    return []


@pytest.fixture
def index(tmp_path, seen):
    return make_index(tmp_path, embed=lambda texts: seen.extend(texts) or embed(texts))


@pytest.fixture
def worker(repo, index, monkeypatch):
    """Its searches get one batch each."""
    monkeypatch.setattr(daemon, "REFRESH_SECONDS", 0.0)
    return daemon.Worker(Config({"notes": repo}), Embedder(), index)


@pytest.fixture
def c80(monkeypatch):
    """One symbol per line. A file that says `poison` fails every call it is part of."""
    calls = []

    def code_entries(root, names):
        calls.append(sorted(names))
        text = {n: (root / n).read_text() for n in names}
        if any("poison" in t for t in text.values()):
            raise entries.ExtractionFailed("c80 took over 10s")
        return {n: [entries.Entry("code", i, line, line, "") for i, line in enumerate(t.splitlines(), 1)] for n, t in text.items()}
    monkeypatch.setattr(entries, "check_c80", lambda: None)
    monkeypatch.setattr(entries, "code_entries", code_entries)
    return calls


def finish(worker):
    clock = steps = 0
    while (wait := worker.work(clock)) is not None:
        clock += wait
        steps += 1
        assert steps < 5000, "never idle"


def test_a_long_file_goes_on_where_the_last_search_left_it(repo, worker, seen):
    write(repo, "long.md", LONG)
    for _ in range(3):
        worker.answer(ask("x"))
    finish(worker)
    assert len(seen) == len(set(seen)), "some of it was embedded twice"
    assert stored_text(worker.index, repo) == {"long.md": [e.text for e in entries.text_entries(repo.root, "long.md")]}


def test_a_long_file_does_not_hold_up_one_saved_after_it(repo, worker):
    write(repo, "long.md", LONG)
    worker.answer(ask("x"))
    write(repo, "new.md", "just saved")
    answer = worker.answer(ask("just saved"))
    assert answer["hits"][0]["path"] == "new.md"
    assert answer["notes"] == ["1 changed files in notes not indexed yet"]


def test_an_edit_to_the_file_in_hand_is_found_at_once(repo, worker, seen):
    write(repo, "long.md", LONG)
    worker.answer(ask("x"))
    seen.clear()
    write(repo, "long.md", "short now")
    answer = worker.answer(ask("short now"))
    assert ([h["text"] for h in answer["hits"]], answer["notes"], seen) == (["short now"], [], ["short now"])


def test_a_file_deleted_while_others_are_indexed_is_not_returned(repo, worker, index, monkeypatch):
    for name in ("old.md", "a.md"):
        write(repo, name, name)
    monkeypatch.setattr(daemon, "REFRESH_SECONDS", 60.0)
    worker.answer(ask("x"))
    write(repo, "old.md", "old again")
    write(repo, "a.md", "a again")
    real = index.embed

    def delete_meanwhile(texts):
        (repo.root / "old.md").unlink(missing_ok=True)
        return real(texts)
    monkeypatch.setattr(index, "embed", delete_meanwhile)
    answer = worker.answer(ask("x"))
    assert (paths(answer), answer["notes"]) == (["a.md"], [])


def test_code_read_ahead_never_replaces_a_newer_version(repo, worker, index, c80):
    for n in range(4):
        write(repo, f"{n}.rs", f"old {n}")
    worker.answer(ask("x", kind="code"))
    write(repo, "0.rs", "new 0")
    worker.answer(ask("x", kind="code"))
    finish(worker)
    assert stored_text(index, repo) == {"0.rs": ["new 0"], "1.rs": ["old 1"], "2.rs": ["old 2"], "3.rs": ["old 3"]}


def test_one_bad_code_file_costs_one_search_one_call_and_blocks_nothing(repo, worker, index, c80):
    write(repo, "note.md", "hello")  # The oldest, so nothing but its kind puts it first.
    for n in range(5):
        write(repo, f"{n}.rs", f"good {n}")
    write(repo, "bad.rs", "poison")
    assert worker.answer(ask("hello"))["notes"] == []
    assert c80 == [], "a search for text has no business with c80"
    for _ in range(3):
        worker.answer(ask("x", kind="code"))
    assert len(c80) == 1
    finish(worker)
    calls = len(c80)
    answer = worker.answer(ask("x", kind="code"))
    assert paths(answer) == [f"{n}.rs" for n in range(5)]
    assert answer["notes"] == ["1 files in notes could not be indexed, first bad.rs: c80 took over 10s"]
    [row] = worker.answer({"command": "status"})["repos"]
    assert (row["pending"], "bad.rs" in row["fault"]) == (0, True)
    assert len(c80) == calls and worker.work(0.0) is None, "tried again though it has not changed"
    write(repo, "bad.rs", "mended")
    finish(worker)
    worker.answer(ask("x", kind="code"))
    finish(worker)
    assert "bad.rs" in stored_text(index, repo)


def test_a_good_file_is_not_blamed_for_the_next_bad_one(repo, worker, c80, monkeypatch):
    monkeypatch.setattr(index_module, "CODE_GROUP", 2)
    for name, text in (("bad2.rs", "poison"), ("bad1.rs", "poison"), ("good.rs", "fine")):  # Read newest first, in pairs.
        write(repo, name, text)
    worker.sync({"repos": ["notes"], "cwd": "/"})
    finish(worker)
    assert sorted(worker.catchups["notes"].failed) == ["bad1.rs", "bad2.rs"]


def test_a_sync_tries_failed_files_and_repos_again_at_once(repo, worker, index, c80, monkeypatch):
    write(repo, "a.rs", "poison")
    worker.sync({"repos": ["notes"], "cwd": "/"})
    finish(worker)
    monkeypatch.setattr(entries, "code_entries", lambda root, names: {n: [entries.Entry("code", 1, n, "fixed", "")] for n in names})
    worker.sync({"repos": ["notes"], "cwd": "/"})
    finish(worker)
    assert stored_text(index, repo) == {"a.rs": ["fixed"]}
    with monkeypatch.context() as m:
        m.setattr(index, "embed", lambda texts: 1 / 0)
        write(repo, "b.md", "hello")
        worker.sync({"repos": ["notes"], "cwd": "/"})
        worker.work(0.0)
    assert worker.work(0.0) != 0, "it should be waiting to retry"
    worker.sync({"repos": ["notes"], "cwd": "/"})
    assert worker.work(0.0) == 0
    assert "b.md" in stored_text(index, repo)


def restarted(tmp_path, repo):
    """The next n80d, after this one left because it was idle."""
    return daemon.Worker(Config({"notes": repo}), Embedder(), make_index(tmp_path))


def test_a_timer_does_not_start_c80_for_files_an_earlier_n80d_could_not_read(repo, worker, tmp_path, c80):
    write(repo, "good.rs", "fine")
    write(repo, "bad.rs", "poison")
    changed = {"command": "sync", "repos": [], "cwd": "/", "changed": True}
    worker.answer(changed)
    finish(worker)
    c80.clear()
    second = restarted(tmp_path, repo)
    [row] = second.answer({"command": "status"})["repos"]
    assert (row["pending"], "bad.rs: c80 took over 10s" in row["fault"]) == (0, True)
    second.answer(changed)
    finish(second)
    assert c80 == []
    write(repo, "bad.rs", "mended")
    second.answer(changed)
    finish(second)
    assert (c80, stored_text(second.index, repo)) == ([["bad.rs"]], {"bad.rs": ["mended"], "good.rs": ["fine"]})
    assert second.index.failures(repo) == {}


def test_a_sync_by_hand_tries_what_an_earlier_n80d_could_not_read(repo, worker, tmp_path, c80):
    write(repo, "bad.rs", "poison")
    worker.sync({"repos": ["notes"], "cwd": "/"})
    finish(worker)
    c80.clear()
    second = restarted(tmp_path, repo)
    second.sync({"repos": ["notes"], "cwd": "/"})
    finish(second)
    assert c80 and set(second.index.failures(repo)) == {"bad.rs"}


def test_a_file_that_failed_as_code_is_still_tried_as_text(repo, worker, tmp_path, c80):
    write(repo, "a.rs", "poison")
    worker.sync({"repos": ["notes"], "cwd": "/"})
    finish(worker)
    second = restarted(tmp_path, repo._replace(extensions=[".md", ".rs"], code=[]))
    assert paths(second.answer(ask("poison"))) == ["a.rs"]


def test_a_deleted_file_or_a_forgotten_repo_leaves_no_failure_behind(repo, worker, index, c80):
    for name in ("a.rs", "b.rs"):
        write(repo, name, "poison")
    worker.sync({"repos": ["notes"], "cwd": "/"})
    finish(worker)
    (repo.root / "a.rs").unlink()
    worker.catchups["notes"].look()
    assert set(index.failures(repo)) == {"b.rs"}
    index.erase("notes")
    assert index.failures(repo) == {}


def test_a_file_c80_leaves_out_does_not_hold_back_the_rest(repo, worker, monkeypatch):
    monkeypatch.setattr(entries, "check_c80", lambda: None)
    calls = []
    monkeypatch.setattr(entries, "code_entries", lambda root, names: calls.append(names) or {n: [entries.Entry("code", 1, n, n, "")] for n in names if n != "bad.rs"})
    for n in range(4):
        write(repo, f"{n}.rs", "x")
    write(repo, "bad.rs", "x")
    monkeypatch.setattr(daemon, "REFRESH_SECONDS", 60.0)
    answer = worker.answer(ask("x", kind="code"))
    assert (paths(answer), len(calls)) == ([f"{n}.rs" for n in range(4)], 1)
    assert "bad.rs: c80 returned no outline" in answer["notes"][0]


def test_text_that_became_code_is_not_found_as_text_even_if_c80_cannot_read_it(repo, worker, index, c80):
    write(repo, "a.py", "the old text")
    worker.configure(Config({"notes": repo._replace(extensions=[".md", ".py"])}))
    assert paths(worker.answer(ask("x"))) == ["a.py"]
    write(repo, "a.py", "poison")
    worker.configure(Config({"notes": repo._replace(code=[".rs", ".py"])}))
    answer = worker.answer(ask("x"))
    assert (paths(answer), answer["notes"]) == ([], [])
    assert paths(worker.answer(ask("x", kind="code"))) == []


def test_failed_searches_do_not_use_up_the_background_retries(repo, worker, index, monkeypatch):
    write(repo, "a.md", "hello")
    with monkeypatch.context() as m:
        m.setattr(index, "embed", lambda texts: 1 / 0)
        for _ in range(daemon.RETRIES + 2):
            worker.answer(ask("x"))
    finish(worker)
    assert index.counts("notes") == (1, 1)


def test_an_old_fault_does_not_turn_a_refusal_into_no_results(repo, worker, monkeypatch):
    def missing():
        raise entries.C80Unusable("c80 is needed")
    monkeypatch.setattr(entries, "check_c80", missing)
    (repo.root / "empty").mkdir()
    write(repo, "a.rs", "x")
    worker.answer(ask("x", kind="code"))
    assert "is indexed under" in worker.answer(ask("x", under="empty"))["error"]


def test_a_missing_c80_faults_the_repo_and_leaves_text_alone(repo, worker, monkeypatch):
    def missing():
        raise entries.C80Unusable("c80 0.11.0 or later is needed")
    monkeypatch.setattr(entries, "check_c80", missing)
    write(repo, "a.rs", "x")
    write(repo, "note.md", "hello")
    answer = worker.answer(ask("hello"))
    assert (paths(answer), answer["notes"]) == (["note.md"], [])
    assert "c80 0.11.0 or later" in worker.answer(ask("hello", kind="code"))["notes"][0]
    assert not worker.catchups["notes"].failed


def test_a_file_over_the_cap_is_named_and_never_read(repo, worker, c80, monkeypatch):
    monkeypatch.setattr(index_module, "MAX_BYTES", 100)
    monkeypatch.setattr(daemon, "REFRESH_SECONDS", 60.0)
    write(repo, "huge.md", "x" * 101)
    write(repo, "huge.rs", "x" * 101)
    write(repo, "small.rs", "x")
    write(repo, "note.md", "hello")
    real, read = entries.text_entries, []
    monkeypatch.setattr(entries, "text_entries", lambda root, name: read.append(name) or real(root, name))
    answer = worker.answer(ask("hello"))
    assert (paths(answer), read) == (["note.md"], ["note.md"])
    assert "huge.md: larger than" in answer["notes"][0]
    assert "huge.rs: larger than" in worker.answer(ask("x", kind="code"))["notes"][0]
    assert c80 == [["small.rs"]]


def test_the_time_limit_is_shared_by_all_the_repos(tmp_path, index, monkeypatch, seen):
    monkeypatch.setattr(daemon, "REFRESH_SECONDS", 0.0)
    repos = {n: make_repo(tmp_path / n, n) for n in ("one", "two", "three")}
    for r in repos.values():
        write(r, "a.md", f"in {r.name}")
    real, listed = files.listing, []
    monkeypatch.setattr(files, "listing", lambda root, *a: listed.append(root.name) or real(root, *a))
    answer = daemon.Worker(Config(repos), Embedder(), index).answer(ask("x", repos=list(repos)))
    assert (listed, seen) == (["one", "two", "three"], ["in one"])
    assert [n.split(" not ")[0] for n in answer["notes"]] == ["1 changed files in two", "1 changed files in three"]


def test_a_repo_that_vanishes_part_way_through_keeps_its_points(repo, worker, index, tmp_path, monkeypatch):
    monkeypatch.setattr(daemon, "REFRESH_SECONDS", 60.0)
    write(repo, "a.md", "one")
    worker.answer(ask("x"))
    write(repo, "a.md", "two")
    worker.sync({"repos": ["notes"], "cwd": "/"})
    worker.catchups["notes"].look()
    repo.root.rename(tmp_path / "away")
    finish(worker)
    assert stored_text(index, repo) == {"a.md": ["one"]}


@pytest.mark.parametrize("seed", range(40))
def test_an_answer_without_a_note_matches_the_disk(repo, index, c80, monkeypatch, seed):
    """Random edits, deletes, ignores, kills, failures and searches, in any order."""
    rnd, checked = random.Random(seed), 0
    monkeypatch.setattr(daemon, "REFRESH_SECONDS", rnd.choice([0.0, 0.0, 0.02]))
    settings = Config({"notes": repo})
    worker = daemon.Worker(settings, Embedder(), index)

    def expected(kind):
        found = {}
        for path in files.listing(repo.root, [".md"] if kind == "text" else [".rs"]):
            text = (repo.root / path).read_text()
            found[path] = [e.text for e in entries.text_entries(repo.root, path)] if kind == "text" else text.splitlines()
        return {p: t for p, t in found.items() if t}

    for n in range(60):
        path, dice = f"{rnd.choice('ab')}/{rnd.randint(0, 4)}{rnd.choice(['.md', '.rs'])}", rnd.random()
        if dice < 0.4:
            write(repo, path, f"version {n}\n" + rnd.choice(["", "", "poison\n", "".join(f"pad {n} {i}\n" for i in range(rnd.randint(20, 900)))]))
        elif dice < 0.5:
            (repo.root / path).unlink(missing_ok=True)
        elif dice < 0.55:
            write(repo, ".gitignore", rnd.choice(["", "a/1.md\n", "b/\n"]))
        elif dice < 0.75:
            worker.work(0.0)
        elif dice < 0.8:
            worker = daemon.Worker(settings, Embedder(), index)  # Killed and started again.
        else:
            kind = rnd.choice(["text", "code"])
            answer = worker.answer(ask("version", kind=kind))
            assert "error" not in answer, answer
            if not answer["notes"]:
                checked += 1
                assert {p: t for p, t in stored_text(index, repo).items() if p.endswith(".rs") == (kind == "code")} == expected(kind)
    worker.sync({"repos": ["notes"], "cwd": "/"})
    finish(worker)
    bad = set(worker.catchups["notes"].failed)
    assert bad == {p for p, t in expected("code").items() if "poison" in t}
    assert set(index.pending(repo).changed) == bad and not index.pending(repo).gone
    stored = stored_text(index, repo)
    assert {p: t for p, t in stored.items() if p not in bad} == {p: t for p, t in (expected("text") | expected("code")).items() if p not in bad}


class Killed(BaseException):
    """Stands in for a n80d that dies inside a batch: nothing after it runs."""


def dies_on(index, monkeypatch, word):
    """A n80d whose batch dies on `word`. As in a real death, the count is never taken down again."""
    def embed_or_die(texts):
        if any(word in t for t in texts):
            monkeypatch.setattr(index, "batch_ends", lambda *a: None)
            raise Killed
        return embed(texts)
    index.embed = embed_or_die


def test_a_file_that_kills_n80d_is_left_alone_after_two_deaths(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(daemon, "REFRESH_SECONDS", 60.0)
    write(repo, "good.md", "hello")
    write(repo, "bad.md", "deadly")

    def next_n80d(deadly="deadly"):
        index = make_index(tmp_path)
        dies_on(index, monkeypatch, deadly)
        return daemon.Worker(Config({"notes": repo}), Embedder(), index)
    for _ in range(2):
        with pytest.raises(Killed):
            next_n80d().answer(ask("x"))
    answer = next_n80d().answer(ask("x"))
    assert paths(answer) == ["good.md"]
    assert "bad.md: n80d died twice" in answer["notes"][0]

    mended = next_n80d("nothing")
    mended.sync({"repos": ["notes"], "cwd": "/"})
    assert paths(mended.answer(ask("x"))) == ["bad.md", "good.md"], "a sync tries it again"
    assert mended.index.db.execute("SELECT count(*) FROM deaths").fetchone() == (0,)


def test_one_death_or_an_edit_condemns_nothing(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(daemon, "REFRESH_SECONDS", 60.0)
    for n in range(3):
        write(repo, "a.md", f"deadly {n}")
        index = make_index(tmp_path)
        dies_on(index, monkeypatch, "deadly")
        with pytest.raises(Killed):
            daemon.Worker(Config({"notes": repo}), Embedder(), index).answer(ask("x"))
    answer = daemon.Worker(Config({"notes": repo}), Embedder(), make_index(tmp_path)).answer(ask("x"))
    assert (paths(answer), answer["notes"]) == (["a.md"], [])


def test_errors_n80d_survives_are_not_deaths(repo, worker, index, monkeypatch):
    write(repo, "a.md", "hello")
    monkeypatch.setattr(index, "embed", lambda texts: 1 / 0)
    for _ in range(3):
        worker.answer(ask("x"))
    assert index.deadly("notes") == {}
