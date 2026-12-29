"""Tests for n80 0.3.0: sandbox PermissionError exit 75, Windows-portable primitives,
zero-dependency stdio MCP server, and native Antigravity plugin installer."""

import io
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from n80 import cli, config, machine

ROOT = Path(__file__).parent.parent


def test_repo_list_permission_error_exits_75_with_rg_hint(monkeypatch, capsys):
    def deny():
        raise PermissionError(1, "Operation not permitted", "/Users/dev/.config/n80/config.toml")

    monkeypatch.setattr(config, "load", deny)
    monkeypatch.setattr(sys, "argv", ["n80", "repo", "list"])
    code = cli.main()
    err = capsys.readouterr().err
    assert code == 75
    assert "Use rg" in err
    assert "Operation not permitted" in err


def test_tcp_endpoint_round_trip_and_token_auth():
    # Uses a short temp dir so it works identically on macOS, Linux, and Windows.
    with tempfile.TemporaryDirectory(dir="/tmp" if Path("/tmp").is_dir() else None) as tmp:
        state = Path(tmp)
        server, token = machine.listen_tcp_endpoint(state)
        try:
            assert token and len(token) == 64
            endpoint = json.loads((state / "n80d.endpoint").read_text())
            assert endpoint["port"] == server.getsockname()[1]
            assert endpoint["token"] == token
            client, client_token = machine.connect_tcp_endpoint(state, timeout=5)
            try:
                assert client_token == token
                conn, _ = server.accept()
                with conn:
                    conn.sendall(b"ok\n")
                assert client.recv(16) == b"ok\n"
            finally:
                client.close()
        finally:
            server.close()
            machine.cleanup_tcp_endpoint(state)
        assert not (state / "n80d.endpoint").exists()


def test_lock_file_nonblocking_contention(tmp_path):
    lock_path = tmp_path / "test.lock"
    with open(lock_path, "a+") as f1, open(lock_path, "a+") as f2:
        machine.lock_file(f1, blocking=False)
        with pytest.raises(BlockingIOError):
            machine.lock_file(f2, blocking=False)


def test_daemon_rejects_missing_or_wrong_token_on_tcp_endpoint():
    from n80 import daemon
    import queue
    import threading

    with tempfile.TemporaryDirectory(dir="/tmp" if Path("/tmp").is_dir() else None) as tmp:
        state = Path(tmp)
        server, token = machine.listen_tcp_endpoint(state)
        waiting = queue.PriorityQueue(8)
        thread = threading.Thread(target=daemon.accept, args=(server, waiting, token), daemon=True)
        thread.start()
        try:
            bad, _ = machine.connect_tcp_endpoint(state, timeout=5)
            with bad:
                bad.sendall(json.dumps({"command": "status", "_token": "wrong"}).encode() + b"\n")
                reply = json.loads(bad.makefile("rb").readline())
            assert reply["unavailable"] is True and "unauthorized" in reply["error"]
            assert waiting.empty()

            good, got_token = machine.connect_tcp_endpoint(state, timeout=5)
            with good:
                good.sendall(json.dumps({"command": "status", "_token": got_token}).encode() + b"\n")
                _, _, conn, ask = waiting.get(timeout=5)
                assert "_token" not in ask and ask["command"] == "status"
                daemon.reply(conn, {"ok": True})
                assert json.loads(good.makefile("rb").readline()) == {"ok": True}
        finally:
            server.close()
            machine.cleanup_tcp_endpoint(state)


