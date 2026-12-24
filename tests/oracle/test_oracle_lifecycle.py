"""The daemon's life: many callers, too many callers, SIGKILL, idle exit."""
import random
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from conftest import git, wait_for

FILES = 90
FILLER = "The minutes record who spoke, what was agreed and which question stayed open. " * 14


def fill(folder, edition, files=FILES):
    for i in range(files):
        (folder / f"n{i:03}.md").write_text(f"# Note {i}\n\nEdition {edition}, number {i}. {FILLER}\n")


def timed(rig, *args):
    began = time.monotonic()
    p = rig.run(*args)
    return p, time.monotonic() - began


def burst(rig, callers):
    with ThreadPoolExecutor(callers) as pool:
        return list(pool.map(lambda i: timed(rig, "search", f"note {i}", "--in", "notes", "-k", "1"),
                             range(callers)))


@pytest.fixture
def small(rigs):
    rig = rigs("many")
    (rig.repo("notes") / "a.md").write_text("# Note\n\nOne short note.\n")
    return rig


def test_simultaneous_cold_callers_share_one_daemon_and_all_get_answers(small):
    results = burst(small, 24)
    bad = [(p.returncode, p.stdout, p.stderr) for p, _ in results if p.returncode or "a.md" not in p.stdout]
    assert not bad, bad[:3]
    pids = small.daemons()
    assert len(pids) == 1
    assert small.status()[0]["pid"] == pids[0]
    assert (small.state / "n80d.log").read_text().count(" ready") == 1, "more than one daemon served"


def test_beyond_32_waiting_the_rest_are_told_busy_at_once(small):
    small.ok("status")  # up, with the model not loaded, so the first searches wait for it
    results = burst(small, 60)
    answered = [t for p, t in results if p.returncode == 0]
    busy = [(p, t) for p, t in results if p.returncode == 75]
    assert len(answered) + len(busy) == 60, [p for p, _ in results if p.returncode not in (0, 75)][:3]
    # One more than 32 may be in service rather than waiting.
    assert 32 <= len(answered) <= 34, f"{len(answered)} answered, {len(busy)} busy"
    for p, _ in busy:
        assert "busy" in p.stderr and "rg" in p.stderr and p.stdout == "", p
    assert max(t for _, t in busy) < min(answered), "a busy caller waited as long as a served one"
    assert "a.md" in small.ok("search", "note", "--in", "notes"), "the next call works"


def assert_claims_are_true(rig):
    """Nothing serves after a kill, so the index holds still. What a new daemon then claims
    before it can have indexed anything (the model takes seconds) has to be there."""
    time.sleep(0.5)
    entries = rig.entries("notes")
    held = {p["path"] for p in entries}
    answer, repos = rig.status()
    assert answer["model"] == "not loaded", "too late to compare"
    claim = repos["notes"]
    assert claim["files"] <= len(held), f"claims {claim['files']} files, the index holds {len(held)}"
    assert claim["entries"] <= len(entries), f"claims {claim['entries']} entries, the index holds {len(entries)}"
    return entries, claim


def test_sigkill_while_indexing_loses_nothing_and_claims_nothing_false(rigs):
    rig = rigs("kill")
    folder = rig.repo("notes")
    fill(folder, "one")

    def edition(name):
        return {p["path"] for p in rig.entries("notes") if f"Edition {name}," in p["text"]}

    # first index
    rig.ok("sync", "notes")
    wait_for(lambda: len(edition("one")) >= 5, 30, "indexing to begin", every=0.05)
    assert rig.kill()
    entries, claim = assert_claims_are_true(rig)
    assert 0 < len({p["path"] for p in entries}) < FILES, "the kill missed the indexing"
    assert claim["pending"] == FILES - claim["files"], claim

    # A refresh is capped, the shortfall is noted, and the rest carries on by itself.
    rig.search("warm the model", "--in", "notes")
    wait_for(lambda: len(edition("one")) == FILES, 60, "background indexing to finish")
    wait_for(lambda: rig.status()[1]["notes"]["pending"] == 0, 10, "pending to reach 0")

    # Every file edited: old entries are replaced while the kill lands.
    fill(folder, "two")
    p, took = timed(rig, "search", "who spoke", "--in", "notes", "-k", "200")
    assert p.returncode == 0 and "note:" in p.stdout, (took, p.stdout[-300:], p.stderr)
    assert took < 9, f"about 5 s of refresh, but the answer took {took:.1f}s"
    assert 0 < len(edition("two")) < FILES, "the kill missed the re-index"
    assert rig.kill()
    entries, claim = assert_claims_are_true(rig)
    renewed = len(edition("two"))
    assert claim["pending"] >= FILES - renewed, f"{claim} but only {renewed} files are up to date"

    rig.search("who spoke", "--in", "notes")
    wait_for(lambda: len(edition("two")) == FILES and not edition("one"), 60, "re-index to finish")
    answer = rig.search("who spoke", "--in", "notes", "-k", "200")
    assert answer["notes"] == [] and len(answer["hits"]) == FILES
    assert all("Edition two," in h["text"] for h in answer["hits"])
    state, repos = rig.status()
    held = rig.entries("notes")
    assert (repos["notes"]["files"], repos["notes"]["entries"], repos["notes"]["pending"]) == \
        (FILES, len(held), 0)
    assert 0 < state["peak_gb"] <= state["limit_gb"]


