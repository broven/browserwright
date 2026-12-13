"""Black-box E2E tests for ``browserwright mcp`` (T2–T7).

Drives a real isolated daemon + real Chrome through real ``browserwright mcp``
stdio subprocesses (and real ``cotree`` ``ctx.mcp`` for T7).
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
import websockets

from .conftest import published_endpoint, scrubbed_env

_BS_HOME = Path(__file__).resolve().parent / "_bs_home" / "cdp"
_PROXY_VARS = (
    "http_proxy", "https_proxy", "all_proxy", "no_proxy",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
)


def _mcp_env(runtime_dir: str) -> dict[str, str]:
    env = {k: v for k, v in scrubbed_env().items() if k not in _PROXY_VARS}
    env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env.get("PATH", "")
    env["XDG_RUNTIME_DIR"] = runtime_dir
    env["XDG_CACHE_HOME"] = str(Path(runtime_dir) / "cache")
    env["XDG_CONFIG_HOME"] = str(Path(runtime_dir) / "config")
    env["TMPDIR"] = runtime_dir
    env["BW_DAEMON_URL"] = published_endpoint(runtime_dir) or ""
    env["BS_HOME"] = str(_BS_HOME)
    env["BD_CONFIG"] = ""
    assert env["BW_DAEMON_URL"], "isolated test daemon did not publish its endpoint"
    return env


class _McpClient:
    """Concurrent JSON-RPC 2.0 stdio client driving a real `browserwright mcp` process."""

    def __init__(self, runtime_dir: str) -> None:
        binary = Path(sys.executable).with_name("browserwright")
        self.proc = subprocess.Popen(
            [str(binary), "mcp"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            env=_mcp_env(runtime_dir),
        )
        assert self.proc.stdin is not None
        assert self.proc.stdout is not None
        assert self.proc.stderr is not None
        self._lock = threading.Lock()
        self._next_id = 1
        self._pending: dict[int, "queue.Queue[dict[str, Any]]"] = {}
        self.stderr_lines: list[str] = []
        self._reader = threading.Thread(target=self._read_stdout, daemon=True)
        self._err_reader = threading.Thread(target=self._read_stderr, daemon=True)
        self._reader.start()
        self._err_reader.start()

    def _read_stdout(self) -> None:
        assert self.proc.stdout is not None
        for raw in self.proc.stdout:
            line = raw.strip()
            if not line:
                continue
            msg = json.loads(line)
            req_id = msg.get("id")
            with self._lock:
                box = self._pending.pop(req_id, None)
            if box is not None:
                box.put(msg)

    def _read_stderr(self) -> None:
        assert self.proc.stderr is not None
        for raw in self.proc.stderr:
            self.stderr_lines.append(raw)

    def start_request(
        self, method: str, params: dict[str, Any] | None = None
    ) -> "queue.Queue[dict[str, Any]]":
        assert self.proc.stdin is not None
        box: "queue.Queue[dict[str, Any]]" = queue.Queue(maxsize=1)
        with self._lock:
            req_id = self._next_id
            self._next_id += 1
            self._pending[req_id] = box
            payload: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
            if params is not None:
                payload["params"] = params
            self.proc.stdin.write(json.dumps(payload) + "\n")
            self.proc.stdin.flush()
        return box

    def request(
        self, method: str, params: dict[str, Any] | None = None, *, timeout: float = 60.0
    ) -> dict[str, Any]:
        box = self.start_request(method, params)
        try:
            return box.get(timeout=timeout)
        except queue.Empty as exc:
            raise TimeoutError(
                f"MCP request {method} timed out; stderr={''.join(self.stderr_lines[-20:])}"
            ) from exc

    def initialize(self) -> dict[str, Any]:
        res = self.request(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "e2e", "version": "1.0"},
            },
        )
        assert "result" in res, res
        assert self.proc.stdin is not None
        with self._lock:
            self.proc.stdin.write(
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
                + "\n"
            )
            self.proc.stdin.flush()
        return res["result"]

    def call_tool(
        self, name: str, arguments: dict[str, Any], *, timeout: float = 60.0
    ) -> dict[str, Any]:
        msg = self.request("tools/call", {"name": name, "arguments": arguments}, timeout=timeout)
        assert "result" in msg, f"JSON-RPC error calling {name}: {msg}"
        return msg["result"]

    def start_tool(
        self, name: str, arguments: dict[str, Any]
    ) -> "queue.Queue[dict[str, Any]]":
        return self.start_request("tools/call", {"name": name, "arguments": arguments})

    def close(self) -> int:
        if self.proc.stdin and not self.proc.stdin.closed:
            self.proc.stdin.close()
        rc = self.proc.wait(timeout=15)
        self._reader.join(timeout=5)
        self._err_reader.join(timeout=5)
        return rc


@pytest.fixture
def mcp_site():
    """Local HTTP test site with form, dynamic DOM, second page, and huge text page."""
    long_items = "\n".join(
        f"<li><a href='/item/{i}'>Item number {i:04d} — detailed verification payload line</a></li>"
        for i in range(1, 260)
    )
    long_paragraphs = "\n".join(
        f"<p>Paragraph {i:04d}: browserwright MCP end-to-end verification text with enough "
        f"characters to exceed the 8000-character producer budget cleanly across many lines.</p>"
        for i in range(1, 180)
    )

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, _fmt: str, *_args) -> None:  # pragma: no cover
            return

        def do_GET(self) -> None:
            path = urllib.parse.urlsplit(self.path).path
            if path == "/form":
                body = (
                    "<!doctype html><html><head><title>MCP Form</title></head><body>"
                    "<h1>MCP Verification Form</h1>"
                    "<p>Enter a name and submit to verify ref-based fill, click, press, and wait_for.</p>"
                    "<label for='name'>Name</label>"
                    "<input id='name' type='text' placeholder='Your name' "
                    "onkeydown=\"if(event.key==='Enter'){document.getElementById('key-status').textContent='ENTER_PRESSED';}\" />"
                    "<button id='submit-btn' onclick=\"setTimeout(() => {"
                    "  const v = document.getElementById('name').value;"
                    "  document.getElementById('out').textContent = 'Hello, ' + v + '!';"
                    "  document.title = 'Submitted ' + v;"
                    "}, 60);\">Submit Form</button>"
                    "<div id='out'></div>"
                    "<div id='key-status'></div>"
                    "</body></html>"
                )
            elif path == "/second":
                body = (
                    "<!doctype html><html><head><title>Second Tab</title></head><body>"
                    "<h1>Second Tab Content</h1><p>Unique marker: TAB_TWO_OK</p>"
                    "</body></html>"
                )
            elif path == "/huge":
                body = (
                    "<!doctype html><html><head><title>Huge Page</title></head><body>"
                    "<article><h1>Huge Document</h1>"
                    f"{long_paragraphs}"
                    f"<ul>{long_items}</ul>"
                    "</article></body></html>"
                )
            else:
                body = f"<!doctype html><title>Page {path}</title><h1>{path}</h1>"
            encoded = body.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _ws_handback(takeover_url: str) -> None:
    parsed = urllib.parse.urlsplit(takeover_url)
    ws_url = f"ws://{parsed.netloc}{parsed.path}/ws"
    origin = f"http://{parsed.netloc}"

    async def _recv_state(ws, *, timeout: float = 5.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while True:
            rem = max(0.05, deadline - time.monotonic())
            raw = await asyncio.wait_for(ws.recv(), timeout=rem)
            if not isinstance(raw, str):
                continue
            msg = json.loads(raw)
            if msg.get("type") == "state":
                return msg

    async def _run() -> None:
        async with websockets.connect(ws_url, origin=origin, proxy=None) as ws:
            await _recv_state(ws)
            await ws.send(json.dumps({"type": "handback"}))
            st = await _recv_state(ws)
            assert st.get("state") == "handed_back", st

    asyncio.run(_run())


def _find_ref(snapshot_text: str, role_and_label_substr: str) -> str:
    for line in snapshot_text.splitlines():
        if role_and_label_substr in line:
            m = re.search(r"\[ref=([A-Za-z0-9_-]+)\]", line)
            if m:
                return m.group(1)
    raise AssertionError(f"ref for {role_and_label_substr!r} not found in:\n{snapshot_text}")


def test_t2_full_browser_mcp_flow(e2e_cdp_daemon, mcp_site):
    """T2: full typed primitive + eval_js + tabs/switch_tab + execute lifecycle."""
    client = _McpClient(e2e_cdp_daemon)
    sid: str | None = None
    try:
        client.initialize()

        created = client.call_tool(
            "session_new",
            {"backend": "cdp", "create": True, "name": "mcp-t2"},
        )["structuredContent"]
        assert created["ok"] is True, created
        sid = created["session_id"]

        listed = client.call_tool("session_list", {})["structuredContent"]
        assert any(s["id"] == sid for s in listed["sessions"])

        nav = client.call_tool(
            "navigate", {"session_id": sid, "url": f"{mcp_site}/form"}
        )["structuredContent"]
        assert nav["ok"] is True, nav
        assert nav["title"] == "MCP Form"
        assert nav["status"] == 200

        snap = client.call_tool("snapshot", {"session_id": sid})["structuredContent"]
        assert snap["ok"] is True, snap
        assert snap["truncated"] is False
        input_ref = _find_ref(snap["snapshot"], "Name")
        btn_ref = _find_ref(snap["snapshot"], "Submit Form")

        filled = client.call_tool(
            "fill", {"session_id": sid, "ref": input_ref, "value": "Cotree"}
        )["structuredContent"]
        assert filled["ok"] is True, filled

        pressed = client.call_tool(
            "press", {"session_id": sid, "ref": input_ref, "key": "Enter"}
        )["structuredContent"]
        assert pressed["ok"] is True, pressed

        clicked = client.call_tool(
            "click", {"session_id": sid, "ref": btn_ref}
        )["structuredContent"]
        assert clicked["ok"] is True, clicked

        waited = client.call_tool(
            "wait_for", {"session_id": sid, "text": "Hello, Cotree!", "timeout_ms": 5000}
        )["structuredContent"]
        assert waited["ok"] is True, waited

        ev = client.call_tool(
            "eval_js",
            {
                "session_id": sid,
                "expression": "(prefix) => ({ out: document.getElementById('out').textContent, key: document.getElementById('key-status').textContent, prefix })",
                "arg": "v1",
            },
        )["structuredContent"]
        assert ev["ok"] is True, ev
        assert ev["value"] == {"out": "Hello, Cotree!", "key": "ENTER_PRESSED", "prefix": "v1"}

        md = client.call_tool("read_markdown", {"session_id": sid})["structuredContent"]
        assert md["ok"] is True, md
        assert "MCP Verification Form" in md["markdown"]

        shot = client.call_tool("screenshot", {"session_id": sid})
        assert shot.get("isError") is not True
        assert shot["structuredContent"]["ok"] is True
        assert shot["structuredContent"]["width"] > 0
        img_blocks = [b for b in shot["content"] if b.get("type") == "image"]
        assert len(img_blocks) == 1
        raw_png = base64.b64decode(img_blocks[0]["data"])
        assert raw_png.startswith(b"\x89PNG\r\n\x1a\n")

        # Open a second tab via `execute` escape hatch and return a structured JSON value.
        ex = client.call_tool(
            "execute",
            {
                "session_id": sid,
                "code": (
                    f"p2 = context.new_page()\n"
                    f"p2.goto({mcp_site + '/second'!r})\n"
                    "print('opened second tab')\n"
                    "{'second_title': p2.title(), 'pages': len(context.pages)}\n"
                ),
            },
        )["structuredContent"]
        assert ex["ok"] is True, ex
        assert "opened second tab" in ex["console"]
        assert ex["value"] == {"second_title": "Second Tab", "pages": 2}

        tb = client.call_tool("tabs", {"session_id": sid})["structuredContent"]
        assert tb["ok"] is True, tb
        assert len(tb["tabs"]) >= 2
        second_tab = next(t for t in tb["tabs"] if "/second" in t["url"])

        sw = client.call_tool(
            "switch_tab", {"session_id": sid, "target": second_tab["targetId"]}
        )["structuredContent"]
        assert sw["ok"] is True, sw
        assert sw["title"] == "Second Tab"

        sw_back = client.call_tool(
            "switch_tab", {"session_id": sid, "target": "/form"}
        )["structuredContent"]
        assert sw_back["ok"] is True, sw_back
        assert "/form" in sw_back["url"]

        ended = client.call_tool("session_end", {"session_id": sid})["structuredContent"]
        assert ended["ok"] is True, ended
        sid = None
    finally:
        if sid is not None:
            client.call_tool("session_end", {"session_id": sid})
        assert client.close() == 0


def test_t3_cross_process_session_persistence(e2e_cdp_daemon, mcp_site):
    """T3: exiting MCP process #1 leaves the session live for MCP process #2 (cotree YIELD -> resume)."""
    c1 = _McpClient(e2e_cdp_daemon)
    c1.initialize()
    created = c1.call_tool(
        "session_new", {"backend": "cdp", "create": True, "name": "mcp-t3-persist"}
    )["structuredContent"]
    assert created["ok"] is True, created
    sid = created["session_id"]

    try:
        nav = c1.call_tool(
            "navigate", {"session_id": sid, "url": f"{mcp_site}/form"}
        )["structuredContent"]
        assert nav["ok"] is True, nav

        set_state = c1.call_tool(
            "eval_js",
            {"session_id": sid, "expression": "() => { window.__cotreeMarker = 42; return true; }"},
        )["structuredContent"]
        assert set_state["ok"] is True, set_state

        # Close MCP process #1 cleanly (simulates cotree exiting on YIELD).
        assert c1.close() == 0

        # Fresh MCP process #2 reconnects to the exact same live session & page.
        c2 = _McpClient(e2e_cdp_daemon)
        try:
            c2.initialize()
            ev = c2.call_tool(
                "eval_js",
                {"session_id": sid, "expression": "() => ({ marker: window.__cotreeMarker, url: location.href })"},
            )["structuredContent"]
            assert ev["ok"] is True, ev
            assert ev["value"]["marker"] == 42
            assert ev["value"]["url"].endswith("/form")

            snap = c2.call_tool("snapshot", {"session_id": sid})["structuredContent"]
            assert snap["ok"] is True, snap
            assert "Submit Form" in snap["snapshot"]
        finally:
            c2.call_tool("session_end", {"session_id": sid})
            assert c2.close() == 0
            sid = None
    finally:
        if sid is not None:
            cleanup = _McpClient(e2e_cdp_daemon)
            cleanup.initialize()
            cleanup.call_tool("session_end", {"session_id": sid})
            cleanup.close()


