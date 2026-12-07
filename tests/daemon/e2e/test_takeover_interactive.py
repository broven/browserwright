"""Issue #153 (slice 3) Seam B E2E: interactive takeover page —
tap -> click, pinch-zoom/pan coordinate accuracy, tab switcher + popup follow
+ session isolation, address bar + domain update, JS dialogs (alert/confirm/prompt),
Playwright auto-dismiss hazard during guarded reads, remote viewport/UA preservation,
and ended-handoff gate.
"""
from __future__ import annotations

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

from .conftest import TEST_CDP_PORT, published_endpoint, scrubbed_env

_BS_HOME = Path(__file__).resolve().parent / "_bs_home" / "cdp"
_PROXY_VARS = (
    "http_proxy", "https_proxy", "all_proxy", "no_proxy",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
)


class _InteractiveSite:
    """Local HTTP test site with buttons, popups, dialogs, and compositor tick."""

    def __init__(self, *, bind_host: str = "127.0.0.1", display_host: str | None = None) -> None:
        self._bind_host = bind_host
        self._display_host = display_host or bind_host
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.base_url = ""
        self.host_port = ""
        self.signals: dict[str, dict] = {}

    def start(self) -> None:
        site = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, _fmt: str, *_args) -> None:  # pragma: no cover
                return

            def do_GET(self) -> None:
                path = urllib.parse.urlsplit(self.path).path
                if path == "/signal":
                    key = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get("key", [""])[0]
                    encoded = json.dumps(site.signals.get(key, {})).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Length", str(len(encoded)))
                    self.end_headers()
                    self.wfile.write(encoded)
                    return
                if path == "/popup":
                    body = (
                        "<!doctype html><title>OAuth Popup</title>"
                        "<style>"
                        "html,body{margin:0;padding:24px;font-family:sans-serif;background:#102a43;color:#fff;}"
                        "#popup-ok{width:320px;height:140px;font-size:28px;background:#22c55e;color:#fff;border:0;border-radius:12px;cursor:pointer;}"
                        "#popup-status{margin-top:20px;font-size:24px;}"
                        "#tick{position:fixed;right:4px;bottom:4px;font:10px monospace;opacity:0.3;}"
                        "</style><body>"
                        "<h1>Sign in Popup</h1>"
                        "<button id='popup-ok' onclick=\"document.getElementById('popup-status').textContent='popup-clicked'\">Approve Sign In</button>"
                        "<div id='popup-status'>popup-idle</div>"
                        "<div id='tick'>0</div>"
                        "<script>let n=0;setInterval(()=>{document.getElementById('tick').textContent=String(++n);},150);</script>"
                        "</body>"
                    )
                elif path == "/page2":
                    body = (
                        "<!doctype html><title>Second Destination</title>"
                        "<style>"
                        "html,body{margin:0;padding:24px;font-family:sans-serif;background:#1e3a8a;color:#fff;}"
                        "#tick{position:fixed;right:4px;bottom:4px;font:10px monospace;opacity:0.3;}"
                        "</style><body>"
                        "<h1 id='dest-heading'>Arrived at Page Two</h1>"
                        "<div id='tick'>0</div>"
                        "<script>let n=0;setInterval(()=>{document.getElementById('tick').textContent=String(++n);},150);</script>"
                        "</body>"
                    )
                elif path == "/sibling":
                    body = (
                        "<!doctype html><title>Sibling Secret Session</title>"
                        "<style>html,body{margin:0;padding:24px;background:#7c2d12;color:#fff;}</style>"
                        "<body><h1>Other Session Tab</h1></body>"
                    )
                else:
                    body = (
                        "<!doctype html><title>Interactive Stage</title>"
                        "<style>"
                        "html,body{margin:0;padding:0;width:100%;height:100%;font-family:sans-serif;background:#0f172a;color:#f8fafc;}"
                        "#click-btn{position:absolute;left:40px;top:40px;width:240px;height:110px;font-size:24px;"
                        "background:#2563eb;color:#fff;border:0;border-radius:10px;cursor:pointer;}"
                        "#popup-btn{position:absolute;left:320px;top:40px;width:240px;height:110px;font-size:22px;"
                        "background:#7c3aed;color:#fff;border:0;border-radius:10px;cursor:pointer;}"
                        "#alert-btn{position:absolute;left:40px;top:180px;width:170px;height:90px;font-size:20px;"
                        "background:#d97706;color:#fff;border:0;border-radius:10px;cursor:pointer;}"
                        "#confirm-btn{position:absolute;left:230px;top:180px;width:170px;height:90px;font-size:20px;"
                        "background:#059669;color:#fff;border:0;border-radius:10px;cursor:pointer;}"
                        "#prompt-btn{position:absolute;left:420px;top:180px;width:170px;height:90px;font-size:20px;"
                        "background:#dc2626;color:#fff;border:0;border-radius:10px;cursor:pointer;}"
                        "#status{position:absolute;left:40px;top:300px;font-size:22px;}"
                        "#dialog-result{position:absolute;left:40px;top:340px;font-size:22px;}"
                        "#empty-zone{position:absolute;left:640px;top:320px;width:200px;height:120px;background:#1e293b;}"
                        "#tick{position:fixed;right:4px;bottom:4px;font:10px monospace;opacity:0.3;}"
                        "</style><body>"
                        "<button id='click-btn' onclick=\"window._clicks=(window._clicks||0)+1;document.getElementById('status').textContent='clicked:'+window._clicks;\">Tap Me</button>"
                        "<button id='popup-btn' onclick=\"window.open('/popup','_blank')\">Sign in with Google</button>"
                        "<button id='alert-btn' onclick=\"alert('Hello from alert');document.getElementById('dialog-result').textContent='alert:ok';\">Alert</button>"
                        "<button id='confirm-btn' onclick=\"const r=confirm('Proceed now?');document.getElementById('dialog-result').textContent='confirm:'+r;\">Confirm</button>"
                        "<button id='prompt-btn' onclick=\"const r=prompt('Enter code','default-code');document.getElementById('dialog-result').textContent='prompt:'+String(r);\">Prompt</button>"
                        "<div id='status'>idle</div>"
                        "<div id='dialog-result'>none</div>"
                        "<div id='empty-zone'>empty</div>"
                        "<div id='tick'>0</div>"
                        "<script>let n=0,lastSignal='';"
                        "setInterval(()=>{document.getElementById('tick').textContent=String(++n)},150);"
                        "if(['/waiting-dialog','/agent-a','/agent-b','/user-confirm'].includes(location.pathname))"
                        "setInterval(async()=>{"
                        "const d=await (await fetch('/signal?key='+encodeURIComponent(location.pathname),{cache:'no-store'})).json();"
                        "if(!d.id||d.id===lastSignal)return;lastSignal=d.id;let r;"
                        "if(d.kind==='prompt')r=prompt(d.message||'signal prompt','default-code');"
                        "else if(d.kind==='confirm')r=confirm(d.message||'signal confirm');"
                        "else {alert(d.message||'signal alert');r='ok';}"
                        "document.getElementById('dialog-result').textContent=d.kind+':'+String(r);"
                        "},1000);</script>"
                        "</body>"
                    )
                encoded = body.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        self._server = ThreadingHTTPServer((self._bind_host, 0), _Handler)
        port = self._server.server_address[1]
        self.host_port = f"{self._display_host}:{port}"
        self.base_url = f"http://{self.host_port}"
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
def interactive_site():
    site = _InteractiveSite(bind_host="127.0.0.1", display_host="127.0.0.1")
    site.start()
    try:
        yield site
    finally:
        site.stop()


