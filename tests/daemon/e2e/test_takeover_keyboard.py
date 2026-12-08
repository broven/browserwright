"""Issue #155 (slice 4) Seam B E2E: phone keyboard input on the takeover page.

Covers, on `cdp --create` through the backend-agnostic page channel:
1. An editable tap focuses the phone's proxy input synchronously (inside the
   gesture) and the remote field; typed ASCII lands remotely.
2. The proxy mirrors type=password, autocomplete=one-time-code +
   inputmode=numeric, and enterkeyhint=go.
3. A real IME composition (Input.imeSetComposition stages + Input.insertText)
   commits the final string exactly once.
4. Backspace deletes, Enter submits the remote form, Tab moves remote focus.
5. Paste inserts text; a missed tap stays plain; the keyboard button summons
   the proxy input for the remotely focused element.
6. Editable rects follow a remote scroll and taps still map onto the moved field.
7. Typed text never reaches any daemon log or file under the daemon's
   state/runtime dirs, with the takeover logger at DEBUG.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from pathlib import Path

import pytest

from .conftest import published_endpoint, scrubbed_env

_BS_HOME = Path(__file__).resolve().parent / "_bs_home" / "cdp"
_PROXY_VARS = (
    "http_proxy", "https_proxy", "all_proxy", "no_proxy",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
)


class _KeyboardSite:
    """Local HTTP page with the form fields #155 must drive from the phone."""

    def __init__(self) -> None:
        self._server = None
        self._thread: threading.Thread | None = None
        self.base_url = ""
        self.suggest_queries: list[str] = []

    def start(self) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        site = self

        class _H(BaseHTTPRequestHandler):
            def log_message(self, _fmt: str, *_args) -> None:  # pragma: no cover
                return

            def do_GET(self) -> None:
                body = (
                    "<!doctype html><title>Keyboard Stage</title>"
                    "<style>"
                    "html,body{margin:0;padding:0;font-family:sans-serif;"
                    "background:#f8fafc;color:#0f172a;min-height:3200px;}"
                    ".field{display:block;margin:18px 40px;width:320px;height:38px;"
                    "font-size:18px;padding:4px 8px;}"
                    "#text-field{margin-top:40px;}"
                    "#scroll-btn{position:fixed;right:40px;bottom:40px;width:180px;"
                    "height:60px;font-size:20px;z-index:10;}"
                    "#submitted{position:fixed;right:8px;top:8px;font:12px monospace;}"
                    "</style><body>"
                    "<form id='login-form' onsubmit=\"event.preventDefault();"
                    "document.getElementById('submitted').textContent="
                    "'submitted:'+document.getElementById('text-field').value;\">"
                    "<input id='text-field' class='field' type='text'"
                    " autocomplete='username' placeholder='Username'>"
                    "<input id='pass-field' class='field' type='password'"
                    " autocomplete='current-password' placeholder='Password'>"
                    "<input id='otp-field' class='field' type='text'"
                    " autocomplete='one-time-code' inputmode='numeric'"
                    " placeholder='One-time code'>"
                    "<input id='go-field' class='field' type='search'"
                    " enterkeyhint='go' autocomplete='off' placeholder='Search'>"
                    "<button id='submit-btn' type='submit'"
                    " style='margin-left:40px;width:160px;height:44px;font-size:18px;'>"
                    "Sign in</button>"
                    "<fieldset disabled style='border:0;padding:0;margin:0'>"
                    "<input id='disabled-field' class='field' autocomplete='disabled-test'>"
                    "</fieldset>"
                    "<input id='readonly-field' class='field' readonly autocomplete='readonly-test'>"
                    # Cancels mousedown: a click succeeds but focus stays put.
                    "<input id='sticky-field' autocomplete='sticky-test'"
                    " style='position:fixed;left:400px;top:240px;width:200px;height:38px'"
                    " onmousedown='event.preventDefault()' placeholder='Sticky'>"
                    "</form>"
                    "<button type='button' id='focus-text' style='position:fixed;right:40px;top:80px'"
                    " onclick=\"document.getElementById('text-field').focus();"
                    "document.getElementById('focus-status').textContent='focused';\">"
                    "Focus username</button><div id='focus-status' hidden>none</div>"
                    "<button type='button' id='change-attrs' style='position:fixed;right:40px;top:120px'"
                    " onclick=\"const el=document.getElementById('pass-field');"
                    "el.type='tel';el.inputMode='tel';\">Change field</button>"
                    "<button type='button' id='popup-btn' style='position:fixed;right:40px;top:160px'"
                    " onclick=\"window.open('/popup','_blank')\">Open popup</button>"
                    "<div style='height:760px'></div>"
                    "<input id='lower-field' class='field' type='text'"
                    " inputmode='decimal' autocomplete='off' placeholder='Lower field'>"
                    "<button type='button' id='scroll-btn'"
                    " onclick=\"window.scrollTo(0, 900);\">Scroll down</button>"
                    "<div id='submitted'>none</div>"
                    "<script>document.getElementById('go-field').addEventListener('input', event => "
                    "fetch('/suggest?q='+encodeURIComponent(event.target.value)).catch(()=>{}));"
                    "</script>"
                    "</body>"
                )
                if self.path == "/popup":
                    body = (
                        "<!doctype html><title>Keyboard Popup</title>"
                        "<input id='popup-field' autofocus autocomplete='off' "
                        "style='margin:40px;width:300px;height:50px;font-size:20px'>"
                    )
                if self.path == "/otp":
                    # Two one-time-code rows: one advances in the input handler,
                    # one via setTimeout(0); plus a field the page focuses by
                    # itself 4 s after `armSteal()` (a stand-in for a desktop Tab).
                    boxes = "".join(
                        f"<input id='{row}{i}' class='otp' maxlength='1' autocomplete='otp-{row}{i}'"
                        f" style='position:absolute;left:{40 + i * 70}px;top:{top}px;width:50px;"
                        "height:50px;font-size:28px'>"
                        for row, top in (("s", 40), ("t", 140)) for i in range(4)
                    )
                    body = (
                        "<!doctype html><title>OTP Stage</title><body style='margin:0'>" + boxes +
                        "<input id='other' autocomplete='other-field' style='position:absolute;"
                        "left:40px;top:260px;width:300px;height:40px'>"
                        "<input id='steal-src' autocomplete='steal-src' style='position:absolute;"
                        "left:40px;top:330px;width:300px;height:40px'>"
                        "<script>"
                        "for (const row of ['s','t']) for (let i = 0; i < 4; i++) {"
                        "  const el = document.getElementById(row + i);"
                        "  el.addEventListener('input', () => {"
                        "    const next = document.getElementById(row + (i + 1));"
                        "    if (!next || !el.value) return;"
                        "    if (row === 's') next.focus(); else setTimeout(() => next.focus(), 0);"
                        "  });"
                        "}"
                        # The first keystroke in #steal-src makes the page move focus
                        # to #other 3 s later: well outside the follow window.
                        "document.getElementById('steal-src').addEventListener('input', () =>"
                        " setTimeout(() => document.getElementById('other').focus(), 3000), {once: true});"
                        "</script></body>"
                    )
                if self.path.startswith("/suggest?"):
                    site.suggest_queries.extend(
                        urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get("q", [])
                    )
                    body = '{"suggestions":[]}'
                encoded = body.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _H)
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
def kb_site():
    site = _KeyboardSite()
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


