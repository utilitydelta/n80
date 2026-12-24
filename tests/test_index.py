import sqlite3

import numpy as np
import pytest

from n80 import entries, profile
from n80.index import Catchup
from rig import LONG, embed, make_index, make_repo, settle, stored_text, write


@pytest.fixture
def repo(tmp_path):
    return make_repo(tmp_path / "notes")


def best(index, repo, text):
    hits = index.search(embed([text])[0], {repo.name: ""}, "text", 5)
    return hits[0]["path"] if hits and hits[0]["score"] > 0.9999 else None


def stored_points(index):
    return index.db.execute("SELECT count(*) FROM entries").fetchone()[0]


def test_the_index_follows_the_disk(repo, tmp_path):
    index = make_index(tmp_path)
    write(repo, "a/one.md", "sealed batches")
    write(repo, "two.md", "x " * 5000)
    settle(index, repo)
    assert best(index, repo, "sealed batches") == "a/one.md"
    assert index.pending(repo) == ([], [])

    write(repo, "a/one.md", "leases instead")
    write(repo, "two.md", "short now")
    settle(index, repo)
    assert best(index, repo, "leases instead") == "a/one.md"
    assert best(index, repo, "sealed batches") is None
    assert stored_points(index) == 2, "chunks of the longer version were left behind"

    (repo.root / "two.md").unlink()
    settle(index, repo)
    assert stored_points(index) == 1


def test_filters_and_one_hit_per_file(repo, tmp_path):
    index = make_index(tmp_path)
    write(repo, "a/b/long.md", "y " * 5000)
    write(repo, "a/short.md", "z")
    write(repo, "c/other.md", "z")
    settle(index, repo)
    paths = [h["path"] for h in index.search(embed(["z"])[0], {"notes": ""}, "text", 10)]
    assert sorted(paths) == ["a/b/long.md", "a/short.md", "c/other.md"]
    under = [h["path"] for h in index.search(embed(["z"])[0], {"notes": "a"}, "text", 10)]
    assert under == ["a/short.md", "a/b/long.md"]


def test_a_repo_folder_that_vanished_keeps_its_points(repo, tmp_path):
    index = make_index(tmp_path)
    write(repo, "one.md", "hello")
    settle(index, repo)
    repo.root.rename(tmp_path / "moved")
    with pytest.raises(Exception, match="(?i)no such file|cannot change to"):
        settle(index, repo)
    assert stored_points(index) == 1


def test_a_delete_in_one_repo_leaves_the_same_path_in_another(repo, tmp_path):
    other = make_repo(tmp_path / "other", "other")
    index = make_index(tmp_path)
    for r in (repo, other):
        write(r, "same.md", "shared words")
        settle(index, r)
    (repo.root / "same.md").unlink()
    settle(index, repo)
    assert best(index, repo, "shared words") is None
    assert best(index, other, "shared words") == "same.md"


