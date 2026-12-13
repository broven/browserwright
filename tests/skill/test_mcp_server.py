"""Integration tests for ``browserwright mcp`` stdio protocol and schemas (T1 + negative)."""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from browserwright.mcp import build_server
from browserwright.mcp.protocol import (
    ERR_INVALID_PARAMS,
    ERR_METHOD_NOT_FOUND,
    ERR_PARSE,
    McpStdioServer,
    ToolSpec,
    ok_outcome,
)
from browserwright.mcp.tools import TOOL_METADATA

EXPECTED_22_TOOLS = {
    # Session (5)
    "session_new",
    "session_list",
    "session_attach_active",
    "session_recover",
    "session_end",
    # Navigation & interaction (6)
    "navigate",
    "click",
    "fill",
    "press",
    "wait_for",
    "eval_js",
    # Observation & tabs (5)
    "snapshot",
    "read_markdown",
    "screenshot",
    "tabs",
    "switch_tab",
    # Human handoff (4)
    "handoff_start",
    "handoff_wait",
    "handoff_status",
    "handoff_cancel",
    # Extensions (2)
    "execute",
    "search",
}

EXPECTED_READ_ONLY_TOOLS = {
    "session_list",
    "snapshot",
    "read_markdown",
    "screenshot",
    "tabs",
    "handoff_wait",
    "handoff_status",
    "search",
}


def _rpc(method: str, params: dict | None = None, req_id: int | None = 1) -> str:
    msg: dict = {"jsonrpc": "2.0", "method": method}
    if req_id is not None:
        msg["id"] = req_id
    if params is not None:
        msg["params"] = params
    return json.dumps(msg)


def _run_mcp_subprocess(
    lines: list[str], *, bs_home: Path
) -> tuple[list[dict], str, int]:
    env = dict(os.environ)
    env["BS_HOME"] = str(bs_home)
    env["BW_DAEMON_URL"] = "http://127.0.0.1:1"  # explicit unreachable; never auto-starts
    binary = Path(sys.executable).with_name("browserwright")
    proc = subprocess.run(
        [str(binary), "mcp"],
        input="\n".join(lines) + "\n",
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    replies = []
    for raw in proc.stdout.splitlines():
        if not raw.strip():
            continue
        # Every single stdout line must be valid JSON-RPC — zero stray logs.
        replies.append(json.loads(raw))
    return replies, proc.stderr, proc.returncode


def test_t1_mcp_handshake_and_22_tools_schema_compliance(tmp_path: Path):
    """T1: real `browserwright mcp` subprocess handshake, ping, and 22-tool contract."""
    replies, stderr, rc = _run_mcp_subprocess(
        [
            _rpc(
                "initialize",
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "pytest", "version": "1.0"},
                },
                req_id=1,
            ),
            _rpc("notifications/initialized", {}, req_id=None),
            _rpc("ping", {}, req_id=2),
            _rpc("tools/list", {}, req_id=3),
        ],
        bs_home=tmp_path / "bs_home",
    )
    assert rc == 0, f"mcp exited {rc}; stderr={stderr}"
    by_id = {r["id"]: r for r in replies}
    assert set(by_id) == {1, 2, 3}

    init = by_id[1]["result"]
    assert init["protocolVersion"] == "2024-11-05"
    assert init["serverInfo"]["name"] == "browserwright"
    assert init["capabilities"]["tools"] == {"listChanged": False}
    assert "session_new" in init["instructions"]

    assert by_id[2]["result"] == {}

    tools = by_id[3]["result"]["tools"]
    assert len(tools) == 22
    names = {t["name"] for t in tools}
    assert names == EXPECTED_22_TOOLS

    # Verify Claude Code / MCP schema constraints on every tool.
    for tool in tools:
        full_name = f"mcp__browserwright__{tool['name']}"
        assert len(full_name) <= 128
        assert isinstance(tool["description"], str) and tool["description"].strip()

        inp = tool["inputSchema"]
        assert inp.get("type") == "object"
        for forbidden in ("anyOf", "oneOf", "allOf"):
            assert forbidden not in inp, f"root combinator in {tool['name']}"
        for prop_name in inp.get("properties", {}):
            assert 1 <= len(prop_name) <= 64
            assert prop_name.isascii()

        out = tool["outputSchema"]
        assert out.get("type") == "object"
        assert "ok" in out.get("properties", {})

        is_ro = bool(tool.get("annotations", {}).get("readOnlyHint"))
        assert is_ro == (tool["name"] in EXPECTED_READ_ONLY_TOOLS), tool["name"]

    # Confirm site-skills / memory are deliberately excluded from MCP (Q6=B).
    assert not any("memory" in n or "site_skill" in n or "task" in n for n in names)


