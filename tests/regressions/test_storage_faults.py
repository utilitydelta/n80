"""Faults once found in the SQLite index, and the kills it has to survive. Each test states what must hold."""

import os
import random
import signal
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from n80 import chunks, daemon, entries, profile  # noqa: E402
from n80.config import Config  # noqa: E402
from n80.index import Catchup  # noqa: E402
from rig import Embedder, ask, make_index, make_repo, settle, stored_text, write  # noqa: E402

DB = f"{profile.INDEX}.db"


def worker_of(index, *repos):
    return daemon.Worker(Config({r.name: r for r in repos}), Embedder(), index)


# What survives a kill

DIES = """
import os, signal, sys
from pathlib import Path
from n80.config import Repo
from rig import make_index, settle
index, left = make_index(Path(sys.argv[1])), int(sys.argv[2])
def count(sql):
    global left
    left -= 1
    if left == 0:
        os.kill(os.getpid(), signal.SIGKILL)
index.db.set_trace_callback(count)
settle(index, Repo("notes", Path(sys.argv[1]) / "notes", [".md"], [], []))
"""


def test_a_sigkill_before_any_statement_leaves_whole_files(tmp_path):
    """A real process, killed before its first SQL statement, then before its second, until one gets to the end."""
    here = Path(__file__).parent.parent
    environment = os.environ | {"PYTHONPATH": f"{here}{os.pathsep}{here.parent}", "PYTHONDONTWRITEBYTECODE": "1"}
    repo = make_repo(tmp_path / "notes")
    long = {v: "".join(f"{v} line {i} of it\n" for i in range(400)) for v in ("old", "new")}
    kills = mixed = 0
    while True:
        for path in tmp_path.glob(DB + "*"):
            path.unlink()
        write(repo, "a.md", long["old"])
        write(repo, "gone.md", "to be deleted")
        first = make_index(tmp_path)
        settle(first, repo)
        old = stored_text(first, repo)
        first.db.close()
        write(repo, "a.md", long["new"])
        (repo.root / "gone.md").unlink()
        new = {"a.md": [e.text for e in entries.text_entries(repo.root, "a.md")]}
        run = subprocess.run([sys.executable, "-c", DIES, str(tmp_path), str(kills + 1)], env=environment, capture_output=True, text=True)
        assert run.returncode in (0, -signal.SIGKILL), run.stderr
        after = make_index(tmp_path)
        found = stored_text(after, repo)
        assert found in (old, {"a.md": old["a.md"]}, new), f"killed before statement {kills + 1}"
        mixed += found == {"a.md": old["a.md"]}
        assert after.pending(repo) == (["gone.md"] if "gone.md" in found else [], [] if found == new else ["a.md"])
        assert {p: len(f.vectors) for p, f in after.files["notes"].items()} == {p: len(t) for p, t in found.items()}
        after.db.close()
        if run.returncode == 0:
            break
        kills += 1
    assert kills > 20 and mixed, "it never died where it matters"


