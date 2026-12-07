"""Issue #152 (slice 2a) Seam A E2E: handoff lifecycle, CLI wait/cancel,
HandoffActive read-allowlist, takeover listener HTTP/WS, and sticky gen.

Verified on `cdp --create` and `cdp --attach` (reusing #150's fixtures).
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
import websockets

from .conftest import TEST_CDP_PORT, published_endpoint, scrubbed_env

_BS_HOME = Path(__file__).resolve().parent / "_bs_home" / "cdp"
_PROXY_VARS = (
    "http_proxy", "https_proxy", "all_proxy", "no_proxy",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
)


@pytest.fixture
def handoff_site():
    """Minimal local HTTP server for handoff E2E navigation and interactions."""

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, _fmt: str, *_args) -> None:  # pragma: no cover
            return

        def do_GET(self) -> None:
            path = urllib.parse.urlsplit(self.path).path
            if path == "/login":
                body = (
                    "<!doctype html><title>Example Login</title>"
                    "<h1>Sign in to Example</h1>"
                    "<input id='user' type='text' placeholder='Username'>"
                    "<button id='go' onclick=\"document.title='Clicked'\">Sign In</button>"
                )
            elif path == "/after":
                body = "<!doctype html><title>After Page</title><h1>After</h1>"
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


def _cli_env(runtime_dir: str, *, daemon_url: str | None = None) -> dict[str, str]:
    env = {k: v for k, v in scrubbed_env().items() if k not in _PROXY_VARS}
    env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env.get("PATH", "")
    env["XDG_RUNTIME_DIR"] = runtime_dir
    env["TMPDIR"] = runtime_dir
    env["BW_DAEMON_URL"] = daemon_url if daemon_url is not None else (published_endpoint(runtime_dir) or "")
    env["BS_HOME"] = str(_BS_HOME)
    return env


def _cli(
    args: list[str],
    runtime_dir: str,
    *,
    stdin: str | None = None,
    timeout: float = 120.0,
    daemon_url: str | None = None,
) -> subprocess.CompletedProcess[str]:
    env = _cli_env(runtime_dir, daemon_url=daemon_url)
    assert env["BW_DAEMON_URL"], "test cdp daemon did not publish its endpoint"
    binary = Path(sys.executable).with_name("browserwright")
    return subprocess.run(
        [str(binary), *args],
        input=stdin,
        capture_output=True,
        text=True,
        env=env,
        timeout=timeout,
    )


def _start_handoff_via_e(
    sid: str, runtime_dir: str, reason: str, timeout: int = 900,
) -> tuple[dict, float]:
    code = (
        "import json, time\n"
        "t0 = time.monotonic()\n"
        f"h = handoff({reason!r}, timeout={timeout})\n"
        "dt = time.monotonic() - t0\n"
        "print('JSON:' + json.dumps({'id': h.id, 'url': h.url, 'dt': dt, 'repr': repr(h)}))\n"
    )
    proc = _cli(["-s", sid, "--code-stdin"], runtime_dir, stdin=code)
    assert proc.returncode == 0, f"handoff() failed:\nOUT:\n{proc.stdout}\nERR:\n{proc.stderr}"
    for line in reversed(proc.stdout.splitlines()):
        if line.startswith("JSON:"):
            data = json.loads(line[5:])
            return data, float(data["dt"])
    raise AssertionError(f"no JSON line in stdout:\n{proc.stdout}\nERR:\n{proc.stderr}")


def _ws_action(takeover_url: str, action: str) -> list[dict]:
    parsed = urllib.parse.urlsplit(takeover_url)
    ws_url = f"ws://{parsed.netloc}{parsed.path}/ws"
    origin = f"http://{parsed.netloc}"

    async def _recv_state(ws, *, timeout: float = 5.0) -> dict:
        deadline = time.monotonic() + timeout
        while True:
            rem = max(0.05, deadline - time.monotonic())
            raw = await asyncio.wait_for(ws.recv(), timeout=rem)
            if not isinstance(raw, str):
                continue
            msg = json.loads(raw)
            if msg.get("type") == "state":
                return msg

    async def _run() -> list[dict]:
        msgs: list[dict] = []
        async with websockets.connect(ws_url, origin=origin, proxy=None) as ws:
            msgs.append(await _recv_state(ws, timeout=5.0))
            await ws.send(json.dumps({"type": action}))
            msgs.append(await _recv_state(ws, timeout=5.0))
        return msgs

    return asyncio.run(_run())


def test_handoff_lifecycle_cdp_create(e2e_cdp_daemon, handoff_site, tmp_path):
    """Full Seam A lifecycle on `cdp --create`:
    1. handoff() returns id + URL in < 1s; listener binds loopback on a distinct port.
    2. handoff wait exits 75 while pending.
    3. Mutating/JS/CDP calls raise HandoffActive (exit 9); reads succeed.
    4. Hand back via WS → wait exits 0 with URL + title; input works again.
    5. Decline (4), expiry (3), cancel (3), unknown id (1), unreachable daemon (1).
    6. HTTP root list, /h/<id> ended page, foreign Origin 403, DNS-rebinding Host refusal,
       ws closes on end and rejects actions on ended handoff.
    7. Queued request behind handoff() stays guarded (sticky gen).
    """
    ep = published_endpoint(e2e_cdp_daemon)
    assert ep
    ep_port = urllib.parse.urlsplit(ep).port

    # Create a cdp --create session
    new_proc = _cli(
        ["session", "new", "--backend=cdp", "--create", "--name=handoff-create"],
        e2e_cdp_daemon,
    )
    assert new_proc.returncode == 0, new_proc.stderr
    sid = new_proc.stdout.strip()

    try:
        # Warm up executor + navigate to test page
        nav = _cli(
            ["-s", sid, "-e", f"page.goto({handoff_site + '/login'!r}); print(page.title())"],
            e2e_cdp_daemon,
        )
        assert nav.returncode == 0, nav.stderr
        assert "Example Login" in nav.stdout

        # 1. Start handoff from -e; measure in-executor latency (< 1s)
        hdata, dt = _start_handoff_via_e(sid, e2e_cdp_daemon, "Sign in to Example")
        hid = hdata["id"]
        hurl = hdata["url"]
        assert dt < 1.0, f"handoff() took {dt:.3f}s (expected < 1s)"
        m = re.fullmatch(r"http://127\.0\.0\.1:(\d+)/h/([A-Za-z0-9_-]+)", hurl)
        assert m, f"unexpected takeover URL: {hurl!r}"
        takeover_port = int(m.group(1))
        assert m.group(2) == hid
        assert takeover_port != ep_port, "takeover listener must use a different port than endpoint"
        takeover_base = f"http://127.0.0.1:{takeover_port}"

        # 2. `browserwright handoff wait <id> --timeout 2` exits 75
        w_pending = _cli(["handoff", "wait", hid, "--timeout", "2"], e2e_cdp_daemon)
        assert w_pending.returncode == 75, (
            f"expected 75, got {w_pending.returncode}\nOUT:{w_pending.stdout}\nERR:{w_pending.stderr}"
        )
        assert "still pending" in (w_pending.stdout + w_pending.stderr).lower()

        # 3. While pending: blocked calls raise HandoffActive (exit 9, fix mentions id)
        blocked_snippets = [
            "page.click('#go')",
            f"page.goto({handoff_site + '/after'!r})",
            "page.evaluate('1 + 1')",
            "page.keyboard.type('abc')",
            "context.new_cdp_session(page)",
            "switch_tab('login')",
        ]
        for snippet in blocked_snippets:
            res = _cli(["-s", sid, "-e", snippet], e2e_cdp_daemon)
            assert res.returncode == 9, (
                f"expected exit 9 for {snippet!r}, got {res.returncode}\n"
                f"OUT:{res.stdout}\nERR:{res.stderr}"
            )
            combined = res.stdout + res.stderr
            assert "HandoffActive" in combined, combined
            assert hid in combined, f"fix line should mention {hid}: {combined}"

        # While pending: reads succeed (including tabs())
        reads_code = (
            "import json\n"
            "t = page.title()\n"
            "u = page.url\n"
            "s = snapshot()\n"
            "md = read_markdown()\n"
            "shot = page.screenshot()\n"
            "tl = tabs()\n"
            "print('JSON:' + json.dumps({"
            "'title': t, 'url': u, 'snap_len': len(s), 'md_len': len(md), "
            "'shot_len': len(shot), 'tabs_len': len(tl)"
            "}))\n"
        )
        r_reads = _cli(["-s", sid, "--code-stdin"], e2e_cdp_daemon, stdin=reads_code)
        assert r_reads.returncode == 0, f"reads failed while pending:\nOUT:{r_reads.stdout}\nERR:{r_reads.stderr}"
        read_line = [ln for ln in r_reads.stdout.splitlines() if ln.startswith("JSON:")][-1]
        read_payload = json.loads(read_line[5:])
        assert read_payload["title"] == "Example Login"
        assert "/login" in read_payload["url"]
        assert read_payload["snap_len"] > 0
        assert read_payload["md_len"] > 0
        assert read_payload["shot_len"] > 0
        assert read_payload["tabs_len"] >= 1

        # Another blocked call followed by one more read to prove binding stays intact
        blocked_again = _cli(["-s", sid, "-e", "page.click('#go')"], e2e_cdp_daemon)
        assert blocked_again.returncode == 9, (
            f"expected exit 9 on second click, got {blocked_again.returncode}\n"
            f"OUT:{blocked_again.stdout}\nERR:{blocked_again.stderr}"
        )
        read_after_blocked = _cli(
            ["-s", sid, "-e", "print(page.title()); print(page.url); print(len(snapshot()))"],
            e2e_cdp_daemon,
        )
        assert read_after_blocked.returncode == 0, read_after_blocked.stderr
        assert "Example Login" in read_after_blocked.stdout
        assert "/login" in read_after_blocked.stdout

        # 6a. HTTP checks while pending: GET /, GET /h/<id>, foreign Origin, DNS-rebinding Host
        with httpx.Client(trust_env=False) as http_client:
            r_root = http_client.get(f"{takeover_base}/")
            assert r_root.status_code == 200
            assert "Sign in to Example" in r_root.text
            assert "handoff-create" in r_root.text

            r_page = http_client.get(hurl)
            assert r_page.status_code == 200
            assert "Sign in to Example" in r_page.text
            assert "127.0.0.1" in r_page.text

            r_rebind = http_client.get(
                f"{takeover_base}/",
                headers={"Host": f"evil.example:{takeover_port}"},
            )
            assert r_rebind.status_code in (403, 421)

            for bad_surface in ("/cdp", "/control", "/exec"):
                assert http_client.get(f"{takeover_base}{bad_surface}").status_code == 404

        async def _check_foreign_origin() -> int:
            try:
                async with websockets.connect(
                    f"ws://127.0.0.1:{takeover_port}/h/{hid}/ws",
                    origin="https://evil.example",
                    proxy=None,
                ):
                    return 200
            except websockets.exceptions.InvalidStatus as exc:
                return exc.response.status_code

        assert asyncio.run(_check_foreign_origin()) == 403

        # 4. Hand back via WS while `handoff wait` is running → wait exits 0 with URL + title
        wait_env = _cli_env(e2e_cdp_daemon)
        binary = Path(sys.executable).with_name("browserwright")
        wait_proc = subprocess.Popen(
            [str(binary), "handoff", "wait", hid, "--timeout", "15"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=wait_env,
        )
        try:
            time.sleep(0.3)
            msgs = _ws_action(hurl, "handback")
            assert msgs[-1]["state"] == "handed_back"
            w_out, w_err = wait_proc.communicate(timeout=15)
        finally:
            if wait_proc.poll() is None:
                wait_proc.kill()
                wait_proc.wait(timeout=5)
        assert wait_proc.returncode == 0, f"expected 0, got {wait_proc.returncode}\nOUT:{w_out}\nERR:{w_err}"
        assert "/login" in w_out
        assert "Example Login" in w_out

        # Input works again after hand back!
        after_click = _cli(
            ["-s", sid, "-e", "page.click('#go'); print(page.title())"],
            e2e_cdp_daemon,
        )
        assert after_click.returncode == 0, after_click.stderr
        assert "Clicked" in after_click.stdout

        # 6b. Root drops ended handoff; /h/<id> says ended; action on ended WS rejected/closed
        with httpx.Client(trust_env=False) as http_client:
            r_root_after = http_client.get(f"{takeover_base}/")
            assert hid not in r_root_after.text
            r_ended = http_client.get(hurl)
            assert r_ended.status_code == 200
            assert "ended" in r_ended.text.lower()

        async def _check_ended_ws() -> bool:
            async with websockets.connect(
                f"ws://127.0.0.1:{takeover_port}/h/{hid}/ws",
                origin=f"http://127.0.0.1:{takeover_port}",
                proxy=None,
            ) as ws:
                first = json.loads(await asyncio.wait_for(ws.recv(), timeout=3.0))
                assert first["state"] == "handed_back"
                try:
                    await ws.send(json.dumps({"type": "handback"}))
                    reply = await asyncio.wait_for(ws.recv(), timeout=3.0)
                    parsed = json.loads(reply)
                    return parsed.get("type") == "error"
                except websockets.exceptions.ConnectionClosed:
                    return True

        assert asyncio.run(_check_ended_ws()) is True

        # 5a. Decline → exit 4
        h_dec, _ = _start_handoff_via_e(sid, e2e_cdp_daemon, "Approve login")
        _ws_action(h_dec["url"], "decline")
        w_dec = _cli(["handoff", "wait", h_dec["id"], "--timeout", "5"], e2e_cdp_daemon)
        assert w_dec.returncode == 4, f"expected 4, got {w_dec.returncode}\nOUT:{w_dec.stdout}\nERR:{w_dec.stderr}"

        # 5b. Short timeout (2s) → expires → wait exits 3 and says expired
        h_exp, _ = _start_handoff_via_e(sid, e2e_cdp_daemon, "Quick 2FA", timeout=2)
        w_exp = _cli(["handoff", "wait", h_exp["id"], "--timeout", "6"], e2e_cdp_daemon)
        assert w_exp.returncode == 3, f"expected 3, got {w_exp.returncode}\nOUT:{w_exp.stdout}\nERR:{w_exp.stderr}"
        assert "expired" in (w_exp.stdout + w_exp.stderr).lower()

        # 5c. Cancel → wait exits 3 and says cancelled; WS closes on cancel
        h_can, _ = _start_handoff_via_e(sid, e2e_cdp_daemon, "Cancel me", timeout=60)

        async def _cancel_closes_ws() -> bool:
            async with websockets.connect(
                f"ws://127.0.0.1:{takeover_port}/h/{h_can['id']}/ws",
                origin=f"http://127.0.0.1:{takeover_port}",
                proxy=None,
            ) as ws:
                first = json.loads(await asyncio.wait_for(ws.recv(), timeout=3.0))
                assert first["state"] == "pending"
                c_proc = _cli(["handoff", "cancel", h_can["id"]], e2e_cdp_daemon)
                assert c_proc.returncode == 0, c_proc.stderr
                # Expect state update then close
                saw_cancelled = False
                try:
                    while True:
                        raw = await asyncio.wait_for(ws.recv(), timeout=3.0)
                        if not isinstance(raw, str):
                            continue
                        msg = json.loads(raw)
                        if msg.get("state") == "cancelled":
                            saw_cancelled = True
                except websockets.exceptions.ConnectionClosed:
                    return saw_cancelled

        assert asyncio.run(_cancel_closes_ws()) is True
        w_can = _cli(["handoff", "wait", h_can["id"], "--timeout", "5"], e2e_cdp_daemon)
        assert w_can.returncode == 3, f"expected 3, got {w_can.returncode}\nOUT:{w_can.stdout}\nERR:{w_can.stderr}"
        assert "cancelled" in (w_can.stdout + w_can.stderr).lower()

        # 5d. Unknown id → exit 1; unreachable daemon URL → exit 1
        w_unk = _cli(["handoff", "wait", "no-such-id", "--timeout", "2"], e2e_cdp_daemon)
        assert w_unk.returncode == 1
        c_unk = _cli(["handoff", "cancel", "no-such-id"], e2e_cdp_daemon)
        assert c_unk.returncode == 1
        w_dead = _cli(
            ["handoff", "wait", "anything", "--timeout", "2"],
            e2e_cdp_daemon,
            daemon_url="http://127.0.0.1:1",
        )
        assert w_dead.returncode == 1

        # 8. Queued request behind handoff() is still guarded (sticky gen).
        # A process-spawn sleep cannot establish executor admission order:
        # p2 can cold-start faster than p1 on a loaded shared machine. Have p1
        # prove that it is already executing before p2 is even launched.
        env = _cli_env(e2e_cdp_daemon)
        marker = tmp_path / "queued-request-in-executor"
        env["BW_QUEUE_MARKER"] = str(marker)
        p1 = subprocess.Popen(
            [
                str(binary), "-s", sid, "--env", "BW_QUEUE_MARKER", "-e",
                "import os, time; from pathlib import Path; "
                "Path(os.environ['BW_QUEUE_MARKER']).write_text('inside executor'); "
                "time.sleep(2); h = handoff('Queued test', timeout=60); print('HID:' + h.id)",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        p2 = None
        try:
            deadline = time.monotonic() + 10
            while not marker.is_file() and time.monotonic() < deadline and p1.poll() is None:
                time.sleep(0.01)
            assert marker.is_file(), "p1 never proved admission to the executor"
            p2 = subprocess.Popen(
                [str(binary), "-s", sid, "-e", "page.click('#go')"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            )
            out1, err1 = p1.communicate(timeout=30)
            out2, err2 = p2.communicate(timeout=30)
        finally:
            # These are exactly the two CLI processes this test launched.
            for process in (p1, p2):
                if process is not None and process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=5)
        assert p1.returncode == 0, f"p1 failed:\nOUT:{out1}\nERR:{err1}"
        assert p2.returncode == 9, (
            f"queued request behind handoff() must stay guarded (exit 9), "
            f"got {p2.returncode}\nOUT:{out2}\nERR:{err2}"
        )
        assert "HandoffActive" in (out2 + err2)
        # Clean up that handoff
        hid_q = [ln[4:] for ln in out1.splitlines() if ln.startswith("HID:")][-1]
        _cli(["handoff", "cancel", hid_q], e2e_cdp_daemon)

        # Same-request immediate guard: calling page.click right after handoff()
        # in the SAME -e call raises HandoffActive (exit 9).
        same_req = _cli(
            ["-s", sid, "-e", "h = handoff('Immediate guard', timeout=60); print('HID:' + h.id); page.click('#go')"],
            e2e_cdp_daemon,
        )
        assert same_req.returncode == 9, (
            f"expected exit 9 in same request after handoff(), got {same_req.returncode}\n"
            f"OUT:{same_req.stdout}\nERR:{same_req.stderr}"
        )
        assert "HandoffActive" in (same_req.stdout + same_req.stderr)
        hid_imm = [ln[4:] for ln in same_req.stdout.splitlines() if ln.startswith("HID:")][-1]
        _cli(["handoff", "cancel", hid_imm], e2e_cdp_daemon)
    finally:
        _cli(["session", "end", sid], e2e_cdp_daemon)


def test_handoff_active_guard_on_cdp_attach(e2e_cdp_daemon, e2e_chrome_cdp, handoff_site):
    """HandoffActive read-allowlist verified on `cdp --attach` (reusing #150's fixtures)."""
    port = e2e_chrome_cdp.port
    assert port == TEST_CDP_PORT

    new_proc = _cli(
        ["session", "new", "--backend=cdp", f"--attach={port}", "--name=handoff-attach"],
        e2e_cdp_daemon,
    )
    assert new_proc.returncode == 0, new_proc.stderr
    sid = new_proc.stdout.strip()

    try:
        nav = _cli(
            ["-s", sid, "-e", f"page.goto({handoff_site + '/login'!r}); print(page.title())"],
            e2e_cdp_daemon,
        )
        assert nav.returncode == 0, nav.stderr

        hdata, dt = _start_handoff_via_e(sid, e2e_cdp_daemon, "Attach login")
        hid = hdata["id"]
        assert dt < 1.0

        # Multiple blocked calls back to back while pending
        for snippet in (
            "page.click('#go')",
            f"page.goto({handoff_site + '/after'!r})",
            "page.evaluate('1 + 1')",
        ):
            blocked = _cli(["-s", sid, "-e", snippet], e2e_cdp_daemon)
            assert blocked.returncode == 9, (
                f"expected exit 9 for {snippet!r}, got {blocked.returncode}\n"
                f"OUT:{blocked.stdout}\nERR:{blocked.stderr}"
            )
            assert "HandoffActive" in (blocked.stdout + blocked.stderr)
            assert hid in (blocked.stdout + blocked.stderr)

        # Read succeeds after the blocked calls, proving binding stays intact
        read_ok = _cli(
            ["-s", sid, "-e", "print(page.title()); print(page.url); print(len(snapshot()))"],
            e2e_cdp_daemon,
        )
        assert read_ok.returncode == 0, read_ok.stderr
        assert "Example Login" in read_ok.stdout
        assert "/login" in read_ok.stdout

        # Hand back → wait exits 0 with URL + title, input works again
        _ws_action(hdata["url"], "handback")
        w = _cli(["handoff", "wait", hid, "--timeout", "5"], e2e_cdp_daemon)
        assert w.returncode == 0, f"OUT:{w.stdout}\nERR:{w.stderr}"
        assert "/login" in w.stdout
        assert "Example Login" in w.stdout

        unblocked = _cli(
            ["-s", sid, "-e", "page.click('#go'); print(page.title())"],
            e2e_cdp_daemon,
        )
        assert unblocked.returncode == 0, unblocked.stderr
        assert "Clicked" in unblocked.stdout
    finally:
        _cli(["session", "end", sid], e2e_cdp_daemon)