@pytest.fixture
def second_site():
    site = _InteractiveSite(bind_host="127.0.0.1", display_host="localhost")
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


def _read_text(sid: str, runtime_dir: str, selector: str) -> str:
    code = (
        "import json\n"
        f"print('VAL:' + json.dumps(page.inner_text({selector!r})))\n"
    )
    proc = _cli(["-s", sid, "--code-stdin"], runtime_dir, stdin=code)
    assert proc.returncode == 0, f"inner_text failed:\nOUT:\n{proc.stdout}\nERR:\n{proc.stderr}"
    for line in reversed(proc.stdout.splitlines()):
        if line.startswith("VAL:"):
            return str(json.loads(line[4:]))
    raise AssertionError(f"no VAL line:\n{proc.stdout}\nERR:\n{proc.stderr}")


def _wait_remote_text(
    sid: str, runtime_dir: str, selector: str, expected: str, *, timeout: float = 10.0,
) -> str:
    deadline = time.monotonic() + timeout
    last = ""
    while time.monotonic() < deadline:
        last = _read_text(sid, runtime_dir, selector)
        if last == expected:
            return last
        time.sleep(0.2)
    raise AssertionError(
        f"remote {selector} did not become {expected!r} within {timeout}s (last={last!r})"
    )


def _read_box_center(sid: str, runtime_dir: str, selector: str) -> tuple[float, float]:
    code = (
        "import json\n"
        f"box = page.locator({selector!r}).bounding_box()\n"
        "print('BOX:' + json.dumps(box))\n"
    )
    proc = _cli(["-s", sid, "--code-stdin"], runtime_dir, stdin=code)
    assert proc.returncode == 0, f"bounding_box failed:\nOUT:\n{proc.stdout}\nERR:\n{proc.stderr}"
    for line in reversed(proc.stdout.splitlines()):
        if line.startswith("BOX:"):
            box = json.loads(line[4:])
            return (box["x"] + box["width"] / 2.0, box["y"] + box["height"] / 2.0)
    raise AssertionError(f"no BOX line:\n{proc.stdout}\nERR:\n{proc.stderr}")