def _read_value(sid: str, runtime_dir: str, selector: str) -> str:
    code = (
        "import json\n"
        f"print('VAL:' + json.dumps(page.input_value({selector!r})))\n"
    )
    proc = _cli(["-s", sid, "--code-stdin"], runtime_dir, stdin=code)
    assert proc.returncode == 0, f"input_value failed:\nOUT:\n{proc.stdout}\nERR:\n{proc.stderr}"
    for line in reversed(proc.stdout.splitlines()):
        if line.startswith("VAL:"):
            return str(json.loads(line[4:]))
    raise AssertionError(f"no VAL line:\n{proc.stdout}")


def _wait_remote_value(
    sid: str, runtime_dir: str, selector: str, expected: str, *, timeout: float = 10.0,
) -> str:
    deadline = time.monotonic() + timeout
    last = ""
    while time.monotonic() < deadline:
        last = _read_value(sid, runtime_dir, selector)
        if last == expected:
            return last
        time.sleep(0.2)
    raise AssertionError(
        f"remote {selector} did not become {expected!r} within {timeout}s (last={last!r})"
    )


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
    raise AssertionError(f"no VAL line:\n{proc.stdout}")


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
    raise AssertionError(f"no BOX line:\n{proc.stdout}")


def _open_session(
    runtime_dir: str, site: _KeyboardSite, name: str,
) -> str:
    new_proc = _cli(
        ["session", "new", "--backend=cdp", "--create", f"--name={name}"],
        runtime_dir,
    )
    assert new_proc.returncode == 0, new_proc.stderr
    sid = new_proc.stdout.strip()
    nav = _cli(["-s", sid, "-e", f"page.goto({site.base_url + '/stage'!r})"], runtime_dir)
    assert nav.returncode == 0, nav.stderr
    return sid


def _wait_editables_pipeline(phone, sid: str, runtime_dir: str) -> None:
    """Wait for the first live frame + the first non-empty editables batch."""
    phone.wait_for_frames(1, timeout=25.0)
    phone.wait_for_editables(
        lambda rs: any(r.get("autocomplete") == "username" for r in rs),
        timeout=20.0,
    )


# ---- 1. Tap focuses the proxy in the same gesture; typing lands remotely ----


def test_tap_focuses_proxy_in_gesture_and_types_ascii(
    e2e_cdp_daemon, kb_site, takeover_phone,
):
    sid = _open_session(e2e_cdp_daemon, kb_site, "kb-tap")
    try:
        h = _start_handoff(sid, e2e_cdp_daemon, "Keyboard tap test")
        phone = takeover_phone(h["url"])
        try:
            _wait_editables_pipeline(phone, sid, e2e_cdp_daemon)
            # Stage handlers bubble to document before any timer/microtask can
            # focus the input; this snapshot proves focus is in the gesture,
            # not merely present by the time Playwright returns from tap().
            phone.page.evaluate("""() => {
                document.addEventListener('pointerup', () => {
                    window.__proxyFocusedInGesture = document.activeElement ===
                        document.getElementById('proxy-input');
                }, {once: true});
            }""")
            phone.tap_editable(autocomplete="username")
            assert phone.page.evaluate("() => window.__proxyFocusedInGesture") is True

            # No asynchronous wait for a timer before inspecting the proxy.
            state = phone.proxy_state()
            assert state.get("active") is True, (
                f"proxy was not focused in the tap gesture: {state!r}"
            )
            assert state.get("type") == "text"

            phone.type_text("hello-42")
            _wait_remote_value(sid, e2e_cdp_daemon, "#text-field", "hello-42")

            phone.hand_back()
            phone.wait_for_ws_closed(timeout=10.0)
        finally:
            phone.close()
        assert _cli(["handoff", "wait", h["id"], "--timeout", "5"], e2e_cdp_daemon).returncode == 0
    finally:
        _cli(["session", "end", sid], e2e_cdp_daemon)


# ---- 2. Attribute mirroring (password, one-time-code, enterkeyhint) ----


