# n80

Search notes and code comments by meaning, from any number of coding agents at once, on your own machine.

Agents already have `rg` for words they know and [`c80`](https://github.com/utilitydelta/column-80) for symbols they can name. `n80` is for what they can only describe: "why did we drop the two-phase handover", "the function that decides when a batch is full".

**Alpha.** Built and tested on an Apple Silicon Mac, and run on Linux with an NVIDIA RTX 5080 and systemd. Windows support (authenticated loopback TCP, `msvcrt` lock) is written and unit-tested without a GPU and has not been run on real hardware yet. The index format and the model may still change, and either one means indexing again.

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

Say which repos to index. Nothing is indexed that you did not name:

```sh
n80 repo add ~/notes
n80 repo add ~/work/my-service --exclude "archive/**"
n80 repo list
n80 repo remove notes       # deletes its entries from the index too, never the repo
```

`add` looks at which files git knows. Markdown and text are for `n80 search`, and code that `c80` can read (Rust, TypeScript, JavaScript, Go, Python, C#) is for `n80 code`, one entry per symbol. `--text` and `--code` choose the file types yourself.

That writes `~/.config/n80/config.toml`, which you can also edit by hand:

```toml
[repos.my-service]
path = "~/work/my-service"
extensions = [".md"]        # searched with `n80 search`
code = [".rs"]              # searched with `n80 code`
exclude = ["archive/**"]
```

To use a `c80` that is not on `PATH`, put `c80 = "/path/to/c80"` above the first repo.

### Tell your agents

They will not use what they do not know about.

#### Google Antigravity (macOS, Linux, Windows — Sandbox-Safe)

Antigravity's terminal sandbox blocks `~/.config/n80`, `~/.local/state/n80`, and daemon sockets. Install `n80` persistently first (e.g. `uv tool install n80`, not ephemeral `uvx`), then install the native Antigravity plugin once from a normal terminal so agents use `n80` over a read-only stdio MCP server without weakening the sandbox:

```sh
n80 antigravity install
```

That writes `~/.gemini/config/plugins/n80/` (`plugin.json`, `mcp_config.json`, `rules/AGENTS.md`, `skills/n80/SKILL.md`) with 5 strictly read-only `n80_*` MCP tools (`n80_search`, `n80_code`, `n80_show`, `n80_repos`, `n80_status`), keeping `PATH`, `N80_*`, `HF_*`, and proxy settings (never tokens). Remove it with `n80 antigravity uninstall`. You can also run `n80 mcp` directly with any MCP-compatible client.

#### Repo-local skill (Claude Code, Codex, OpenCode)

In a repo you run agents from:

```sh
n80 skill --install         # writes .claude/skills/n80 or .agents/skills/n80, whichever the repo uses
n80 skill --pointer         # prints two lines to add to AGENTS.md or CLAUDE.md
```

If its agents mostly search other repos, name those, and the skill will too: `n80 skill --install --in my-service,notes`.

### On a Mac

Let launchd run it:

```sh
n80 service install      # `n80 service uninstall` takes it away again
```

launchd then holds the socket and starts `n80d` when something connects, so agents in a sandbox can use it too, as long as their sandbox lets them open a unix socket. It also indexes changed files every 15 minutes, and loads the model only if there are any. The jobs keep the `PATH` and `N80_*` settings of the terminal you ran this in, so run it again if those change.

### On Linux

`systemd` already starts `n80d`. To index changed files on a timer as well, run this in a terminal where `c80` works:

```sh
mkdir -p ~/.config/systemd/user
cat > ~/.config/systemd/user/n80-sync.service <<EOF
[Service]
Type=oneshot
Environment="PATH=$PATH"
ExecStart=$(command -v n80) sync --changed
EOF
cat > ~/.config/systemd/user/n80-sync.timer <<EOF
[Timer]
OnBootSec=5min
OnUnitActiveSec=30min
[Install]
WantedBy=timers.target
EOF
systemctl --user daemon-reload
systemctl --user enable --now n80-sync.timer
```

An `n80d` that the timer starts gets its `PATH` from there. Without that line it does not find a `c80` or `node` from nvm, and `n80 status` says `C80Unusable`. Run this again if your `PATH` changes, such as after a new version of node.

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

`n80 "a question"` is short for `n80 search`. `--in` defaults to the repo you are in. `--under DIR`, `--ext md`, `-k 10` and `--json` narrow or reshape the answer. A code hit that is a test says so, by the same rules as `c80 callers --no-tests`.

`--kind` takes the names `c80 outline --kind` does, and `fn` covers methods too. Use it when you know what you are after, because a wrong kind hides the answer. The variants of an enum are `field`. A function is found by its doc comment, its signature and the comments at the top level of its body.

| Exit code | Meaning |
|---|---|
| 0 | Answered. A `note:` line says so if the index is behind the disk |
| 2 | The request was wrong, and the message says how |
| 75 | Not available. Use `rg` |

The first index of a large repo takes minutes. On an M1 Pro it runs at about 10 chunks a second, on an RTX 5080 at about 95.

## Limits

- The index is held in memory: about 130 MB for 17,000 entries. Past 100,000 on a 16 GB machine, watch `n80 status`.
- Indexing code needs memory for `c80` too, which starts a language server for each project it finds. One repo needed 18 of them and 14 GB. On Linux it may take half the machine's memory. It leaves after two idle minutes, and is only started for files that changed.
- A file that could not be indexed is not tried again until it changes, or until you run `n80 sync`. Do that after you update `c80` or install what a project was missing.
- Files over 5 MB are named in a note, not indexed.
- A repo taken out of the config by hand stays in the index file until `n80 repo remove NAME`.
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
