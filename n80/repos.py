"""Add and remove repos in the config file. Comments and everything else somebody wrote there stay as they are."""

import json
import os
import re
import tomllib
from pathlib import Path
from typing import NamedTuple

from n80 import config, files, machine

CODE = [".rs", ".ts", ".tsx", ".js", ".jsx", ".go", ".py", ".cs"]  # What `c80 outline` reads in a folder.
TEXT = [".md", ".txt"]


class Refused(Exception):
    pass


class Added(NamedTuple):
    repo: config.Repo
    text: int  # files
    code: int


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8") if path.exists() else ""


def _write(path: Path, text: str, expected: dict):
    """Only if it means what was intended. The file may be written in a way that this module does not know."""
    try:
        right = tomllib.loads(text).get("repos", {}) == expected
    except tomllib.TOMLDecodeError:
        right = False
    if not right:
        raise Refused(f"{path} is not laid out as one [repos.NAME] table after another, so change it by hand")
    path = path.resolve()  # A link to somebody's dotfiles stays a link.
    new = path.with_name(f"{path.name}.{os.getpid()}")
    new.write_text(text, encoding="utf-8")
    if path.exists():
        new.chmod(path.stat().st_mode & 0o777)
    new.replace(path)


def _locked():
    lock = open(config.state_dir() / "config.lock", "a+")
    machine.lock_file(lock, blocking=True)
    return lock


def _short(path: Path) -> str:
    home = Path.home()
    return f"~/{path.relative_to(home)}" if path.is_relative_to(home) and path != home else str(path)


def add(folder: Path | str, name: str | None = None, text: list[str] | None = None, code: list[str] | None = None, exclude: list[str] = []) -> Added:
    folder = Path(folder).expanduser()
    if not folder.is_dir():
        raise Refused(f"no folder {folder}")
    if not (root := files.root_of(folder)):
        raise Refused(f"{folder} is not a git repo, and n80 takes the list of files from git")
    name = root.name if name is None else name.strip()
    if not name or "," in name:
        raise Refused("a repo needs a name without a comma. Give it one with --name")
    counts = {e: 0 for e in CODE}
    for path in files.listing(root, CODE, exclude) if code is None else ():
        counts[Path(path).suffix] += 1
    repo = config.Repo(name, root, TEXT if text is None else text, exclude, [e for e in CODE if counts[e]] if code is None else code)
    listed = files.listing(root, repo.extensions + repo.code, exclude)
    is_code = sum(Path(p).suffix in repo.code for p in listed)

    path = config.config_path()
    with _locked():
        before = _read(path)
        known = tomllib.loads(before).get("repos", {})
        for other, r in known.items():
            if Path(r["path"]).expanduser().resolve() == root.resolve():
                raise Refused(f"{root} is already there, as {other}")
        if name in known:
            raise Refused(f"another repo is already called {name}. Give this one a --name")
        table = {"path": _short(root), "extensions": repo.extensions, "code": repo.code, "exclude": exclude}
        # JSON strings and lists of strings are also TOML.
        lines = [f"{key} = {json.dumps(value)}" for key, value in table.items() if value or key == "extensions"]
        block = "\n".join([f"[repos.{name if re.fullmatch(r'[A-Za-z0-9_-]+', name) else json.dumps(name)}]", *lines, ""])
        path.parent.mkdir(parents=True, exist_ok=True)
        _write(path, before + ("\n" if before.endswith("\n") else "\n\n" if before else "") + block,
               known | {name: {k: v for k, v in table.items() if v or k == "extensions"}})
    return Added(repo, len(listed) - is_code, is_code)


def _table(lines: list[str], name: str) -> tuple[int, int] | None:
    """The lines of [repos.NAME]. Comments and blank lines just above the next table belong to that one."""
    def header(line: str) -> dict | None:
        if not line.lstrip().startswith("["):
            return None
        try:
            return tomllib.loads(line)
        except tomllib.TOMLDecodeError:
            return None  # Part of a list.
    start = next((i for i, line in enumerate(lines) if header(line) == {"repos": {name: {}}}), None)
    if start is None:
        return None
    end = next((i for i in range(start + 1, len(lines)) if header(lines[i])), len(lines))
    while not lines[end - 1].strip() or lines[end - 1].lstrip().startswith("#"):
        end -= 1
    return start, end


def remove(name: str) -> bool:
    """False if the config does not have it."""
    path = config.config_path()
    with _locked():
        before = _read(path)
        known = tomllib.loads(before).get("repos", {})
        if name not in known:
            return False
        lines = before.splitlines(keepends=True)
        if (found := _table(lines, name)) is None:
            raise Refused(f"{path} is not laid out as one [repos.NAME] table after another, so change it by hand")
        start, end = found
        # One blank line where there were two, or none at the end of the file.
        if start and not lines[start - 1].strip() and (end == len(lines) or not lines[end].strip()):
            start -= 1
        _write(path, "".join(lines[:start] + lines[end:]), {n: r for n, r in known.items() if n != name})
        return True