def test_it_finishes_background_work_before_it_exits_idle_and_then_comes_back(rigs):
    rig = rigs("idle", idle=2)
    folder = rig.repo("notes")
    fill(folder, "one", files=25)
    rig.ok("sync", "notes")
    [pid] = rig.daemons()
    wait_for(lambda: not rig.daemons(), 40, "the idle exit")
    assert len({p["path"] for p in rig.entries("notes")}) == 25, "it exited with work left"
    _, repos = rig.status()
    assert repos["notes"]["files"] == 25 and repos["notes"]["pending"] == 0
    assert rig.daemons() and rig.daemons() != [pid]
    wait_for(lambda: not rig.daemons(), 15, "the second idle exit")


def test_the_callers_git_environment_does_not_reach_the_index(rigs):
    """A shell that manages dotfiles, or an alias with --git-dir and --work-tree, exports these."""
    rig = rigs("hook")
    folder = rig.repo("notes")
    fill(folder, "one", files=3)
    elsewhere = rig.root / "elsewhere"
    elsewhere.mkdir()
    git(elsewhere, "init", "-q")
    (elsewhere / "x.md").write_text("x\n")
    git(elsewhere, "add", "x.md")
    _, repos = rig.status(GIT_DIR=str(elsewhere / ".git"),
                          GIT_WORK_TREE=str(elsewhere))
    assert (repos["notes"]["pending"], repos["notes"]["fault"]) == (3, "")


SECTION = "Edition {e}, file {i}, section {s}, records who spoke and what was agreed. "


def paged(i, edition, sections):
    """Every sentence names its edition, so a passage always shows which version it is from."""
    return f"# File {i}\n\n" + "\n\n".join(
        f"## Section {s}\n\n" + SECTION.format(e=edition, i=i, s=s) * 14 for s in range(sections)) + "\n"


def stored_files(rig):
    """{path: [(n, line, title, text)]}, and no file recorded without its passages or the reverse."""
    files, entries = rig.rows()
    found = {}
    for e in entries:
        found.setdefault(e["path"], []).append((e["n"], e["line"], e["title"], e["text"]))
    assert sorted(f["path"] for f in files) == sorted(found), "file records and passages disagree"
    return found


def test_sigkill_at_random_moments_never_leaves_a_mix_of_two_versions(rigs):
    rig = rigs("mix")
    folder = rig.repo("notes")
    count, kills = 16, 5
    # Editions alternate between long and short, so a mix also shows as a wrong number of passages.
    names = [f"e{c}{c}" for c in "abcdefgh"]
    shape = [6, 3]

    def write(r):
        for i in range(count):
            (folder / f"f{i:02}.md").write_text(paged(i, names[r], shape[r % 2]))

    def all_are(name):
        return lambda hits: len(hits) == count and all(f"Edition {name}," in h["text"] for h in hits.values())

    # What a whole file looks like, from two undisturbed passes. The second one is also timed, warm.
    whole = {}
    for r in (0, 1):
        write(r)
        began = time.monotonic()
        rig.fresh("notes", all_are(names[r]), f"edition {names[r]}", timeout=90)
        took = time.monotonic() - began
        whole[r] = stored_files(rig)
        assert len(whole[r]) == count
        assert all(len(v) > 1 for v in whole[r].values()), "the scenario needs several passages a file"
        assert all(f"Edition {names[r]}," in e[3] for v in whole[r].values() for e in v)
    assert len(whole[0]["f00.md"]) != len(whole[1]["f00.md"]), "the editions must differ in length"

    def version(path, held):
        for r, name in enumerate(names):
            if held == [(n, line, title, text.replace(names[r % 2], name))
                        for n, line, title, text in whole[r % 2][path]]:
                return r
        raise AssertionError(f"{path} is no whole version: " + repr([(n, t[:70]) for n, _, _, t in held]))

    seed = random.randrange(10**6)
    dice = random.Random(seed)
    landed = []
    for r in range(2, 2 + kills):
        write(r)
        rig.ok("sync", "notes")
        # Spread over the re-index, random within each part of it.
        time.sleep((r - 2 + dice.random()) / kills * took)
        assert rig.kill(), "the daemon was gone before the kill"
        held = stored_files(rig)
        assert len(held) == count, f"seed {seed}: files were lost: {len(held)} of {count}"
        versions = [version(path, entries) for path, entries in held.items()]
        assert set(versions) <= {r - 1, r}, f"seed {seed}: {versions}"
        renewed = versions.count(r)
        landed.append(renewed)
        claim = rig.status()[1]["notes"]
        assert claim["pending"] >= count - renewed, f"seed {seed}: {claim}, but {renewed} are up to date"
        rig.fresh("notes", all_are(names[r]), f"recovery from kill {r - 1}, seed {seed}", timeout=90)
        assert {version(path, entries) for path, entries in stored_files(rig).items()} == {r}
    print(f"seed {seed}: files renewed at each kill, of {count}: {landed}")
    assert any(0 < n < count for n in landed), f"seed {seed}: no kill landed inside a re-index: {landed}"


