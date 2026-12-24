"""Turn files into the entries that get embedded. Markdown becomes chunks, code becomes one entry per symbol."""

import json
import os
import subprocess
from pathlib import Path
from typing import NamedTuple

from n80 import config
from n80.chunks import split

C80_MINIMUM = (0, 10, 0)
C80_SECONDS = 10

# The names `c80 outline --kind` takes. Only here "fn" covers methods too: whoever describes code rarely knows which it is.
KINDS = {name: {name} for name in ("struct", "enum", "trait", "type", "class", "interface", "method", "constructor",
                                   "field", "constant", "variable", "module", "impl", "macro")}
KINDS |= {name: {"function", "method", "constructor"} for name in ("fn", "func", "function")}
KINDS |= {short: KINDS[name] for short, name in (("const", "constant"), ("var", "variable"), ("prop", "field"), ("property", "field"), ("mod", "module"))}

_program = ""  # From the config. Empty is the c80 on PATH.
_marks = False


class Entry(NamedTuple):
    kind: str  # "text" or "code"
    line: int
    title: str  # the heading, or the symbol's signature
    text: str  # what gets embedded
    summary: str  # what a hit shows
    test: bool | None = False  # code that c80 calls test code, None if that c80 cannot say
    symbol: str = ""  # c80's kind, such as "method" or "struct"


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
    doc = symbol.get("docText") or ""
    signature = symbol.get("signature") or symbol["qualifiedName"]
    # An undocumented field or type says nothing about intent. An undocumented function still has a signature.
    if not doc and symbol["kind"] not in ("function", "method"):
        return None
    return Entry("code", symbol.get("defLine") or symbol["startLine"], signature,
                 "\n".join(filter(None, (doc, signature, *symbol.get("bodyComments", [])))), symbol.get("doc") or "", symbol.get("isTest") is True, symbol["kind"])


def kinds(names: str) -> set[str]:
    """The kinds c80 gives symbols, from what a caller wrote after --kind. KeyError names the first one that is not valid."""
    return set().union(*(KINDS[name.strip().lower()] for name in names.split(","))) if names else set()


def use_c80(program: str):
    global _program, _marks
    if program != _program:
        _program, _marks = program, False


def _c80(*arguments: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
    # c80 reuses any running daemon of its own version, so a build of the same version would be answered by the installed one.
    own = {"C80_RUNTIME_DIR": str(config.state_dir() / "c80")} if _program else {}
    try:
        return subprocess.run([_program or "c80", *arguments], cwd=cwd, capture_output=True, text=True, timeout=C80_SECONDS, env=os.environ | own)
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


def marks_tests() -> bool:
    """c80 0.10.0 says nothing about tests, and its silence looks like "not a test"."""
    global _marks
    try:
        _marks = _marks or "isTest" in _c80("--help").stdout
    except OSError:
        pass
    return _marks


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
    except (ValueError, KeyError, TypeError) as e:
        raise ExtractionFailed(f"c80 outline: {(run.stderr or run.stdout).strip()[:300]}") from e
    return found if marks_tests() else {name: [e._replace(test=None) for e in es] for name, es in found.items()}