def test_proxy_mirrors_remote_attributes(
    e2e_cdp_daemon, kb_site, takeover_phone, e2e_artifacts_dir,
):
    sid = _open_session(e2e_cdp_daemon, kb_site, "kb-attrs")
    try:
        h = _start_handoff(sid, e2e_cdp_daemon, "Keyboard attribute mirroring")
        phone = takeover_phone(h["url"])
        try:
            _wait_editables_pipeline(phone, sid, e2e_cdp_daemon)

            # password field -> proxy type=password, autocomplete mirrored
            phone.tap_editable(type="password")
            state = phone.wait_for_proxy(lambda s: s.get("active") is True)
            assert state.get("type") == "password", state
            assert state.get("autocomplete") == "current-password", state
            assert state.get("ringVisible") is True, state
            # The proxy sits over the tapped field (same gesture positioning).
            rect = state.get("rect") or {}
            assert 0 < float(rect.get("width", 0)) <= 400

            shot = phone.screenshot(
                e2e_artifacts_dir / "takeover-keyboard-password-phone.png"
            )
            assert shot.is_file() and shot.stat().st_size > 1000

            phone.type_text("s3cret")
            _wait_remote_value(sid, e2e_cdp_daemon, "#pass-field", "s3cret")

            # One-time-code -> autocomplete=one-time-code + inputmode=numeric
            phone.tap_editable(autocomplete="one-time-code")
            state = phone.wait_for_proxy(lambda s: s.get("active") is True)
            assert state.get("autocomplete") == "one-time-code", state
            assert state.get("inputmode") == "numeric", state

            # enterkeyhint=go mirrored (type=search maps to a text proxy)
            phone.tap_editable(enterkeyhint="go")
            state = phone.wait_for_proxy(lambda s: s.get("active") is True)
            assert state.get("enterkeyhint") == "go", state
            assert state.get("type") == "text", state

            phone.hand_back()
            phone.wait_for_ws_closed(timeout=10.0)
        finally:
            phone.close()
        assert _cli(["handoff", "wait", h["id"], "--timeout", "5"], e2e_cdp_daemon).returncode == 0
    finally:
        _cli(["session", "end", sid], e2e_cdp_daemon)


# ---- 3. IME composition commits the final string exactly once -------------


@pytest.mark.parametrize("autofill_after", [False, True], ids=["ime", "ime-then-autofill"])
def test_ime_composition_commits_final_text_once(
    e2e_cdp_daemon, kb_site, takeover_phone, autofill_after,
):
    sid = _open_session(e2e_cdp_daemon, kb_site, "kb-ime")
    try:
        h = _start_handoff(sid, e2e_cdp_daemon, "Keyboard IME test")
        phone = takeover_phone(h["url"])
        try:
            _wait_editables_pipeline(phone, sid, e2e_cdp_daemon)
            phone.tap_editable(autocomplete="username")
            phone.wait_for_proxy(lambda s: s.get("active") is True)

            if autofill_after:
                # Mobile autofill commits can equal the preceding IME result.
                # Dispatch its replacement input on the next task, immediately
                # after the real CDP-driven composition (no timing round-trip
                # through Python, so a string/time de-dupe cannot hide here).
                phone.page.evaluate("""() => {
                    const input = document.getElementById('proxy-input');
                    input.addEventListener('compositionend', event => {
                        const text = event.data;
                        setTimeout(() => {
                            input.value = text;
                            input.dispatchEvent(new InputEvent('input', {
                                bubbles: true, inputType: 'insertReplacementText', data: text,
                            }));
                        }, 0);
                    }, {once: true});
                }""")
            phone.ime_compose(["zh", "中"], "中文")
            expected = "中文中文" if autofill_after else "中文"
            _wait_remote_value(sid, e2e_cdp_daemon, "#text-field", expected)

            # Exactly once per commit: no partial stages or duplicate echoes.
            time.sleep(0.6)
            assert _read_value(sid, e2e_cdp_daemon, "#text-field") == expected

            phone.hand_back()
            phone.wait_for_ws_closed(timeout=10.0)
        finally:
            phone.close()
        assert _cli(["handoff", "wait", h["id"], "--timeout", "5"], e2e_cdp_daemon).returncode == 0
    finally:
        _cli(["session", "end", sid], e2e_cdp_daemon)


# ---- 4. Backspace deletes, Enter submits, Tab moves remote focus ----------


def test_backspace_enter_and_tab_reach_remote(
    e2e_cdp_daemon, kb_site, takeover_phone,
):
    sid = _open_session(e2e_cdp_daemon, kb_site, "kb-keys")
    try:
        h = _start_handoff(sid, e2e_cdp_daemon, "Keyboard keys test")
        phone = takeover_phone(h["url"])
        try:
            _wait_editables_pipeline(phone, sid, e2e_cdp_daemon)
            phone.tap_editable(autocomplete="username")
            phone.wait_for_proxy(lambda s: s.get("active") is True)

            phone.type_text("abc")
            _wait_remote_value(sid, e2e_cdp_daemon, "#text-field", "abc")

            phone.press("Backspace")
            _wait_remote_value(sid, e2e_cdp_daemon, "#text-field", "ab")

            phone.press("Enter")
            deadline = time.monotonic() + 10.0
            submitted = ""
            while time.monotonic() < deadline:
                submitted = _read_text(sid, e2e_cdp_daemon, "#submitted")
                if submitted == "submitted:ab":
                    break
                time.sleep(0.2)
            assert submitted == "submitted:ab", (
                f"Enter did not submit the remote form (got {submitted!r})"
            )

            # Tab moves remote focus: typing next lands in the password field.
            phone.press("Tab")
            phone.type_text("pw-77")
            _wait_remote_value(sid, e2e_cdp_daemon, "#pass-field", "pw-77")

            phone.hand_back()
            phone.wait_for_ws_closed(timeout=10.0)
        finally:
            phone.close()
        assert _cli(["handoff", "wait", h["id"], "--timeout", "5"], e2e_cdp_daemon).returncode == 0
    finally:
        _cli(["session", "end", sid], e2e_cdp_daemon)


