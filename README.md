# n80

Search notes and code comments by meaning, from any number of coding agents at once, on your own machine.

Agents already have `rg` for words they know and [`c80`](https://github.com/utilitydelta/column-80) for symbols they can name. `n80` is for what they can only describe: "why did we drop the two-phase handover", "the function that decides when a batch is full".

**Alpha.** Built and tested on an Apple Silicon Mac. The Linux path (NVIDIA GPU, systemd) is written, and its tests pass without a GPU, but it has not been run on real hardware. No Windows. The index format and the model may still change, and either one means indexing again.

## Why a daemon

Good embeddings need a model of about 3 GB. Ten agents that each load one will take the machine down.

- `n80` is a small client that starts in milliseconds. It never loads the model or opens the index.
- `n80d` is one process that owns both. The first call starts it, a lock keeps it to one, and it exits after a few idle minutes.
- Every search first catches up with the disk for up to 5 seconds. If it cannot finish, the answer says what is missing.

Nothing leaves the machine. The model is downloaded once from Hugging Face.

## Install

Needs Python 3.11, [uv](https://docs.astral.sh/uv/) and git. Searching code also needs `c80` 0.11.0 or later.

```sh
uv tool install n80
npm install -g @utilitydelta/c80       # only for `n80 code`
```

Name your repos in `~/.config/n80/config.toml`. To use a `c80` that is not on `PATH`, add `c80 = "/path/to/c80"` above them.

```toml
[repos.notes]
path = "~/notes"

[repos.my-service]
path = "~/work/my-service"
extensions = [".md"]        # searched with `n80 search`. Default: .md and .txt
code = [".rs"]              # searched with `n80 code`, one entry per symbol
exclude = ["archive/**"]
```

On a Mac, let launchd run it:

```sh
n80 service install      # `n80 service uninstall` takes it away again
```

launchd then holds the socket and starts `n80d` when something connects, so agents in a sandbox can use it too, as long as their sandbox lets them open a unix socket. It also indexes changed files every 15 minutes, and loads the model only if there are any. The jobs keep the `PATH` and `N80_*` settings of the terminal you ran this in, so run it again if those change. On Linux, `systemd` already starts `n80d`. For the timer, run `n80 sync --changed` from one of your own.

## Use

```sh
n80 search "why did we drop the two-phase handover" --in notes
n80 code "decides when a batch is full" --in my-service
n80 code "decides when a batch is full" --no-tests          # something to reuse
n80 code "state kept while a file is closed" --kind struct,enum
n80 code "a batch that fills mid-write" --only-tests        # is this case covered?
n80 show 861ba8a571         # the full text behind a hit
n80 sync                    # index in the background now
n80 status
```

`--in` defaults to the repo you are in. `--under DIR`, `--ext md`, `-k 10` and `--json` narrow or reshape the answer. A code hit that is a test says so, by the same rules as `c80 callers --no-tests`.

`--kind` takes the names `c80 outline --kind` does, and `fn` covers methods too. Use it when you know what you are after, because a wrong kind hides the answer. The variants of an enum are `field`. A function is found by its doc comment, its signature and the comments at the top level of its body.

To have your agents use it, put something like this in `AGENTS.md` or `CLAUDE.md`:

```md
- Know the word? `rg`. Know the symbol? `c80`. Can only describe it? `n80`.
- `n80 search "<question>"` for notes and decisions, `n80 code "<what it does>" --no-tests` before writing a new helper.
- Search two or three repos with `--in a,b`. One can crowd out another, so raise `-k` or ask each by itself when both sides matter.
- `n80 code` finds the right area more often than the exact symbol. Confirm with `c80` or by reading the file.
- Exit code 75 means it is not available. Use `rg` and carry on.
```

| Exit code | Meaning |
|---|---|
| 0 | Answered. A `note:` line says so if the index is behind the disk |
| 2 | The request was wrong, and the message says how |
| 75 | Not available. Use `rg` |

The first index of a large repo takes minutes. On an M1 Pro it runs at about 10 chunks a second.

## Limits

- The index is held in memory: about 130 MB for 17,000 entries. Past 100,000 on a 16 GB machine, watch `n80 status`.
- Files over 5 MB are named in a note, not indexed.
- A repo removed from the config stays in the index file. To forget it, stop `n80d` and delete the `.db` file in `~/.local/state/n80`.
- On a Mac, `n80d` cannot be started from inside a sandbox, unless launchd does it: `n80 service install`.

`N80_CONFIG`, `N80_STATE` and `N80_IDLE_SECONDS` override the config file, the state folder and the idle limit.

## Work on it

```sh
uv venv && uv pip install -e . pytest
.venv/bin/python -m pytest tests --ignore tests/oracle    # no model, about a minute
.venv/bin/python -m pytest tests/oracle                   # the real daemon and model
.venv/bin/python -m eval.acceptance
```

## Licence

Apache-2.0. The embedding model, `microsoft/harrier-oss-v1-0.6b`, is MIT and is not part of this package.
