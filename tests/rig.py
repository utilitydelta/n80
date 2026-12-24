"""What the hermetic tests share: a repo on disk, an index in memory and vectors that need no model."""

import hashlib
import subprocess
from types import SimpleNamespace

from n80 import machine, profile
from n80.config import Repo
from n80.index import Catchup, Index

# The tests count batches and compare memory with the limit, so both are the Mac's on every machine.
machine.BATCH = 4
machine.FOOTPRINT_LIMIT = 4_500_000_000

LONG = "".join(f"line {i} of the log\n" for i in range(3000))


def embed(texts):
    """Same text, same vector. Enough to follow a file through the index."""
    return [[b / 255 for b in hashlib.sha256(t.strip().encode()).digest()] * (profile.VECTOR_SIZE // 32) for t in texts]


class Embedder:
    model = SimpleNamespace(device="fake")

    def load(self):
        return self.model

    def embed(self, texts):
        return embed([t.removeprefix(profile.SEARCH_PREFIX).removeprefix(profile.CODE_PREFIX) for t in texts])


def make_repo(root, name="notes", extensions=(".md",), exclude=(), code=()):
    subprocess.run(["git", "init", "-q", root], check=True)
    return Repo(name, root, list(extensions), list(exclude), list(code))


def make_index(state, embed=embed):
    return Index(state, embed)


def write(repo, name, text):
    path = repo.root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def settle(index, repo):
    """Index everything that changed."""
    catchup = Catchup(index, repo)
    catchup.look()
    while catchup.step():
        pass
    return catchup


def ask(query, **changes):
    return {"command": "search", "kind": "text", "query": query, "repos": ["notes"], "cwd": "/", "limit": 50, "under": "", "extension": ""} | changes


def paths(answer):
    return sorted(h["path"] for h in answer["hits"])


def stored_text(index, repo):
    """Every stored text by path, in file order: what a search can find."""
    found = {}
    for path, text in index.db.execute("SELECT path, text FROM entries WHERE repo = ? ORDER BY path, n", (repo.name,)):
        found.setdefault(path, []).append(text)
    return found