# ---- 5. Paste; missed tap stays plain; keyboard button summons the proxy --


def test_paste_missed_tap_and_keyboard_button(
    e2e_cdp_daemon, kb_site, takeover_phone,
):
    sid = _open_session(e2e_cdp_daemon, kb_site, "kb-paste")
    try:
        h = _start_handoff(sid, e2e_cdp_daemon, "Keyboard paste/button test")
        phone = takeover_phone(h["url"])
        try:
            _wait_editables_pipeline(phone, sid, e2e_cdp_daemon)

            # A tap that misses every field is a plain click: no proxy focus.
            phone.tap_stage_fraction(0.9, 0.5)
            time.sleep(0.5)
            assert phone.proxy_state().get("active") is False, (
                f"missed tap wrongly focused the proxy: {phone.proxy_state()!r}"
            )

            # A non-editable remote button focuses a field programmatically
            # (like a canvas editor's hidden input). There is no local hit, so
            # only the keyboard button can summon the proxy for that focus.
            phone.tap_remote(*_read_box_center(sid, e2e_cdp_daemon, "#focus-text"))
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                if _read_text(sid, e2e_cdp_daemon, "#focus-status") == "focused":
                    break
                time.sleep(0.2)
            else:
                pytest.fail("the remote button did not focus the field")
            assert phone.proxy_state().get("active") is False
            phone.keyboard_button()
            state = phone.wait_for_proxy(lambda s: s.get("active") is True)
            assert state.get("type") == "text", state
            phone.type_text("via-btn")
            _wait_remote_value(sid, e2e_cdp_daemon, "#text-field", "via-btn")

            # Paste into the proxy sends the pasted text to the remote field.
            phone.tap_editable(enterkeyhint="go")
            phone.wait_for_proxy(lambda s: s.get("active") is True)
            phone.paste("PASTED-99")
            _wait_remote_value(sid, e2e_cdp_daemon, "#go-field", "PASTED-99")

            phone.hand_back()
            phone.wait_for_ws_closed(timeout=10.0)
        finally:
            phone.close()
        assert _cli(["handoff", "wait", h["id"], "--timeout", "5"], e2e_cdp_daemon).returncode == 0
    finally:
        _cli(["session", "end", sid], e2e_cdp_daemon)


# ---- 6. Editable rects follow a remote scroll ------------------------------


def test_editables_update_after_remote_scroll(
    e2e_cdp_daemon, kb_site, takeover_phone,
):
    sid = _open_session(e2e_cdp_daemon, kb_site, "kb-scroll")
    try:
        h = _start_handoff(sid, e2e_cdp_daemon, "Keyboard scroll test")
        phone = takeover_phone(h["url"])
        try:
            _wait_editables_pipeline(phone, sid, e2e_cdp_daemon)
            assert not any(
                r.get("inputmode") == "decimal" for r in phone.editables()
            ), "lower field should start below the viewport"

            scroll_x, scroll_y = _read_box_center(sid, e2e_cdp_daemon, "#scroll-btn")
            phone.tap_remote(scroll_x, scroll_y)

            phone.wait_for_editables(
                lambda rs: any(r.get("inputmode") == "decimal" for r in rs),
                timeout=20.0,
            )
            # The previously visible top fields scrolled out of the viewport.
            assert not any(
                r.get("autocomplete") == "username" for r in phone.editables()
            ), f"stale top-field rects after scroll: {phone.editables()!r}"

            # A tap on the moved field still focuses the proxy with its attrs.
            phone.tap_editable(inputmode="decimal")
            state = phone.wait_for_proxy(lambda s: s.get("active") is True)
            assert state.get("inputmode") == "decimal", state
            phone.type_text("12")
            _wait_remote_value(sid, e2e_cdp_daemon, "#lower-field", "12")

            phone.hand_back()
            phone.wait_for_ws_closed(timeout=10.0)
        finally:
            phone.close()
        assert _cli(["handoff", "wait", h["id"], "--timeout", "5"], e2e_cdp_daemon).returncode == 0
    finally:
        _cli(["session", "end", sid], e2e_cdp_daemon)


# ---- 6b. DOM changes and navigation refresh the editable attributes --------


def test_editables_follow_dom_changes_and_navigation(
    e2e_cdp_daemon, kb_site, takeover_phone,
):
    sid = _open_session(e2e_cdp_daemon, kb_site, "kb-navigation")
    try:
        h = _start_handoff(sid, e2e_cdp_daemon, "Keyboard DOM/navigation test")
        phone = takeover_phone(h["url"])
        try:
            _wait_editables_pipeline(phone, sid, e2e_cdp_daemon)
            phone.tap_remote(*_read_box_center(sid, e2e_cdp_daemon, "#change-attrs"))
            phone.wait_for_editables(
                lambda rs: any(r.get("type") == "tel" for r in rs),
            )
            phone.tap_editable(type="tel")
            assert phone.proxy_state().get("type") == "tel"
            assert phone.proxy_state().get("inputmode") == "tel"
            phone.type_text("123")
            _wait_remote_value(sid, e2e_cdp_daemon, "#pass-field", "123")

            # The same target gets a new document: its isolated-world context
            # must be re-created, not just the viewport/metadata refreshed.
            phone.navigate(kb_site.base_url + "/next")
            phone.wait_for_editables(
                lambda rs: any(r.get("type") == "password" for r in rs),
            )
            phone.tap_editable(type="password")
            assert phone.proxy_state().get("type") == "password"
            phone.type_text("after-nav")
            _wait_remote_value(sid, e2e_cdp_daemon, "#pass-field", "after-nav")
            phone.hand_back()
            phone.wait_for_ws_closed()
            assert phone.proxy_state().get("active") is False
        finally:
            phone.close()
    finally:
        _cli(["session", "end", sid], e2e_cdp_daemon)


