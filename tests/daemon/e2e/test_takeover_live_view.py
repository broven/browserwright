"""Issue #159 (slice 2b) Seam B E2E: live screencast over takeover WebSocket
driven by a separate mobile-emulated (iPhone 13) Chrome for Testing.

Covers:
1. Red → blue live frame streaming on `cdp --create` + phone PNG artifact.
2. Background tab (`cdp --attach` with a frontmost user tab) brought to front
   and streamed cleanly.
3. Ending paths (hand back, decline, cancel, expiry): phone socket closes,
   `window.__bwTakeover.frames` stops growing, daemon `active_screencasts == 0`.
4. Remote page `window.innerWidth`, `window.innerHeight`, and `navigator.userAgent`
   are unchanged before and after a mobile takeover.
"""
from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

from .conftest import TEST_CDP_PORT, published_endpoint, scrubbed_env

_BS_HOME = Path(__file__).resolve().parent / "_bs_home" / "cdp"
_PROXY_VARS = (
    "http_proxy", "https_proxy", "all_proxy", "no_proxy",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
)


class _ColorSite:
    """Local HTTP test site whose stage page paints a solid configurable color."""

    def __init__(self) -> None:
        self.color = "#ff0000"
        self.title = "Color Stage"
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.base_url = ""

    def start(self) -> None:
        site = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, _fmt: str, *_args) -> None:  # pragma: no cover
                return

            def do_GET(self) -> None:
                path = urllib.parse.urlsplit(self.path).path
                if path == "/color":
                    body = json.dumps({"color": site.color, "title": site.title})
                    ctype = "application/json; charset=utf-8"
                elif path == "/user-tab":
                    body = (
                        "<!doctype html><title>User Front Tab</title>"
                        "<style>html,body{margin:0;width:100%;height:100%;background:#ffff00;}</style>"
                        "<body><h1>User Tab</h1></body>"
                    )
                    ctype = "text/html; charset=utf-8"
                else:
                    # Solid background controlled by /color; a tiny 2px corner
                    # counter updates every 150ms so Chrome's compositor keeps
                    # emitting screencast frames while the center stays solid.
                    body = (
                        "<!doctype html>"
                        f"<title>{site.title}</title>"
                        "<style>"
                        f"html,body{{margin:0;width:100%;height:100%;background:{site.color};overflow:hidden;}}"
                        "#tick{position:fixed;right:0;bottom:0;font:1px monospace;opacity:0.05;}"
                        "</style>"
                        "<body><div id='tick'>0</div><script>"
                        "let n=0;"
                        "async function poll(){"
                        "  n++;"
                        "  const el=document.getElementById('tick');"
                        "  if(el) el.textContent=String(n);"
                        "  try{"
                        "    const r=await fetch('/color',{cache:'no-store'});"
                        "    const d=await r.json();"
                        "    document.documentElement.style.background=d.color;"
                        "    document.body.style.background=d.color;"
                        "    if(d.title) document.title=d.title;"
                        "  }catch(_e){}"
                        "}"
                        "setInterval(poll, 150);"
                        "</script></body>"
                    )
                    ctype = "text/html; charset=utf-8"
                encoded = body.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        port = self._server.server_address[1]
        self.base_url = f"http://127.0.0.1:{port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None


@pytest.fixture
def color_site():
    site = _ColorSite()
    site.start()
    try:
        yield site
    finally:
        site.stop()


def _cli_env(runtime_dir: str) -> dict[str, str]:
    env = {k: v for k, v in scrubbed_env().items() if k not in _PROXY_VARS}
    env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env.get("PATH", "")
    env["XDG_RUNTIME_DIR"] = runtime_dir
    env["TMPDIR"] = runtime_dir
    env["BW_DAEMON_URL"] = published_endpoint(runtime_dir) or ""
    env["BS_HOME"] = str(_BS_HOME)
    return env


def _cli(
    args: list[str],
    runtime_dir: str,
    *,
    stdin: str | None = None,
    timeout: float = 120.0,
) -> subprocess.CompletedProcess[str]:
    env = _cli_env(runtime_dir)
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


def _start_handoff(sid: str, runtime_dir: str, reason: str, timeout: int = 900) -> dict:
    code = (
        "import json\n"
        f"h = handoff({reason!r}, timeout={timeout})\n"
        "print('JSON:' + json.dumps({'id': h.id, 'url': h.url}))\n"
    )
    proc = _cli(["-s", sid, "--code-stdin"], runtime_dir, stdin=code)
    assert proc.returncode == 0, f"handoff() failed:\nOUT:\n{proc.stdout}\nERR:\n{proc.stderr}"
    for line in reversed(proc.stdout.splitlines()):
        if line.startswith("JSON:"):
            return json.loads(line[5:])
    raise AssertionError(f"no JSON line in stdout:\n{proc.stdout}\nERR:\n{proc.stderr}")