def openers(rig):
    """{pid: parent} of the processes that hold the index file open."""
    p = subprocess.run(["lsof", "-FpR", str(rig.index)], capture_output=True, text=True)
    found = {}
    for line in p.stdout.splitlines():
        if line[0] == "p":
            pid = int(line[1:])
            found[pid] = None
        elif line[0] == "R":
            found[pid] = int(line[1:])
    return found


def strangers(family, pid):
    """Neither the daemon nor its own fork, caught on the way to running git."""
    return {p: parent for p, parent in family.items() if p != pid and parent != pid}


def test_many_agents_at_once_share_one_daemon_with_no_lock_errors(rigs):
    rig = rigs("agents")
    folder = rig.repo("notes")
    fill(folder, "one", files=12)
    calls = [["search", "who spoke", "--in", "notes", "-k", "3"], ["status", "--json"], ["sync", "notes"]]
    agents = 24

    def wave(edition=None):
        """Every agent calls at the same moment, while the notes are being rewritten."""
        gate = threading.Barrier(agents)

        def agent(i):
            gate.wait()
            if edition and i < 12:
                (folder / f"n{i:03}.md").write_text(f"# Note {i}\n\nEdition {edition}, number {i}. {FILLER}\n")
            return i, rig.run(*calls[i % 3], timeout=90)
        with ThreadPoolExecutor(agents) as pool:
            jobs = [pool.submit(agent, i) for i in range(agents)]
            seen = []
            while not all(j.done() for j in jobs):
                seen.append((rig.family(), openers(rig)))
            return [j.result() for j in jobs], seen

    def all_answered(results):
        for i, p in results:
            assert p.returncode == 0, (calls[i % 3], p.returncode, p.stdout[-300:], p.stderr[-300:])
            assert "locked" not in (p.stdout + p.stderr).lower(), (calls[i % 3], p.stdout, p.stderr)
            if i % 3 == 0:
                assert "/notes/n0" in p.stdout, p.stdout

    results, _ = wave()  # cold: the first callers also have to start it
    all_answered(results)
    [pid] = rig.daemons()
    for edition in ("two", "three", "four"):
        results, seen = wave(edition)
        all_answered(results)
        forks = [{p: parent for p, parent in who.items() if p != pid} for sample in seen for who in sample]
        print("strays, as pid: parent, of n80d", pid, [f for f in forks if f])
        assert seen and all(pid in family for family, _ in seen), f"{pid} went away: {seen}"
        others = [family for family, _ in seen if strangers(family, pid)]
        assert not others, f"not only {pid}, as pid: parent: {others}"
        others = [who for _, who in seen if strangers(who, pid)]
        assert not others, f"not only {pid} opened the index, as pid: parent: {others}"
    last = openers(rig)
    assert pid in last and not strangers(last, pid), f"not only {pid} has the index open, as pid: parent: {last}"
    last = rig.family()
    assert pid in last and not strangers(last, pid), f"not only {pid}, as pid: parent: {last}"
    log = (rig.state / "n80d.log").read_text()
    assert log.count(" ready") == 1 and "locked" not in log.lower(), log[-1000:]
    rig.fresh("notes", lambda h: len(h) == 12 and all("Edition four," in x["text"] for x in h.values()),
              "after the crowd", timeout=60)
