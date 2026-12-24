"""The index: one SQLite file that only n80d opens, with every vector also held in memory to search.

A file's record and its entries are written in one transaction. A kill at any moment leaves the old version
or the new one, and the next refresh sees which."""

import heapq
import sqlite3
import uuid
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import NamedTuple

import numpy as np

from n80 import entries, files, machine, profile
from n80.config import Repo

Embed = Callable[[list[str]], list[list[float]]]

CODE_GROUP = 50
MAX_BYTES = 5_000_000  # A file is read whole. This one is several minutes of embedding on an M1 Pro.

_TABLES = """
CREATE TABLE IF NOT EXISTS files (repo TEXT, path TEXT, kind TEXT, size INTEGER, changed INTEGER, PRIMARY KEY (repo, path));
CREATE TABLE IF NOT EXISTS entries (repo TEXT, path TEXT, n INTEGER, key TEXT, line INTEGER, title TEXT, text TEXT, summary TEXT,
                                    vector BLOB, test INTEGER, symbol TEXT, PRIMARY KEY (repo, path, n));
CREATE INDEX IF NOT EXISTS entries_by_key ON entries (key);
CREATE TABLE IF NOT EXISTS profile (fingerprint TEXT);
CREATE TABLE IF NOT EXISTS deaths (repo TEXT, path TEXT, size INTEGER, changed INTEGER, n INTEGER, PRIMARY KEY (repo, path));
CREATE TABLE IF NOT EXISTS failures (repo TEXT, path TEXT, kind TEXT, size INTEGER, changed INTEGER, why TEXT, PRIMARY KEY (repo, path));
"""


class Indexed(NamedTuple):
    signature: files.Signature
    kind: str
    vectors: np.ndarray  # One row of length 1 per entry.
    tests: np.ndarray  # One bool per entry.
    symbols: np.ndarray  # One name per entry, "" for text.


def _unit(vectors: list[list[float]]) -> np.ndarray:
    rows = np.asarray(vectors, dtype=np.float32).reshape(-1, profile.VECTOR_SIZE)
    if not np.isfinite(rows).all():
        raise ValueError("the model returned a vector that is not a number")
    return rows / np.maximum(np.linalg.norm(rows, axis=1, keepdims=True), 1e-12)