def _takeover_base(handoff_url: str) -> str:
    parts = urllib.parse.urlsplit(handoff_url)
    return f"{parts.scheme}://{parts.netloc}"


def _api_handoffs(base: str) -> dict:
    with httpx.Client(trust_env=False, timeout=5.0) as client:
        r = client.get(f"{base}/api/handoffs")
        assert r.status_code == 200, r.text
        return r.json()


def _wait_screencast_stopped(base: str, hid: str, *, timeout: float = 8.0) -> dict:
    deadline = time.monotonic() + timeout
    last: dict = {}
    while time.monotonic() < deadline:
        last = _api_handoffs(base)
        ids = last.get("active_screencast_ids") or []
        if hid not in ids and last.get("active_screencasts", 0) == 0:
            return last
        time.sleep(0.15)
    raise AssertionError(f"screencast for {hid} still active after {timeout}s: {last!r}")


def _is_red(rgb: tuple[int, int, int]) -> bool:
    r, g, b = rgb
    return r > 180 and g < 70 and b < 70


def _is_blue(rgb: tuple[int, int, int]) -> bool:
    r, g, b = rgb
    return b > 180 and r < 70 and g < 70


def _is_green(rgb: tuple[int, int, int]) -> bool:
    r, g, b = rgb
    return g > 150 and r < 70 and b < 70


def test_live_view_red_to_blue_and_screenshot(
    e2e_cdp_daemon, color_site, takeover_phone, e2e_artifacts_dir,
):
    """Test 1: solid red remote tab streams >= 2 red frames to iPhone 13 phone,
    then turns blue when the remote page changes its background to blue.
    Writes a phone-view PNG artifact to tests/daemon/e2e/_artifacts/.
    """
    color_site.color = "#ff0000"
    new_proc = _cli(
        ["session", "new", "--backend=cdp", "--create", "--name=live-red-blue"],
        e2e_cdp_daemon,
    )
    assert new_proc.returncode == 0, new_proc.stderr
    sid = new_proc.stdout.strip()

    try:
        nav = _cli(
            ["-s", sid, "-e", f"page.goto({color_site.base_url + '/stage'!r})"],
            e2e_cdp_daemon,
        )
        assert nav.returncode == 0, nav.stderr

        h = _start_handoff(sid, e2e_cdp_daemon, "Verify live color stage")
        phone = takeover_phone(h["url"])
        try:
            count = phone.wait_for_frames(2, timeout=20.0)
            assert count >= 2

            tab = phone.current_tab()
            assert "/stage" in (tab.get("url") or "")

            red_rgb = phone.wait_for_frame_color(_is_red, timeout=15.0)
            assert _is_red(red_rgb), f"expected red frame, got RGB={red_rgb}"

            # Save the acceptance screenshot showing a live frame on the phone view
            shot_path = phone.screenshot(e2e_artifacts_dir / "takeover-live-view-phone.png")
            assert shot_path.is_file() and shot_path.stat().st_size > 1000

            # Daemon reports active screencast for this handoff
            api = _api_handoffs(_takeover_base(h["url"]))
            assert api["active_screencasts"] == 1
            assert h["id"] in api["active_screencast_ids"]

            # Remote page changes background to blue (no agent input calls)
            color_site.color = "#0000ff"
            blue_rgb = phone.wait_for_frame_color(_is_blue, timeout=15.0)
            assert _is_blue(blue_rgb), f"expected blue frame, got RGB={blue_rgb}"

            phone.hand_back()
            phone.wait_for_ws_closed(timeout=10.0)
        finally:
            phone.close()

        wait_proc = _cli(["handoff", "wait", h["id"], "--timeout", "5"], e2e_cdp_daemon)
        assert wait_proc.returncode == 0, wait_proc.stderr
        _wait_screencast_stopped(_takeover_base(h["url"]), h["id"])
    finally:
        _cli(["session", "end", sid], e2e_cdp_daemon)


