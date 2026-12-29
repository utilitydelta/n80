"""n80: search notes and code comments by meaning. Standard library only, so it starts fast."""

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from n80 import config, files, machine, service

NOT_AVAILABLE = 75
START_SECONDS = 30
ANSWER_SECONDS = 90
SNIPPET = 160


class Unavailable(Exception):
    pass


def _exchange(ask: dict) -> tuple[bool, dict | None]:
    """One request to a running n80d: whether it was delivered, and the answer if one came back whole."""
    try:
        s, token = machine.connect_endpoint(config.state_dir(), ANSWER_SECONDS)
    except (FileNotFoundError, ConnectionRefusedError):
        return False, None
    with s:
        payload = ask | ({"_token": token} if token is not None else {})
        try:
            s.sendall(json.dumps(payload).encode() + b"\n")
            with s.makefile("rb") as lines:
                line = lines.readline()
        except TimeoutError as e:
            raise Unavailable(f"n80d did not answer in {ANSWER_SECONDS}s") from e
        except ConnectionError:
            return True, None
        return True, json.loads(line) if line.endswith(b"\n") else None


def _ask(ask: dict) -> dict:
    log = config.state_dir() / "n80d.log"
    # Where launchd holds the socket, connecting is what starts n80d. One started from here would take the socket away
    # from launchd, so that is only for when launchd has had its time and does not answer.
    def begin() -> float:
        return time.monotonic() if service.installed(log.parent) else float("-inf")

    deadline, launched, unanswered = time.monotonic() + START_SECONDS, begin(), 0
    while True:
        delivered, answer = _exchange(ask)
        if answer is not None:
            return answer
        # Once is a n80d that was going idle or was killed. Twice, and this request may be what kills it.
        unanswered += delivered
        if unanswered == 2:
            raise Unavailable(f"n80d died twice before answering this. See {log}")
        now = time.monotonic()
        if delivered:
            deadline = now + START_SECONDS  # It was up. The time spent in its queue is not time spent starting.
            launched = begin()
        if now > deadline:
            raise Unavailable(f"n80d did not start. See {log}")
        # Launch again if nothing came up: the last one may have found an exiting n80d still holding the lock.
        if now - launched > 3:
            machine.launch([sys.executable, "-m", "n80.daemon"], log)
            launched = now
        time.sleep(0.05)


def request(ask: dict) -> dict:
    try:
        return _ask(ask)
    except (OSError, subprocess.SubprocessError) as e:
        raise Unavailable(f"n80d cannot be reached: {e}") from e


def _snippet(text: str) -> list[str]:
    lines = [" ".join(line.split()) for line in text.splitlines() if line.strip() and not line.startswith("#")]
    return [line[:SNIPPET] + ("…" if len(line) > SNIPPET else "") for line in lines[:2]]


def format_hits(answer: dict) -> str:
    lines: list[str] = []
    for hit in answer["hits"]:
        title = " ".join(hit["title"].split())[:SNIPPET]
        lines.append(f"{hit['score']:.2f} {hit['root']}/{hit['path']}:{hit['line']}  {title}  [{hit['key']}]{'  test' if hit.get('test') else ''}")
        for line in _snippet(hit["summary"]):
            lines.append(f"     {line}")
    if not answer["hits"]:
        lines.append("no results")
    for note in answer["notes"]:
        lines.append(f"note: {note}")
    return "\n".join(lines)


def _print_hits(answer: dict):
    print(format_hits(answer))


def format_show(answer: dict) -> str:
    hit = answer["hit"]
    return f"{hit['file']}:{hit['line']}  {hit['title']}\n\n{hit['text']}"


def format_repos(repos) -> str:
    return "\n".join(
        f"{repo.name:28} {repo.root}{'' if repo.root.is_dir() else ' (missing)'}  "
        f"text: {' '.join(repo.extensions) or 'none'}  code: {' '.join(repo.code) or 'none'}"
        for repo in repos
    )


def format_status(answer: dict) -> str:
    lines = [
        f"n80d {answer['pid']} up {answer['up_s']}s  model {answer['model']}  "
        f"{answer['footprint_gb']:.1f} GB now, {answer['peak_gb']:.1f} GB peak, {answer['limit_gb']:.1f} GB limit"
    ]
    if killed := answer.get("killed"):
        lines.append(f"n80d {killed} was killed or crashed. `n80 sync` continues what it had not indexed")
    for row in answer["repos"]:
        lines.append(
            f"{row['repo']:28} {row['files']:6} files {row['entries']:7} entries {row.get('pending', '?'):>6} pending"
            f"{'  syncing' if row['syncing'] else ''}{'  FAULT: ' + row['fault'] if row['fault'] else ''}"
        )
    return "\n".join(lines)


