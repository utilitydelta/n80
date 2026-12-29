"""n80d: one process that owns the model and the index, however many agents ask.

Requests and replies are one JSON object per connection. One worker does everything in order, and searches
go ahead of indexing between GPU batches."""

import hmac
import itertools
import json
import os
import queue
import signal
import socket
import sqlite3
import sys
import threading
import time
from pathlib import Path
from typing import TextIO

from n80 import config, entries, files, machine, profile, service
from n80.config import Repo

WAITING = 32
REFRESH_SECONDS = 5.0
RETRIES = 5
RETRY_SECONDS = 5.0  # Doubles each time.
STARTED = time.time()


class Refused(Exception):
    """The caller asked for something that cannot be done. The message is for them."""


def log(message: str):
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {message}", file=sys.stderr, flush=True)


def reply(connection: socket.socket, body: dict):
    with connection:
        try:
            connection.sendall(json.dumps(body).encode() + b"\n")
        except OSError:
            pass  # The caller gave up waiting.


class Embedder:
    """Loads the model on first use and dies before it outgrows the machine."""

    def __init__(self):
        self.model = None

    def load(self):
        if self.model is None:
            from n80.model import Model
            t = time.monotonic()
            self.model = Model()
            log(f"model loaded on {self.model.device} in {time.monotonic() - t:.1f}s")
        return self.model

    def embed(self, texts: list[str]) -> list[list[float]]:
        try:
            return self.load().embed(texts)
        finally:
            # Also when it failed: running out of GPU memory is when the footprint is at its worst.
            used, _ = machine.footprint(os.getpid())
            if used > machine.FOOTPRINT_LIMIT:
                # Die alone rather than drag the machine down. The files in hand are still marked as changed.
                log(f"footprint {used / 1e9:.1f} GB is over the limit, exiting")
                os._exit(70)


