import subprocess
import sys
import tomllib
from types import SimpleNamespace

import pytest

from n80 import cli, config, daemon, repos
from tests.rig import Embedder, make_index, make_repo, write

HAND_WRITTEN = '''# My notes about this file.
[repos.notes]
path = "~/notes"  # the big one

# Work.
[repos."my service"]
path = "/work/my service"
code = [".rs"]
'''


@pytest.fixture
def settings(tmp_path, monkeypatch):
    path = tmp_path / "config" / "config.toml"
    monkeypatch.setenv("N80_CONFIG", str(path))
    monkeypatch.setenv("N80_STATE", str(tmp_path / "state"))
    return path


@pytest.fixture
def cloned(tmp_path):
    repo = make_repo(tmp_path / "my-repo")
    for name in ("a.md", "b.txt", "src/lib.rs", "web/x.ts", "web/y.tsx", "data.csv"):
        write(repo, name, "x")
    return repo.root


def test_add_makes_the_config_and_finds_out_what_is_there(settings, cloned):
    added = repos.add(cloned / "src")  # Any folder of it will do.
    assert (added.repo.name, added.repo.root, added.repo.extensions, added.repo.code) == ("my-repo", cloned, [".md", ".txt"], [".rs", ".ts", ".tsx"])
    assert (added.text, added.code) == (2, 3)
    assert config.load().repos == {"my-repo": added.repo}


def test_what_the_caller_names_wins(settings, cloned):
    added = repos.add(cloned, name="mine", text=[".md"], code=[], exclude=["web/**"])
    assert config.load().repos["mine"] == added.repo and added.repo.code == [] and (added.text, added.code) == (1, 0)


def test_the_rest_of_the_file_stays_as_it_was_written(settings, cloned):
    settings.parent.mkdir()
    settings.write_text(HAND_WRITTEN)
    repos.add(cloned)
    assert settings.read_text().startswith(HAND_WRITTEN)
    assert repos.remove("my-repo") and settings.read_text() == HAND_WRITTEN
    assert repos.remove("notes")
    assert settings.read_text() == '# My notes about this file.\n\n# Work.\n[repos."my service"]\npath = "/work/my service"\ncode = [".rs"]\n'
    assert repos.remove("my service") and config.load().repos == {}
    assert not repos.remove("my service")


def test_a_file_that_cannot_be_edited_safely_is_left_alone(settings):
    settings.parent.mkdir()
    settings.write_text('repos = {notes = {path = "/a"}, other = {path = "/b"}}\n')
    with pytest.raises(repos.Refused, match="by hand"):
        repos.remove("notes")
    assert "notes" in settings.read_text()


def test_text_that_looks_like_a_header_is_not_one(settings):
    settings.parent.mkdir()
    text = '[repos.a]\npath = "/a"\nexclude = [\n"x",\n]\n\n[repos.b]\npath = "/b"\n'
    settings.write_text(text)
    repos.remove("a")
    assert tomllib.loads(settings.read_text()) == {"repos": {"b": {"path": "/b"}}}


@pytest.mark.parametrize("change, message", [
    ({"path": "missing"}, "no folder"), ({"path": "plain"}, "not a git repo"), ({"name": "a,b"}, "comma"), ({"name": ""}, "name")])
def test_add_refuses(settings, cloned, tmp_path, change, message):
    (tmp_path / "plain").mkdir()
    with pytest.raises(repos.Refused, match=message):
        repos.add(tmp_path / change["path"] if "path" in change else cloned, name=change.get("name"))
    assert not settings.exists()


def test_the_same_repo_or_name_twice_is_refused(settings, cloned, tmp_path):
    repos.add(cloned)
    with pytest.raises(repos.Refused, match="already .* as my-repo"):
        repos.add(cloned, name="again")
    other = make_repo(tmp_path / "x" / "my-repo")
    with pytest.raises(repos.Refused, match="--name"):
        repos.add(other.root)


def test_a_linked_config_stays_a_link(settings, cloned, tmp_path):
    settings.parent.mkdir()
    (tmp_path / "dotfiles.toml").write_text(HAND_WRITTEN)
    settings.symlink_to(tmp_path / "dotfiles.toml")
    repos.add(cloned)
    assert settings.is_symlink() and "my-repo" in (tmp_path / "dotfiles.toml").read_text()


def test_agents_that_add_at_the_same_moment_all_get_in(settings, tmp_path):
    roots = [make_repo(tmp_path / f"r{i}").root for i in range(8)]
    running = [subprocess.Popen([sys.executable, "-c", "import sys; from n80 import repos; repos.add(sys.argv[1])", str(r)]) for r in roots]
    assert [p.wait(30) for p in running] == [0] * 8
    assert set(config.load().repos) == {r.name for r in roots}


def test_forget_deletes_what_a_removed_repo_left_and_nothing_else(tmp_path):
    one, two = make_repo(tmp_path / "one", name="one"), make_repo(tmp_path / "two", name="two")
    for repo in (one, two):
        write(repo, "a.md", f"the secret of {repo.name}")
    index = make_index(tmp_path)
    worker = daemon.Worker(config.Config({"one": one, "two": two}), Embedder(), index)
    worker.answer({"command": "sync", "repos": [], "cwd": "/"})
    while worker.work(0.0) == 0.0:
        pass
    assert "still in the config" in worker.answer({"command": "forget", "repo": "one"})["error"]
    worker.configure(config.Config({"two": two}))
    assert worker.answer({"command": "forget", "repo": "one"}) == {"files": 1}
    assert index.counts("one") == (0, 0) and index.counts("two") == (1, 1) and "one" not in worker.known
    assert b"secret of one" not in index.path.read_bytes() + index.path.with_name(index.path.name + "-wal").read_bytes()
    assert b"secret of two" in index.path.read_bytes()
    assert worker.answer({"command": "forget", "repo": "one"}) == {"files": 0}


def run(monkeypatch, capsys, *words, answer=None):
    asked = []
    monkeypatch.setattr(cli, "request", lambda ask: asked.append(ask) or answer)
    monkeypatch.setattr(sys, "argv", ["n80", *words])
    return cli.main(), *capsys.readouterr(), asked


def test_the_command_adds_lists_and_removes(settings, cloned, monkeypatch, capsys):
    code, out, _, asked = run(monkeypatch, capsys, "repo", "add", str(cloned), "--code", "rs", answer={"queued": ["my-repo"]})
    assert code == 0 and "2 text" in out and "1 code" in out and (asked[0]["command"], asked[0]["repos"]) == ("sync", ["my-repo"])
    code, out, _, asked = run(monkeypatch, capsys, "repo", "list")
    assert code == 0 and "my-repo" in out and str(cloned) in out and ".rs" in out and not asked
    code, out, _, asked = run(monkeypatch, capsys, "repo", "remove", "my-repo", answer={"files": 3})
    assert code == 0 and "3 files" in out and (asked[0]["command"], asked[0]["repo"]) == ("forget", "my-repo")
    code, _, err, _ = run(monkeypatch, capsys, "repo", "remove", "my-repo", answer={"files": 0})
    assert code == 2 and "no repo my-repo" in err


def test_a_repo_is_removed_from_the_config_even_when_n80d_is_not_available(settings, cloned, monkeypatch, capsys):
    repos.add(cloned)

    def unavailable(ask):
        raise cli.Unavailable("down")
    monkeypatch.setattr(cli, "request", unavailable)
    monkeypatch.setattr(sys, "argv", ["n80", "repo", "remove", "my-repo"])
    assert cli.main() == 75 and "again" in capsys.readouterr().err
    assert config.load().repos == {}