# ---- Review regressions: tap order, effective disabled state, stale input ---


def test_plain_tap_is_sent_before_a_following_editable_tap(
    e2e_cdp_daemon, kb_site, takeover_phone,
):
    sid = _open_session(e2e_cdp_daemon, kb_site, "kb-tap-order")
    try:
        h = _start_handoff(sid, e2e_cdp_daemon, "Keyboard tap order")
        phone = takeover_phone(h["url"])
        try:
            _wait_editables_pipeline(phone, sid, e2e_cdp_daemon)
            phone.capture_input_wire()
            points = [phone.remote_to_client(30, 65), phone.remote_to_client(130, 65)]
            # Both gestures run on one browser task: the 260 ms timer cannot
            # hide a wire reordering behind a slow Python/CDP round trip.
            phone.page.evaluate("""points => {
                const stage = document.getElementById('live-stage');
                for (const [x, y] of points) {
                    for (const type of ['pointerdown', 'pointerup']) {
                        stage.dispatchEvent(new PointerEvent(type, {
                            bubbles: true, cancelable: true, pointerId: 1,
                            pointerType: 'touch', isPrimary: true, button: 0,
                            clientX: x, clientY: y,
                        }));
                    }
                }
            }""", points)
            phone.page.wait_for_timeout(350)
            taps = [msg["x"] for msg in phone.input_wire() if msg["type"] == "tap"]
            assert taps == pytest.approx([30, 130], abs=0.1)
            _wait_remote_value(sid, e2e_cdp_daemon, "#text-field", "")
            phone.hand_back()
            phone.wait_for_ws_closed()
        finally:
            phone.close()
    finally:
        _cli(["session", "end", sid], e2e_cdp_daemon)


def test_effective_disabled_and_readonly_fields_do_not_summon_proxy(
    e2e_cdp_daemon, kb_site, takeover_phone,
):
    sid = _open_session(e2e_cdp_daemon, kb_site, "kb-disabled")
    try:
        h = _start_handoff(sid, e2e_cdp_daemon, "Keyboard disabled fields")
        phone = takeover_phone(h["url"])
        try:
            _wait_editables_pipeline(phone, sid, e2e_cdp_daemon)
            disabled = phone.editable_matching(autocomplete="disabled-test")
            readonly = phone.editable_matching(autocomplete="readonly-test")
            assert disabled["disabled"] is True
            assert readonly["readonly"] is True
            phone.tap_remote(*_read_box_center(sid, e2e_cdp_daemon, "#disabled-field"))
            assert phone.proxy_state().get("active") is False
            phone.tap_remote(*_read_box_center(sid, e2e_cdp_daemon, "#readonly-field"))
            assert phone.proxy_state().get("active") is False
            phone.hand_back()
            phone.wait_for_ws_closed()
        finally:
            phone.close()
    finally:
        _cli(["session", "end", sid], e2e_cdp_daemon)


def test_commit_from_old_tab_is_rejected_after_popup_switch(
    e2e_cdp_daemon, kb_site, takeover_phone,
):
    sid = _open_session(e2e_cdp_daemon, kb_site, "kb-stale")
    try:
        h = _start_handoff(sid, e2e_cdp_daemon, "Keyboard stale popup commit")
        phone = takeover_phone(h["url"])
        try:
            _wait_editables_pipeline(phone, sid, e2e_cdp_daemon)
            phone.capture_input_wire()
            phone.tap_editable(autocomplete="username")
            old = phone.current_tab()
            phone.tap_remote(*_read_box_center(sid, e2e_cdp_daemon, "#popup-btn"))
            phone.wait_for_tabs(lambda tabs: any("/popup" in t["url"] and t["shown"] for t in tabs))
            assert phone.current_tab()["targetId"] != old["targetId"]
            phone.send_input_message({"type": "insert", "text": "late-commit",
                "targetId": old["targetId"], "focusGen": old.get("focusGen", 0)})
            phone.page.wait_for_function("""() => document.getElementById('status-note')
                .textContent.includes('Focus moved; tap the field again')""")
            deadline = time.monotonic() + 10.0
            values = []
            while time.monotonic() < deadline:
                result = _cli(["-s", sid, "--code-stdin"], e2e_cdp_daemon, stdin=(
                    "import json\n"
                    "page.title()  # guarded read pumps Playwright's pending popup events\n"
                    "for p in context.pages:\n"
                    "    if p.url.endswith('/popup'):\n"
                    "        print('POPUP:' + json.dumps(p.input_value('#popup-field')))\n"
                ))
                assert result.returncode == 0, result.stderr
                values = [json.loads(line[6:]) for line in result.stdout.splitlines() if line.startswith("POPUP:")]
                if values:
                    break
                time.sleep(0.2)
            assert values == [""], result.stdout
            assert phone.proxy_state().get("active") is False
            assert phone.proxy_state().get("ringVisible") is False
            phone.hand_back()
            try:
                phone.wait_for_ws_closed()
            except TimeoutError as error:
                state = phone.page.evaluate("() => window.__bwTakeover.state")
                note = phone.page.locator("#status-note").inner_text()
                raise AssertionError(f"handoff not closed: state={state!r}, note={note!r}") from error
        finally:
            phone.close()
    finally:
        _cli(["session", "end", sid], e2e_cdp_daemon)