def test_mcp_protocol_negative_paths_and_unknown_session(tmp_path: Path):
    """Negative JSON-RPC errors + unknown session_id structured error without crashing."""
    replies, stderr, rc = _run_mcp_subprocess(
        [
            "{not-valid-json",
            _rpc("unknown/method", {}, req_id=10),
            _rpc("tools/call", {"name": "no_such_tool", "arguments": {}}, req_id=11),
            _rpc("tools/call", {"name": "session_list", "arguments": ["bad"]}, req_id=12),
            _rpc(
                "tools/call",
                {"name": "eval_js", "arguments": {"session_id": "99999", "expression": "1+1"}},
                req_id=13,
            ),
            _rpc(
                "tools/call",
                {"name": "click", "arguments": {"session_id": "1"}},
                req_id=14,
            ),
            _rpc(
                "tools/call",
                {"name": "click", "arguments": {"session_id": "1", "ref": "e1", "selector": "#a"}},
                req_id=15,
            ),
            _rpc("tools/call", {"name": "session_list", "arguments": {}}, req_id=16),
        ],
        bs_home=tmp_path / "bs_home",
    )
    assert rc == 0, stderr

    parse_err = next(r for r in replies if r.get("id") is None)
    assert parse_err["error"]["code"] == ERR_PARSE

    by_id = {r["id"]: r for r in replies if r.get("id") is not None}
    assert by_id[10]["error"]["code"] == ERR_METHOD_NOT_FOUND
    assert by_id[11]["error"]["code"] == ERR_INVALID_PARAMS
    assert by_id[12]["error"]["code"] == ERR_INVALID_PARAMS

    # Tool-level failures return structured MCP isError instead of crashing.
    r13 = by_id[13]["result"]
    assert r13["isError"] is True
    assert r13["structuredContent"]["ok"] is False
    assert r13["structuredContent"]["error"]["code"] == "NoSession"
    assert r13["structuredContent"]["error"].get("fix")
    assert json.loads(r13["content"][0]["text"]) == r13["structuredContent"]

    for req_id in (14, 15):
        res = by_id[req_id]["result"]
        assert res["isError"] is True
        assert res["structuredContent"]["error"]["code"] == "InvalidArguments"

    # Server stayed healthy after all errors.
    r16 = by_id[16]["result"]
    assert r16.get("isError") is not True
    assert r16["structuredContent"] == {"ok": True, "sessions": []}


def test_mcp_stdout_guard_and_concurrent_dispatch():
    """Handlers printing to stdout never corrupt frames, and a blocking call does not block another."""
    unblock = threading.Event()
    started = threading.Event()

    def slow_handler(_args: dict):
        print("STRAY STDOUT NOISE THAT MUST GO TO STDERR")
        started.set()
        unblock.wait(timeout=5.0)
        return ok_outcome({"done": "slow"})

    def fast_handler(_args: dict):
        assert started.wait(timeout=2.0)
        unblock.set()
        return ok_outcome({"done": "fast"})

    server = McpStdioServer(
        tools=[
            ToolSpec(
                name="slow",
                description="blocks until fast runs",
                input_schema={"type": "object", "properties": {}},
                output_schema={"type": "object", "properties": {"ok": {"type": "boolean"}}},
                handler=slow_handler,
            ),
            ToolSpec(
                name="fast",
                description="unblocks slow",
                input_schema={"type": "object", "properties": {}},
                output_schema={"type": "object", "properties": {"ok": {"type": "boolean"}}},
                handler=fast_handler,
            ),
        ],
        instructions="test",
    )

    stdin_buf = io.StringIO(
        "\n".join([
            _rpc("tools/call", {"name": "slow", "arguments": {}}, req_id=1),
            _rpc("tools/call", {"name": "fast", "arguments": {}}, req_id=2),
        ])
        + "\n"
    )
    stdout_buf = io.StringIO()
    t0 = time.monotonic()
    rc = server.serve(stdin=stdin_buf, stdout=stdout_buf, redirect_sys_stdout=True)
    elapsed = time.monotonic() - t0
    assert rc == 0
    assert elapsed < 3.0, "fast call was blocked behind slow call"

    lines = [json.loads(ln) for ln in stdout_buf.getvalue().splitlines() if ln.strip()]
    by_id = {m["id"]: m["result"]["structuredContent"] for m in lines}
    assert by_id[1] == {"ok": True, "done": "slow"}
    assert by_id[2] == {"ok": True, "done": "fast"}


