"""What one warm daemon answers: shape, filters, refusals and freshness."""
import json
import os
import re
import shutil
import unicodedata

import pytest

from conftest import git, wait_for

LONG = "# Bridges\n\n" + "\n\n".join(
    f"## Span {i}\n\n" + f"Suspension bridge number {i} hangs from steel cables over the river. " * 8
    for i in range(40)
) + "\n\n## Coda\n\nThe marmalade recipe needs seville oranges, sugar and patience.\n"

DISK = {
    "tea.md": "# Tea\n\nThe kettle whistles when water boils for the morning tea.\n",
    "sub/volcano.md": "# Volcano\n\nMagma rises through the crust and erupts as lava.\n",
    "sub/deep/penguin.txt": "Penguins huddle on the ice to keep warm in winter.\n",
    "subway/train.md": "# Metro\n\nCommuter trains run under the city every four minutes.\n",
    "two words/loan.md": "# Loan\n\nThe bank charges interest on the mortgage each month.\n",
    "long.md": LONG,
    "tool.py": "# magma, lava and volcano in a file type that is not configured\n",
}
INDEXED = set(DISK) - {"tool.py"}


def put(folder, path, text):
    f = folder / path
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(text) if isinstance(text, bytes) else f.write_text(text)
    return f


def filled(folder, files):
    for path, text in files.items():
        put(folder, path, text)
    git(folder, "add", "-A")
    git(folder, "commit", "-qm", "corpus")


@pytest.fixture(scope="module")
def n80(rigs):
    rig = rigs("srch")
    filled(rig.repo("main"), DISK)
    filled(rig.repo("other", extensions=[".rst"], exclude=["archive/**"]), {
        "sail.rst": "The mainsail is trimmed to catch the wind.\n",
        "readme.md": "The mainsail again, in a type this repo leaves out.\n",
        "archive/old.rst": "The mainsail of an archived boat.\n",
    })
    filled(rig.repo("lab"), {"seed.md": "# Seed\n\nA seed so the repo is never empty.\n"})
    filled(rig.repo("flee"), {"wander.md": "# Nomad\n\nCamels cross the desert at night.\n"})
    (rig.root / "main-two").mkdir()
    rig.search("warm up", "--in", "main,other,lab,flee")
    return rig


@pytest.fixture(scope="module")
def lab(n80):
    return n80.repos["lab"][0]


def paths(answer):
    return [h["path"] for h in answer["hits"]]


# the answer

def test_a_hit_carries_every_field_an_agent_needs(n80):
    answer = n80.search("volcanic eruption of molten rock", "--in", "main", "-k", "1")
    assert answer["notes"] == []
    [hit] = answer["hits"]
    score, key = hit.pop("score"), hit.pop("key")
    assert 0 < score <= 1 and re.fullmatch(r"[0-9a-f]{10}", key)
    summary = hit.pop("summary")
    assert "Magma rises" in summary
    assert hit == {
        "repo": "main", "path": "sub/volcano.md", "file": "main/sub/volcano.md",
        "kind": "text", "line": 1, "title": "Volcano",
        "text": DISK["sub/volcano.md"].strip(), "root": str(n80.repos["main"][0]),
    }


def test_text_output_names_the_file_line_and_a_key_that_show_accepts(n80):
    out = n80.ok("search", "volcanic eruption of molten rock", "--in", "main", "-k", "1")
    m = re.match(r"\d\.\d\d (\S+):(\d+)  Volcano  \[([0-9a-f]{10})\]\n", out)
    assert m, out
    assert m[1] == str(n80.repos["main"][0] / "sub/volcano.md") and m[2] == "1"
    shown = n80.ok("show", m[3])
    assert "main/sub/volcano.md:1" in shown and DISK["sub/volcano.md"].strip() in shown


@pytest.mark.parametrize("query,path", [
    ("boiling water for a hot drink", "tea.md"),
    ("birds staying warm in the cold", "sub/deep/penguin.txt"),
    ("home loan repayments", "two words/loan.md"),
    ("public transport underground", "subway/train.md"),
])
def test_the_best_match_by_meaning_is_first(n80, query, path):
    answer = n80.search(query, "--in", "main", "-k", "50")
    assert paths(answer)[0] == path
    scores = [h["score"] for h in answer["hits"]]
    assert scores == sorted(scores, reverse=True)


