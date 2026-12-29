"""Turn files into the entries that get embedded. Markdown becomes chunks, code becomes one entry per symbol."""

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import NamedTuple

from n80 import config, machine
from n80.chunks import split

C80_MINIMUM = (0, 11, 0)  # The first to mark tests.
C80_SECONDS = 10
C80_IDLE_MS = "120000"  # For a daemon that n80 is the first to need. By itself it stays for half an hour, with its language servers.

# The names `c80 outline --kind` takes. Only here "fn" covers methods too: whoever describes code rarely knows which it is.
KINDS = {name: {name} for name in ("struct", "enum", "trait", "type", "class", "interface", "method", "constructor",
                                   "field", "constant", "variable", "module", "impl", "macro")}
KINDS |= {name: {"function", "method", "constructor"} for name in ("fn", "func", "function")}
KINDS |= {short: KINDS[name] for short, name in (("const", "constant"), ("var", "variable"), ("prop", "field"), ("property", "field"), ("mod", "module"))}

_program = ""  # From the config. Empty is the c80 on PATH.


class Entry(NamedTuple):
    kind: str  # "text" or "code"
    line: int
    title: str  # the heading, or the symbol's signature
    text: str  # what gets embedded
    summary: str  # what a hit shows
    test: bool = False  # code that c80 calls test code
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
    global _program
    _program = program


def _c80_command() -> list[str]:
    program = _program or "c80"
    resolved = shutil.which(program) or program
    # On Windows, global npm installs expose a `.cmd` shim; invoking `node c80.cjs`
    # directly avoids cmd.exe's 8,191-char limit and metacharacter parsing on filenames.
    if resolved.lower().endswith((".cmd", ".bat")):
        shim_dir = Path(resolved).parent
        cjs = shim_dir / "node_modules" / "@utilitydelta" / "c80" / "dist" / "c80.cjs"
        node = shutil.which("node")
        if cjs.is_file() and node:
            return [node, str(cjs)]
    return [resolved]


def _c80(*arguments: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
    # c80 reuses any running daemon of its own version, so a build of the same version would be answered by the installed one.
    own = {"C80_RUNTIME_DIR": str(config.state_dir() / "c80")} if _program else {}
    own["C80_IDLE_MS"] = os.environ.get("C80_IDLE_MS", C80_IDLE_MS)
    try:
        return subprocess.run(machine.apart([*_c80_command(), *arguments]), cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=C80_SECONDS, env=os.environ | own)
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
            name = Path(outline["file"]).resolve().relative_to(root.resolve()).as_posix()
            found[name] = [e for s in _symbols(outline["symbols"]) if (e := _code_entry(s))]
        return found
    except (ValueError, KeyError, TypeError) as e:
        raise ExtractionFailed(f"c80 outline: {(run.stderr or run.stdout).strip()[:300]}") from e
