"""What is on disk now, and how that differs from what was indexed."""

import stat
import subprocess
from pathlib import Path
from typing import NamedTuple

# (size, ctime in ns). Not mtime: tools restore that, and the edit would never be seen. Take it before reading
# the file: an edit during the read then shows up as a change next time.
Signature = tuple[int, int]

GIT_SECONDS = 20


class ListingFailed(Exception):
    """The repo could not be listed. Never treat this as an empty repo: that would delete its index."""


class Diff(NamedTuple):
    gone: list[str]
    changed: list[str]


def root_of(folder: Path) -> Path | None:
    run = subprocess.run(["git", "-C", str(folder), "rev-parse", "--show-toplevel"], capture_output=True, text=True, encoding="utf-8", errors="replace")
    return Path(run.stdout.rstrip("\n")) if run.stdout.strip() else None


def signature(path: Path) -> Signature | None:
    try:
        info = path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None  # Deleted, or its folder is a file now, or its name is not UTF-8.
    return (info.st_size, info.st_ctime_ns) if stat.S_ISREG(info.st_mode) else None


def listing(root: Path, extensions: list[str], exclude: list[str] = ()) -> dict[str, Signature]:
    """Files git tracks or would track, by path relative to root. An agent's new note counts before it is added."""
    if not extensions:
        return {}  # git would list everything.
    try:
        run = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z", "--cached", "--others", "--exclude-standard",
             "--", *(f"*{e}" for e in extensions), *(f":(exclude,glob){e}" for e in exclude)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=GIT_SECONDS)
    except subprocess.TimeoutExpired as e:
        raise ListingFailed(f"git ls-files took over {GIT_SECONDS}s") from e
    if run.returncode:
        raise ListingFailed(run.stderr.strip())
    found = {}
    for name in filter(None, run.stdout.split("\0")):
        if found_now := signature(root / name):
            found[name] = found_now
    return found


def diff(stored: dict[str, Signature], disk: dict[str, Signature]) -> Diff:
    """Newest change first, so a search that runs out of time has done the files most likely to matter."""
    changed = [name for name, signature in disk.items() if stored.get(name) != signature]
    return Diff(gone=[name for name in stored if name not in disk],
                changed=sorted(changed, key=lambda name: -disk[name][1]))