class Worker:
    def __init__(self, settings: config.Config, embedder: Embedder, index):
        self.embedder, self.index = embedder, index
        self.known: dict[str, Catchup] = {}  # Also of repos the current config does not name: what was queued for them is still done.
        self.faults: dict[str, str] = {}
        self.retries: dict[str, tuple[int, float]] = {}  # attempts so far, and when the next one is due
        self.killed = ""  # The pid of the n80d before this one, if it did not get to leave by itself. Until the next sync.
        self.configure(settings)

    def configure(self, settings: config.Config):
        """Callers may take turns with different configs. What was queued or half done for a repo stays, unless the repo itself changed."""
        from n80.index import Catchup  # Slow to import, and early callers are already queueing.
        self.settings = settings
        entries.use_c80(settings.c80)
        for name, repo in settings.repos.items():
            old = self.known.get(name)
            if old is None or old.repo != repo:
                self.known[name] = Catchup(self.index, repo)
                self.known[name].due = old is not None and old.busy()
                self.caught_up(name)
        self.catchups = {name: self.known[name] for name in settings.repos}

    def repos(self, names: list[str], cwd: str) -> list[Repo]:
        known = self.settings.repos
        valid = f"Valid: {', '.join(sorted(known))}"
        if not names:
            here = [r for r in known.values() if cwd and Path(cwd).resolve().is_relative_to(r.root.resolve())]
            if not here:
                raise Refused(f"{cwd or 'a deleted folder'} is not in an indexed repo, so name one with --in. {valid}")
            return [max(here, key=lambda r: len(r.root.resolve().parts))]
        if unknown := [n for n in names if n not in known]:
            raise Refused(f"unknown repo {', '.join(unknown)}. {valid}")
        return [known[n] for n in names]

    def work(self, now: float) -> float | None:
        """One GPU batch of background indexing. Returns how long until there is more to do, or None if there is nothing."""
        waits = []
        for name, catchup in self.known.items():
            if not catchup.busy():
                continue
            if (wait := self.retries.get(name, (0, 0.0))[1] - now) > 0:
                waits.append(wait)
                continue
            try:
                self.embedder.load()  # Not inside a batch, or a model that kills n80d would be blamed on the files.
                catchup.step()
                if not catchup.busy():
                    self.caught_up(name)
            except Exception as e:
                self.faults[name] = self.describe(e)
                catchup.due = True
                self.failed(name, now)
            return 0.0
        return min(waits, default=None)

    def describe(self, e: Exception) -> str:
        return self.index.explain(e) if isinstance(e, sqlite3.Error) else f"{type(e).__name__}: {e}"

    def caught_up(self, name: str):
        self.faults.pop(name, None)
        self.retries.pop(name, None)

    def failed(self, name: str, now: float):
        attempts = self.retries.pop(name, (0, 0.0))[0] + 1
        log(f"refresh of {name} failed, attempt {attempts} of {RETRIES + 1}: {self.faults[name]}")
        if attempts > RETRIES:
            self.known[name].stop()  # Until somebody asks again.
        else:
            self.retries[name] = attempts, now + RETRY_SECONDS * 2 ** (attempts - 1)

    def refresh(self, repos: list[Repo], kind: str) -> tuple[list[str], set[str]]:
        """Spend a few seconds catching up with the disk. Returns what the caller should know about the rest, and the repos that failed."""
        faulty, notes, deadline, first = set(), [], time.monotonic() + REFRESH_SECONDS, True
        for repo in repos:
            catchup = self.catchups[repo.name]
            if not repo.root.is_dir():
                notes.append(f"{repo.root} does not exist, so {repo.name} results may be stale")
                continue
            try:
                catchup.look()
                while (first or time.monotonic() < deadline) and catchup.step(kind):
                    first = False
                if not catchup.busy():
                    self.caught_up(repo.name)
            except Exception as e:
                # Left to the background, whose retries this does not use up.
                self.faults[repo.name] = self.describe(e)
                catchup.due = True
                faulty.add(repo.name)
                notes.append(f"{repo.name} could not be refreshed, results may be stale: {self.describe(e)}")
                continue
            if left := catchup.of_kind(kind, catchup.todo):
                notes.append(f"{len(left)} changed files in {repo.name} not indexed yet")
            if bad := catchup.of_kind(kind, catchup.failed):
                notes.append(f"{len(bad)} files in {repo.name} could not be indexed, first {bad[0]}: {catchup.failed[bad[0]][1]}")
        return notes, faulty

    def nested(self, repo: Repo, cwd: str) -> list[str]:
        """A repo or worktree inside this one is not indexed as part of it, so its callers must not think they searched it."""
        here, root = Path(cwd).resolve(), repo.root.resolve()
        inner = next((p for p in (here, *here.parents) if p == root or (p / ".git").exists()), root)
        return [] if inner == root else [f"{inner} is a separate git checkout and is not indexed, these results are from {root}"]

    def folders(self, under: str, repos: list[Repo]) -> dict[str, str]:
        """The folder to search in each repo that has it, "" for the whole repo."""
        if not under:
            return {r.name: "" for r in repos}
        found = {}
        for repo in repos:
            root = repo.root.resolve()
            path = (root / under).resolve()
            if path.is_dir() and path.is_relative_to(root):
                found[repo.name] = "" if path == root else str(path.relative_to(root))
        if not found:
            raise Refused(f"no folder {under} in {', '.join(r.name for r in repos)}")
        return found

    def holding(self, folders: dict[str, str], kind: str, faulty: set[str]) -> dict[str, str]:
        """Drops the folders with nothing to find in them. If that is all of them, no results would be a wrong answer."""
        kept = {}
        for name, folder in folders.items():
            catchup = self.catchups[name]
            # A repo that could not be refreshed is searched as it was, and has a note.
            if not folder or name in faulty or any(p.startswith(f"{folder}/") for p in catchup.of_kind(kind, catchup.disk)):
                kept[name] = folder
        if not kept:
            raise Refused(f"no {kind} is indexed under {', '.join(f'{n}/{f}' for n, f in folders.items())}: "
                          "it is excluded, a separate checkout, or spelled in another case")
        return kept

    def search(self, ask: dict) -> dict:
        repos = self.repos(ask["repos"], ask["cwd"])
        kind = ask["kind"]
        if not ask["query"].strip():
            raise Refused("the query is empty")
        if ask["limit"] < 1:
            raise Refused("-k must be at least 1")
        have = [r for r in repos if (r.code if kind == "code" else r.extensions)]
        skipped = []
        if without := ", ".join(r.name for r in repos if r not in have):
            skipped = [f"no code is indexed for {without}" if kind == "code" else f"no text is indexed for {without}, only code"]
        if not have:
            others = ", ".join(r.name for r in self.settings.repos.values() if r.code) or "none"
            raise Refused(skipped[0] + (f". Has code: {others}" if kind == "code" else ""))
        repos = have
        tests = {"no": False, "only": True}.get(ask.get("tests"))
        try:
            symbols = entries.kinds(ask.get("symbols", ""))
        except KeyError as e:
            raise Refused(f"--kind does not know {e}. Valid: {', '.join(entries.KINDS)}") from e
        folders = self.folders(ask["under"], repos)
        repos = [r for r in repos if r.name in folders]
        indexed = sorted({e for r in repos for e in (r.code if kind == "code" else r.extensions)})
        wanted = ask["extension"] and "." + ask["extension"].lstrip(".").lower()
        extensions = [e for e in indexed if e.lower() == wanted]
        if wanted and not extensions:
            raise Refused(f"no {wanted} files are indexed there. Valid: {', '.join(indexed)}")
        self.embedder.load()  # Before the clock starts, or a cold start would spend the whole refresh budget.
        start = time.monotonic()
        notes, faulty = self.refresh(repos, kind)
        notes += skipped
        notes += ([] if ask["repos"] else self.nested(repos[0], ask["cwd"]))
        folders = self.holding(folders, kind, faulty)
        refreshed = time.monotonic()
        prefix = profile.CODE_PREFIX if kind == "code" else profile.SEARCH_PREFIX
        [vector] = self.embedder.embed([(prefix + ask["query"])[:profile.MAX_CHARS]])
        hits = self.index.search(vector, folders, kind, ask["limit"], extensions, tests, symbols)
        for hit in hits:
            hit["root"] = str(self.settings.repos[hit["repo"]].root)
        return {"hits": hits, "notes": notes, "refresh_ms": round((refreshed - start) * 1000),
                "search_ms": round((time.monotonic() - refreshed) * 1000)}

    def show(self, ask: dict) -> dict:
        found = ask["key"] and self.index.show(ask["key"])
        if not found or found["repo"] not in self.settings.repos:
            raise Refused(f"no entry {ask['key']}. Ids change when a file is re-indexed, so search again")
        return {"hit": found}

    def sync(self, ask: dict) -> dict:
        repos = self.repos(ask["repos"], ask["cwd"]) if ask["repos"] else list(self.settings.repos.values())
        queued = [r for r in repos if r.root.is_dir()]
        if missing := [str(r.root) for r in repos if ask["repos"] and r not in queued]:
            raise Refused(f"{', '.join(missing)} does not exist on this machine")
        self.killed = ""
        for repo in queued:
            if ask.get("changed"):
                try:
                    self.catchups[repo.name].look()  # Now, because work() loads the model before it looks.
                except Exception as e:
                    self.faults[repo.name] = self.describe(e)
            else:
                self.catchups[repo.name].retry_failed()
                self.retries.pop(repo.name, None)
        return {"queued": [r.name for r in queued]}

    def forget(self, ask: dict) -> dict:
        name = ask["repo"]
        if name in self.settings.repos:
            raise Refused(f"{name} is still in the config")
        self.known.pop(name, None)
        self.caught_up(name)
        return {"files": self.index.erase(name)}

    def status(self, ask: dict) -> dict:
        rows = []
        for repo in self.settings.repos.values():
            count, total = self.index.counts(repo.name)
            known = self.index.failures(repo) | self.catchups[repo.name].failed  # An n80d that has just started has not looked yet.
            failed = {p: why for p, (signature, why) in known.items() if files.signature(repo.root / p) == signature}
            row = {"repo": repo.name, "files": count, "entries": total, "syncing": self.catchups[repo.name].busy(), "fault": self.faults.get(repo.name, "")}
            if failed:
                row["fault"] = row["fault"] or f"{len(failed)} files could not be indexed, first {next(iter(failed))}: {next(iter(failed.values()))}"
            if not repo.root.is_dir():
                row["fault"] = f"{repo.root} does not exist"
            else:
                try:
                    gone, changed = self.index.pending(repo)
                    row["pending"] = len({*gone, *changed} - failed.keys())
                except Exception as e:
                    row["fault"] = self.describe(e)
            rows.append(row)
        used, peak = machine.footprint(os.getpid())
        return {"pid": os.getpid(), "up_s": round(time.time() - STARTED), "model": self.embedder.model.device if self.embedder.model else "not loaded",
                "footprint_gb": used / 1e9, "peak_gb": peak / 1e9, "limit_gb": machine.FOOTPRINT_LIMIT / 1e9, "killed": self.killed, "repos": rows}

    def answer(self, ask: dict) -> dict:
        try:
            return {"search": self.search, "show": self.show, "sync": self.sync, "forget": self.forget, "status": self.status}[ask["command"]](ask)
        except Refused as e:
            return {"error": str(e)}
        except Exception as e:
            log(f"{ask.get('command')} failed: {self.describe(e)}")
            return {"error": f"n80d: {self.describe(e)}", "unavailable": True}