def test_every_configured_file_is_one_hit_however_long_it_is(n80):
    answer = n80.search("suspension bridge steel cables", "--in", "main", "-k", "50")
    assert sorted(paths(answer)) == sorted(INDEXED)
    assert paths(answer)[0] == "long.md"
    assert sum(p["path"] == "long.md" for p in n80.entries("main")) > 5, "the scenario needs many chunks"


def test_a_hit_in_a_long_file_is_its_matching_passage_at_its_real_line(n80):
    [hit] = n80.search("orange preserve ingredients", "--in", "main", "-k", "1")["hits"]
    assert hit["path"] == "long.md" and "marmalade" in hit["text"]
    lines = LONG.splitlines()
    marmalade = next(i for i, line in enumerate(lines, 1) if "marmalade" in line)
    assert 1 < hit["line"] <= marmalade
    assert hit["text"].splitlines()[0].strip() in lines[hit["line"] - 1]
    assert "marmalade" in n80.ok("show", hit["key"])


@pytest.mark.parametrize("k", [1, 3, 5])
def test_k_is_the_number_of_hits(n80, k):
    every = paths(n80.search("city", "--in", "main", "-k", "50"))
    assert paths(n80.search("city", "--in", "main", "-k", str(k))) == every[:k]


# which repo

def test_in_takes_a_list_and_searches_only_those(n80):
    answer = n80.search("wind in the sail", "--in", "main,other", "-k", "50")
    assert {(h["repo"], h["path"]) for h in answer["hits"]} == \
        {("main", p) for p in INDEXED} | {("other", "sail.rst")}
    assert answer["hits"][0]["file"] == "other/sail.rst"


@pytest.mark.parametrize("where", ["", "sub/deep"])
def test_in_defaults_to_the_repo_holding_the_working_directory(n80, where):
    answer = n80.search("lava", "-k", "50", cwd=n80.repos["main"][0] / where)
    assert {h["repo"] for h in answer["hits"]} == {"main"}
    assert set(paths(answer)) == INDEXED


@pytest.mark.parametrize("where", ["", "main-two"])
def test_outside_every_repo_is_refused_and_lists_the_valid_ones(n80, where):
    err = n80.refused("search", "lava", cwd=n80.root / where)
    assert all(name in err for name in n80.repos), err


@pytest.mark.parametrize("args", [
    ["search", "lava", "--in", "nope"], ["search", "lava", "--in", "main,nope"],
    ["search", "lava", "--in", "Main"], ["sync", "nope"], ["sync", "main", "nope"],
])
def test_an_unknown_repo_is_refused_and_lists_the_valid_ones(n80, args):
    err = n80.refused(*args)
    assert all(name in err for name in n80.repos), err


# filters

@pytest.mark.parametrize("args,expected", [
    (["--under", "sub"], {"sub/volcano.md", "sub/deep/penguin.txt"}),
    (["--under", "sub/"], {"sub/volcano.md", "sub/deep/penguin.txt"}),
    (["--under", "sub/deep"], {"sub/deep/penguin.txt"}),
    (["--under", "two words"], {"two words/loan.md"}),
    (["--ext", "txt"], {"sub/deep/penguin.txt"}),
    (["--ext", ".md"], INDEXED - {"sub/deep/penguin.txt"}),
    (["--under", "sub", "--ext", "md"], {"sub/volcano.md"}),
], ids=str)
def test_a_filter_keeps_exactly_the_files_it_names(n80, args, expected):
    assert set(paths(n80.search("lava", "--in", "main", "-k", "50", *args))) == expected


# refusals

@pytest.mark.parametrize("args", [
    [], ["search"], ["frobnicate"], ["search", "x", "--in", "main", "--bogus"],
    ["search", "x", "--in", "main", "-k", "abc"], ["search", "x", "--in", "main", "-k", "0"],
    ["search", "x", "--in", "main", "-k", "-1"], ["show"], ["show", "ffffffffff"], ["show", "zz zz"],
    ["show", ""],
], ids=str)
def test_a_wrong_request_exits_2_with_a_reason(n80, args):
    n80.refused(*args)


# status and sync

def test_status_counts_are_what_the_index_holds(n80):
    answer, repos = n80.status()
    assert set(repos) == set(n80.repos)
    assert answer["pid"] in n80.daemons()
    for name in ("main", "other"):
        held = n80.entries(name)
        got = {k: repos[name][k] for k in ("files", "entries", "pending", "fault")}
        assert got == {"files": len({e["path"] for e in held}), "entries": len(held),
                       "pending": 0, "fault": ""}, name
    text = n80.ok("status")
    assert all(name in text for name in n80.repos)