def _print_status(answer: dict):
    print(format_status(answer))


def _names(text: str) -> list[str]:
    return [name.strip() for name in text.split(",") if name.strip()]


def _extensions(text: str) -> list[str]:
    return ["." + name.lstrip(".") for name in _names(text)]


def parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="n80", description="Search notes and code comments by meaning. For exact words use rg.")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, what in (("search", "notes, decisions and transcripts"), ("code", "what functions say they are for")):
        p = commands.add_parser(name, help=what)
        p.add_argument("query")
        p.add_argument("--in", dest="repos", default="", help="repo names, comma separated. Default: the repo you are in")
        p.add_argument("--under", default="", help="only this folder of the repo")
        p.add_argument("--ext", dest="extension", default="", help="only this file type")
        p.add_argument("-k", dest="limit", type=int, default=5)
        p.add_argument("--json", action="store_true")
        if name == "code":
            p.add_argument("--kind", dest="symbols", default="", help="only these, comma separated: fn (methods too), struct, enum, trait, field, const, ...")
            which = p.add_mutually_exclusive_group()
            which.add_argument("--no-tests", dest="tests", action="store_const", const="no", help="leave test code out")
            which.add_argument("--only-tests", dest="tests", action="store_const", const="only", help='only test code: "is this case already covered?"')
    commands.add_parser("show", help="the full text behind a hit").add_argument("key")
    p = commands.add_parser("sync", help="index changed files in the background")
    p.add_argument("repos", nargs="*")
    p.add_argument("--changed", action="store_true", help="leave files that failed before alone until they change. For a timer")
    p = commands.add_parser("service", help="on a Mac: let launchd start n80d, also for agents in a sandbox, and index changes every 15 minutes")
    p.add_argument("action", choices=("install", "uninstall"))
    actions = commands.add_parser("repo", help="which repos are indexed").add_subparsers(dest="action", required=True)
    p = actions.add_parser("add", help="index a git repo from now on")
    p.add_argument("path", nargs="?", default=".")
    p.add_argument("--name", help="default: the name of its folder")
    p.add_argument("--text", type=_extensions, help="file types for `n80 search`, comma separated. Default: md,txt")
    p.add_argument("--code", type=_extensions, help='file types for `n80 code`, comma separated, "" for none. Default: those it has that c80 can read')
    p.add_argument("--exclude", action="append", default=[], metavar="GLOB", help='such as "archive/**". Can be repeated')
    actions.add_parser("remove", help="stop indexing a repo and delete its entries").add_argument("name")
    actions.add_parser("list")
    p = commands.add_parser("skill", help="print a skill file that tells coding agents when to use n80")
    p.add_argument("--install", action="store_true", help="write it into the repo you are in")
    p.add_argument("--pointer", action="store_true", help="print two lines for its AGENTS.md or CLAUDE.md instead")
    p.add_argument("--in", dest="repos", type=_names, default=[], help="name the repos its agents should search")
    p.add_argument("--target", choices=("auto", "all", "claude", "agents"), default="auto", help=".claude, .agents, or what the repo already has")
    p.add_argument("--dir", default="", help="another folder to install into")
    p = commands.add_parser("antigravity", help="install or remove the native Google Antigravity plugin (MCP server, rules, skill)")
    p.add_argument("action", choices=("install", "uninstall"))
    p.add_argument("--dir", default="", help="Antigravity config folder (default: ~/.gemini/config)")
    p.add_argument("--in", dest="repos", type=_names, default=[], help="name the repos its agents should search")
    commands.add_parser("mcp", help="run the read-only stdio MCP server")
    commands.add_parser("status").add_argument("--json", action="store_true")
    return parser


def _repo(ask: dict) -> int:
    from n80 import repos
    try:
        if ask["action"] == "list":
            if text := format_repos(config.load().repos.values()):
                print(text)
            return 0
        if ask["action"] == "add":
            added = repos.add(ask["path"], ask["name"], ask["text"], ask["code"], ask["exclude"])
            print(f"added {added.repo.name}: {added.text} text files ({' '.join(added.repo.extensions) or 'none'}), {added.code} code files ({' '.join(added.repo.code) or 'none'})")
            answer = request(ask | {"command": "sync", "repos": [added.repo.name]})
            print("indexing in the background, `n80 status` shows how far it is" if "queued" in answer else f"not indexed yet: {answer['error']}")
            return 0
        known = repos.remove(ask["name"])
    except FileNotFoundError:
        print(f"n80: there is no {config.config_path()} yet. `n80 repo add PATH` makes one", file=sys.stderr)
        return 2
    except PermissionError as e:
        print(f"n80: {e}. Use rg", file=sys.stderr)
        return NOT_AVAILABLE
    except (repos.Refused, files.ListingFailed, ValueError, OSError) as e:
        print(f"n80: {e}", file=sys.stderr)
        return 2
    except Unavailable as e:
        print(f"not indexed yet: {e}")
        return 0
    try:
        answer = request(ask | {"command": "forget", "repo": ask["name"]})
    except Unavailable as e:
        answer = {"error": str(e)}
    if "error" in answer:
        print(f"n80: its entries are still in the index, run this again later: {answer['error']}", file=sys.stderr)
        return NOT_AVAILABLE
    if not known and not answer["files"]:
        print(f"n80: no repo {ask['name']}. `n80 repo list` has the names", file=sys.stderr)
        return 2
    print(f"removed {ask['name']}, and {answer['files']} files from the index. The repo itself is untouched")
    return 0