# ---- Test 1: Tap -> click --------------------------------------------------


def test_interactive_tap_clicks_remote_button(
    e2e_cdp_daemon, interactive_site, takeover_phone,
):
    new_proc = _cli(
        ["session", "new", "--backend=cdp", "--create", "--name=int-tap"],
        e2e_cdp_daemon,
    )
    assert new_proc.returncode == 0, new_proc.stderr
    sid = new_proc.stdout.strip()
    try:
        nav = _cli(
            ["-s", sid, "-e", f"page.goto({interactive_site.base_url + '/stage'!r})"],
            e2e_cdp_daemon,
        )
        assert nav.returncode == 0, nav.stderr
        btn_x, btn_y = _read_box_center(sid, e2e_cdp_daemon, "#click-btn")

        h = _start_handoff(sid, e2e_cdp_daemon, "Tap the button")
        phone = takeover_phone(h["url"])
        try:
            phone.wait_for_frames(2, timeout=20.0)
            phone.tap_remote(btn_x, btn_y)
            _wait_remote_text(sid, e2e_cdp_daemon, "#status", "clicked:1")
            phone.hand_back()
            phone.wait_for_ws_closed(timeout=10.0)
        finally:
            phone.close()
        assert _cli(["handoff", "wait", h["id"], "--timeout", "5"], e2e_cdp_daemon).returncode == 0
    finally:
        _cli(["session", "end", sid], e2e_cdp_daemon)


# ---- Test 2: Zoom 2.5x + pan -> tap accuracy -------------------------------


def test_interactive_zoom_and_pan_tap_accuracy(
    e2e_cdp_daemon, interactive_site, takeover_phone,
):
    new_proc = _cli(
        ["session", "new", "--backend=cdp", "--create", "--name=int-zoom"],
        e2e_cdp_daemon,
    )
    assert new_proc.returncode == 0, new_proc.stderr
    sid = new_proc.stdout.strip()
    try:
        nav = _cli(
            ["-s", sid, "-e", f"page.goto({interactive_site.base_url + '/stage'!r})"],
            e2e_cdp_daemon,
        )
        assert nav.returncode == 0, nav.stderr
        btn_x, btn_y = _read_box_center(sid, e2e_cdp_daemon, "#click-btn")

        h = _start_handoff(sid, e2e_cdp_daemon, "Zoom and pan tap test")
        phone = takeover_phone(h["url"])
        try:
            phone.wait_for_frames(2, timeout=20.0)
            unzoomed_client = phone.remote_to_client(btn_x, btn_y)

            # Zoom to 2.5x and pan so the button moves to a noticeably different screen position
            z = phone.set_zoom(2.5, (-30.0, -15.0))
            assert z["scale"] == pytest.approx(2.5)
            zoomed_client = phone.remote_to_client(btn_x, btn_y)
            moved_dist = (
                (zoomed_client[0] - unzoomed_client[0]) ** 2
                + (zoomed_client[1] - unzoomed_client[1]) ** 2
            ) ** 0.5
            assert moved_dist > 15.0, (
                f"expected button to move on screen after zoom+pan: "
                f"before={unzoomed_client} after={zoomed_client}"
            )

            phone.tap_remote(btn_x, btn_y)
            _wait_remote_text(sid, e2e_cdp_daemon, "#status", "clicked:1")

            # Pan to the clamp limit (bottom-right of the page) so the
            # top-left button is entirely off-screen, then tap the stage
            # center: that maps to empty page background, never the button.
            phone.set_zoom(2.5, (-10000.0, -10000.0))
            btn_pos = phone.map_remote_or_none(btn_x, btn_y)
            assert btn_pos is None or not btn_pos["inStage"], (
                f"button still on screen after max pan: {btn_pos!r}"
            )
            phone.tap_stage_fraction(0.5, 0.5)
            time.sleep(0.6)
            assert _read_text(sid, e2e_cdp_daemon, "#status") == "clicked:1"

            phone.hand_back()
            phone.wait_for_ws_closed(timeout=10.0)
        finally:
            phone.close()
        assert _cli(["handoff", "wait", h["id"], "--timeout", "5"], e2e_cdp_daemon).returncode == 0
    finally:
        _cli(["session", "end", sid], e2e_cdp_daemon)