def test_sync_indexes_in_the_background_without_a_search(n80, lab):
    put(lab, "synced.md", "Syncing alone brings in the walrus.\n")
    n80.ok("sync", "lab")
    wait_for(lambda: any(p["path"] == "synced.md" and "walrus" in p["text"] for p in n80.entries("lab")),
             10, "sync to index a new file")


# freshness

def test_an_untracked_file_is_found_and_an_ignored_one_is_not(n80, lab):
    put(lab, ".gitignore", "secret*.md\nbuild/\n")
    put(lab, "untracked.md", "Untracked okapi.\n")
    put(lab, "secret.md", "Ignored okapi.\n")
    put(lab, "build/out.md", "Built okapi.\n")
    n80.fresh("lab", lambda h: "untracked.md" in h and not {"secret.md", "build/out.md"} & set(h), "ignore rules")


def test_a_file_that_becomes_ignored_leaves_the_answers(n80, lab):
    put(lab, "private.md", "Private narwhal.\n")
    n80.fresh("lab", lambda h: "private.md" in h, "before")
    with open(lab / ".gitignore", "a") as f:
        f.write("private.md\n")
    n80.fresh("lab", lambda h: "private.md" not in h, "now ignored")
    assert not [p for p in n80.entries("lab") if p["path"] == "private.md"]


@pytest.mark.parametrize("keep_mtime", [False, True], ids=["new mtime", "same mtime"])
def test_an_edit_of_the_same_size_is_seen(n80, lab, keep_mtime):
    f = put(lab, "same.md", "The colour is crimson.\n")
    old = f.stat()
    n80.fresh("lab", lambda h: "crimson" in h["same.md"]["text"], "before")
    f.write_text("The colour is emerald.\n")
    assert f.stat().st_size == old.st_size
    if keep_mtime:
        os.utime(f, ns=(old.st_atime_ns, old.st_mtime_ns))
    n80.fresh("lab", lambda h: "emerald" in h["same.md"]["text"], "edited")
    assert [p["text"] for p in n80.entries("lab") if p["path"] == "same.md"] == ["The colour is emerald."]


def test_a_rename_moves_the_hit(n80, lab):
    f = put(lab, "before.md", "Renamed platypus.\n")
    n80.fresh("lab", lambda h: "before.md" in h, "before")
    f.rename(lab / "after.md")
    n80.fresh("lab", lambda h: "after.md" in h and "before.md" not in h, "renamed")


def test_a_deleted_tracked_file_leaves_the_answers_and_the_index(n80, lab):
    f = put(lab, "doomed.md", "Doomed dodo.\n")
    git(lab, "add", "doomed.md")
    n80.fresh("lab", lambda h: "doomed.md" in h, "before")
    f.unlink()
    n80.fresh("lab", lambda h: "doomed.md" not in h, "deleted")
    assert not [p for p in n80.entries("lab") if p["path"] == "doomed.md"]


def test_a_file_that_shrinks_leaves_no_old_passages(n80, lab):
    f = put(lab, "shrink.md", LONG)
    n80.fresh("lab", lambda h: "shrink.md" in h, "before")
    f.write_text("Only a haiku now.\n")
    n80.fresh("lab", lambda h: h["shrink.md"]["text"] == "Only a haiku now.", "shrunk")
    assert [p["text"] for p in n80.entries("lab") if p["path"] == "shrink.md"] == ["Only a haiku now."]
    f.write_text("")
    n80.fresh("lab", lambda h: "shrink.md" not in h, "emptied")


def test_a_file_replaced_by_a_folder_and_back(n80, lab):
    f = put(lab, "swap.md", "Swap as a file.\n")
    n80.fresh("lab", lambda h: "swap.md" in h, "file")
    f.unlink()
    put(lab, "swap.md/inner.md", "Swap as a folder.\n")
    n80.fresh("lab", lambda h: "swap.md/inner.md" in h and "swap.md" not in h, "folder")
    shutil.rmtree(lab / "swap.md")
    put(lab, "swap.md", "Swap as a file again.\n")
    n80.fresh("lab", lambda h: "again" in h["swap.md"]["text"] and "swap.md/inner.md" not in h, "file again")


