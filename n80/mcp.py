"""`n80 mcp`: zero-dependency stdio JSON-RPC 2.0 MCP server exposing read-only semantic search tools.

Antigravity's OS-level terminal sandbox (macOS Seatbelt, Linux namespaces, Windows AppContainer) blocks
host config/state paths and daemon sockets. Running `n80 mcp` as a local stdio MCP server inside an
Antigravity plugin keeps the terminal sandbox intact while giving agents full warm-daemon access.

Wire invariant: stdout carries ONLY single-line JSON-RPC 2.0 objects."""

import importlib.metadata
import json
import os
import sys
from typing import Any, BinaryIO

from n80 import cli, config

DEFAULT_PROTOCOL_VERSION = "2025-03-26"
SUPPORTED_PROTOCOL_VERSIONS = {"2025-03-26", "2024-11-05"}

READ_ONLY_ANNOTATIONS = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}


def _version() -> str:
    try:
        return importlib.metadata.version("n80")
    except importlib.metadata.PackageNotFoundError:
        return "0.3.0"


MCP_TOOLS = [
    {
        "name": "n80_search",
        "description": "Search notes, decisions, and documents by meaning using the local n80d daemon.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Full phrase describing what you are looking for."},
                "repos": {"type": ["array", "string"], "items": {"type": "string"}, "description": "Optional repo names to search."},
                "under": {"type": "string", "description": "Restrict results to this subdirectory."},
                "ext": {"type": "string", "description": "Restrict results to this file extension."},
                "limit": {"type": "integer", "minimum": 1, "description": "Maximum hits (default 5)."},
                "cwd": {"type": "string", "description": "Optional repo directory used when repos is omitted."},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "n80_code",
        "description": "Search functions, types, and symbols by what their signature and comments say.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Full phrase describing what the code does."},
                "repos": {"type": ["array", "string"], "items": {"type": "string"}, "description": "Optional repo names to search."},
                "kind": {"type": "string", "description": "Optional comma-separated kinds (fn, struct, enum, trait, field, ...)."},
                "tests": {"type": "string", "enum": ["no", "only"], "description": "'no' skips test code; 'only' searches test code."},
                "under": {"type": "string", "description": "Restrict results to this subdirectory."},
                "ext": {"type": "string", "description": "Restrict results to this file extension."},
                "limit": {"type": "integer", "minimum": 1, "description": "Maximum hits (default 5)."},
                "cwd": {"type": "string", "description": "Optional repo directory used when repos is omitted."},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "n80_show",
        "description": "Show the full text behind a hit key returned by n80_search or n80_code.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "key": {"type": "string", "description": "Hit key shown in brackets at the end of a search hit."},
            },
            "required": ["key"],
            "additionalProperties": False,
        },
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "n80_repos",
        "description": "List the repositories configured in n80.",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "n80_status",
        "description": "Show n80d daemon status without spawning a daemon.",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        "annotations": READ_ONLY_ANNOTATIONS,
    },
]


class _InvalidParams(Exception):
    pass


def _write(out: BinaryIO, payload: dict[str, Any]):
    out.write(json.dumps(payload).encode("utf-8") + b"\n")
    out.flush()


def _text_result(text: str, is_error: bool = False) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def _repo_list(raw: Any) -> list[str]:
    if raw is None or raw == "":
        return []
    if isinstance(raw, str):
        return [part.strip() for part in raw.split(",") if part.strip()]
    if isinstance(raw, list) and all(isinstance(item, str) for item in raw):
        return [item.strip() for item in raw if item.strip()]
    raise ValueError("repos must be a string or list of strings")


def _default_cwd(args: dict[str, Any]) -> str:
    raw = args.get("cwd")
    if isinstance(raw, str) and raw.strip():
        return raw
    try:
        return os.getcwd()
    except OSError:
        return ""


def _require_str(args: dict[str, Any], key: str) -> str:
    val = args.get(key)
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f"{key} is required and must be a non-empty string")
    return val


def _optional_str(args: dict[str, Any], key: str, default: str = "") -> str:
    val = args.get(key)
    if val is None:
        return default
    if not isinstance(val, str):
        raise ValueError(f"{key} must be a string")
    return val


def _optional_int(args: dict[str, Any], key: str, default: int) -> int:
    val = args.get(key)
    if val is None:
        return default
    if isinstance(val, bool) or not isinstance(val, int) or val < 1:
        raise ValueError(f"{key} must be a positive integer")
    return val


_TOOL_SCHEMAS = {tool["name"]: tool["inputSchema"] for tool in MCP_TOOLS}


def _check_known_args(name: str, args: dict[str, Any]):
    schema = _TOOL_SCHEMAS.get(name)
    if schema is None:
        return
    allowed = set(schema.get("properties", {}).keys())
    unknown = sorted(set(args.keys()) - allowed)
    if unknown:
        raise ValueError(f"unknown argument(s) for {name}: {', '.join(unknown)}")


