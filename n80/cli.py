"""n80: search notes and code comments by meaning. Standard library only, so it starts fast."""

import argparse
import json
import os
import socket
import subprocess
import sys
import time

from n80 import config, machine, service

NOT_AVAILABLE = 75
START_SECONDS = 30
ANSWER_SECONDS = 90
SNIPPET = 160


class Unavailable(Exception):
    pass


def _exchange(ask: dict) -> tuple[bool, dict | None]:
    """One request to a running n80d: whether it was delivered, and the answer if one came back whole."""
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(ANSWER_SECONDS)
        try:
            s.connect(str(config.state_dir() / "n80d.sock"))
        except (FileNotFoundError, ConnectionRefusedError):
            return False, None
        try:
            s.sendall(json.dumps(ask).encode() + b"\n")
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
        return time.monotonic() if service.installed() else float("-inf")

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


def _print_hits(answer: dict):
    for hit in answer["hits"]:
        title = " ".join(hit["title"].split())[:SNIPPET]
        print(f"{hit['score']:.2f} {hit['root']}/{hit['path']}:{hit['line']}  {title}  [{hit['key']}]{'  test' if hit.get('test') else ''}")
        for line in _snippet(hit["summary"]):
            print(f"     {line}")
    if not answer["hits"]:
        print("no results")
    for note in answer["notes"]:
        print(f"note: {note}")


def _print_status(answer: dict):
    print(f"n80d {answer['pid']} up {answer['up_s']}s  model {answer['model']}  "
          f"{answer['footprint_gb']:.1f} GB now, {answer['peak_gb']:.1f} GB peak, {answer['limit_gb']:.1f} GB limit")
    for row in answer["repos"]:
        print(f"{row['repo']:28} {row['files']:6} files {row['entries']:7} entries {row.get('pending', '?'):>6} pending"
              f"{'  syncing' if row['syncing'] else ''}{'  FAULT: ' + row['fault'] if row['fault'] else ''}")


def _arguments() -> argparse.Namespace:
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
    commands.add_parser("status").add_argument("--json", action="store_true")
    return parser.parse_args()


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
    ask = vars(_arguments()) | {"cwd": cwd, "config": str(config.config_path())}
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
    if as_json:
        print(json.dumps(answer))
    elif command in ("search", "code"):
        _print_hits(answer)
    elif command == "show":
        hit = answer["hit"]
        print(f"{hit['file']}:{hit['line']}  {hit['title']}\n\n{hit['text']}")
    elif command == "sync":
        print(f"queued: {', '.join(answer['queued'])}")
    else:
        _print_status(answer)
    return 0


if __name__ == "__main__":
    sys.exit(main())