def test_mcp_help_and_bad_cli_args():
    binary = Path(sys.executable).with_name("browserwright")
    help_proc = subprocess.run([str(binary), "mcp", "--help"], capture_output=True, text=True, timeout=15)
    assert help_proc.returncode == 0
    assert "browserwright mcp" in help_proc.stdout

    bad_proc = subprocess.run([str(binary), "mcp", "--bogus"], capture_output=True, text=True, timeout=15)
    assert bad_proc.returncode == 1
    assert "unexpected arguments" in bad_proc.stderr


def test_build_server_matches_metadata():
    server = build_server()
    assert len(server.list_tools()) == len(TOOL_METADATA) == 22


def test_mcp_long_running_waits_never_starve_worker_pool():
    """Ten concurrent blocking long_running calls must not starve normal tools."""
    release = threading.Event()
    entered = threading.Barrier(11, timeout=5.0)

    def blocking_wait(_args: dict):
        entered.wait()
        release.wait(timeout=5.0)
        return ok_outcome({"state": "handed_back"})

    def fast_status(_args: dict):
        entered.wait()
        release.set()
        return ok_outcome({"state": "pending"})

    server = McpStdioServer(
        tools=[
            ToolSpec(
                name="wait",
                description="long wait",
                input_schema={"type": "object", "properties": {}},
                output_schema={"type": "object", "properties": {"ok": {"type": "boolean"}}},
                handler=blocking_wait,
                long_running=True,
            ),
            ToolSpec(
                name="status",
                description="fast check",
                input_schema={"type": "object", "properties": {}},
                output_schema={"type": "object", "properties": {"ok": {"type": "boolean"}}},
                handler=fast_status,
            ),
        ],
        instructions="test",
        max_workers=2,
    )

    lines = [_rpc("tools/call", {"name": "wait", "arguments": {}}, req_id=i) for i in range(1, 11)]
    lines.append(_rpc("tools/call", {"name": "status", "arguments": {}}, req_id=99))
    stdout_buf = io.StringIO()
    t0 = time.monotonic()
    rc = server.serve(stdin=io.StringIO("\n".join(lines) + "\n"), stdout=stdout_buf, redirect_sys_stdout=False)
    assert rc == 0
    assert time.monotonic() - t0 < 3.0
    msgs = [json.loads(ln) for ln in stdout_buf.getvalue().splitlines() if ln.strip()]
    assert len(msgs) == 11
    by_id = {m["id"]: m["result"]["structuredContent"] for m in msgs}
    assert by_id[99] == {"ok": True, "state": "pending"}


def test_mcp_non_finite_floats_emit_strict_rfc8259_json():
    """NaN and Infinity values are sanitized so strict JS JSON.parse succeeds."""
    server = McpStdioServer(
        tools=[
            ToolSpec(
                name="nan_tool",
                description="returns non-finite floats",
                input_schema={"type": "object", "properties": {}},
                output_schema={"type": "object", "properties": {"ok": {"type": "boolean"}}},
                handler=lambda _a: ok_outcome(
                    {"a": float("nan"), "b": float("inf"), "nested": [float("-inf"), 1.5]}
                ),
            ),
        ],
        instructions="test",
    )
    stdout_buf = io.StringIO()
    rc = server.serve(
        stdin=io.StringIO(_rpc("tools/call", {"name": "nan_tool", "arguments": {}}, req_id=1) + "\n"),
        stdout=stdout_buf,
        redirect_sys_stdout=False,
    )
    assert rc == 0
    raw_line = stdout_buf.getvalue().strip()
    assert "NaN" not in raw_line and "Infinity" not in raw_line
    parsed = json.loads(raw_line)
    assert parsed["result"]["structuredContent"] == {
        "ok": True,
        "a": None,
        "b": None,
        "nested": [None, 1.5],
    }