def test_only_the_text_the_model_sees_is_cut(repo, tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(profile, "MAX_CHARS", 10)
    index = make_index(tmp_path, lambda texts: seen.extend(texts) or embed(texts))
    write(repo, "one.md", "0123456789abcdef")
    settle(index, repo)
    assert seen == ["0123456789"]
    [hit] = index.search(embed(["0123456789"])[0], {"notes": ""}, "text", 1)
    assert hit["text"] == "0123456789abcdef"
    assert len(hit["key"]) == 10


def test_a_file_stays_whole_in_its_old_version_until_the_new_one_is_complete(repo, tmp_path):
    index = make_index(tmp_path)
    write(repo, "a.md", "the old version")
    settle(index, repo)
    write(repo, "a.md", LONG)
    catchup = Catchup(index, repo)
    catchup.look()
    catchup.step()
    for reader in (index, make_index(tmp_path)):  # Now, and as the next n80d finds it if this one is killed here.
        assert stored_text(reader, repo) == {"a.md": ["the old version"]}
        assert best(reader, repo, "the old version") == "a.md"
        assert reader.pending(repo).changed == ["a.md"]
    while catchup.step():
        pass
    assert stored_text(index, repo) == {"a.md": [e.text for e in entries.text_entries(repo.root, "a.md")]}


@pytest.mark.parametrize("statement", ["DELETE FROM entries", "INSERT INTO files", "INSERT INTO entries"])
def test_a_write_that_fails_part_way_changes_nothing_on_disk_or_in_memory(repo, tmp_path, statement):
    index = make_index(tmp_path)
    write(repo, "a.md", "the old version")
    settle(index, repo)
    write(repo, "a.md", "the new version")
    table, event = statement.split()[-1], statement.split()[0]
    index.db.execute(f"CREATE TEMP TRIGGER full BEFORE {event} ON {table} BEGIN SELECT RAISE(ABORT, 'disk full'); END")
    with pytest.raises(sqlite3.Error, match="disk full"):
        settle(index, repo)
    for reader in (index, make_index(tmp_path)):
        assert best(reader, repo, "the old version") == "a.md"
        assert reader.counts("notes") == (1, 1) and reader.pending(repo).changed == ["a.md"]
    index.db.execute("DROP TRIGGER full")
    settle(index, repo)
    assert best(index, repo, "the new version") == "a.md"


def test_what_is_in_memory_is_what_the_next_n80d_loads(repo, tmp_path):
    index = make_index(tmp_path)
    write(repo, "empty.md", "")
    write(repo, "gone.md", "gone")
    write(repo, "long.md", LONG)
    settle(index, repo)
    (repo.root / "gone.md").unlink()
    settle(index, repo)
    loaded = make_index(tmp_path)
    assert loaded.files["notes"].keys() == index.files["notes"].keys() == {"empty.md", "long.md"}
    for path, file in index.files["notes"].items():
        again = loaded.files["notes"][path]
        assert (again.signature, again.kind, again.vectors.shape) == (file.signature, file.kind, file.vectors.shape)
        assert np.allclose(again.vectors, file.vectors, atol=1e-3)
    [hit] = loaded.search(embed(["line 0 of the log"])[0], {"notes": ""}, "text", 5)
    assert loaded.show(hit["key"]) == {k: v for k, v in hit.items() if k != "score"}
    assert loaded.show("no such key") is None


def test_code_gives_one_hit_per_symbol_best_first(tmp_path, monkeypatch):
    monkeypatch.setattr(entries, "check_c80", lambda: None)
    monkeypatch.setattr(entries, "code_entries", lambda root, names: {n: [entries.Entry("code", i, w, w, "") for i, w in enumerate("abc")] for n in names})
    repo = make_repo(tmp_path / "notes", code=[".rs"])
    index = make_index(tmp_path)
    write(repo, "a.rs", "x")
    write(repo, "b.rs", "x")
    settle(index, repo)
    hits = index.search(embed(["b"])[0], {"notes": ""}, "code", 4)
    assert sorted((h["path"], h["title"]) for h in hits[:2]) == [("a.rs", "b"), ("b.rs", "b")]
    assert len(hits) == 4 and [h["score"] for h in hits] == sorted((h["score"] for h in hits), reverse=True)
    assert index.search(embed(["b"])[0], {"notes": ""}, "text", 4) == []


def test_one_long_file_does_not_push_the_others_out(repo, tmp_path):
    index = make_index(tmp_path, lambda texts: [[1.0] + [0.0] * (profile.VECTOR_SIZE - 1)] * len(texts))
    write(repo, "long.md", "".join(f"{'words ' * 200}{i}\n" for i in range(2500)))
    for n in range(4):
        write(repo, f"{n}.md", "short")
    settle(index, repo)
    assert len(index.files["notes"]["long.md"].vectors) > 2000
    hits = index.search([1.0] + [0.0] * (profile.VECTOR_SIZE - 1), {"notes": ""}, "text", 5)
    assert len({h["path"] for h in hits}) == 5


def test_filters_agree_with_brute_force(tmp_path):
    rng = np.random.default_rng(0)
    index = make_index(tmp_path, lambda texts: (rng.normal(size=(len(texts), profile.VECTOR_SIZE)) * 7).tolist())
    repos = [make_repo(tmp_path / n, n, extensions=(".md", ".txt")) for n in ("one", "two")]
    for r in repos:
        for path in ("a.md", "docs/b.md", "docs/deep/c.txt", "docs2/d.md"):
            write(r, path, "line of text\n" * 400)
        settle(index, r)
    query = rng.normal(size=profile.VECTOR_SIZE)
    for folders, extensions in [({"one": ""}, []), ({"one": "docs", "two": ""}, []), ({"one": "", "two": "docs"}, [".txt"]), ({"two": "docs/deep"}, [])]:
        expected = {}
        for repo, path, blob in index.db.execute("SELECT repo, path, vector FROM entries"):
            if repo in folders and (not folders[repo] or path.startswith(folders[repo] + "/")) and (not extensions or path[-4:] in extensions):
                v = np.frombuffer(blob, dtype=np.float16).astype(np.float64)
                score = v @ query / np.linalg.norm(v) / np.linalg.norm(query)
                expected[repo, path] = max(score, expected.get((repo, path), -1))
        hits = index.search(query.tolist(), folders, "text", 50, extensions)
        assert [(h["repo"], h["path"]) for h in hits] == sorted(expected, key=expected.get, reverse=True)
        assert np.allclose([h["score"] for h in hits], sorted(expected.values(), reverse=True), atol=1e-3)


def test_a_vector_that_is_not_a_number_is_refused(repo, tmp_path):
    index = make_index(tmp_path, lambda texts: [[float("nan")] * profile.VECTOR_SIZE] * len(texts))
    write(repo, "a.md", "hello")
    with pytest.raises(ValueError, match="not a number"):
        settle(index, repo)
    assert index.counts("notes") == (0, 0)


def test_a_damaged_file_says_which_and_what_to_do(tmp_path):
    (tmp_path / f"{profile.INDEX}.db").write_bytes(b"junk" * 5000)
    with pytest.raises(RuntimeError, match=f"{profile.INDEX}.db is damaged .* Delete it"):
        make_index(tmp_path)


def test_the_same_profile_keeps_the_index_and_a_new_one_starts_over(repo, tmp_path, monkeypatch):
    index = make_index(tmp_path)
    write(repo, "a.md", "hello")
    settle(index, repo)
    assert make_index(tmp_path).pending(repo) == ([], [])
    monkeypatch.setattr(profile, "REVISION", "another")
    for reader in (make_index(tmp_path), make_index(tmp_path)):
        assert reader.counts("notes") == (0, 0) and stored_text(reader, repo) == {}


def test_a_full_disk_is_not_called_damage(tmp_path):
    index = make_index(tmp_path)
    assert "Delete it" not in index.explain(sqlite3.OperationalError("database or disk is full"))
    assert "private words" not in index.explain(sqlite3.OperationalError("Could not decode to UTF-8 column 'text' with text 'private words'"))
