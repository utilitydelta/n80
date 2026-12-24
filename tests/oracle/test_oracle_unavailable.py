"""When n80 cannot answer at all: exit 75, a pointer to rg, never a traceback."""
import subprocess

import pytest

from conftest import Rig

CASES = ["broken toml", "missing config", "index is junk", "index is junk after its header", "relative config"]


def damage(rig, keep):
    """A real index file, then junk over all but its first `keep` bytes while no daemon runs."""
    rig.ok("status")
    rig.kill()
    size = rig.index.stat().st_size
    assert size > 1000, "the scenario needs an index file"
    with open(rig.index, "r+b") as f:
        f.seek(keep)
        f.write(b"junk" * (size // 4))
    for tail in ("-wal", "-shm"):  # or its log would put good pages back
        rig.index.with_name(rig.index.name + tail).unlink(missing_ok=True)


@pytest.fixture(scope="module")
def outcomes():
    """Started together: a daemon that cannot start is waited for, for about 30 s each."""
    rigs, calls = {}, {}
    for i, case in enumerate(CASES):
        rig = rigs[case] = Rig(f"un{i}")
        (rig.repo("notes") / "a.md").write_text("A note.\n")
    rigs["broken toml"].config.write_text("repos = [\n")
    rigs["missing config"].config.unlink()
    try:
        damage(rigs["index is junk"], keep=0)
        damage(rigs["index is junk after its header"], keep=100)
        for case in CASES[:-1]:
            calls[case] = rigs[case].start("search", "a note", "--in", "notes")
        rig = rigs["relative config"]
        calls["relative config"] = rig.start("status", cwd=rig.root, N80_CONFIG="c.toml")
        done = {}
        for case, p in calls.items():
            out, err = p.communicate(timeout=60)
            done[case] = subprocess.CompletedProcess(case, p.returncode, out, err)
        yield done
    finally:
        for p in calls.values():
            p.kill()
        for rig in rigs.values():
            rig.close()


@pytest.mark.parametrize("case", CASES[:-1])
def test_a_daemon_that_cannot_start_means_exit_75_use_rg(outcomes, case):
    p = outcomes[case]
    assert p.returncode == 75, (p.returncode, p.stdout, p.stderr)
    assert p.stdout == "" and "rg" in p.stderr and "Traceback" not in p.stderr, p.stderr


def test_a_relative_n80_config_is_relative_to_the_caller(outcomes):
    p = outcomes["relative config"]
    assert p.returncode == 0 and "notes" in p.stdout, (p.returncode, p.stdout, p.stderr)


def test_a_state_folder_too_long_for_a_socket_uses_a_contract_exit_code():
    rig = Rig("long")
    try:
        rig.repo("notes")
        rig.state = rig.root / ("x" * 110)
        p = rig.run("status")
        assert p.returncode in (0, 2, 75), (p.returncode, p.stderr[-300:])
        assert "Traceback" not in p.stderr
    finally:
        rig.close()