def start(settings: config.Config, state: Path) -> Worker:
    from n80.index import Index

    embedder = Embedder()
    return Worker(settings, embedder, Index(state, embedder.embed))


def accept(listener: socket.socket, waiting: queue.PriorityQueue, token: str | None = None):
    order = itertools.count()
    while True:
        try:
            connection, _ = listener.accept()
        except OSError as e:
            if listener.fileno() == -1:
                return
            # On a Mac the socket launchd holds reports aborted connections once n80d has been started a second time.
            log(f"accept failed: {e}")
            time.sleep(0.05)  # So an error that stays does not spin.
            continue
        try:
            connection.settimeout(2)
            with connection.makefile("rb") as lines:
                ask = json.loads(lines.readline())
            if token is not None:
                supplied = ask.pop("_token", None) if isinstance(ask, dict) else None
                if not isinstance(supplied, str) or not hmac.compare_digest(supplied.encode("utf-8"), token.encode("utf-8")):
                    reply(connection, {"error": "unauthorized", "unavailable": True})
                    continue
            waiting.put_nowait((1 if ask["command"] == "sync" else 0, next(order), connection, ask))
        except queue.Full:
            reply(connection, {"error": "busy", "unavailable": True})
        except Exception as e:  # Nothing one caller sends may end this loop for the others.
            reply(connection, {"error": f"bad request: {e}"})


