"""Tell coding agents that n80 is there: a skill file for a repo, and two lines for its AGENTS.md or CLAUDE.md."""

import os
from pathlib import Path

FOLDERS = {"claude": ".claude", "agents": ".agents"}
FILES = {"claude": "CLAUDE.md", "agents": "AGENTS.md"}
CLAUDE_ENV = ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CLAUDE_SESSION_ID")
AGENTS_ENV = ("ANTIGRAVITY_CONVERSATION_ID", "CODEX_THREAD_ID", "OPENCODE_SESSION_ID")

_SKILL = """---
name: n80
description: Search notes, decisions and code comments by meaning with the local `n80` command. Use when you can describe something but do not know its name or wording (why a decision was made, whether a helper for X already exists, where Y is handled), and before writing a new helper.
---

# `n80`: search by meaning

- You know the word: `rg`.
- You know the symbol: `c80` if it is installed, else `rg`.
- You can only describe it: `n80`.

```sh
n80 search "why did we drop the two-phase handover"{names}
n80 code "decides when a batch is full" --kind fn --no-tests{names}
n80 code "a batch that fills mid-write" --only-tests{names}
n80 show 861ba8a571
```

`search` finds notes and documents. `code` finds functions and types by what their signature and comments say. `show` prints the full text behind the id at the end of a hit.

{where}

## Asking well

- Ask in a full phrase about purpose, not a list of keywords.
- `--kind fn`, or `--kind struct,enum`, helps a lot when you know which you want. A wrong kind hides the answer, so leave it out if unsure. `fn` covers methods, and the variants of an enum are `field`.
- `--no-tests` when looking for something to reuse, `--only-tests` to see if a case is covered.
- One repo can crowd another out. Raise `-k` (default 5), or ask each repo by itself, when you need both sides.
- `--under DIR` and `--ext md` narrow a search. `--json` is for scripts.

## Reading the answer

- A hit is a lead, not proof. Open the file before relying on it. The exact symbol is often elsewhere in the same file.
- No good hit does not prove that something does not exist. Follow up with `rg`.
- A `note:` line says the index is behind the disk, and by how much.
- Exit code 75 means n80 is not available: use `rg` and carry on. 2 means the request was wrong, and the message says how.

## Repos

`n80 repo list` shows what is indexed. Add one with `n80 repo add PATH` only when the user asks: a big repo takes minutes of GPU time, and all of them share one index in memory.
"""

_HERE = "Without `--in`, the repo you are in is searched. For others name them, as in `--in my-service,notes`. `n80 repo list` has the names."
_NAMED = "For work in this folder, search `--in {}`, or only the one that fits. `n80 repo list` has the others."


class Refused(Exception):
    pass


def _flag(names: list[str]) -> str:
    return f" --in {','.join(names)}" if names else ""


def text(names: list[str] = []) -> str:
    return _SKILL.replace("{names}", _flag(names)).replace("{where}", _NAMED.format(",".join(names)) if names else _HERE)


def pointer(names: list[str] = []) -> str:
    return (f"- To find something you can describe but not name, use `n80` before `rg`: `n80 search \"<question>\"{_flag(names)}` for notes and decisions, "
            f"`n80 code \"<what it does>\" --no-tests{_flag(names)}` for code.\n"
            "- Before writing a new helper, ask `n80 code` whether one exists. Open the file before relying on a hit. If `n80` is not available, use `rg`.\n")


def _targets(folder: Path) -> list[str]:
    for found in ([k for k in FOLDERS if (folder / FOLDERS[k]).is_dir()], [k for k in FILES if (folder / FILES[k]).exists()],
                  [k for k, names in (("claude", CLAUDE_ENV), ("agents", AGENTS_ENV)) if any(os.environ.get(n) for n in names)]):
        if found:
            return found
    return list(FOLDERS)


def install(folder: Path, target: str = "auto", names: list[str] = []) -> list[Path]:
    """Writes the skill where the agents that work in `folder` look for one, and returns where."""
    folder = folder.resolve()
    kinds = {"auto": _targets(folder), "all": list(FOLDERS)}.get(target, [target])
    places = []
    for kind in kinds:
        try:
            place = (folder / FOLDERS[kind] / "skills/n80/SKILL.md").resolve()
        except (OSError, RuntimeError) as e:  # A link to itself.
            raise Refused(str(e)) from e
        if not place.is_relative_to(folder):
            raise Refused(f"{FOLDERS[kind]} is a link that leads outside {folder}, to {place}")
        if place not in places:
            places.append(place)
    for place in places:
        place.parent.mkdir(parents=True, exist_ok=True)
        place.write_text(text(names))
    return places