def test_live_view_background_tab_brings_to_front(
    e2e_cdp_daemon, e2e_chrome_cdp, color_site, takeover_phone,
):
    """Test 2 (on cdp --attach): session's tab sits in the background behind a
    frontmost 'user' tab opened via /json/new; opening the takeover page brings
    the session's tab to front and streams its green content (not the yellow
    user tab).
    """
    color_site.color = "#00cc00"
    new_proc = _cli(
        [
            "session", "new", "--backend=cdp",
            f"--attach={TEST_CDP_PORT}", "--name=live-bg-attach",
        ],
        e2e_cdp_daemon,
    )
    assert new_proc.returncode == 0, new_proc.stderr
    sid = new_proc.stdout.strip()

    user_target_id: str | None = None
    try:
        nav = _cli(
            ["-s", sid, "-e", f"page.goto({color_site.base_url + '/stage'!r})"],
            e2e_cdp_daemon,
        )
        assert nav.returncode == 0, nav.stderr

        # Open a yellow "user" tab in front of the session's tab directly on Chrome
        user_url = color_site.base_url + "/user-tab"
        with httpx.Client(trust_env=False, timeout=5.0) as client:
            r_new = client.put(
                f"http://127.0.0.1:{TEST_CDP_PORT}/json/new?{urllib.parse.quote(user_url, safe='')}"
            )
            assert r_new.status_code == 200, r_new.text
            user_target_id = r_new.json()["id"]
            r_act = client.get(f"http://127.0.0.1:{TEST_CDP_PORT}/json/activate/{user_target_id}")
            assert r_act.status_code == 200

        h = _start_handoff(sid, e2e_cdp_daemon, "Bring background tab to front")
        phone = takeover_phone(h["url"])
        try:
            count = phone.wait_for_frames(2, timeout=20.0)
            assert count >= 2
            green_rgb = phone.wait_for_frame_color(_is_green, timeout=15.0)
            assert _is_green(green_rgb), f"expected green session tab, got RGB={green_rgb}"
            phone.hand_back()
            phone.wait_for_ws_closed(timeout=10.0)
        finally:
            phone.close()

        wait_proc = _cli(["handoff", "wait", h["id"], "--timeout", "5"], e2e_cdp_daemon)
        assert wait_proc.returncode == 0, wait_proc.stderr
        _wait_screencast_stopped(_takeover_base(h["url"]), h["id"])
    finally:
        _cli(["session", "end", sid], e2e_cdp_daemon)
        if user_target_id:
            with httpx.Client(trust_env=False, timeout=5.0) as client:
                client.get(f"http://127.0.0.1:{TEST_CDP_PORT}/json/close/{user_target_id}")


def test_live_view_ending_stops_screencast_and_closes_socket(
    e2e_cdp_daemon, color_site, takeover_phone,
):
    """Test 3: hand back, decline, cancel (CLI), and expiry all close the
    phone's WebSocket, freeze `window.__bwTakeover.frames`, and stop the
    daemon's screencast for that handoff.
    """
    color_site.color = "#ff0000"
    new_proc = _cli(
        ["session", "new", "--backend=cdp", "--create", "--name=live-endings"],
        e2e_cdp_daemon,
    )
    assert new_proc.returncode == 0, new_proc.stderr
    sid = new_proc.stdout.strip()

    try:
        nav = _cli(
            ["-s", sid, "-e", f"page.goto({color_site.base_url + '/stage'!r})"],
            e2e_cdp_daemon,
        )
        assert nav.returncode == 0, nav.stderr

        # (a) Hand back via phone tap
        h_hb = _start_handoff(sid, e2e_cdp_daemon, "Hand back test")
        base = _takeover_base(h_hb["url"])
        phone = takeover_phone(h_hb["url"])
        try:
            phone.wait_for_frames(2, timeout=20.0)
            assert h_hb["id"] in _api_handoffs(base)["active_screencast_ids"]
            phone.hand_back()
            phone.wait_for_ws_closed(timeout=10.0)
            frozen = phone.frame_count()
            time.sleep(0.6)
            assert phone.frame_count() == frozen
        finally:
            phone.close()
        _wait_screencast_stopped(base, h_hb["id"])
        assert _cli(["handoff", "wait", h_hb["id"], "--timeout", "5"], e2e_cdp_daemon).returncode == 0

        # (b) Decline via phone tap
        h_dec = _start_handoff(sid, e2e_cdp_daemon, "Decline test")
        phone = takeover_phone(h_dec["url"])
        try:
            phone.wait_for_frames(2, timeout=20.0)
            assert h_dec["id"] in _api_handoffs(base)["active_screencast_ids"]
            phone.decline()
            phone.wait_for_ws_closed(timeout=10.0)
            frozen = phone.frame_count()
            time.sleep(0.6)
            assert phone.frame_count() == frozen
        finally:
            phone.close()
        _wait_screencast_stopped(base, h_dec["id"])
        assert _cli(["handoff", "wait", h_dec["id"], "--timeout", "5"], e2e_cdp_daemon).returncode == 4

        # (c) Cancel via CLI
        h_can = _start_handoff(sid, e2e_cdp_daemon, "Cancel test")
        phone = takeover_phone(h_can["url"])
        try:
            phone.wait_for_frames(2, timeout=20.0)
            assert h_can["id"] in _api_handoffs(base)["active_screencast_ids"]
            can_proc = _cli(["handoff", "cancel", h_can["id"]], e2e_cdp_daemon)
            assert can_proc.returncode == 0, can_proc.stderr
            phone.wait_for_ws_closed(timeout=10.0)
            frozen = phone.frame_count()
            time.sleep(0.6)
            assert phone.frame_count() == frozen
        finally:
            phone.close()
        _wait_screencast_stopped(base, h_can["id"])
        assert _cli(["handoff", "wait", h_can["id"], "--timeout", "5"], e2e_cdp_daemon).returncode == 3

        # (d) Expiry. Prove the phone's socket was OPEN and its screencast was
        # active before waiting for expiry — otherwise a phone that loaded
        # only after expiry would make this pass tautologically (S4).
        h_exp = _start_handoff(sid, e2e_cdp_daemon, "Expiry test", timeout=25)
        phone = takeover_phone(h_exp["url"])
        try:
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                active = h_exp["id"] in _api_handoffs(base)["active_screencast_ids"]
                if phone.ws_state() == 1 and active:
                    break
                time.sleep(0.1)
            assert phone.ws_state() == 1, "expiry precondition: phone WS never became OPEN"
            assert h_exp["id"] in _api_handoffs(base)["active_screencast_ids"], (
                "expiry precondition: screencast was never active"
            )
            with contextlib.suppress(TimeoutError):
                phone.wait_for_frames(1, timeout=8.0)
            phone.wait_for_ws_closed(timeout=30.0)
            frozen = phone.frame_count()
            time.sleep(0.6)
            assert phone.frame_count() == frozen
        finally:
            phone.close()
        _wait_screencast_stopped(base, h_exp["id"])
        assert _cli(["handoff", "wait", h_exp["id"], "--timeout", "5"], e2e_cdp_daemon).returncode == 3
    finally:
        _cli(["session", "end", sid], e2e_cdp_daemon)


