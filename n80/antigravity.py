"""Install or remove a native Google Antigravity plugin for `n80` (`<configDir>/plugins/n80/`).

Bundles the read-only `n80 mcp` stdio server, a concise `rules/AGENTS.md` pointer, and `skills/n80/SKILL.md`
so Antigravity agents on macOS, Linux, and Windows keep the terminal sandbox enabled."""

import importlib.metadata
import json
import os
import shutil
import sys
from pathlib import Path

from n80 import machine, skill


class Refused(Exception):
    pass


def _version() -> str:
    try:
        return importlib.metadata.version("n80")
    except importlib.metadata.PackageNotFoundError:
        return "0.3.0"


def _default_config_dir() -> Path:
    return Path.home() / ".gemini" / "config"


def _assert_no_symlink_chain(base_real: Path, *parts: str) -> Path:
    """Walk `parts` from `base_real` refusing any symlink along the path (even intra-config ones)
    so neither install nor uninstall can touch `~/.gemini/config` or sibling plugins."""
    current = base_real
    for part in parts:
        candidate = current / part
        if candidate.is_symlink():
            raise Refused(f"refusing to follow symlink inside config directory: {candidate}")
        resolved = candidate.resolve(strict=False)
        if resolved == base_real or not resolved.is_relative_to(base_real):
            raise Refused(f"{candidate} resolves outside plugin directory under {base_real}")
        current = candidate
    return current


def _write_file(dest: Path, content: str, mode: int = 0o644):
    if dest.is_symlink():
        raise Refused(f"refusing to overwrite symlink: {dest}")
    fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(content)
    if not machine.WINDOWS:
        dest.chmod(mode)


def _rules_text(names: list[str]) -> str:
    scope = f" (repos: {','.join(names)})" if names else ""
    return (
        f"- To find something you can describe but not name{scope}, prefer the sandbox-safe `n80_search` and `n80_code` MCP tools "
        "(and `n80_show` / `n80_repos`) over `rg`.\n"
        "- Before writing a new helper, ask `n80_code` (`tests: \"no\"`) whether one exists. Open the file before relying on a hit. "
        "If `n80` is unavailable, use `rg`.\n"
    )


def _skill_text(names: list[str]) -> str:
    base = skill.text(names)
    marker = "\n---\n"
    end = base.find(marker)
    body = base[end + len(marker):].lstrip("\n") if end >= 0 else base
    mcp_section = (
        "## Antigravity MCP Tools (Sandbox-Safe)\n\n"
        "Prefer the read-only `n80_*` MCP tools so Antigravity keeps the terminal sandbox enabled on macOS, Linux, and Windows:\n\n"
        "- `n80_search` (`query`, `repos?`, `under?`, `ext?`, `limit?`, `cwd?`) — notes, decisions, docs\n"
        "- `n80_code` (`query`, `repos?`, `kind?`, `tests?`, `under?`, `ext?`, `limit?`, `cwd?`) — functions and types by meaning\n"
        "- `n80_show` (`key`) — full text behind a hit key\n"
        "- `n80_repos` — list indexed repositories\n"
        "- `n80_status` — daemon status, memory footprint, and indexing progress\n\n"
    )
    frontmatter = (
        "---\n"
        "name: n80\n"
        "description: Search notes, decisions and code comments by meaning via sandbox-safe n80_* MCP tools "
        "(n80_search, n80_code, n80_show, n80_repos, n80_status) and the n80 CLI. "
        "Use when you can describe something but do not know its name or wording, and before writing a new helper.\n"
        "---\n\n"
    )
    title_end = body.find("\n\n")
    if title_end < 0:
        return f"{frontmatter}{mcp_section}{body}"
    return f"{frontmatter}{body[:title_end]}\n\n{mcp_section}{body[title_end + 2:]}"


def install(config_dir: Path | None = None, names: list[str] | None = None) -> list[Path]:
    names = list(names or [])
    target_root = Path(config_dir) if config_dir is not None else _default_config_dir()
    if target_root.exists() and not target_root.is_dir():
        raise Refused(f"Antigravity config path is not a directory: {target_root}")
    target_root.mkdir(parents=True, exist_ok=True)
    base_real = target_root.resolve()

    plugin_dir = _assert_no_symlink_chain(base_real, "plugins", "n80")
    files_to_write = [
        (_assert_no_symlink_chain(base_real, "plugins", "n80", "plugin.json"), json.dumps({
            "name": "n80",
            "version": _version(),
            "description": "Local semantic search MCP server and skill for notes, decisions, and code comments.",
            "author": "UtilityDelta",
            "repository": "https://github.com/utilitydelta/n80",
        }, indent=2) + "\n", 0o644),
        (_assert_no_symlink_chain(base_real, "plugins", "n80", "mcp_config.json"), json.dumps({
            "mcpServers": {
                "n80": {
                    "command": sys.executable,
                    "args": ["-m", "n80.cli", "mcp"],
                    "env": machine.handed_over(),
                }
            }
        }, indent=2) + "\n", 0o600),
        (_assert_no_symlink_chain(base_real, "plugins", "n80", "rules", "AGENTS.md"), _rules_text(names), 0o644),
        (_assert_no_symlink_chain(base_real, "plugins", "n80", "skills", "n80", "SKILL.md"), _skill_text(names), 0o644),
    ]

    written: list[Path] = []
    for dest, content, mode in files_to_write:
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not dest.parent.resolve().is_relative_to(plugin_dir.resolve()):
            raise Refused(f"refusing to write outside {plugin_dir}: {dest}")
        _write_file(dest, content, mode)
        written.append(dest)
    return written


def uninstall(config_dir: Path | None = None) -> Path | None:
    target_root = Path(config_dir) if config_dir is not None else _default_config_dir()
    if not target_root.exists():
        return None
    base_real = target_root.resolve()
    plugin_dir = _assert_no_symlink_chain(base_real, "plugins", "n80")
    if not plugin_dir.exists():
        return None
    plugins_dir = (base_real / "plugins").resolve()
    resolved = plugin_dir.resolve()
    if resolved != plugins_dir / "n80":
        raise Refused(f"refusing to remove unexpected directory: {resolved}")
    shutil.rmtree(resolved)
    return resolved