def test_t4_large_payload_spill_and_save_to(e2e_cdp_daemon, mcp_site, tmp_path: Path):
    """T4: >8000-char pages auto-spill whole lines + save_to omits inline body/base64."""
    client = _McpClient(e2e_cdp_daemon)
    sid: str | None = None
    try:
        client.initialize()
        sid = client.call_tool(
            "session_new", {"backend": "cdp", "create": True, "name": "mcp-t4-large"}
        )["structuredContent"]["session_id"]

        nav = client.call_tool(
            "navigate", {"session_id": sid, "url": f"{mcp_site}/huge"}
        )["structuredContent"]
        assert nav["ok"] is True, nav

        # 1. Default snapshot auto-truncates at 8000 chars with whole-line integrity + full_path.
        snap = client.call_tool("snapshot", {"session_id": sid})["structuredContent"]
        assert snap["ok"] is True, snap
        assert snap["truncated"] is True
        assert snap["chars"] > 8000
        assert len(snap["snapshot"]) <= 8020  # 8000 + marker
        assert snap["full_path"] and Path(snap["full_path"]).is_file()
        full_snap_disk = Path(snap["full_path"]).read_text(encoding="utf-8")
        assert len(full_snap_disk) == snap["chars"]
        # Verify no severed [ref=...] token on any line.
        for ln in snap["snapshot"].splitlines():
            assert "[ref=" not in ln or re.search(r"\[ref=[A-Za-z0-9_-]+\]", ln), f"severed ref line: {ln!r}"

        # 2. Default read_markdown auto-truncates at 8000 chars + full_path.
        md = client.call_tool("read_markdown", {"session_id": sid, "mode": "full"})["structuredContent"]
        assert md["ok"] is True, md
        assert md["truncated"] is True
        assert md["chars"] > 8000
        assert md["full_path"] and Path(md["full_path"]).is_file()
        assert len(Path(md["full_path"]).read_text(encoding="utf-8")) == md["chars"]

        # 3. save_to writes directly to disk and omits inline body / image base64.
        snap_file = tmp_path / "artifacts" / "snap.txt"
        snap_saved = client.call_tool(
            "snapshot", {"session_id": sid, "save_to": str(snap_file)}
        )["structuredContent"]
        assert snap_saved["ok"] is True, snap_saved
        assert "snapshot" not in snap_saved
        assert snap_saved["saved_to"] == str(snap_file)
        assert snap_file.read_text(encoding="utf-8") == full_snap_disk

        md_file = tmp_path / "artifacts" / "page.md"
        md_saved = client.call_tool(
            "read_markdown", {"session_id": sid, "mode": "full", "save_to": str(md_file)}
        )["structuredContent"]
        assert md_saved["ok"] is True, md_saved
        assert "markdown" not in md_saved
        assert md_file.stat().st_size == md_saved["bytes"] > 8000

        shot_file = tmp_path / "artifacts" / "shot.png"
        shot_saved = client.call_tool(
            "screenshot", {"session_id": sid, "save_to": str(shot_file)}
        )
        assert shot_saved["structuredContent"]["ok"] is True
        assert shot_saved["structuredContent"]["saved_to"] == str(shot_file)
        assert not any(b.get("type") == "image" for b in shot_saved["content"])
        assert shot_file.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    finally:
        if sid is not None:
            client.call_tool("session_end", {"session_id": sid})
        assert client.close() == 0


