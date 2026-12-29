import re
import shlex
from pathlib import Path

import pytest

from n80 import cli, skill

ROOT = Path(__file__).parent.parent


@pytest.fixture(autouse=True)
def no_agent(monkeypatch):
    for name in skill.CLAUDE_ENV + skill.AGENTS_ENV:
        monkeypatch.delenv(name, raising=False)


def places(folder):
    return sorted(str(p.relative_to(folder)) for p in folder.rglob("SKILL.md"))


CLAUDE, AGENTS = ".claude/skills/n80/SKILL.md", ".agents/skills/n80/SKILL.md"


@pytest.mark.parametrize("there, target, expected", [
    ([], "auto", [AGENTS, CLAUDE]), ([".claude/"], "auto", [CLAUDE]), ([".agents/"], "auto", [AGENTS]), ([".claude/", ".agents/"], "auto", [AGENTS, CLAUDE]),
    (["CLAUDE.md"], "auto", [CLAUDE]), (["AGENTS.md"], "auto", [AGENTS]), ([".claude/", "AGENTS.md"], "auto", [CLAUDE]),
    ([".claude/"], "agents", [AGENTS]), ([".agents/"], "claude", [CLAUDE]), ([".claude/"], "all", [AGENTS, CLAUDE])])
def test_it_goes_where_the_agents_of_this_repo_look(tmp_path, there, target, expected):
    for name in there:
        (tmp_path / name).mkdir() if name.endswith("/") else (tmp_path / name).touch()
    written = skill.install(tmp_path, target)
    assert places(tmp_path) == expected and sorted(str(p.relative_to(tmp_path)) for p in written) == expected


def test_an_agent_that_runs_it_in_a_bare_repo_gets_its_own_kind(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDECODE", "1")
    skill.install(tmp_path)
    assert places(tmp_path) == [CLAUDE]


def test_a_link_inside_the_repo_is_followed_and_written_once(tmp_path):
    (tmp_path / ".claude/skills/n80").mkdir(parents=True)
    (tmp_path / ".agents/skills").mkdir(parents=True)
    (tmp_path / ".agents/skills/n80").symlink_to("../../.claude/skills/n80")
    assert len(skill.install(tmp_path)) == 1 and (tmp_path / ".agents/skills/n80").is_symlink()


@pytest.mark.parametrize("target", ["../outside", "/nowhere/else"])
def test_a_link_that_leaves_the_repo_is_refused_before_anything_is_written(tmp_path, target):
    (tmp_path / "outside").mkdir()
    repo = tmp_path / "repo"
    (repo / ".claude/skills").mkdir(parents=True)
    (repo / ".agents").symlink_to(target)
    with pytest.raises(skill.Refused, match="outside"):
        skill.install(repo, "all")
    assert places(tmp_path) == []


def test_the_repos_to_search_are_written_in(tmp_path):
    [path] = skill.install(tmp_path, "claude", ["engine", "wiki"])
    assert "--in engine,wiki" in path.read_text() and "--in engine,wiki" in skill.pointer(["engine", "wiki"])
    skill.install(tmp_path, "claude")
    assert "engine" not in path.read_text() and "n80 repo list" in path.read_text()


def test_it_starts_the_way_agents_need_it():
    text = skill.text()
    assert text.startswith("---\nname: n80\ndescription: ") and text.count("\n---\n") == 1


@pytest.mark.parametrize("text", [skill.text(["a", "b"]), skill.pointer(["a"]), (ROOT / "README.md").read_text()], ids=["skill", "pointer", "readme"])
def test_every_command_that_is_written_down_is_one_that_works(text):
    found = re.findall(r"^(n80 (?:(?:search|code|show|sync|status|service|repo|skill|antigravity) .*?|mcp))(?:\s+#.*)?$|`(n80 (?:(?:search|code|show|sync|status|service|repo|skill|antigravity) [^`]*|mcp))`", text, re.M)
    commands = [a or b for a, b in found]
    assert commands
    for command in commands:
        cli.parser().parse_args(shlex.split(command)[1:])
