"""Turn files into the entries that get embedded. Markdown becomes chunks, code becomes one entry per symbol."""

import json
import subprocess
from pathlib import Path
from typing import NamedTuple

from n80.chunks import split

C80_MINIMUM = (0, 10, 0)
C80_SECONDS = 10


class Entry(NamedTuple):
    kind: str  # "text" or "code"
    line: int
    title: str  # the heading, or the symbol's signature
    text: str  # what gets embedded
    summary: str  # what a hit shows


class ExtractionFailed(Exception):
    pass


class C80Unusable(Exception):
    """Missing or too old. No file is at fault."""


def text_entries(root: Path, name: str) -> list[Entry]:
    text = (root / name).read_text(encoding="utf-8", errors="replace")
    return [Entry("text", c.line, c.heading, c.text, c.text) for c in split(text)]


def _symbols(symbols: list[dict]):
    for symbol in symbols:
        yield symbol
        yield from _symbols(symbol.get("children") or [])


def _code_entry(symbol: dict) -> Entry | None:
    doc, body = symbol.get("docText") or "", symbol.get("bodyComments") or ""
    if isinstance(body, list):
        body = "\n".join(c if isinstance(c, str) else c["text"] for c in body)
    signature = symbol.get("signature") or symbol["qualifiedName"]
    # An undocumented field or type says nothing about intent. An undocumented function still has a signature.
    if not doc and symbol["kind"] not in ("function", "method"):
        return None
    return Entry("code", symbol.get("defLine") or symbol["startLine"], signature,
                 "\n".join(filter(None, (doc, signature, body))), symbol.get("doc") or "")


def _c80(*arguments: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(["c80", *arguments], cwd=cwd, capture_output=True, text=True, timeout=C80_SECONDS)
    except subprocess.TimeoutExpired as e:
        raise ExtractionFailed(f"c80 {arguments[0]} took over {C80_SECONDS}s") from e


def check_c80():
    try:
        found = _c80("--version").stdout.strip()
        version = tuple(int(part) for part in found.split("."))
    except (FileNotFoundError, ValueError):
        version, found = (), "none"
    if version < C80_MINIMUM:
        raise C80Unusable(f"c80 {'.'.join(map(str, C80_MINIMUM))} or later is needed for `outline --comments`, found {found}")


def code_entries(root: Path, names: list[str]) -> dict[str, list[Entry]]:
    """What c80 returned whole. A named file that is missing from the result is a hole in the index unless the caller reports it."""
    run = _c80("outline", *(f"./{name}" for name in names), "--all", "--depth", "6", "--json", "--comments", cwd=root)
    try:
        result = json.loads(run.stdout)["result"]
        found = {}
        for outline in [r["result"] for r in result["results"] if r["ok"]] if "results" in result else [result]:
            if outline["truncated"]:
                continue
            name = str(Path(outline["file"]).resolve().relative_to(root.resolve()))
            found[name] = [e for s in _symbols(outline["symbols"]) if (e := _code_entry(s))]
        return found
    except (ValueError, KeyError, TypeError) as e:
        raise ExtractionFailed(f"c80 outline: {(run.stderr or run.stdout).strip()[:300]}") from e