def test_focus_ring_top_uses_the_jpeg_width_scale_with_offset_top_40(
    e2e_cdp_daemon, kb_site, takeover_phone,
):
    sid = _open_session(e2e_cdp_daemon, kb_site, "kb-ring-offset")
    try:
        h = _start_handoff(sid, e2e_cdp_daemon, "Keyboard ring geometry")
        phone = takeover_phone(h["url"])
        try:
            _wait_editables_pipeline(phone, sid, e2e_cdp_daemon)
            phone.capture_input_wire()
            phone.tap_remote(500, 330)
            phone.page.wait_for_function("() => Boolean(window.__bwTestSocket)")
            phone.page.evaluate("""() => {
                const socket = window.__bwTestSocket;
                const receive = socket.onmessage;
                socket.onmessage = function(event) {
                    if (typeof event.data === 'string') {
                        const msg = JSON.parse(event.data);
                        if (msg.type === 'frame') {
                            msg.metadata.offsetTop = 40;
                            event = new MessageEvent('message', {data: JSON.stringify(msg)});
                        }
                    }
                    return receive.call(this, event);
                };
            }""")
            rect = phone.editable_matching(type="password")
            phone.tap_editable(type="password")
            phone.page.wait_for_function("() => window.__bwTakeover.lastFrameMeta.offsetTop === 40")
            geometry = phone.page.evaluate("""remote => {
                const img = document.getElementById('live-frame');
                const fit = window.bwTakeoverGeom.fittedImageRect(img.getBoundingClientRect(),
                    img.naturalWidth, img.naturalHeight);
                const width = window.__bwTakeover.lastFrameMeta.deviceWidth;
                return {expectedTop: fit.top + remote.y * fit.width / width,
                    top: document.getElementById('proxy-focus-ring').getBoundingClientRect().top};
            }""", rect)
            assert geometry["top"] == pytest.approx(geometry["expectedTop"], abs=1)
            phone.hand_back()
            phone.wait_for_ws_closed()
        finally:
            phone.close()
    finally:
        _cli(["session", "end", sid], e2e_cdp_daemon)


def test_keyboard_button_flushes_a_deferred_plain_tap_before_paste(
    e2e_cdp_daemon, kb_site, takeover_phone,
):
    sid = _open_session(e2e_cdp_daemon, kb_site, "kb-button-order")
    try:
        h = _start_handoff(sid, e2e_cdp_daemon, "Keyboard button tap order")
        phone = takeover_phone(h["url"])
        try:
            _wait_editables_pipeline(phone, sid, e2e_cdp_daemon)
            phone.capture_input_wire()
            point = phone.remote_to_client(500, 330)
            phone.page.evaluate("""([x, y]) => {
                const stage = document.getElementById('live-stage');
                for (const type of ['pointerdown', 'pointerup']) {
                    stage.dispatchEvent(new PointerEvent(type, {bubbles: true,
                        pointerId: 2, pointerType: 'touch', button: 0, clientX: x, clientY: y}));
                }
                document.getElementById('keyboard-btn').click();
                const data = new DataTransfer(); data.setData('text/plain', 'queued-paste');
                document.getElementById('proxy-input').dispatchEvent(new ClipboardEvent('paste',
                    {clipboardData: data, bubbles: true, cancelable: true}));
            }""", point)
            phone.page.wait_for_timeout(350)
            kinds = [msg["type"] for msg in phone.input_wire() if msg["type"] in ("tap", "insert")]
            assert kinds == ["tap", "insert"]
            phone.hand_back()
            phone.wait_for_ws_closed()
        finally:
            phone.close()
    finally:
        _cli(["session", "end", sid], e2e_cdp_daemon)


def test_new_rects_do_not_relabel_an_old_displayed_jpeg_after_navigation(
    e2e_cdp_daemon, kb_site, takeover_phone,
):
    sid = _open_session(e2e_cdp_daemon, kb_site, "kb-stale-jpeg")
    try:
        h = _start_handoff(sid, e2e_cdp_daemon, "Keyboard stale JPEG replay")
        phone = takeover_phone(h["url"])
        try:
            _wait_editables_pipeline(phone, sid, e2e_cdp_daemon)
            phone.capture_input_wire()
            phone.tap_remote(500, 330)
            phone.page.wait_for_function("() => Boolean(window.__bwTestSocket)")
            old_generation = phone.current_tab()["focusGen"]
            old_image = phone.page.locator("#live-frame").get_attribute("src")
            # Keep the old pixels while allowing tab/editables/header updates.
            phone.page.evaluate("""() => {
                const socket = window.__bwTestSocket, receive = socket.onmessage;
                socket.onmessage = function(event) {
                    if (typeof event.data !== 'string') return;
                    return receive.call(this, event);
                };
            }""")
            phone.navigate(kb_site.base_url + "/next")
            phone.page.wait_for_function("old => window.__bwTakeover.tab.focusGen > old && "
                "window.__bwTakeover.tab.url.endsWith('/next')", arg=old_generation)
            phone.wait_for_editables(lambda rects: any(r.get("autocomplete") == "username" for r in rects))
            assert phone.page.locator("#live-frame").get_attribute("src") == old_image
            phone.page.evaluate("""() => {
                window.__bwTestWire = [];
                document.getElementById('status-note').textContent = '';
            }""")
            phone.tap_editable(autocomplete="username")
            phone.page.wait_for_function("() => window.__bwTestWire.some(m => m.type === 'tap')")
            sent = [msg for msg in phone.input_wire() if msg["type"] == "tap"][-1]
            assert sent["focusGen"] == old_generation
            assert phone.proxy_state().get("active") is False
            phone.page.wait_for_function("() => document.getElementById('status-note').textContent"
                ".includes('Focus moved; tap the field again')")
            phone.hand_back()
            phone.wait_for_ws_closed()
        finally:
            phone.close()
    finally:
        _cli(["session", "end", sid], e2e_cdp_daemon)