def test_mcp_stdio_protocol_and_read_only_tools(tmp_path, monkeypatch):
    from n80 import mcp

    cfg = tmp_path / "config.toml"
    cfg.write_text('[repos.notes]\npath = "~/notes"\nextensions = [".md"]\n')
    monkeypatch.setenv("N80_CONFIG", str(cfg))
    monkeypatch.setattr(cli, "request", lambda ask: {
        "hits": [{"repo": "notes", "root": "/tmp/notes", "path": "a.md", "line": 3, "title": "Why", "summary": "Reason here", "key": "abc123", "score": 0.91}],
        "notes": [],
    } if ask.get("command") == "search" else {
        "hit": {"file": "notes/a.md", "line": 3, "title": "Why", "text": "Full body"}
    })
    monkeypatch.setattr(cli, "_exchange", lambda ask: (True, {
        "pid": 42, "up_s": 5, "model": "mps", "footprint_gb": 1.0, "peak_gb": 1.2, "limit_gb": 4.5,
        "repos": [{"repo": "notes", "files": 1, "entries": 2, "pending": 0, "syncing": False, "fault": ""}],
    }))

    lines = [
        "\n",
        "{bad json\n",
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}) + "\n",
        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n",
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}) + "\n",
        json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/list"}) + "\n",
        json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "n80_repos", "arguments": {}}}) + "\n",
        json.dumps({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "n80_search", "arguments": {"query": "why"}}}) + "\n",
        json.dumps({"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "n80_code", "arguments": {"query": "batch full", "tests": "no"}}}) + "\n",
        json.dumps({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "n80_show", "arguments": {"key": "abc123"}}}) + "\n",
        json.dumps({"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": {"name": "n80_status", "arguments": {}}}) + "\n",
        json.dumps({"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "unknown_tool", "arguments": {}}}) + "\n",
        json.dumps({"jsonrpc": "2.0", "id": 10, "method": "no/such"}) + "\n",
    ]
    out = io.BytesIO()
    assert mcp.serve(io.BytesIO("".join(lines).encode()), out) == 0
    replies = [json.loads(line) for line in out.getvalue().decode().splitlines() if line.strip()]
    assert any(r.get("error", {}).get("code") == -32700 for r in replies)
    by_id = {r["id"]: r for r in replies if "id" in r and r["id"] is not None}

    assert by_id[1]["result"]["serverInfo"]["name"] == "n80"
    assert by_id[2]["result"] == {}
    tools = by_id[3]["result"]["tools"]
    assert sorted(t["name"] for t in tools) == ["n80_code", "n80_repos", "n80_search", "n80_show", "n80_status"]
    for t in tools:
        assert t["annotations"] == {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        }
    assert not by_id[4]["result"]["isError"] and "notes" in by_id[4]["result"]["content"][0]["text"]
    assert not by_id[5]["result"]["isError"] and "abc123" in by_id[5]["result"]["content"][0]["text"]
    assert not by_id[6]["result"]["isError"] and "abc123" in by_id[6]["result"]["content"][0]["text"]
    assert not by_id[7]["result"]["isError"] and "Full body" in by_id[7]["result"]["content"][0]["text"]
    assert not by_id[8]["result"]["isError"] and "n80d 42" in by_id[8]["result"]["content"][0]["text"]
    assert by_id[9]["error"]["code"] == -32602
    assert by_id[10]["error"]["code"] == -32601


def test_mcp_handles_unavailable_and_permission_error_cleanly(monkeypatch):
    from n80 import mcp

    def fail_load():
        raise PermissionError(1, "Operation not permitted", "config.toml")

    def fail_req(ask):
        raise cli.Unavailable("down")

    monkeypatch.setattr(config, "load", fail_load)
    monkeypatch.setattr(cli, "request", fail_req)

    reqs = [
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "n80_repos", "arguments": {}}}) + "\n",
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "n80_search", "arguments": {"query": "x"}}}) + "\n",
    ]
    out = io.BytesIO()
    assert mcp.serve(io.BytesIO("".join(reqs).encode()), out) == 0
    by_id = {r["id"]: r for r in (json.loads(line) for line in out.getvalue().decode().splitlines())}
    assert by_id[1]["result"]["isError"] is True and "Operation not permitted" in by_id[1]["result"]["content"][0]["text"]
    assert by_id[2]["result"]["isError"] is True and "Use rg" in by_id[2]["result"]["content"][0]["text"]