# ---- Test 3: Popup follow + tab switching + session isolation + screenshot 1


def test_interactive_popup_follow_switch_and_session_isolation(
    e2e_cdp_daemon, e2e_chrome_cdp, interactive_site, takeover_phone, e2e_artifacts_dir,
):
    p1 = _cli(
        ["session", "new", "--backend=cdp", f"--attach={TEST_CDP_PORT}", "--name=int-pop-s1"],
        e2e_cdp_daemon,
    )
    assert p1.returncode == 0, p1.stderr
    s1 = p1.stdout.strip()

    p2 = _cli(
        ["session", "new", "--backend=cdp", f"--attach={TEST_CDP_PORT}", "--name=int-pop-s2"],
        e2e_cdp_daemon,
    )
    assert p2.returncode == 0, p2.stderr
    s2 = p2.stdout.strip()

    try:
        assert _cli(
            ["-s", s1, "-e", f"page.goto({interactive_site.base_url + '/stage'!r})"],
            e2e_cdp_daemon,
        ).returncode == 0
        assert _cli(
            ["-s", s2, "-e", f"page.goto({interactive_site.base_url + '/sibling'!r})"],
            e2e_cdp_daemon,
        ).returncode == 0

        popup_btn_x, popup_btn_y = _read_box_center(s1, e2e_cdp_daemon, "#popup-btn")
        click_btn_x, click_btn_y = _read_box_center(s1, e2e_cdp_daemon, "#click-btn")

        h = _start_handoff(s1, e2e_cdp_daemon, "Sign in with popup")
        phone = takeover_phone(h["url"])
        try:
            phone.wait_for_frames(2, timeout=20.0)

            # Initially 1 tab (session 1 only; session 2's /sibling must NEVER appear)
            initial_tabs = phone.wait_for_tabs(lambda ts: len(ts) == 1, timeout=10.0)
            assert all("/sibling" not in (t.get("url") or "") for t in initial_tabs)
            orig_tid = initial_tabs[0]["targetId"]

            # Tap "Sign in with Google" button -> opens /popup
            phone.tap_remote(popup_btn_x, popup_btn_y)

            # Popup appears in switcher and live view follows it automatically
            tabs_after = phone.wait_for_tabs(
                lambda ts: len(ts) == 2 and any("/popup" in (t.get("url") or "") and t.get("shown") for t in ts),
                timeout=15.0,
            )
            assert all("/sibling" not in (t.get("url") or "") for t in tabs_after)
            popup_tab = next(t for t in tabs_after if "/popup" in (t.get("url") or ""))
            assert popup_tab["shown"] is True

            # Wait for popup frames, capture screenshot 1 (live view + tab switcher + domain bar)
            prev_frames = phone.frame_count()
            phone.wait_for_frames(prev_frames + 2, timeout=15.0)
            shot1 = phone.screenshot(e2e_artifacts_dir / "takeover-interactive-tabs-phone.png")
            assert shot1.is_file() and shot1.stat().st_size > 1000

            # Tap inside the popup (#popup-ok sits at left~184, top~150)
            phone.tap_remote(184, 150)
            # Confirm popup click via context.pages read (allowed while guarded)
            deadline = time.monotonic() + 10.0
            popup_status = ""
            while time.monotonic() < deadline:
                proc = _cli(
                    [
                        "-s", s1, "--code-stdin",
                    ],
                    e2e_cdp_daemon,
                    stdin=(
                        "for p in context.pages:\n"
                        "    if '/popup' in p.url:\n"
                        "        print('PSTATUS:' + p.inner_text('#popup-status'))\n"
                    ),
                )
                for line in proc.stdout.splitlines():
                    if line.startswith("PSTATUS:"):
                        popup_status = line[8:].strip()
                if popup_status == "popup-clicked":
                    break
                time.sleep(0.2)
            assert popup_status == "popup-clicked", f"tap inside popup did not click (got {popup_status!r})"

            # Switch back to the original tab via tab switcher
            phone.switch_tab(orig_tid)
            phone.wait_for_tabs(
                lambda ts: any(t["targetId"] == orig_tid and t.get("shown") for t in ts),
                timeout=10.0,
            )
            prev_frames = phone.frame_count()
            phone.wait_for_frames(prev_frames + 2, timeout=15.0)
            # Tap button on original tab to prove we really switched back
            phone.tap_remote(click_btn_x, click_btn_y)
            _wait_remote_text(s1, e2e_cdp_daemon, "#status", "clicked:1")

            phone.hand_back()
            phone.wait_for_ws_closed(timeout=10.0)
        finally:
            phone.close()
        assert _cli(["handoff", "wait", h["id"], "--timeout", "5"], e2e_cdp_daemon).returncode == 0
    finally:
        _cli(["session", "end", s1], e2e_cdp_daemon)
        _cli(["session", "end", s2], e2e_cdp_daemon)