def config_version() -> tuple[str, int]:
    path = config.config_path()
    try:
        return str(path), path.stat().st_mtime_ns
    except OSError:
        return str(path), 0


def main() -> int:
    # Set by a git hook or alias that called n80, these would point every `git ls-files` here at the caller's repo.
    for name in [n for n in os.environ if n.startswith("GIT_")]:
        del os.environ[name]
    # An ordinary kill leaves by way of the `finally`s, so it does not count as a death in the file being indexed.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    state = config.state_dir()
    if not machine.WINDOWS:
        os.umask(0o077)
    given = machine.launchd_socket(service.SOCKET)
    lock = open(state / "n80d.lock", "a+")
    try:
        # Held until the process ends, however it ends. Whoever holds it owns the index, and the socket unless launchd does.
        # launchd would start us again at once, so then wait for the other one to finish.
        machine.lock_file(lock, blocking=bool(given))
    except BlockingIOError:
        return 0
    lock.seek(0)
    killed = lock.read().strip()  # Whoever leaves by itself takes its pid out.
    lock.truncate(0)
    print(os.getpid(), file=lock, flush=True)
    try:
        return run(state, given, lock, killed)
    except SystemExit:
        lock.truncate(0)
        raise


def run(state: Path, given: socket.socket | None, lock: TextIO, killed: str) -> int:
    if given is not None:
        listener, token = given, None
    else:
        listener, token = machine.listen_endpoint(state)
    waiting: queue.PriorityQueue = queue.PriorityQueue(WAITING)
    # Accept before the slow imports, so early callers queue instead of failing.
    threading.Thread(target=accept, args=(listener, waiting, token), daemon=True).start()
    loaded = config_version()
    try:
        worker = start(config.load(), state)
    except Exception as e:
        log(f"cannot start: {type(e).__name__}: {e}")
        turn_away(waiting, f"n80d cannot start: {type(e).__name__}: {e}")
        if given is None:
            machine.cleanup_endpoint(state)
        lock.truncate(0)
        return 1
    log(f"n80d {os.getpid()} ready")
    if killed:
        log(f"n80d {killed} was killed or crashed")
        worker.killed = killed
    serve(worker, waiting, loaded)
    worker.index.db.close()
    # In this order, so that a caller whose connection closes can start the next n80d at once.
    if given is None:
        machine.cleanup_endpoint(state)
    listener.close()
    lock.truncate(0)
    lock.close()
    while not waiting.empty():
        waiting.get()[2].close()
    return 0


def listen(path: Path) -> socket.socket:
    path.unlink(missing_ok=True)
    listener = socket.socket(socket.AF_UNIX)
    listener.bind(str(path))
    listener.listen(64)
    return listener


def turn_away(waiting: queue.PriorityQueue, reason: str):
    """Tell whoever is queued why, for as long as callers of the same moment keep arriving."""
    deadline = time.monotonic() + 2
    while (left := deadline - time.monotonic()) > 0:
        try:
            _, _, connection, _ = waiting.get(timeout=left)
        except queue.Empty:
            return
        reply(connection, {"error": reason, "unavailable": True})


def serve(worker: Worker, waiting: queue.PriorityQueue, loaded: tuple[str, int]):
    """Answer until there is nothing left to do. Each caller is answered from its own config as it is now."""
    idle = float(os.environ.get("N80_IDLE_SECONDS", machine.IDLE_SECONDS))
    while True:
        # Look for a caller first, then do one batch: a search never waits for more than that.
        try:
            _, _, connection, ask = waiting.get_nowait()
        except queue.Empty:
            pause = worker.work(time.monotonic())
            if pause == 0:
                continue
            try:
                _, _, connection, ask = waiting.get(timeout=idle if pause is None else pause)
            except queue.Empty:
                if pause is None:
                    log("idle, exiting")
                    return
                continue
        if "config" in ask:
            os.environ["N80_CONFIG"] = ask["config"]
        if (version := config_version()) != loaded:
            try:
                worker.configure(config.load())
                loaded = version
                log("config loaded again")
            except Exception as e:
                # The old one is kept, and the next caller tries again: the file may be half written.
                reply(connection, {"error": f"the new config cannot be used: {type(e).__name__}: {e}", "unavailable": True})
                continue
        reply(connection, worker.answer(ask))


if __name__ == "__main__":
    sys.exit(main())