def test_mcp_executor_temp_files_cleaned_on_exception(monkeypatch, tmp_path: Path):
    """If run_on_executor raises, no bw-mcp-* temp files are leaked."""
    from browserwright.mcp import handlers

    created: list[str] = []
    real_mkstemp = handlers.tempfile.mkstemp

    def tracking_mkstemp(*args, **kwargs):
        fd, path = real_mkstemp(*args, dir=str(tmp_path), **kwargs)
        created.append(path)
        return fd, path

    monkeypatch.setattr(handlers.tempfile, "mkstemp", tracking_mkstemp)
    monkeypatch.setattr(handlers, "_resolve_bound_session", lambda sid: object())

    def boom(*_args, **_kwargs):
        raise RuntimeError("simulated transport drop")

    monkeypatch.setattr(handlers, "run_on_executor", boom)

    _, _, _, err = handlers._run_executor_json(
        "s1", "pass", {}, timeout_ms=5000, with_binary_out=True
    )
    assert err is not None and err.is_error is True
    assert len(created) == 2
    assert [p for p in created if Path(p).exists()] == []


def test_mcp_remote_and_ssh_tunnel_large_chunked_transfer(monkeypatch):
    """When executor does not share filesystem (remote or SSH localhost forward), >16KB payloads transfer losslessly."""
    from browserwright._executor.protocol import ExecuteResponse
    from browserwright.mcp import handlers

    remote_globals: dict = {}

    def fake_remote_run_on_executor(_sess, code: str, *, timeout_ms: int, env: dict):
        # Simulate a remote host: BW_MCP_OUT points to a path that does NOT exist
        # on the remote executor (even if URL were loopback via SSH tunnel).
        remote_env = dict(env)
        if "BW_MCP_OUT" in remote_env:
            remote_env["BW_MCP_OUT"] = "/nonexistent-remote-fs/bw-mcp-out.json"
        if "BW_MCP_BIN" in remote_env:
            remote_env["BW_MCP_BIN"] = "/nonexistent-remote-fs/bw-mcp-bin.bin"

        old_env = {k: os.environ.get(k) for k in remote_env}
        buf = io.StringIO()
        prev_out = sys.stdout
        try:
            os.environ.update(remote_env)
            sys.stdout = buf
            exec(compile(code, "<remote-exec>", "exec"), remote_globals)
        finally:
            sys.stdout = prev_out
            for k, old in old_env.items():
                if old is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = old
        out = buf.getvalue()
        # Enforce the exact 10,000-char executor transport cap so any unchunked
        # large write would fail loudly here just like in production.
        assert len(out) <= 10_000, f"remote console exceeded 10KB cap: {len(out)}"
        return ExecuteResponse(console=out, exit_code=0)

    monkeypatch.setattr(handlers, "_resolve_bound_session", lambda sid: object())
    monkeypatch.setattr(handlers, "run_on_executor", fake_remote_run_on_executor)

    big_text = ("line-of-text-" + "x" * 90 + "\n") * 200  # >20,000 chars
    raw_png = b"\x89PNG\r\n\x1a\n" + os.urandom(18_000)
    remote_globals["_TEST_TEXT"] = big_text
    remote_globals["_TEST_BIN"] = raw_png

    code = (
        "_bw_res = {'text': _TEST_TEXT, 'nan': float('nan')}\n"
        "_bw_raw_bytes = _TEST_BIN\n"
        + handlers._EMIT_RESULT_SNIPPET
    )
    data, got_bytes, _, err = handlers._run_executor_json(
        "s1", code, {}, timeout_ms=5000, with_binary_out=True
    )
    assert err is None, err
    assert data is not None
    assert data["text"] == big_text
    assert data["nan"] is None
    assert got_bytes == raw_png
    # Chunk store cleaned up after final slice.
    assert remote_globals.get("__bw_mcp_chunks__") == {}