def test_quick_handback_waits_for_locally_buffered_input_binding_ack(
    e2e_cdp_daemon, kb_site, takeover_phone,
):
    sid = _open_session(e2e_cdp_daemon, kb_site, "kb-quick-handback")
    try:
        h = _start_handoff(sid, e2e_cdp_daemon, "Keyboard quick handback")
        phone = takeover_phone(h["url"])
        try:
            _wait_editables_pipeline(phone, sid, e2e_cdp_daemon)
            phone.capture_input_wire()
            rect = phone.editable_matching(autocomplete="username")
            point = phone.remote_to_client(rect["x"] + rect["w"] / 2, rect["y"] + rect["h"] / 2)
            phone.page.evaluate("""([x, y]) => {
                const stage = document.getElementById('live-stage');
                for (const type of ['pointerdown', 'pointerup']) {
                    stage.dispatchEvent(new PointerEvent(type, {bubbles: true, pointerId: 9,
                        pointerType: 'touch', button: 0, clientX: x, clientY: y}));
                }
                const data = new DataTransfer(); data.setData('text/plain', 'before-handback');
                document.getElementById('proxy-input').dispatchEvent(new ClipboardEvent('paste',
                    {clipboardData: data, bubbles: true, cancelable: true}));
                document.querySelector('button[data-action="handback"]').click();
            }""", point)
            phone.wait_for_ws_closed()
            _wait_remote_value(sid, e2e_cdp_daemon, "#text-field", "before-handback")
            assert [msg["type"] for msg in phone.input_wire() if msg["type"] in ("tap", "insert", "handback")] == ["tap", "insert", "handback"]
        finally:
            phone.close()
    finally:
        _cli(["session", "end", sid], e2e_cdp_daemon)


def test_two_phone_viewers_cannot_type_with_another_viewers_binding(
    e2e_cdp_daemon, kb_site, takeover_phone,
):
    sid = _open_session(e2e_cdp_daemon, kb_site, "kb-two-phones")
    try:
        h = _start_handoff(sid, e2e_cdp_daemon, "Keyboard viewer isolation")
        first, second = takeover_phone(h["url"]), takeover_phone(h["url"])
        try:
            _wait_editables_pipeline(first, sid, e2e_cdp_daemon)
            _wait_editables_pipeline(second, sid, e2e_cdp_daemon)
            first.capture_input_wire()
            second.capture_input_wire()
            first.tap_editable(autocomplete="username")
            old = first.wait_for_proxy(lambda state: state.get("bindingId", 0) > 0)
            second.tap_editable(type="password")
            current = second.wait_for_proxy(lambda state: state.get("bindingId", 0) > 0)
            assert old["bindingId"] != current["bindingId"]
            first.send_input_message({"type": "insert", "text": "wrong-owner",
                "targetId": old["targetId"], "focusGen": old["focusGen"], "bindingId": old["bindingId"]})
            first.page.wait_for_function("() => document.getElementById('status-note').textContent"
                ".includes('Focus moved; tap the field again')")
            assert _read_value(sid, e2e_cdp_daemon, "#text-field") == ""
            assert _read_value(sid, e2e_cdp_daemon, "#pass-field") == ""
            second.type_text("right-owner")
            _wait_remote_value(sid, e2e_cdp_daemon, "#pass-field", "right-owner")
            # "wrong-owner" never landed: the first Hand back warns once (no
            # later success, even another viewer's, proves that text arrived).
            second.hand_back()
            second.page.wait_for_function("() => document.getElementById('status-note').textContent"
                ".includes(\"Some input didn't reach the page\")")
            second.hand_back()
            second.wait_for_ws_closed()
            first.wait_for_ws_closed()
        finally:
            first.close()
            second.close()
    finally:
        _cli(["session", "end", sid], e2e_cdp_daemon)


# ---- 7. Secret hygiene: typed text never reaches logs or disk -------------