class Index:
    def __init__(self, state: Path, embed: Embed):
        self.embed = embed
        self.path = state / f"{profile.INDEX}.db"
        try:
            self.db = sqlite3.connect(self.path, isolation_level=None)
            self._load()
        except (sqlite3.Error, ValueError) as e:
            raise RuntimeError(self.explain(e)) from e

    def explain(self, e: Exception) -> str:
        """Which file, and what to do. Only damage is mended by deleting it: a full or locked disk is not."""
        undecodable = "decode" in str(e)  # SQLite quotes the text itself here, which is somebody's note.
        if isinstance(e, sqlite3.OperationalError) and not undecodable:
            return f"{self.path}: {e}"
        return f"{self.path} is damaged ({'text that is not UTF-8' if undecodable else e}). Delete it to index again from nothing"

    def _load(self):
        self.db.execute("PRAGMA journal_mode = WAL")
        self.db.execute("PRAGMA synchronous = NORMAL")  # A power cut may lose the last files, which are then indexed again.
        self.db.execute("PRAGMA checkpoint_fullfsync = ON")  # Without it a Mac may write out of order, and lose more than that.
        self.db.executescript(_TABLES)
        if self.db.execute("SELECT fingerprint FROM profile").fetchall() != [(profile.fingerprint(),)]:
            with self.db:
                self.db.execute("BEGIN")
                for table in ("files", "entries", "deaths", "failures", "profile"):
                    self.db.execute(f"DELETE FROM {table}")
                self.db.execute("INSERT INTO profile VALUES (?)", (profile.fingerprint(),))
        blobs, tests, symbols = defaultdict(list), defaultdict(list), defaultdict(list)
        for repo, path, vector, test, symbol in self.db.execute("SELECT repo, path, vector, test, symbol FROM entries ORDER BY repo, path, n"):
            blobs[repo, path].append(vector)
            tests[repo, path].append(test)
            symbols[repo, path].append(symbol)
        self.files: dict[str, dict[str, Indexed]] = defaultdict(dict)
        for repo, path, kind, *signature in self.db.execute("SELECT repo, path, kind, size, changed FROM files"):
            vectors = np.frombuffer(b"".join(blobs.pop((repo, path), [])), dtype=np.float16).astype(np.float32)
            self.files[repo][path] = Indexed(tuple(signature), kind, vectors.reshape(-1, profile.VECTOR_SIZE),
                                              np.array(tests[repo, path], dtype=bool), np.array(symbols[repo, path], dtype=str))

    def pending(self, repo: Repo) -> files.Diff:
        return self.compare(repo, files.listing(repo.root, repo.extensions + repo.code, repo.exclude))

    def compare(self, repo: Repo, disk: dict[str, files.Signature]) -> files.Diff:
        """A file stored as text that the config now calls code, or the reverse, is both gone and changed."""
        right = {path: f.signature for path, f in self.files[repo.name].items() if f.kind == kind_of(repo, path)}
        gone, changed = files.diff(right, disk)
        return files.Diff(gone + [path for path in self.files[repo.name] if path not in right], changed)

    def forget(self, repo: str, paths: list[str]):
        if not paths:
            return
        with self.db:
            self.db.execute("BEGIN")
            for path in paths:
                self._delete(repo, path)
        for path in paths:
            del self.files[repo][path]

    def erase(self, repo: str) -> int:
        """Forget all of a repo, and leave no text of it behind in the file. Returns how many files that was."""
        paths = [path for (path,) in self.db.execute("SELECT path FROM files WHERE repo = ?", (repo,))]
        self.forget(repo, paths)
        self.pardon(repo)
        self.files.pop(repo, None)
        if paths:
            self.db.execute("VACUUM")
            self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return len(paths)

    def _delete(self, repo: str, path: str):
        self.db.execute("DELETE FROM entries WHERE repo = ? AND path = ?", (repo, path))
        self.db.execute("DELETE FROM files WHERE repo = ? AND path = ?", (repo, path))
        self.db.execute("DELETE FROM deaths WHERE repo = ? AND path = ?", (repo, path))
        self.excuse(repo, path)

    def batch_begins(self, repo: str, path: str, signature: files.Signature):
        """Counted down again by batch_ends, so what stays is how often n80d died inside a batch of this version of the file."""
        self.db.execute("INSERT INTO deaths VALUES (?, ?, ?, ?, 1) ON CONFLICT (repo, path) DO UPDATE SET size = excluded.size, changed = excluded.changed, "
                        "n = CASE WHEN size = excluded.size AND changed = excluded.changed THEN n + 1 ELSE 1 END", (repo, path, *signature))

    def batch_ends(self, repo: str, path: str):
        self.db.execute("UPDATE deaths SET n = MAX(n - 1, 0) WHERE repo = ? AND path = ?", (repo, path))

    def deadly(self, repo: str) -> dict[str, files.Signature]:
        """Two deaths, because that is when a caller gives up: a bad file costs one failed command and the next one works."""
        return {path: tuple(signature) for path, *signature in self.db.execute("SELECT path, size, changed FROM deaths WHERE repo = ? AND n >= 2", (repo,))}

    def fail(self, repo: str, path: str, kind: str, signature: files.Signature, why: str):
        """Kept on disk, because n80d leaves when idle. Each new one would start c80 again for every file it cannot read."""
        self.db.execute("INSERT OR REPLACE INTO failures VALUES (?, ?, ?, ?, ?, ?)", (repo, path, kind, *signature, why))

    def excuse(self, repo: str, path: str):
        self.db.execute("DELETE FROM failures WHERE repo = ? AND path = ?", (repo, path))

    def failures(self, repo: Repo) -> dict[str, tuple[files.Signature, str]]:
        """Not those of a file that was code and is now text, or the reverse: it has not been tried as that."""
        rows = self.db.execute("SELECT path, kind, size, changed, why FROM failures WHERE repo = ?", (repo.name,))
        return {path: ((size, changed), why) for path, kind, size, changed, why in rows if kind == kind_of(repo, path)}

    def pardon(self, repo: str):
        self.db.execute("DELETE FROM deaths WHERE repo = ?", (repo,))
        self.db.execute("DELETE FROM failures WHERE repo = ?", (repo,))

    def replace(self, repo: str, path: str, kind: str, signature: files.Signature, found: list[entries.Entry]) -> Iterator[None]:
        """Runs one GPU batch each time it is advanced. The old version stays until the last one, which swaps in the new."""
        batches = []
        for at in range(0, len(found), machine.BATCH):
            if at:
                yield
            batches.append(_unit(self.embed([e.text[:profile.MAX_CHARS] for e in found[at:at + machine.BATCH]])))
        rows = np.concatenate(batches or [_unit([])])
        with self.db:
            self.db.execute("BEGIN")
            self._delete(repo, path)
            self.db.execute("INSERT INTO files VALUES (?, ?, ?, ?, ?)", (repo, path, kind, *signature))
            self.db.executemany("INSERT INTO entries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", [
                (repo, path, n, uuid.uuid5(uuid.NAMESPACE_URL, f"{repo}/{path}#{n} {e.text}").hex[:10],
                 e.line, e.title, e.text, e.summary, row.astype(np.float16).tobytes(), e.test, e.symbol)
                for n, (e, row) in enumerate(zip(found, rows, strict=True))])
        self.files[repo][path] = Indexed(signature, kind, rows, np.array([e.test for e in found], dtype=bool),
                                          np.array([e.symbol for e in found], dtype=str))

    def search(self, vector: list[float], folders: dict[str, str], kind: str, limit: int, extensions: list[str] = [],
               tests: bool | None = None, symbols: set[str] = frozenset()) -> list[dict]:
        """Looks in one folder of each repo, "" for all of it. Best first. One hit per file for text, so a long
        transcript cannot fill the page; one per symbol for code. `tests` keeps only test code, or only the rest.
        `symbols` keeps only those kinds of code."""
        [query], best = _unit([vector]), []
        for repo, folder in folders.items():
            under = f"{folder}/" if folder else ""
            for path, file in self.files[repo].items():
                if file.kind != kind or not len(file.vectors) or not path.startswith(under) or (extensions and Path(path).suffix not in extensions):
                    continue
                scores = file.vectors @ query
                if kind == "text":
                    top = [scores.argmax()]
                else:
                    wanted = np.ones(len(scores), dtype=bool)
                    if tests is not None:
                        wanted &= file.tests == tests
                    if symbols:
                        wanted &= np.isin(file.symbols, list(symbols))
                    kept = np.flatnonzero(wanted)
                    top = kept[np.argsort(-scores[kept])[:limit]]
                best += [(float(scores[n]), repo, path, int(n)) for n in top]
        return [self._hit(repo, path, n) | {"score": score} for score, repo, path, n in heapq.nlargest(limit, best)]

    def _hit(self, repo: str, path: str, n: int) -> dict:
        key, line, title, text, summary, test, symbol = self.db.execute(
            "SELECT key, line, title, text, summary, test, symbol FROM entries WHERE repo = ? AND path = ? AND n = ?", (repo, path, n)).fetchone()
        kind = self.files[repo][path].kind
        hit = {"repo": repo, "path": path, "file": f"{repo}/{path}", "kind": kind, "key": key, "line": line, "title": title, "text": text, "summary": summary}
        return hit | {"test": bool(test), "symbol": symbol} if kind == "code" else hit

    def show(self, key: str) -> dict | None:
        found = self.db.execute("SELECT repo, path, n FROM entries WHERE key = ?", (key,)).fetchone()
        return found and self._hit(*found)

    def counts(self, repo: str) -> tuple[int, int]:
        """(files, entries) indexed. A falling entry count is how an extraction fault shows itself."""
        return len(self.files[repo]), sum(len(f.vectors) for f in self.files[repo].values())