# ---- Test 4: Address bar navigation + domain display update ----------------


def test_interactive_address_bar_navigation_and_domain_update(
    e2e_cdp_daemon, interactive_site, second_site, takeover_phone,
):
    new_proc = _cli(
        ["session", "new", "--backend=cdp", "--create", "--name=int-nav"],
        e2e_cdp_daemon,
    )
    assert new_proc.returncode == 0, new_proc.stderr
    sid = new_proc.stdout.strip()
    try:
        assert _cli(
            ["-s", sid, "-e", f"page.goto({interactive_site.base_url + '/stage'!r})"],
            e2e_cdp_daemon,
        ).returncode == 0

        h = _start_handoff(sid, e2e_cdp_daemon, "Navigate via address bar")
        phone = takeover_phone(h["url"])
        try:
            phone.wait_for_frames(2, timeout=20.0)
            assert interactive_site.host_port in phone.domain_text()

            # Unsafe URL is rejected without leaving the page
            phone.navigate("javascript:alert(1)")
            time.sleep(0.4)
            assert interactive_site.host_port in phone.domain_text()

            # Valid http URL on second host updates remote page & domain display
            dest = second_site.base_url + "/page2"
            phone.navigate(dest)

            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline:
                if second_site.host_port in phone.domain_text():
                    break
                time.sleep(0.15)
            assert second_site.host_port in phone.domain_text(), (
                f"domain display did not update to {second_site.host_port!r}: {phone.domain_text()!r}"
            )
            assert "/page2" in phone.url_text()
            _wait_remote_text(sid, e2e_cdp_daemon, "#dest-heading", "Arrived at Page Two")

            phone.hand_back()
            phone.wait_for_ws_closed(timeout=10.0)
        finally:
            phone.close()
        assert _cli(["handoff", "wait", h["id"], "--timeout", "5"], e2e_cdp_daemon).returncode == 0
    finally:
        _cli(["session", "end", sid], e2e_cdp_daemon)


# ---- Test 5: JS dialogs (alert / confirm / prompt) + screenshot 2 ----------