def test_live_view_preserves_remote_viewport_and_user_agent(
    e2e_cdp_daemon, color_site, takeover_phone,
):
    """Test 4: remote page's window.innerWidth, window.innerHeight, and
    navigator.userAgent are identical before and after a mobile takeover.
    """
    color_site.color = "#ff0000"
    new_proc = _cli(
        ["session", "new", "--backend=cdp", "--create", "--name=live-no-emulation"],
        e2e_cdp_daemon,
    )
    assert new_proc.returncode == 0, new_proc.stderr
    sid = new_proc.stdout.strip()

    probe_code = (
        "import json\n"
        "info = page.evaluate('() => ({w: window.innerWidth, h: window.innerHeight, ua: navigator.userAgent})')\n"
        "print('PROBE:' + json.dumps(info))\n"
    )

    def _read_probe() -> dict:
        proc = _cli(["-s", sid, "--code-stdin"], e2e_cdp_daemon, stdin=probe_code)
        assert proc.returncode == 0, f"probe failed:\n{proc.stdout}\n{proc.stderr}"
        for line in reversed(proc.stdout.splitlines()):
            if line.startswith("PROBE:"):
                return json.loads(line[6:])
        raise AssertionError(f"no PROBE line:\n{proc.stdout}")

    try:
        nav_and_probe = (
            "import json\n"
            f"page.goto({color_site.base_url + '/stage'!r}, wait_until='domcontentloaded')\n"
            "info = page.evaluate('() => ({w: window.innerWidth, h: window.innerHeight, ua: navigator.userAgent})')\n"
            "print('PROBE:' + json.dumps(info))\n"
        )
        nav_proc = _cli(["-s", sid, "--code-stdin"], e2e_cdp_daemon, stdin=nav_and_probe)
        assert nav_proc.returncode == 0, f"nav+probe failed:\n{nav_proc.stdout}\n{nav_proc.stderr}"
        before = None
        for line in reversed(nav_proc.stdout.splitlines()):
            if line.startswith("PROBE:"):
                before = json.loads(line[6:])
                break
        assert before is not None, f"no PROBE line:\n{nav_proc.stdout}"
        assert before["w"] > 0 and before["h"] > 0
        assert "iPhone" not in before["ua"]

        h = _start_handoff(sid, e2e_cdp_daemon, "Viewport preservation check")
        phone = takeover_phone(h["url"])
        try:
            phone.wait_for_frames(2, timeout=20.0)
            phone.hand_back()
            phone.wait_for_ws_closed(timeout=10.0)
        finally:
            phone.close()

        assert _cli(["handoff", "wait", h["id"], "--timeout", "5"], e2e_cdp_daemon).returncode == 0

        after = _read_probe()
        assert after == before, f"remote viewport/UA mutated: before={before!r} after={after!r}"
    finally:
        _cli(["session", "end", sid], e2e_cdp_daemon)
