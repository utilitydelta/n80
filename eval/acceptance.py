"""Does the real n80d, with the real model, survive what agents will do to it?

    .venv/bin/python -m eval.acceptance

Uses its own state folder and config, and removes them afterwards. About a minute."""

import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


from n80 import machine

N80 = Path(sys.executable).parent / "n80"
IDLE = 6


def main() -> int:
    failures = []

    def check(name: str, good: bool, detail: str):
        print(f"{'ok  ' if good else 'FAIL'} {name}: {detail}", flush=True)
        if not good:
            failures.append(name)

    # /tmp, because a Mac's TMPDIR is too long for a unix socket path.
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        root = Path(tmp) / "notes"
        subprocess.run(["git", "init", "-q", root], check=True)
        for i, topic in enumerate(["sourdough starter hydration", "bicycle chain wear", "lease renewal under clock skew", "tomato blight", "sail trim upwind"]):
            (root / f"note{i}.md").write_text(f"# Note {i}\n\nEverything we learned about {topic}.\n")
        config = Path(tmp) / "config.toml"
        config.write_text(f'[repos.notes]\npath = "{root}"\n')
        env = {**os.environ, "N80_CONFIG": str(config), "N80_STATE": f"{tmp}/s", "N80_IDLE_SECONDS": str(IDLE)}

        def n80(*args: str) -> tuple[int, str]:
            run = subprocess.run([N80, *args], env=env, capture_output=True, text=True)
            return run.returncode, run.stdout + run.stderr

        def search(query: str) -> tuple[int, str]:
            return n80("search", query, "--in", "notes", "-k", "1")

        def daemons() -> list[int]:
            """Every n80d on the machine started with this test's state folder."""
            found = subprocess.run(["ps", "axeww", "-o", "pid=,command="], capture_output=True, text=True).stdout
            return [int(line.split()[0]) for line in found.splitlines() if "-m n80.daemon" in line and f"N80_STATE={tmp}/s" in line]

        try:
            t = time.monotonic()
            with ThreadPoolExecutor(20) as pool:
                answers = list(pool.map(search, ["how do we handle leases when clocks drift"] * 20))
            right = sum(code == 0 and "note2.md" in out for code, out in answers)
            running = daemons()
            check("20 cold parallel searches", right == 20, f"{right} right in {time.monotonic() - t:.1f}s {next((o for c, o in answers if c), '')}")
            check("one process", len(running) == 1, f"{running}")
            _, peak = machine.footprint(running[0])
            check("under the limit", peak < machine.FOOTPRINT_LIMIT, f"peak {peak / 1e9:.1f} of {machine.FOOTPRINT_LIMIT / 1e9:.1f} GB")

            t = time.monotonic()
            search("bread")
            check("warm search", True, f"{(time.monotonic() - t) * 1000:.0f} ms end to end")

            (root / "fresh.md").write_text("The espresso grinder burrs were replaced on Tuesday.")
            code, out = search("coffee equipment maintenance")
            check("a file saved a moment ago is found", "fresh.md" in out, out.splitlines()[0])
            (root / "fresh.md").unlink()
            code, out = search("coffee equipment maintenance")
            check("a file deleted a moment ago is not", code == 0 and "fresh.md" not in out, out.splitlines()[0])

            # A long file, so the kill lands while it is being indexed.
            (root / "long.md").write_text("".join(f"Entry {i}: the pump ran at {i} rpm.\n" for i in range(2000)))
            threading.Timer(1.5, os.kill, (running[0], signal.SIGKILL)).start()
            code, out = search("sail trim")
            survivor = daemons()
            check("killed mid-search", survivor != running and len(survivor) == 1, f"that search exited {code}, n80d {running} became {survivor}")
            (root / "long.md").unlink()
            code, out = search("fungus on vegetables")
            check("the next search works", code == 0 and "note3.md" in out, out.splitlines()[0])

            while "syncing" in n80("status")[1]:
                time.sleep(0.5)
            deadline = time.monotonic() + IDLE + 5
            while daemons() and time.monotonic() < deadline:
                time.sleep(0.5)
            check("exits when idle", not daemons(), f"idle limit {IDLE}s, still running {daemons()}")
            if failures:
                print(Path(f"{tmp}/s/n80d.log").read_text()[-1500:])
        finally:
            for pid in daemons():
                os.kill(pid, signal.SIGKILL)
    print(json.dumps({"failures": failures}))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