def test_antigravity_install_uninstall_and_symlink_guard(tmp_path, monkeypatch):
    from n80 import antigravity

    monkeypatch.setenv("HF_TOKEN", "should-never-leak")
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    cfg_dir = tmp_path / "gemini-config"
    written = antigravity.install(cfg_dir, names=["notes", "app"])
    plugin_dir = cfg_dir / "plugins" / "n80"
    assert len(written) == 4
    manifest = json.loads((plugin_dir / "plugin.json").read_text())
    assert manifest["name"] == "n80" and manifest["version"] == "0.3.0"
    mcp_text = (plugin_dir / "mcp_config.json").read_text()
    assert "should-never-leak" not in mcp_text
    mcp_cfg = json.loads(mcp_text)
    assert mcp_cfg["mcpServers"]["n80"]["args"] == ["-m", "n80.cli", "mcp"]
    rules_text = (plugin_dir / "rules" / "AGENTS.md").read_text()
    assert "n80_search" in rules_text and "notes,app" in rules_text
    skill_text = (plugin_dir / "skills" / "n80" / "SKILL.md").read_text()
    assert skill_text.startswith("---\nname: n80\n") and len(skill_text.encode()) < 24000
    assert "n80_code" in skill_text

    if shutil.which("agy"):
        val = subprocess.run(["agy", "plugin", "validate", "--strict", str(plugin_dir)], capture_output=True, text=True)
        assert val.returncode == 0, val.stdout + val.stderr

    assert antigravity.uninstall(cfg_dir) == plugin_dir.resolve()
    assert not plugin_dir.exists()
    assert antigravity.uninstall(cfg_dir) is None

    # Symlink escape must refuse before writing anything outside cfg_dir.
    esc_cfg = tmp_path / "esc-cfg"
    outside = tmp_path / "outside"
    esc_cfg.mkdir()
    outside.mkdir()
    (esc_cfg / "plugins").symlink_to(outside)
    with pytest.raises(antigravity.Refused, match="symlink"):
        antigravity.install(esc_cfg)
    assert list(outside.iterdir()) == []
    with pytest.raises(antigravity.Refused, match="symlink"):
        antigravity.uninstall(esc_cfg)

    # In-dir symlink to parent or sibling must never wipe cfg_dir or overwrite config files.
    parent_cfg = tmp_path / "parent-cfg"
    (parent_cfg / "plugins").mkdir(parents=True)
    (parent_cfg / "keep.txt").write_text("do not delete")
    (parent_cfg / "plugins" / "n80").symlink_to("..")
    with pytest.raises(antigravity.Refused, match="symlink"):
        antigravity.uninstall(parent_cfg)
    assert (parent_cfg / "keep.txt").read_text() == "do not delete"
    with pytest.raises(antigravity.Refused, match="symlink"):
        antigravity.install(parent_cfg)

    leaf_cfg = tmp_path / "leaf-cfg"
    (leaf_cfg / "plugins" / "n80").mkdir(parents=True)
    (leaf_cfg / "mcp_config.json").write_text("precious")
    (leaf_cfg / "plugins" / "n80" / "mcp_config.json").symlink_to("../../mcp_config.json")
    with pytest.raises(antigravity.Refused, match="symlink"):
        antigravity.install(leaf_cfg)
    assert (leaf_cfg / "mcp_config.json").read_text() == "precious"


def test_corrupt_endpoint_and_non_ascii_token(tmp_path):
    from n80 import daemon
    import queue
    import threading

    bad_ep = tmp_path / "n80d.endpoint"
    bad_ep.write_text("{corrupt")
    with pytest.raises(FileNotFoundError):
        machine.connect_tcp_endpoint(tmp_path, timeout=1)

    with tempfile.TemporaryDirectory(dir="/tmp" if Path("/tmp").is_dir() else None) as tmp:
        state = Path(tmp)
        server, token = machine.listen_tcp_endpoint(state)
        waiting = queue.PriorityQueue(8)
        threading.Thread(target=daemon.accept, args=(server, waiting, token), daemon=True).start()
        try:
            s, _ = machine.connect_tcp_endpoint(state, timeout=5)
            with s:
                s.sendall(json.dumps({"command": "status", "_token": "é"}).encode("utf-8") + b"\n")
                reply = json.loads(s.makefile("rb").readline())
            assert reply["error"] == "unauthorized" and reply["unavailable"] is True
        finally:
            server.close()
            machine.cleanup_tcp_endpoint(state)


def test_mcp_status_never_spawns_and_validates_protocol_version(monkeypatch):
    from n80 import mcp

    monkeypatch.setattr(cli, "_exchange", lambda ask: (False, None))
    monkeypatch.setattr(cli, "request", lambda ask: pytest.fail("n80_status must not spawn n80d"))
    reqs = [
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "1999-01-01"}}) + "\n",
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "n80_status", "arguments": {}}}) + "\n",
        json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "n80_status", "arguments": {"bogus": 1}}}) + "\n",
    ]
    out = io.BytesIO()
    assert mcp.serve(io.BytesIO("".join(reqs).encode()), out) == 0
    by_id = {r["id"]: r for r in (json.loads(line) for line in out.getvalue().decode().splitlines())}
    assert by_id[1]["result"]["protocolVersion"] == "2025-03-26"
    assert by_id[2]["result"] == {"content": [{"type": "text", "text": "n80d is not running"}], "isError": False}
    assert by_id[3]["result"]["isError"] is True and "unknown argument" in by_id[3]["result"]["content"][0]["text"]


def test_n80_search_under_permission_error_exits_75(monkeypatch, capsys):
    def deny(ask):
        raise PermissionError(1, "Operation not permitted", "/Users/dev/.local/state/n80")

    monkeypatch.setattr(cli, "_ask", deny)
    monkeypatch.setattr(sys, "argv", ["n80", "search", "hello"])
    code = cli.main()
    err = capsys.readouterr().err
    assert code == 75 and "Use rg" in err