def test_switching_branch_changes_the_answers(n80, lab):
    put(lab, "branch.md", "On the first branch, a heron.\n")
    git(lab, "add", "branch.md")
    git(lab, "commit", "-qm", "heron")
    git(lab, "checkout", "-qb", "second")
    put(lab, "branch.md", "On the other branch, a stork.\n")
    git(lab, "commit", "-qam", "stork")
    n80.fresh("lab", lambda h: "stork" in h["branch.md"]["text"], "second branch")
    git(lab, "checkout", "-q", "-")
    n80.fresh("lab", lambda h: "heron" in h["branch.md"]["text"], "first branch")


def test_identical_files_are_separate_hits(n80, lab):
    for name in ("twin-a.md", "twin-b.md"):
        put(lab, name, "Twin text about an axolotl.\n")
    hits = n80.fresh("lab", lambda h: {"twin-a.md", "twin-b.md"} <= set(h), "twins")
    assert hits["twin-a.md"]["key"] != hits["twin-b.md"]["key"]


NAMES = ["with space.md", "naïve-日本語-🦉.md", "new\nline.md", "tab\there.md", 'quote"d.md', "it's.md",
         "back\\slash.md", "-dash.md", "[glob]*.md", ":(top)magic.md", ".hidden.md", "UPPER.MD"]


@pytest.mark.parametrize("tracked", [False, True], ids=["untracked", "tracked"])
def test_unusual_names_come_back_exactly(n80, lab, tracked):
    for i, name in enumerate(NAMES):
        put(lab, f"names/{name}", f"File number {i} has an unusual name. {tracked}\n")
    if tracked:
        git(lab, "add", "names")

    def exact(hits):
        found = {unicodedata.normalize("NFC", p): h for p, h in hits.items()}
        wrong = [n for i, n in enumerate(NAMES[:-1])
                 if f"number {i} has" not in found.get(f"names/{n}", {}).get("text", "")
                 or str(tracked) not in found[f"names/{n}"]["text"]]
        assert not wrong, f"missing or stale: {wrong}"
        return True
    n80.fresh("lab", exact, "unusual names")
    n80.ok("search", "unusual name", "--in", "lab", "-k", "50")


def test_files_that_hold_no_text_do_not_break_the_others(n80, lab):
    put(lab, "odd/empty.md", "")
    put(lab, "odd/blank.md", "\n  \n")
    put(lab, "odd/nul.md", b"\x00\xff\xfe\x80" * 50)
    put(lab, "odd/latin.md", "Caf\xe9 with an accent.\n".encode("latin-1"))
    (lab / "odd/dangling.md").symlink_to("nowhere.md")
    put(lab, "odd/good.md", "The good file beside them.\n")
    hits = n80.fresh("lab", lambda h: "odd/good.md" in h, "odd files")
    assert not {"odd/empty.md", "odd/blank.md", "odd/dangling.md"} & set(hits)
    assert "with an accent" in hits["odd/latin.md"]["text"]
    assert n80.status()[1]["lab"]["pending"] == 0, "a file that cannot be indexed is pending for ever"


def test_a_file_that_cannot_be_read_is_noted_and_the_rest_still_answers(n80, lab):
    f = put(lab, "locked.md", "Readable at first, a lynx.\n")
    n80.fresh("lab", lambda h: "locked.md" in h, "before")
    f.write_text("Changed, then locked.\n")
    f.chmod(0)
    try:
        answer = n80.search("lynx", "--in", "lab", "-k", "200")
        hits = {h["path"]: h["text"] for h in answer["hits"]}
        assert "seed.md" in hits
        assert "lynx" not in hits.get("locked.md", "") or answer["notes"], "stale text and no note"
    finally:
        f.chmod(0o644)
        f.unlink()


# a repo that goes away. Last, because it empties `flee`.

def test_a_vanished_repo_is_noted_spares_the_others_and_comes_back(n80):
    folder = n80.repos["flee"][0]
    away = n80.root / "away"
    folder.rename(away)
    out = n80.ok("search", "camels", "--in", "flee,main")
    assert re.search(r"^note: .*flee", out, re.M) and "/main/" in out, out
    answer = n80.search("camels", "--in", "flee,main", "-k", "50")
    assert INDEXED <= set(paths(answer)) and any("flee" in n for n in answer["notes"])
    assert "flee" in n80.status()[1]["flee"]["fault"]
    assert paths(n80.search("tea", "--in", "main", "-k", "1")) == ["tea.md"]
    away.rename(folder)
    hits = n80.fresh("flee", lambda h: set(h) == {"wander.md"}, "folder is back")
    assert "Camels" in hits["wander.md"]["text"]