def test_interactive_js_dialogs_alert_confirm_prompt(
    e2e_cdp_daemon, interactive_site, takeover_phone, e2e_artifacts_dir,
):
    new_proc = _cli(
        ["session", "new", "--backend=cdp", "--create", "--name=int-dialogs"],
        e2e_cdp_daemon,
    )
    assert new_proc.returncode == 0, new_proc.stderr
    sid = new_proc.stdout.strip()
    try:
        assert _cli(
            ["-s", sid, "-e", f"page.goto({interactive_site.base_url + '/stage'!r})"],
            e2e_cdp_daemon,
        ).returncode == 0
        alert_xy = _read_box_center(sid, e2e_cdp_daemon, "#alert-btn")
        confirm_xy = _read_box_center(sid, e2e_cdp_daemon, "#confirm-btn")
        prompt_xy = _read_box_center(sid, e2e_cdp_daemon, "#prompt-btn")

        h = _start_handoff(sid, e2e_cdp_daemon, "Answer JS dialogs")
        phone = takeover_phone(h["url"])
        try:
            phone.wait_for_frames(2, timeout=20.0)

            # (a) alert -> OK
            phone.tap_remote(*alert_xy)
            dlg = phone.wait_for_dialog(timeout=15.0)
            assert dlg["dialogType"] == "alert"
            assert dlg["message"] == "Hello from alert"
            phone.answer_dialog(accept=True)
            phone.wait_for_dialog_closed(timeout=10.0)
            _wait_remote_text(sid, e2e_cdp_daemon, "#dialog-result", "alert:ok")

            # (b) confirm -> Cancel (false) then OK (true)
            phone.tap_remote(*confirm_xy)
            dlg = phone.wait_for_dialog(timeout=15.0)
            assert dlg["dialogType"] == "confirm"
            assert dlg["message"] == "Proceed now?"
            phone.answer_dialog(accept=False)
            phone.wait_for_dialog_closed(timeout=10.0)
            _wait_remote_text(sid, e2e_cdp_daemon, "#dialog-result", "confirm:false")

            phone.tap_remote(*confirm_xy)
            phone.wait_for_dialog(timeout=15.0)
            phone.answer_dialog(accept=True)
            phone.wait_for_dialog_closed(timeout=10.0)
            _wait_remote_text(sid, e2e_cdp_daemon, "#dialog-result", "confirm:true")

            # (c) prompt -> capture screenshot 2 with modal visible, then enter text & OK
            phone.tap_remote(*prompt_xy)
            dlg = phone.wait_for_dialog(timeout=15.0)
            assert dlg["dialogType"] == "prompt"
            assert dlg["message"] == "Enter code"
            assert dlg["defaultPrompt"] == "default-code"
            shot2 = phone.screenshot(e2e_artifacts_dir / "takeover-interactive-dialog-phone.png")
            assert shot2.is_file() and shot2.stat().st_size > 1000

            phone.answer_dialog(accept=True, prompt_text="OTP-4242")
            phone.wait_for_dialog_closed(timeout=10.0)
            _wait_remote_text(sid, e2e_cdp_daemon, "#dialog-result", "prompt:OTP-4242")

            phone.hand_back()
            phone.wait_for_ws_closed(timeout=10.0)
        finally:
            phone.close()
        assert _cli(["handoff", "wait", h["id"], "--timeout", "5"], e2e_cdp_daemon).returncode == 0
    finally:
        _cli(["session", "end", sid], e2e_cdp_daemon)


# ---- Test 6: Playwright auto-dismiss hazard during guarded read ------------


def test_interactive_dialog_survives_guarded_agent_read(
    e2e_cdp_daemon, interactive_site, takeover_phone,
):
    """While a JS dialog is open on the remote page, an agent running a guarded
    read (`page.title()`) through the CLI must NOT trigger Playwright's
    auto-dismiss: the dialog stays open on the phone and accepts the user's answer.
    """
    new_proc = _cli(
        ["session", "new", "--backend=cdp", "--create", "--name=int-autodismiss"],
        e2e_cdp_daemon,
    )
    assert new_proc.returncode == 0, new_proc.stderr
    sid = new_proc.stdout.strip()
    try:
        assert _cli(
            ["-s", sid, "-e", f"page.goto({interactive_site.base_url + '/stage'!r})"],
            e2e_cdp_daemon,
        ).returncode == 0
        prompt_xy = _read_box_center(sid, e2e_cdp_daemon, "#prompt-btn")

        h = _start_handoff(sid, e2e_cdp_daemon, "Dialog survives agent read")
        phone = takeover_phone(h["url"])
        try:
            phone.wait_for_frames(2, timeout=20.0)

            phone.tap_remote(*prompt_xy)
            dlg = phone.wait_for_dialog(timeout=15.0)
            assert dlg["dialogType"] == "prompt"

            # Agent runs a guarded read while the dialog is open
            read_proc = _cli(["-s", sid, "-e", "print('TITLE:' + page.title())"], e2e_cdp_daemon)
            assert read_proc.returncode == 0, (
                f"guarded page.title() failed:\nOUT:{read_proc.stdout}\nERR:{read_proc.stderr}"
            )

            # Give any stray Playwright auto-dismiss a chance to fire — it must NOT!
            time.sleep(0.5)
            assert phone.dialog() is not None, "Playwright auto-dismissed the user's dialog!"
            assert phone.page.locator("#js-dialog-backdrop").is_visible()

            phone.answer_dialog(accept=True, prompt_text="SURVIVED-777")
            phone.wait_for_dialog_closed(timeout=10.0)
            _wait_remote_text(sid, e2e_cdp_daemon, "#dialog-result", "prompt:SURVIVED-777")

            phone.hand_back()
            phone.wait_for_ws_closed(timeout=10.0)
        finally:
            phone.close()
        assert _cli(["handoff", "wait", h["id"], "--timeout", "5"], e2e_cdp_daemon).returncode == 0
    finally:
        _cli(["session", "end", sid], e2e_cdp_daemon)