def _call_tool(name: str, raw_args: Any) -> dict[str, Any]:
    if name not in _TOOL_SCHEMAS:
        raise _InvalidParams(f"unknown tool: {name}")
    if raw_args is not None and not isinstance(raw_args, dict):
        raise ValueError("arguments must be an object")
    args = raw_args if isinstance(raw_args, dict) else {}
    try:
        _check_known_args(name, args)
        if name == "n80_repos":
            repos = list(config.load().repos.values())
            text = cli.format_repos(repos)
            return _text_result(text or "no repos configured")

        if name in ("n80_search", "n80_code"):
            query = _require_str(args, "query")
            repos = _repo_list(args.get("repos"))
            under = _optional_str(args, "under")
            extension = _optional_str(args, "ext")
            limit = _optional_int(args, "limit", 5)
            ask: dict[str, Any] = {
                "command": "search",
                "kind": "code" if name == "n80_code" else "text",
                "query": query,
                "repos": repos,
                "under": under,
                "extension": extension,
                "limit": limit,
                "cwd": _default_cwd(args),
                "config": str(config.config_path()),
            }
            if name == "n80_code":
                ask["symbols"] = _optional_str(args, "kind")
                tests = args.get("tests")
                if tests is not None:
                    if tests not in ("no", "only"):
                        raise ValueError("tests must be 'no' or 'only'")
                    ask["tests"] = tests
            answer = cli.request(ask)
            if answer.get("unavailable"):
                return _text_result(f"n80: {answer['error']}. Use rg", True)
            if "error" in answer:
                return _text_result(f"n80: {answer['error']}", True)
            return _text_result(cli.format_hits(answer))

        if name == "n80_show":
            key = _require_str(args, "key")
            answer = cli.request({"command": "show", "key": key, "cwd": _default_cwd(args), "config": str(config.config_path())})
            if answer.get("unavailable"):
                return _text_result(f"n80: {answer['error']}. Use rg", True)
            if "error" in answer:
                return _text_result(f"n80: {answer['error']}", True)
            return _text_result(cli.format_show(answer))

        if name == "n80_status":
            ask = {"command": "status", "cwd": _default_cwd(args), "config": str(config.config_path())}
            # Probe an existing daemon directly so status stays strictly read-only and never spawns n80d.
            try:
                delivered, answer = cli._exchange(ask)
            except (OSError, PermissionError) as e:
                return _text_result(f"n80: {e}. Use rg", True)
            if not delivered or answer is None:
                return _text_result("n80d is not running")
            if answer.get("unavailable"):
                return _text_result(f"n80: {answer['error']}. Use rg", True)
            if "error" in answer:
                return _text_result(f"n80: {answer['error']}", True)
            return _text_result(cli.format_status(answer))

        raise _InvalidParams(f"unknown tool: {name}")
    except _InvalidParams:
        raise
    except cli.Unavailable as e:
        return _text_result(f"n80: {e}. Use rg", True)
    except FileNotFoundError:
        return _text_result(f"n80: there is no {config.config_path()} yet. Run `n80 repo add PATH` first", True)
    except PermissionError as e:
        return _text_result(f"n80: {e}. Use rg", True)
    except (ValueError, OSError) as e:
        return _text_result(f"n80: {e}", True)


def _handle(msg: dict[str, Any], out: BinaryIO):
    has_id = "id" in msg
    msg_id = msg.get("id")
    if msg.get("jsonrpc") != "2.0":
        if has_id:
            _write(out, {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32600, "message": "invalid request: jsonrpc must be '2.0'"}})
        return
    method = msg.get("method")
    if not isinstance(method, str):
        if has_id:
            _write(out, {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32600, "message": "invalid request: missing method"}})
        return
    if not has_id:
        return

    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
    if method == "initialize":
        requested = params.get("protocolVersion")
        version = requested if isinstance(requested, str) and requested in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
        _write(out, {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": version,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "n80", "version": _version()},
            },
        })
        return
    if method == "ping":
        _write(out, {"jsonrpc": "2.0", "id": msg_id, "result": {}})
        return
    if method == "resources/list":
        _write(out, {"jsonrpc": "2.0", "id": msg_id, "result": {"resources": []}})
        return
    if method == "prompts/list":
        _write(out, {"jsonrpc": "2.0", "id": msg_id, "result": {"prompts": []}})
        return
    if method == "tools/list":
        _write(out, {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": MCP_TOOLS}})
        return
    if method == "tools/call":
        name = params.get("name")
        if not isinstance(name, str) or not name:
            _write(out, {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32602, "message": "invalid params: tool name is required"}})
            return
        try:
            result = _call_tool(name, params.get("arguments"))
        except _InvalidParams as e:
            _write(out, {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32602, "message": str(e)}})
            return
        _write(out, {"jsonrpc": "2.0", "id": msg_id, "result": result})
        return
    _write(out, {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32601, "message": f"method not found: {method}"}})


def serve(inp: BinaryIO | None = None, out: BinaryIO | None = None) -> int:
    reader = sys.stdin.buffer if inp is None else inp
    writer = sys.stdout.buffer if out is None else out
    try:
        for raw in reader:
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                _write(writer, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
                continue
            if not isinstance(msg, dict):
                _write(writer, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}})
                continue
            _handle(msg, writer)
    except BrokenPipeError:
        return 0
    return 0
