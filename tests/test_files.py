import os
import subprocess

import pytest

from n80 import files


@pytest.fixture
def repo(tmp_path):
    subprocess.run(["git", "init", "-q", tmp_path], check=True)
    (tmp_path / ".gitignore").write_text("ignored.md\n")
    for name in ("tracked.md", "deleted.md", "ignored.md", ".index.md", "code.rs", "sp ace\u00e9.md"):
        (tmp_path / name).write_text(name)
    subprocess.run(["git", "-C", tmp_path, "add", "tracked.md", "deleted.md"], check=True)
    (tmp_path / "deleted.md").unlink()
    (tmp_path / "link.md").symlink_to("tracked.md")
    return tmp_path


def test_lists_what_is_on_disk_including_files_git_has_not_seen(repo):
    assert set(files.listing(repo, [".md"])) == {"tracked.md", "sp ace\u00e9.md"}


def test_a_folder_that_is_not_a_repo_is_an_error_not_an_empty_listing(tmp_path):
    with pytest.raises(files.ListingFailed, match="not a git repository"):
        files.listing(tmp_path, [".md"])


def test_an_edit_that_keeps_the_size_and_restores_the_mtime_is_still_a_change(repo):
    before = files.listing(repo, [".md"])
    modified = (repo / "tracked.md").stat().st_mtime_ns
    (repo / "tracked.md").write_text("TRACKED.md")
    os.utime(repo / "tracked.md", ns=(modified, modified))
    assert files.diff(before, files.listing(repo, [".md"])) == files.Diff(gone=[], changed=["tracked.md"])


@pytest.mark.parametrize("name, stored, disk, gone, changed", [
    ("nothing moved", {"a": (1, 1)}, {"a": (1, 1)}, [], []),
    ("new file", {}, {"a": (1, 1)}, [], ["a"]),
    ("deleted file", {"a": (1, 1)}, {}, ["a"], []),
    ("older time than the one stored", {"a": (1, 9)}, {"a": (1, 3)}, [], ["a"]),
    ("newest change first", {}, {"a": (1, 1), "b": (1, 5)}, [], ["b", "a"]),
])
def test_diff(name, stored, disk, gone, changed):
    assert files.diff(stored, disk) == files.Diff(gone, changed), name


def test_excluded_folders_are_not_listed(repo):
    (repo / "archive/deep").mkdir(parents=True)
    (repo / "archive/deep/old.md").write_text("old")
    (repo / "kept.md").write_text("kept")
    assert "archive/deep/old.md" in files.listing(repo, [".md"])
    listed = files.listing(repo, [".md"], ["archive/**"])
    assert "archive/deep/old.md" not in listed and "kept.md" in listed


def test_no_extensions_means_no_files(repo):
    (repo / "a.md").write_text("a")
    assert files.listing(repo, []) == {}