def test_t5_handoff_concurrent_wait_guard_and_handback(e2e_cdp_daemon, mcp_site):
    """T5: handoff_start -> concurrent handoff_wait -> click blocked (HandoffActive), snapshot allowed -> handback."""
    client = _McpClient(e2e_cdp_daemon)
    sid: str | None = None
    try:
        client.initialize()
        sid = client.call_tool(
            "session_new", {"backend": "cdp", "create": True, "name": "mcp-t5-handoff"}
        )["structuredContent"]["session_id"]

        client.call_tool("navigate", {"session_id": sid, "url": f"{mcp_site}/form"})

        started = client.call_tool(
            "handoff_start",
            {"session_id": sid, "reason": "Complete MCP E2E sign-in", "timeout_s": 120},
        )["structuredContent"]
        assert started["ok"] is True, started
        hid = started["id"]
        hurl = started["url"]
        assert started["state"] == "pending"

        # Start blocking handoff_wait concurrently on the SAME stdio connection.
        wait_box = client.start_tool("handoff_wait", {"handoff_id": hid, "timeout_s": 30})
        time.sleep(0.3)

        # While waiting, non-blocking handoff_status works.
        status = client.call_tool("handoff_status", {"handoff_id": hid})["structuredContent"]
        assert status["ok"] is True and status["state"] == "pending", status

        # Mutating call (click) is rejected with HandoffActive.
        blocked = client.call_tool(
            "click", {"session_id": sid, "selector": "#submit-btn"}
        )
        assert blocked.get("isError") is True
        assert blocked["structuredContent"]["error"]["code"] == "HandoffActive"

        # Read-only view (snapshot) stays allowed while waiting.
        snap = client.call_tool("snapshot", {"session_id": sid})["structuredContent"]
        assert snap["ok"] is True, snap
        assert "Submit Form" in snap["snapshot"]

        # Complete handback on the takeover WebSocket.
        _ws_handback(hurl)

        wait_msg = wait_box.get(timeout=15)
        wait_res = wait_msg["result"]["structuredContent"]
        assert wait_res["ok"] is True, wait_res
        assert wait_res["state"] == "handed_back"
        assert wait_res["final"]["url"].endswith("/form")

        # Mutating calls work again after handback.
        after_click = client.call_tool(
            "click", {"session_id": sid, "selector": "#submit-btn"}
        )["structuredContent"]
        assert after_click["ok"] is True, after_click

        # Verify handoff_cancel path too.
        h2 = client.call_tool(
            "handoff_start", {"session_id": sid, "reason": "Cancel test", "timeout_s": 60}
        )["structuredContent"]
        cancelled = client.call_tool(
            "handoff_cancel", {"handoff_id": h2["id"]}
        )["structuredContent"]
        assert cancelled["ok"] is True and cancelled["state"] == "cancelled", cancelled
    finally:
        if sid is not None:
            client.call_tool("session_end", {"session_id": sid})
        assert client.close() == 0


