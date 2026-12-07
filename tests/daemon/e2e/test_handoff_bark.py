"""Issue #154 Seam C E2E: exactly one Bark push per created handoff.

A local fake Bark server records requests; the cdp daemon for this test is
started with ``BARK_ENDPOINT`` pointing at it (via the ``daemon_extra_env``
override). Verifies:

  - starting a handoff from ``-e`` sends exactly one POST whose ``title`` is
    the reason and whose ``url`` is the takeover URL ``handoff()`` returned;
  - an idempotent re-start while pending sends no second POST;
  - a new handoff after hand back sends exactly one more.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import websockets

from .conftest import published_endpoint, scrubbed_env

_BS_HOME = Path(__file__).resolve().parent / "_bs_home" / "cdp"
_PROXY_VARS = (
    "http_proxy", "https_proxy", "all_proxy", "no_proxy",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
)
_FAKE_KEY = "FAKEKEY"


class _FakeBark:
    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.lock = threading.Lock()
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, _fmt: str, *_args) -> None:  # pragma: no cover
                return

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length).decode("utf-8")
                form = {
                    k: v[-1]
                    for k, v in urllib.parse.parse_qs(
                        raw, keep_blank_values=True).items()
                }
                with server.lock:
                    server.requests.append({
                        "path": self.path,
                        "form": form,
                        "user_agent": self.headers.get("User-Agent"),
                    })
                body = b'{"code":200,"message":"ok","timestamp":0}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def port(self) -> int:
        return self._server.server_address[1]

    @property
    def endpoint(self) -> str:
        return f"http://127.0.0.1:{self.port}/{_FAKE_KEY}"

    def snapshot(self) -> list[dict]:
        with self.lock:
            return list(self.requests)

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


@pytest.fixture
def bark():
    fake = _FakeBark()
    try:
        yield fake
    finally:
        fake.close()


@pytest.fixture
def daemon_extra_env(bark) -> dict[str, str]:
    # Overrides the conftest default for this module only: the daemon for this
    # test (e2e_cdp_daemon is function-scoped) gets the fake endpoint.
    return {"BARK_ENDPOINT": bark.endpoint}


def _cli_env(runtime_dir: str) -> dict[str, str]:
    env = {k: v for k, v in scrubbed_env().items() if k not in _PROXY_VARS}
    env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env.get("PATH", "")
    env["XDG_RUNTIME_DIR"] = runtime_dir
    env["TMPDIR"] = runtime_dir
    env["BW_DAEMON_URL"] = published_endpoint(runtime_dir) or ""
    env["BS_HOME"] = str(_BS_HOME)
    return env


def _cli(args: list[str], runtime_dir: str, *, stdin: str | None = None, timeout: float = 120.0):
    env = _cli_env(runtime_dir)
    assert env["BW_DAEMON_URL"], "test cdp daemon did not publish its endpoint"
    binary = Path(sys.executable).with_name("browserwright")
    return subprocess.run(
        [str(binary), *args], input=stdin, capture_output=True, text=True,
        env=env, timeout=timeout,
    )


def _start_handoff(sid: str, runtime_dir: str, reason: str) -> dict:
    code = (
        "import json\n"
        f"h = handoff({reason!r}, timeout=900)\n"
        "print('JSON:' + json.dumps({'id': h.id, 'url': h.url, 'created': h.created}))\n"
    )
    proc = _cli(["-s", sid, "--code-stdin"], runtime_dir, stdin=code)
    assert proc.returncode == 0, f"handoff() failed:\nOUT:{proc.stdout}\nERR:{proc.stderr}"
    for line in reversed(proc.stdout.splitlines()):
        if line.startswith("JSON:"):
            return json.loads(line[5:])
    raise AssertionError(f"no JSON line:\nOUT:{proc.stdout}\nERR:{proc.stderr}")


def _ws_action(takeover_url: str, action: str) -> list[dict]:
    parsed = urllib.parse.urlsplit(takeover_url)
    ws_url = f"ws://{parsed.netloc}{parsed.path}/ws"
    origin = f"http://{parsed.netloc}"

    async def _recv_state(ws, *, timeout: float = 5.0) -> dict:
        # The socket also carries live-view traffic (tab/frame/stream text and
        # binary JPEG frames, #159); only `state` messages matter here.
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
            msgs.append(await _recv_state(ws))
            await ws.send(json.dumps({"type": action}))
            msgs.append(await _recv_state(ws))
        return msgs

    return asyncio.run(_run())


def _wait_for_requests(bark: _FakeBark, n: int, timeout: float = 10.0) -> list[dict]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        reqs = bark.snapshot()
        if len(reqs) >= n:
            return reqs
        time.sleep(0.05)
    raise AssertionError(
        f"expected {n} Bark request(s), got {len(bark.snapshot())}: {bark.snapshot()}")


def test_handoff_bark_push_once_per_created(e2e_cdp_daemon, e2e_chrome_cdp, bark):
    # `cdp --attach` to the fixture's isolated Chrome (the stable path on a
    # loaded box; `cdp --create` intermittently loses its tab under load).
    new_proc = _cli(
        ["session", "new", "--backend=cdp",
         f"--attach={e2e_chrome_cdp.port}", "--name=bark-session"],
        e2e_cdp_daemon,
    )
    assert new_proc.returncode == 0, new_proc.stderr
    sid = new_proc.stdout.strip()

    try:
        nav = _cli(
            ["-s", sid, "-e",
             "page.goto('data:text/html,<title>Bark Login</title><h1>hi</h1>'); print(page.title())"],
            e2e_cdp_daemon,
        )
        assert nav.returncode == 0, nav.stderr

        # 1. One push when the handoff is created.
        first = _start_handoff(sid, e2e_cdp_daemon, "Sign in to Example")
        assert first["created"] is True
        reqs = _wait_for_requests(bark, 1)
        assert len(reqs) == 1, reqs

        req = reqs[0]
        assert req["path"] == f"/{_FAKE_KEY}"
        assert req["form"]["title"] == "Sign in to Example"
        assert "browserwright session bark-session needs you" in req["form"]["body"]
        assert req["form"]["url"] == first["url"]
        assert req["form"]["group"] == "browserwright-handoff"
        assert req["form"]["level"] == "active"
        assert req["user_agent"].startswith("browserwright/")

        # No duplicate after settling.
        time.sleep(0.6)
        assert len(bark.snapshot()) == 1

        # 2. Idempotent re-start while pending: same handoff, no second POST.
        again = _start_handoff(sid, e2e_cdp_daemon, "A different reason")
        assert again["id"] == first["id"]
        assert again["created"] is False
        assert again["url"] == first["url"]
        time.sleep(0.6)
        assert len(bark.snapshot()) == 1

        # 3. Hand back, then a genuinely new handoff pushes exactly one more.
        msgs = _ws_action(first["url"], "handback")
        assert msgs[-1]["state"] == "handed_back"

        second = _start_handoff(sid, e2e_cdp_daemon, "Solve the captcha")
        assert second["created"] is True
        assert second["id"] != first["id"]
        reqs = _wait_for_requests(bark, 2)
        assert len(reqs) == 2, reqs
        assert reqs[1]["form"]["title"] == "Solve the captcha"
        assert reqs[1]["form"]["url"] == second["url"]
        time.sleep(0.6)
        assert len(bark.snapshot()) == 2

        _cli(["handoff", "cancel", second["id"]], e2e_cdp_daemon)
    finally:
        _cli(["session", "end", sid], e2e_cdp_daemon)