# ---- Test 7: Remote viewport & UA unchanged after interactive takeover -----


def test_interactive_preserves_remote_viewport_and_user_agent(
    e2e_cdp_daemon, interactive_site, takeover_phone,
):
    new_proc = _cli(
        ["session", "new", "--backend=cdp", "--create", "--name=int-no-emul"],
        e2e_cdp_daemon,
    )
    assert new_proc.returncode == 0, new_proc.stderr
    sid = new_proc.stdout.strip()

    probe_code = (
        "import json\n"
        "info = page.evaluate('() => ({w: window.innerWidth, h: window.innerHeight, ua: navigator.userAgent})')\n"
        "print('PROBE:' + json.dumps(info))\n"
    )

    def _probe() -> dict:
        proc = _cli(["-s", sid, "--code-stdin"], e2e_cdp_daemon, stdin=probe_code)
        assert proc.returncode == 0, proc.stderr
        for line in reversed(proc.stdout.splitlines()):
            if line.startswith("PROBE:"):
                return json.loads(line[6:])
        raise AssertionError(proc.stdout)

    try:
        assert _cli(
            ["-s", sid, "-e", f"page.goto({interactive_site.base_url + '/stage'!r})"],
            e2e_cdp_daemon,
        ).returncode == 0
        before = _probe()
        btn_x, btn_y = _read_box_center(sid, e2e_cdp_daemon, "#click-btn")

        h = _start_handoff(sid, e2e_cdp_daemon, "Viewport preservation after interactive ops")
        phone = takeover_phone(h["url"])
        try:
            phone.wait_for_frames(2, timeout=20.0)
            phone.set_zoom(2.5, (-20.0, -10.0))
            phone.tap_remote(btn_x, btn_y)
            _wait_remote_text(sid, e2e_cdp_daemon, "#status", "clicked:1")
            phone.hand_back()
            phone.wait_for_ws_closed(timeout=10.0)
        finally:
            phone.close()
        assert _cli(["handoff", "wait", h["id"], "--timeout", "5"], e2e_cdp_daemon).returncode == 0

        after = _probe()
        assert after == before, f"viewport/UA mutated: before={before!r} after={after!r}"
    finally:
        _cli(["session", "end", sid], e2e_cdp_daemon)


# ---- Test 8: Ended handoff rejects actions and closes socket ---------------


def test_interactive_ended_handoff_rejects_actions_and_closes_socket(
    e2e_cdp_daemon, interactive_site, takeover_phone,
):
    new_proc = _cli(
        ["session", "new", "--backend=cdp", "--create", "--name=int-ended"],
        e2e_cdp_daemon,
    )
    assert new_proc.returncode == 0, new_proc.stderr
    sid = new_proc.stdout.strip()
    try:
        assert _cli(
            ["-s", sid, "-e", f"page.goto({interactive_site.base_url + '/stage'!r})"],
            e2e_cdp_daemon,
        ).returncode == 0
        h = _start_handoff(sid, e2e_cdp_daemon, "Ended handoff gate test")
        phone = takeover_phone(h["url"])
        try:
            phone.wait_for_frames(1, timeout=20.0)
            assert _cli(["handoff", "cancel", h["id"]], e2e_cdp_daemon).returncode == 0
            phone.wait_for_ws_closed(timeout=10.0)
        finally:
            phone.close()

        # Connecting to the ended handoff's WS returns final state and closes; actions cannot run
        ws_url = h["url"].replace("http://", "ws://", 1) + "/ws"
        from websockets.sync.client import connect as sync_ws_connect

        with sync_ws_connect(ws_url) as ws:
            first = json.loads(ws.recv(timeout=5.0))
            assert first["type"] == "state"
            assert first["state"] == "cancelled"
            with pytest.raises(websockets.exceptions.ConnectionClosed):
                ws.recv(timeout=5.0)
    finally:
        _cli(["session", "end", sid], e2e_cdp_daemon)