@pytest.mark.parametrize("seed", range(6))
def test_memory_equals_a_fresh_load_and_search_equals_brute_force(tmp_path, monkeypatch, seed):
    rnd, rng = random.Random(seed), np.random.default_rng(seed)
    monkeypatch.setattr(entries, "check_c80", lambda: None)
    monkeypatch.setattr(entries, "code_entries", lambda root, names: {
        n: [entries.Entry("code", i, line, line, "") for i, line in enumerate((root / n).read_text().splitlines(), 1)] for n in names})
    index = make_index(tmp_path, lambda texts: [(5 * np.random.default_rng(list(t.encode()[:200])).normal(size=profile.VECTOR_SIZE)).tolist() for t in texts])
    repos = [make_repo(tmp_path / n, n, extensions=(".md", ".txt"), code=(".rs", ".py")) for n in ("one", "two")]
    catchups = [Catchup(index, r) for r in repos]
    names = [f"{folder}{n}{e}" for folder in ("", "docs/", "docs2/", "docs/deep/", "do/") for n in "ab" for e in (".md", ".txt", ".rs", ".py")]
    for n in range(60):
        r = rnd.randrange(2)
        if rnd.random() < 0.7:
            write(repos[r], rnd.choice(names), "".join(f"{n} {i} words\n" for i in range(rnd.choice([1, 3, 600]))))
        else:
            (repos[r].root / rnd.choice(names)).unlink(missing_ok=True)
        catchups[r].look()
        for _ in range(rnd.randint(0, 4)):
            catchups[r].step()
            assert not index.db.in_transaction, "left open between two batches"
    loaded = make_index(tmp_path)
    for r in repos:
        live, fresh = index.files[r.name], loaded.files[r.name]
        assert {p: f[:2] for p, f in live.items()} == {p: f[:2] for p, f in fresh.items()}
        assert all(np.allclose(f.vectors, fresh[p].vectors, atol=1e-3) for p, f in live.items())
    rows = [(repo, path, n, np.frombuffer(v, dtype=np.float16).astype(np.float64)) for repo, path, n, v in index.db.execute("SELECT repo, path, n, vector FROM entries")]
    assert rows
    for _ in range(30):
        query, limit, kind = rng.normal(size=profile.VECTOR_SIZE), rnd.choice([1, 3, 1000]), rnd.choice(["text", "code"])
        folders = {n: rnd.choice(["", "docs", "do", "docs/deep"]) for n in rnd.sample(["one", "two"], rnd.randint(1, 2))}
        every = [".md", ".txt"] if kind == "text" else [".rs", ".py"]
        extensions = rnd.choice([[], [every[0]]])
        expected = {}
        for repo, path, n, v in rows:
            if repo in folders and path.startswith(folders[repo] and folders[repo] + "/") and Path(path).suffix in (extensions or every):
                key = (repo, path) if kind == "text" else (repo, path, n)
                expected[key] = max(expected.get(key, -2), v @ query / np.linalg.norm(v) / np.linalg.norm(query))
        hits = index.search(query.tolist(), folders, kind, limit, extensions)
        best = sorted(expected.values(), reverse=True)[:limit]
        assert np.allclose([h["score"] for h in hits], best, atol=1e-3) and len(hits) == len(best)
        assert all(abs(expected[(h["repo"], h["path"]) if kind == "text" else (h["repo"], h["path"], h["line"] - 1)] - h["score"]) < 1e-3 for h in hits)


# Faults

def test_an_id_from_an_older_answer_never_shows_another_text(tmp_path):
    repo = make_repo(tmp_path / "notes")
    worker = worker_of(make_index(tmp_path), repo)
    write(repo, "a.md", "deploy with blue green")
    [hit] = worker.answer(ask("deploy"))["hits"]
    write(repo, "a.md", "never deploy on a friday")
    worker.answer(ask("deploy"))
    answer = worker.answer({"command": "show", "key": hit["key"]})
    assert "Ids change when a file is re-indexed" in answer.get("error", ""), answer


@pytest.mark.parametrize("name, value", [("MODEL", "another/model"), ("REVISION", "another"), ("CHUNK_CHARS", 500)])
def test_a_changed_profile_never_reuses_the_old_vectors(tmp_path, monkeypatch, name, value):
    repo = make_repo(tmp_path / "notes")
    write(repo, "a.md", "some words\n" * 500)
    first = make_index(tmp_path)
    settle(first, repo)
    first.db.close()
    monkeypatch.setattr(profile, name, value)
    if name == "CHUNK_CHARS":
        monkeypatch.setattr(chunks, name, value)
    try:
        index = make_index(tmp_path)
    except RuntimeError:
        return  # Refusing to start is as good.
    assert index.pending(repo).changed == ["a.md"], "vectors of the old profile are searched as if they were of the new one"


def test_damage_found_while_running_says_which_file_and_what_to_do(tmp_path):
    repo = make_repo(tmp_path / "notes")
    write(repo, "a.md", "MARK some words")
    first = make_index(tmp_path)
    settle(first, repo)
    first.db.close()
    data = (tmp_path / DB).read_bytes()
    (tmp_path / DB).write_bytes(data.replace(b"MARK", b"\xff\xff\xff\xff"))
    answer = worker_of(make_index(tmp_path), repo).answer(ask("words"))
    assert answer.get("unavailable") and DB in answer["error"] and "Delete it" in answer["error"], answer


def test_a_file_that_cannot_be_opened_is_named(tmp_path):
    (tmp_path / DB).mkdir()
    with pytest.raises(Exception, match=DB):
        make_index(tmp_path)