def test_t6_operation_timeout_and_session_recover(e2e_cdp_daemon, mcp_site):
    """T6: OperationTimeout preserves executor; session_recover heals after executor recycle."""
    client = _McpClient(e2e_cdp_daemon)
    sid: str | None = None
    try:
        client.initialize()
        sid = client.call_tool(
            "session_new", {"backend": "cdp", "create": True, "name": "mcp-t6-neg"}
        )["structuredContent"]["session_id"]

        client.call_tool("navigate", {"session_id": sid, "url": f"{mcp_site}/form"})
        # Store state in executor to prove OperationTimeout keeps the executor alive.
        client.call_tool(
            "execute", {"session_id": sid, "code": "state['alive'] = 'yes'"}
        )

        # Missing selector with short timeout_ms surfaces as OperationTimeout (not DeadlineExceeded).
        timed_out = client.call_tool(
            "click",
            {"session_id": sid, "selector": "#does-not-exist-anywhere", "timeout_ms": 600},
        )
        assert timed_out.get("isError") is True
        err = timed_out["structuredContent"]["error"]
        assert err["code"] == "OperationTimeout", err
        assert err.get("fix")

        # Executor survived OperationTimeout.
        check = client.call_tool(
            "execute", {"session_id": sid, "code": "state.get('alive')"}
        )["structuredContent"]
        assert check["ok"] is True and check["value"] == "yes", check

        # Kill the executor via CLI `session reset`, then call session_recover and verify eval_js works.
        binary = Path(sys.executable).with_name("browserwright")
        reset_proc = subprocess.run(
            [str(binary), "session", "reset", sid],
            capture_output=True,
            text=True,
            env=_mcp_env(e2e_cdp_daemon),
            timeout=30,
        )
        assert reset_proc.returncode == 0, reset_proc.stderr

        rec = client.call_tool("session_recover", {"session_id": sid})["structuredContent"]
        assert rec["ok"] is True, rec
        assert rec["state"] == "healthy", rec

        ev = client.call_tool(
            "eval_js", {"session_id": sid, "expression": "document.title"}
        )["structuredContent"]
        assert ev["ok"] is True and ev["value"] == "MCP Form", ev
    finally:
        if sid is not None:
            client.call_tool("session_end", {"session_id": sid})
        assert client.close() == 0