def _skill(ask: dict) -> int:
    from n80 import skill
    if not ask["install"]:
        print(skill.pointer(ask["repos"]) if ask["pointer"] else skill.text(ask["repos"]), end="")
        return 0
    try:
        written = skill.install(Path(ask["dir"] or files.root_of(Path.cwd()) or "."), ask["target"], ask["repos"])
    except (skill.Refused, OSError) as e:
        print(f"n80: {e}", file=sys.stderr)
        return 2
    for path in written:
        print(f"wrote {path}")
    print("For AGENTS.md or CLAUDE.md, add what `n80 skill --pointer` prints")
    return 0


def _antigravity(ask: dict) -> int:
    from n80 import antigravity
    target = Path(ask["dir"]) if ask["dir"] else None
    try:
        if ask["action"] == "install":
            written = antigravity.install(target, ask["repos"])
            for path in written:
                print(f"wrote {path}")
            print("Restart Antigravity (or run `agy plugin list`) to load the sandbox-safe n80_* MCP tools.")
            return 0
        if ask["repos"]:
            print("n80: --in cannot be used with `antigravity uninstall`", file=sys.stderr)
            return 2
        removed = antigravity.uninstall(target)
        print(f"removed {removed}" if removed else "n80 Antigravity plugin is not installed")
        return 0
    except (antigravity.Refused, OSError) as e:
        print(f"n80: {e}", file=sys.stderr)
        return 2


def main() -> int:
    try:
        cwd = os.getcwd()
    except OSError:
        cwd = ""  # Deleted under the caller, which only matters if something below needs it.
    # n80d starts in another folder, so what is relative here must not reach it that way.
    for name in ("N80_CONFIG", "N80_STATE"):
        if value := os.path.expanduser(os.environ.pop(name, "")):
            if not cwd and not os.path.isabs(value):
                print(f"n80: {name} is relative to a folder that was deleted", file=sys.stderr)
                return 2
            os.environ[name] = os.path.normpath(os.path.join(cwd, value))
    given = sys.argv[1:]
    # No command has a space in it, so this is a question from someone who did not know there are commands.
    if bare := bool(given) and " " in given[0]:
        given = ["search", *given]
    ask = vars(parser().parse_args(given)) | {"cwd": cwd, "config": str(config.config_path())}
    as_json = ask.pop("json", False)
    command = ask["command"]
    if command == "service":
        try:
            getattr(service, ask["action"])()
        except (service.Failed, OSError) as e:
            print(f"n80: {e}", file=sys.stderr)
            return 2
        print(f"{ask['action']}ed")
        return 0
    if command in ("repo", "skill", "antigravity"):
        return {"repo": _repo, "skill": _skill, "antigravity": _antigravity}[command](ask)
    if command == "mcp":
        from n80 import mcp
        return mcp.serve()
    if command in ("search", "code"):
        ask |= {"command": "search", "kind": "code" if command == "code" else "text", "repos": [r.strip() for r in ask["repos"].split(",")] if ask["repos"] else []}
    try:
        answer = request(ask)
    except Unavailable as e:
        print(f"n80: {e}. Use rg", file=sys.stderr)
        return NOT_AVAILABLE
    if answer.get("unavailable"):
        print(f"n80: {answer['error']}, use rg", file=sys.stderr)
        return NOT_AVAILABLE
    if "error" in answer:
        print(f"n80: {answer['error']}", file=sys.stderr)
        return 2
    if bare:
        answer["notes"].append('only notes were searched. For functions and types: `n80 code "..."`')
    if as_json:
        print(json.dumps(answer))
    elif command in ("search", "code"):
        _print_hits(answer)
    elif command == "show":
        print(format_show(answer))
    elif command == "sync":
        print(f"queued: {', '.join(answer['queued'])}")
    else:
        _print_status(answer)
    return 0


if __name__ == "__main__":
    sys.exit(main())
