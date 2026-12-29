"""Where n80 keeps things, and which repos it knows."""

import os
import tomllib
from pathlib import Path
from typing import NamedTuple

from n80 import machine


class Repo(NamedTuple):
    name: str
    root: Path
    extensions: list[str]
    exclude: list[str]
    code: list[str]


class Config(NamedTuple):
    repos: dict[str, Repo]
    c80: str = ""  # A c80 to use in place of the one on PATH.


def config_path() -> Path:
    return Path(os.environ.get("N80_CONFIG", "~/.config/n80/config.toml")).expanduser()


def state_dir() -> Path:
    """Short on purpose: a unix socket path has to fit in 104 bytes on a Mac."""
    path = Path(os.environ.get("N80_STATE", "~/.local/state/n80")).expanduser()
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not machine.WINDOWS:
        found = path.stat()
        if found.st_uid != os.getuid() or found.st_mode & 0o022:
            raise PermissionError(f"{path} has to be yours, and writable by nobody else. Try chmod 700, or name another folder in N80_STATE")
    return path


def load() -> Config:
    raw = tomllib.loads(config_path().read_text(encoding="utf-8"))
    repos = {
        name: Repo(name, Path(r["path"]).expanduser(), r.get("extensions", [".md", ".txt"]), r.get("exclude", []), r.get("code", []))
        for name, r in raw.get("repos", {}).items()
    }
    return Config(repos, str(Path(raw["c80"]).expanduser()) if raw.get("c80") else "")