def test_t7_cotree_ctx_mcp_interop(e2e_cdp_daemon, mcp_site, tmp_path: Path):
    """T7: real `cotree` calls this worktree's `browserwright mcp` via `ctx.mcp` with zero shell glue."""
    cotree_bin = shutil.which("cotree")
    if not cotree_bin:
        pytest.skip("cotree binary not installed on PATH")

    bw_bin = str(Path(sys.executable).with_name("browserwright"))
    mcp_env = _mcp_env(e2e_cdp_daemon)
    mcp_servers = {
        "mcpServers": {
            "browserwright": {
                "command": bw_bin,
                "args": ["mcp"],
                "env": {
                    "BW_DAEMON_URL": mcp_env["BW_DAEMON_URL"],
                    "BS_HOME": mcp_env["BS_HOME"],
                    "XDG_RUNTIME_DIR": mcp_env["XDG_RUNTIME_DIR"],
                    "XDG_CACHE_HOME": mcp_env["XDG_CACHE_HOME"],
                    "XDG_CONFIG_HOME": mcp_env["XDG_CONFIG_HOME"],
                    "TMPDIR": mcp_env["TMPDIR"],
                    "BD_CONFIG": "",
                    "PATH": mcp_env["PATH"],
                },
                "timeoutMs": 60_000,
            }
        }
    }

    tree_file = tmp_path / "bw-mcp-smoke.ts"
    tree_file.write_text(
        f"""
import {{ leaf, sequence, withHooks }} from 'cotree'

const closeSession = async (ctx: any) => {{
  const sid = ctx.bb.getObserved('sid')?.value
  if (sid) {{
    await ctx.mcp('browserwright', 'session_end', {{ session_id: sid }})
  }}
}}

export default withHooks(
  'bw-mcp-smoke',
  sequence('steps', [
    leaf('open', async (ctx) => {{
      const res: any = await ctx.mcp('browserwright', 'session_new', {{
        backend: 'cdp',
        create: true,
        name: 'cotree-t7',
      }})
      if (!res?.ok || !res?.session_id) throw new Error('session_new failed: ' + JSON.stringify(res))
      ctx.bb.observe('sid', res.session_id)
      return 'SUCCESS'
    }}),
    leaf('nav', async (ctx) => {{
      const sid = ctx.bb.getObserved('sid')!.value
      const res: any = await ctx.mcp('browserwright', 'navigate', {{
        session_id: sid,
        url: {json.dumps(mcp_site + '/form')},
      }})
      if (!res?.ok) throw new Error('navigate failed: ' + JSON.stringify(res))
      ctx.bb.observe('title', res.title)
      return 'SUCCESS'
    }}),
    leaf('eval', async (ctx) => {{
      const sid = ctx.bb.getObserved('sid')!.value
      const res: any = await ctx.mcp('browserwright', 'eval_js', {{
        session_id: sid,
        expression: '() => document.querySelector("h1")?.textContent || ""',
      }})
      if (!res?.ok) throw new Error('eval_js failed: ' + JSON.stringify(res))
      ctx.bb.observe('heading', res.value)
      return 'SUCCESS'
    }}),
  ]),
  {{
    onFinish: closeSession,
  }},
)
""".strip()
        + "\n",
        encoding="utf-8",
    )

    run_env = dict(os.environ)
    run_env["COTREE_STATE_DIR"] = str(tmp_path / "cotree-state")
    run_env["COTREE_MCP_SERVERS"] = json.dumps(mcp_servers)

    proc = subprocess.run(
        [cotree_bin, "run", str(tree_file)],
        capture_output=True,
        text=True,
        env=run_env,
        timeout=90,
    )
    assert proc.returncode == 0, f"cotree failed:\nOUT:\n{proc.stdout}\nERR:\n{proc.stderr}"
    out = json.loads(proc.stdout.strip())
    assert out["status"] == "DONE", out
    observed = out["summary"]["observed"]
    assert observed["title"]["value"] == "MCP Form"
    assert observed["heading"]["value"] == "MCP Verification Form"