def kind_of(repo: Repo, path: str) -> str:
    return "code" if Path(path).suffix in repo.code else "text"


class Catchup:
    """Brings one repo's index up to date, one GPU batch at a time. The only thing that writes to it."""

    def __init__(self, index: Index, repo: Repo):
        self.index, self.repo = index, repo
        self.due = False  # The disk has to be looked at again.
        self.disk: dict[str, files.Signature] = {}
        self.todo: list[str] = []  # Newest change first.
        self.partial: dict[str, tuple[files.Signature, Iterator[None]]] = {}
        self.read: dict[str, tuple[files.Signature, list[entries.Entry]]] = {}  # Code that c80 read ahead.
        self.failed: dict[str, tuple[files.Signature, str]] = {}  # Not tried again until the file changes. As of the last look.
        # Code whose group failed, so each goes to c80 by itself, never in a search.
        self.alone: dict[str, tuple[files.Signature, None]] = {}

    def of_kind(self, kind: str, paths: Iterable[str]) -> list[str]:
        return [p for p in paths if kind_of(self.repo, p) == kind]

    def busy(self) -> bool:
        return self.due or bool(self.todo)

    def retry_failed(self):
        self.due = True
        self.index.pardon(self.repo.name)
        self.failed.clear()
        self.alone.clear()

    def stop(self):
        """Do nothing more until somebody asks. The rows still say what is missing."""
        self.due, self.todo = False, []
        self.partial.clear()

    def look(self):
        self.disk = files.listing(self.repo.root, self.repo.extensions + self.repo.code, self.repo.exclude)
        gone, changed = self.index.compare(self.repo, self.disk)
        self.index.forget(self.repo.name, gone)
        self.failed = self.index.failures(self.repo)
        for held in (self.partial, self.read, self.failed, self.alone):
            for path in [p for p, (signature, _) in held.items() if self.disk.get(p) != signature]:
                del held[path]
                if held is self.failed:
                    self.index.excuse(self.repo.name, path)
        for path, signature in self.index.deadly(self.repo.name).items():
            if self.disk.get(path) == signature:
                self.failed[path] = signature, "n80d died twice while indexing it. `n80 sync` tries again"
        self.todo = [p for p in changed if p not in self.failed]
        self.due = False

    def step(self, kind: str = "") -> bool:
        """One batch, for a search that wants `kind` or for nobody. False if there was nothing to do."""
        if self.due:
            self.look()
        path = self._next(kind)
        if path is None:
            return False
        if path not in self.partial:
            self._open(path)
        if path in self.partial:
            try:
                self.index.batch_begins(self.repo.name, path, self.partial[path][0])
                next(self.partial[path][1])
            except StopIteration:
                del self.partial[path]
                self.todo.remove(path)
            except Exception:
                del self.partial[path]
                raise
            finally:
                self.index.batch_ends(self.repo.name, path)
        return True

    def _next(self, kind: str) -> str | None:
        if kind:
            # New files before a long one that is part way through: the background finishes that.
            mine = [p for p in self.of_kind(kind, self.todo) if p not in self.alone]
            return next((p for p in mine if p not in self.partial), mine[0] if mine else None)
        return next(iter(self.of_kind("text", self.todo) or self.todo), None)

    def _open(self, path: str):
        # Taken again before the read, because the listing may be minutes old.
        signature = files.signature(self.repo.root / path)
        if signature is None:
            self.due = True  # Not proof that the file is gone: its whole repo may be. Listing it tells the two apart.
            return
        try:
            if signature[0] > MAX_BYTES:
                raise entries.ExtractionFailed(f"larger than {MAX_BYTES / 1e6:.0f} MB")
            if kind_of(self.repo, path) == "text":
                found = entries.text_entries(self.repo.root, path)
            else:
                if path not in self.read:
                    self._read_group(path)
                if path not in self.read:
                    return  # Its group failed.
                signature, found = self.read.pop(path)
                self.alone.pop(path, None)
        except FileNotFoundError:
            self.due = True
            return
        except (OSError, entries.ExtractionFailed) as e:
            self.failed[path] = signature, str(e)
            self.index.fail(self.repo.name, path, kind_of(self.repo, path), signature, str(e))
            self.todo.remove(path)
            return
        self.partial[path] = signature, self.index.replace(self.repo.name, path, kind_of(self.repo, path), signature, found)

    def _read_group(self, path: str):
        """c80 is slow to start, so files go to it together. If the call fails nobody knows which one is at fault."""
        entries.check_c80()
        others = [] if path in self.alone else [
            p for p in self.of_kind("code", self.todo) if p != path and not any(p in held for held in (self.alone, self.partial, self.read))]
        taken = {p: files.signature(self.repo.root / p) for p in [path, *others[:CODE_GROUP - 1]]}
        taken = {p: signature for p, signature in taken.items() if signature and signature[0] <= MAX_BYTES}
        try:
            found = entries.code_entries(self.repo.root, list(taken))
        except entries.ExtractionFailed:
            if path in self.alone:
                raise
            self.alone.update({p: (signature, None) for p, signature in taken.items()})
            return
        self.read.update({p: (taken[p], e) for p, e in found.items() if p in taken})
        if path not in found:
            raise entries.ExtractionFailed("c80 returned no outline for it, or a trimmed one")