def _scan_files_for_marker(root: Path, marker: bytes) -> list[str]:
    if not root.exists():
        return []
    # Search binary files too, but skip sockets/devices in the live runtime
    # directory. Exit 1 means no match; a read error must not masquerade as a
    # clean privacy check. Print paths only, never the matching text.
    proc = subprocess.run(
        ["grep", "-r", "-a", "-F", "-l", "-D", "skip", "--", marker, str(root)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode in (0, 1), f"marker scan failed: {proc.stderr}"
    return proc.stdout.splitlines()


@pytest.mark.parametrize("e2e_cdp_daemon", ["debug"], indirect=True)
def test_typed_text_never_reaches_daemon_logs_or_disk(
    e2e_cdp_daemon, kb_site, takeover_phone, e2e_artifacts_dir,
):
    sid = _open_session(e2e_cdp_daemon, kb_site, "kb-hygiene")
    runtime_dir = Path(e2e_cdp_daemon)
    marker = f"zq-marker-{uuid.uuid4().hex}"
    try:
        h = _start_handoff(sid, e2e_cdp_daemon, "Keyboard secret hygiene")
        phone = takeover_phone(h["url"])
        try:
            _wait_editables_pipeline(phone, sid, e2e_cdp_daemon)
            phone.tap_editable(enterkeyhint="go")
            phone.wait_for_proxy(lambda s: s.get("active") is True)
            # Commit one string (e.g. a mobile keyboard suggestion or SMS
            # code), not one character per command: a whole-marker search must
            # not pass merely because DEBUG logged every character separately.
            phone.page.keyboard.insert_text(marker)
            # Exercise both an explicit guarded read and browser events that
            # echo the value in a suggestion URL. CLI stdout is allowed; none
            # of the resident daemon bridges may write the value to a log.
            _wait_remote_value(sid, e2e_cdp_daemon, "#go-field", marker)
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                if marker in kb_site.suggest_queries:
                    break
                time.sleep(0.2)
            else:
                pytest.fail("the remote suggestion request did not arrive")
            time.sleep(0.4)

            # The daemon really is at root DEBUG; otherwise the generic
            # WebSocket body-log absence assertion below would be vacuous.
            log_files = [p for p in runtime_dir.glob("*.log") if p.is_file()]
            log_files.append(e2e_artifacts_dir / "daemon-cdp.log")
            log_text = "\n".join(
                p.read_text(encoding="utf-8", errors="replace")
                for p in log_files
                if p.is_file()
            )
            assert "takeover ws(" in log_text, (
                f"no takeover log lines found; log was at {log_files!r}"
            )
            assert "DEBUG" in log_text and "e2e root DEBUG enabled" in log_text
            assert "recv type=insert" in log_text, (
                "takeover logger did not emit DEBUG type-only insert lines; "
                f"checked {[str(p) for p in log_files]}"
            )

            # Typed text must not appear in any log or daemon state/runtime file.
            marker_bytes = marker.encode("utf-8")
            assert marker_bytes not in log_text.encode("utf-8"), (
                f"typed text leaked into daemon logs: {[str(p) for p in log_files]}"
            )
            hits = _scan_files_for_marker(runtime_dir, marker_bytes)
            hits += _scan_files_for_marker(_BS_HOME, marker_bytes)
            assert not hits, f"typed text was persisted to disk: {hits!r}"

            phone.hand_back()
            phone.wait_for_ws_closed(timeout=10.0)
        finally:
            phone.close()
        assert _cli(["handoff", "wait", h["id"], "--timeout", "5"], e2e_cdp_daemon).returncode == 0
    finally:
        _cli(["session", "end", sid], e2e_cdp_daemon)

    # Include shutdown writeback: the daemon still owns these runtime/state
    # directories until the fixture tears down, but its session Chrome is gone.
    post_shutdown_hits = _scan_files_for_marker(runtime_dir, marker.encode("utf-8"))
    post_shutdown_hits += _scan_files_for_marker(_BS_HOME, marker.encode("utf-8"))
    assert not post_shutdown_hits, f"typed text persisted at shutdown: {post_shutdown_hits!r}"


def test_click_that_does_not_take_focus_never_types_into_the_previous_field(
    e2e_cdp_daemon, kb_site, takeover_phone,
):
    sid = _open_session(e2e_cdp_daemon, kb_site, "kb-sticky")
    try:
        h = _start_handoff(sid, e2e_cdp_daemon, "Keyboard focus proof")
        phone = takeover_phone(h["url"])
        try:
            _wait_editables_pipeline(phone, sid, e2e_cdp_daemon)
            phone.tap_editable(autocomplete="username")
            phone.type_text("first")
            _wait_remote_value(sid, e2e_cdp_daemon, "#text-field", "first")
            # The sticky field cancels mousedown, so remote focus stays on the
            # username field even though the click itself succeeds.
            phone.tap_editable(autocomplete="sticky-test")
            phone.type_text("demo")
            phone.page.wait_for_timeout(1500)
            assert _read_value(sid, e2e_cdp_daemon, "#text-field") == "first"
            assert _read_value(sid, e2e_cdp_daemon, "#sticky-field") == ""
            note = phone.page.evaluate(
                "() => (document.getElementById('status-note') || {}).textContent || ''")
            assert "tap" in note.lower(), note
            phone.decline()
            phone.wait_for_ws_closed()
        finally:
            phone.close()
    finally:
        _cli(["session", "end", sid], e2e_cdp_daemon)


def _wait_otp_editables(phone) -> None:
    phone.wait_for_frames(1, timeout=25.0)
    phone.wait_for_editables(
        lambda rs: any(r.get("autocomplete") == "otp-s0" for r in rs), timeout=20.0)


def _otp_session(runtime_dir: str, site: _KeyboardSite, name: str) -> str:
    sid = _open_session(runtime_dir, site, name)
    nav = _cli(["-s", sid, "-e", f"page.goto({site.base_url + '/otp'!r})"], runtime_dir)
    assert nav.returncode == 0, nav.stderr
    return sid


@pytest.mark.parametrize("row", ["s", "t"])
def test_typing_follows_one_time_code_boxes_that_advance_on_their_own(
    e2e_cdp_daemon, kb_site, takeover_phone, row,
):
    sid = _otp_session(e2e_cdp_daemon, kb_site, f"kb-otp-{row}")
    try:
        h = _start_handoff(sid, e2e_cdp_daemon, "Enter the code")
        phone = takeover_phone(h["url"])
        try:
            _wait_otp_editables(phone)
            phone.tap_editable(autocomplete=f"otp-{row}0")
            for digit in "4721":
                phone.type_text(digit)
                phone.page.wait_for_timeout(250)
            for i, digit in enumerate("4721"):
                _wait_remote_value(sid, e2e_cdp_daemon, f"#{row}{i}", digit)
            phone.decline()
            phone.wait_for_ws_closed()
        finally:
            phone.close()
    finally:
        _cli(["session", "end", sid], e2e_cdp_daemon)


def test_focus_moved_by_the_page_later_revokes_the_binding(
    e2e_cdp_daemon, kb_site, takeover_phone,
):
    sid = _otp_session(e2e_cdp_daemon, kb_site, "kb-steal")
    try:
        h = _start_handoff(sid, e2e_cdp_daemon, "Focus watch")
        phone = takeover_phone(h["url"])
        try:
            _wait_otp_editables(phone)
            phone.tap_editable(autocomplete="steal-src")
            phone.type_text("9")
            _wait_remote_value(sid, e2e_cdp_daemon, "#steal-src", "9")
            phone.page.wait_for_timeout(4500)   # the page moved focus to #other meanwhile
            phone.type_text("X")
            phone.page.wait_for_function(
                "() => (document.getElementById('status-note') || {}).textContent"
                ".toLowerCase().includes('tap')", timeout=10000)
            assert _read_value(sid, e2e_cdp_daemon, "#other") == "", "typed into a field focus moved to later"
            assert _read_value(sid, e2e_cdp_daemon, "#steal-src") == "9"
            phone.decline()
            phone.wait_for_ws_closed()
        finally:
            phone.close()
    finally:
        _cli(["session", "end", sid], e2e_cdp_daemon)
