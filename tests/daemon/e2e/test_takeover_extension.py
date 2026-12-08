"""#156: real extension relay + Seam-B phone, never the daily Chrome.

The first test measures E4 on the harness's headful Chrome for Testing. Window
state is controlled only through its extension service worker's test CDP socket;
no production extension hook or blocked browser method is needed.
"""
from __future__ import annotations

import json
import os
import sys
import platform
import time

import pytest

from . import test_takeover_interactive as interactive
from . import test_takeover_keyboard as keyboard
from .test_takeover_keyboard import kb_site  # noqa: F401 - shared pytest fixture
from .test_takeover_review_rework import _send, _wait_until
from .test_human_input_no_focus import _Worker
from .test_l2_multisession import _extension_id_from_path
from .test_takeover_interactive import (  # noqa: F401 - shared pytest fixture
    _cli,
    _start_handoff,
    interactive_site,
)


@pytest.fixture
def extension_workspace(e2e_daemon, ext_ready, monkeypatch):
    monkeypatch.setattr(interactive, "_BS_HOME", interactive._BS_HOME.parent / "extension")
    monkeypatch.setattr(keyboard, "_BS_HOME", keyboard._BS_HOME.parent / "extension")
    return e2e_daemon.runtime_dir


def _new_session(runtime, url, name):
    created = _cli(["session", "new", "--backend=extension", f"--name={name}"], runtime)
    assert created.returncode == 0, created.stderr
    sid = created.stdout.strip()
    nav = _cli(["-s", sid, "-e", f"page.goto({url!r}, wait_until='load')"], runtime)
    assert nav.returncode == 0, nav.stderr
    return sid


def _environment():
    return {"platform": platform.platform(), "display": os.environ.get("DISPLAY"),
            "wayland_display": os.environ.get("WAYLAND_DISPLAY"),
            "headless": os.environ.get("BW_E2E_HEADLESS") == "1"}


def _visibility(worker, tab_id):
    return worker.eval(
        f"chrome.debugger.sendCommand({{tabId:{tab_id}}}, 'Runtime.evaluate', "
        "{expression:'document.visibilityState', returnByValue:true}).then(r => r.result.value)")


def _measure(phone, seconds=7):
    before = phone.frame_count()
    started = time.monotonic()
    phone.page.wait_for_timeout(seconds * 1000)
    return {"seconds": round(time.monotonic() - started, 2),
            "frames": phone.frame_count() - before,
            "hint_visible": phone.page.locator("#no-frames-hint").is_visible()}


def _window_manager_running() -> bool | None:
    """True/False when it can be told (EWMH root property), None when xprop is missing."""
    import shutil
    import subprocess
    if not os.environ.get("DISPLAY") or shutil.which("xprop") is None:
        return None
    out = subprocess.run(["xprop", "-root", "_NET_SUPPORTING_WM_CHECK"],
                         capture_output=True, text=True, timeout=5)
    return out.returncode == 0 and "window id" in out.stdout


@pytest.mark.skipif(os.environ.get("BW_E2E_HEADLESS") == "1", reason="E4 window measurements require headful Chrome")
@pytest.mark.skipif(sys.platform.startswith("linux") and _window_manager_running() is False,
                    reason="E4 needs a window manager to minimise/cover windows (none on this display)")
def test_01_e4_minimized_and_unfocused_frames(
    extension_workspace, e2e_chrome, patched_ext_dir, interactive_site,
    takeover_phone, e2e_artifacts_dir,
):
    runtime = extension_workspace
    sid = _new_session(runtime, interactive_site.base_url + "/stage", "extension-e4")
    worker = _Worker(e2e_chrome, _extension_id_from_path(patched_ext_dir))
    record = {"environment": _environment(), "control": "test CDP -> extension service worker",
              "mac_lock_sleep": "not reproducible on Linux; not measured"}
    phone = None
    window_id = None
    other_window = None
    try:
        h = _start_handoff(sid, runtime, "E4 extension frame probe")
        phone = takeover_phone(h["url"])
        phone.wait_for_frames(3)
        record["foreground"] = _measure(phone, 2)
        tab_id = int(phone.current_tab()["targetId"].removeprefix("ext-tab-"))
        window_id = worker.eval(f"chrome.tabs.get({tab_id}).then(t => t.windowId)")
        worker.eval(f"chrome.windows.update({window_id}, {{state:'minimized'}})")
        # Chrome's update promise can resolve before X11's WM applies the state.
        _wait_until(lambda: worker.eval(
            f"chrome.windows.get({window_id}).then(w => w.state)") == "minimized")
        record["minimized_state"] = worker.eval(f"chrome.windows.get({window_id})")
        assert record["minimized_state"]["state"] == "minimized", record
        record["minimized_visibility"] = _visibility(worker, tab_id)
        record["minimized"] = _measure(phone)
        record["minimized_end_state"] = worker.eval(f"chrome.windows.get({window_id})")
        # If frames stop, the UI must explain it instead of showing black.
        if record["minimized"]["frames"] == 0:
            hint = phone.page.locator("#no-frames-hint")
            assert hint.is_visible(), record
            assert "unlock the Mac / bring Chrome to the front" in hint.inner_text()
        # A real hidden transition may trigger the accepted bringToFront recovery.
        worker.eval(f"chrome.windows.update({window_id}, {{state:'normal', focused:true}})")
        phone.wait_for_frames(phone.frame_count() + 3)
        other_window = worker.eval(
            f"chrome.windows.create({{url:{interactive_site.base_url + '/sibling'!r}, "
            "focused:true}).then(w => w.id)")
        _wait_until(lambda: worker.eval(f"chrome.windows.get({other_window}).then(w => w.focused)")
                    and not worker.eval(f"chrome.windows.get({window_id}).then(w => w.focused)"))
        record["unfocused_state"] = worker.eval(f"chrome.windows.get({window_id})")
        record["covering_window"] = worker.eval(f"chrome.windows.get({other_window})")
        assert not record["unfocused_state"]["focused"], record
        assert record["covering_window"]["focused"], record
        record["unfocused_visibility"] = _visibility(worker, tab_id)
        record["unfocused"] = _measure(phone)
        worker.eval(f"chrome.windows.update({window_id}, {{focused:true}})")
        phone.wait_for_frames(phone.frame_count() + 3)
        phone.hand_back()
        phone.wait_for_ws_closed()
        result = _cli(["handoff", "wait", h["id"], "--timeout", "5"], runtime)
        assert result.returncode == 0, result.stderr
    finally:
        print("E4_MEASUREMENT=" + json.dumps(record, sort_keys=True))
        (e2e_artifacts_dir / "extension-e4.json").write_text(json.dumps(record, indent=2) + "\n")
        if window_id is not None:
            worker.eval(f"chrome.windows.update({window_id}, {{state:'normal', focused:true}})")
        if other_window is not None:
            worker.eval(f"chrome.windows.remove({other_window})")
        worker.close()
        if phone is not None:
            phone.close()
        _cli(["session", "end", sid], runtime)


@pytest.mark.skipif(os.environ.get("BW_E2E_HEADLESS") == "1", reason="Visibility measurements require headful Chrome")
def test_background_visibility_measurement_and_hidden_notice_ui(
    extension_workspace, e2e_chrome, patched_ext_dir, interactive_site, takeover_phone,
    e2e_artifacts_dir,
):
    runtime = extension_workspace
    sid = _new_session(runtime, interactive_site.base_url + "/stage", "extension-hidden")
    worker = _Worker(e2e_chrome, _extension_id_from_path(patched_ext_dir))
    user_tab = None
    phone = None
    try:
        h = _start_handoff(sid, runtime, "Hidden tab visibility recovery")
        phone = takeover_phone("about:blank")
        phone.page.add_init_script("""(() => {
            const Original = WebSocket;
            window.WebSocket = class extends Original {
                constructor(...args) { super(...args); window.__testSocket = this; }
            };
        })()""")
        phone.open(h["url"])
        phone.wait_for_frames(3)
        phone.page.evaluate("""() => {
            window.__hiddenNotices = [];
            // Registered after the production onmessage handler: observe its
            // immediate UI result in this same event, before another JPEG.
            window.__testSocket.addEventListener('message', event => {
                if (typeof event.data !== 'string') return;
                const msg = JSON.parse(event.data);
                if (msg.type === 'stream' && msg.reason === 'hidden')
                    __hiddenNotices.push({active:msg.active,
                        hintVisible:!document.getElementById('no-frames-hint').hidden});
            });
        }""")
        tab_id = int(phone.current_tab()["targetId"].removeprefix("ext-tab-"))
        window_id = worker.eval(f"chrome.tabs.get({tab_id}).then(t => t.windowId)")
        # Probe a background tab too: Xvfb's captured document may report
        # visible even when Chrome confirms that the session tab is inactive.
        user_tab = worker.eval(
            f"chrome.tabs.create({{windowId:{window_id}, active:true, "
            f"url:{interactive_site.base_url + '/sibling'!r}}}).then(t => t.id)")
        phone.page.wait_for_timeout(500)
        measured = _visibility(worker, tab_id)
        phone.page.wait_for_timeout(3500)
        notices = phone.page.evaluate("() => __hiddenNotices")
        state = worker.eval(f"chrome.tabs.get({tab_id}).then(t => ({{active:t.active}}))")
        (e2e_artifacts_dir / "extension-visibility-probe.json").write_text(json.dumps({
            "environment": _environment(),
            "background_tab_visibility": measured, "session_tab_state": state,
            "hidden_notices": notices,
        }, indent=2) + "\n")
        if measured == "hidden" or notices:
            assert notices and notices[0] == {"active": False, "hintVisible": True}
            _wait_until(lambda: _visibility(worker, tab_id) == "visible")
        else:
            assert measured == "visible" and not state["active"], (measured, state)
            # This platform never reported hidden. The daemon side is proved by
            # the fake-channel unit test; replay its hidden wire notice here to
            # prove the real phone handler's immediate hint (explicitly synthetic,
            # not a claim about natural Mac lock/sleep or Xvfb visibility).
            visible_now = phone.page.evaluate("""() => {
                __testSocket.dispatchEvent(new MessageEvent('message', {data:
                    JSON.stringify({type:'stream', active:false, reason:'hidden'})}));
                return !document.getElementById('no-frames-hint').hidden;
            }""")
            assert visible_now is True
        assert "unlock the Mac / bring Chrome to the front" in phone.page.locator(
            "#no-frames-hint").inner_text()
        phone.wait_for_frames(phone.frame_count() + 3)
        assert not phone.page.locator("#no-frames-hint").is_visible()
        (e2e_artifacts_dir / "extension-visibility.json").write_text(json.dumps({
            "environment": _environment(),
            "background_tab_visibility": measured, "hidden_notices": notices,
            "ui_notice_source": "real" if notices else "synthetic",
            "recovered_visibility": _visibility(worker, tab_id),
        }, indent=2) + "\n")
        phone.hand_back()
        phone.wait_for_ws_closed()
    finally:
        if user_tab is not None:
            worker.eval(f"chrome.tabs.remove({user_tab})")
        worker.close()
        if phone is not None:
            phone.close()
        _cli(["session", "end", sid], runtime)


def test_extension_live_tap_ascii_ime_switch_and_handback(
    extension_workspace, interactive_site, kb_site, takeover_phone, e2e_artifacts_dir,
):
    runtime = extension_workspace
    sid = _new_session(runtime, interactive_site.base_url + "/stage", "extension-takeover")
    try:
        added = _cli(["-s", sid, "--code-stdin"], runtime, stdin=(
            "state['form'] = context.new_page()\n"
            f"state['form'].goto({kb_site.base_url + '/stage'!r}, wait_until='load')\n"
        ))
        assert added.returncode == 0, added.stderr
        h = _start_handoff(sid, runtime, "Tap, type, and hand back on extension")
        phone = takeover_phone(h["url"])
        try:
            phone.wait_for_frames(3)
            tabs = phone.wait_for_tabs(lambda rows: len(rows) == 2)
            stage = next(t["targetId"] for t in tabs if t["url"].startswith(interactive_site.base_url))
            form = next(t["targetId"] for t in tabs if t["url"].startswith(kb_site.base_url))
            phone.switch_tab(stage)
            _wait_until(lambda: phone.current_tab().get("targetId") == stage)
            phone.wait_for_frames(phone.frame_count() + 2)
            before = phone.screenshot_frame_color()
            phone.tap_remote(160, 95)
            interactive._wait_remote_text(sid, runtime, "#status", "clicked:1")

            # Observe a genuinely changed live image, not merely frame counters.
            phone.navigate(interactive_site.base_url + "/page2")
            after = phone.wait_for_frame_color(lambda rgb: rgb[2] > before[2] + 40)
            assert after != before
            phone.wait_for_tabs(lambda rows: any("/page2" in t["url"] for t in rows))

            phone.switch_tab(form)
            _wait_until(lambda: phone.current_tab().get("targetId") == form)
            phone.wait_for_frames(phone.frame_count() + 2)
            phone.tap_editable(autocomplete="username")
            binding = phone.wait_for_proxy(lambda s: s.get("bindingId", 0) > 0)
            assert binding["active"] and binding["targetId"] == form, binding
            phone.type_text("extension-42")
            # Read through the guarded executor; input is exclusively the phone's
            # accepted-tap binding protocol, never agent fill/evaluate.
            read_form = "print('VAL:' + json.dumps(state['form'].input_value('#text-field')))"

            def value():
                proc = _cli(["-s", sid, "--code-stdin"], runtime,
                            stdin="import json\n" + read_form)
                assert proc.returncode == 0, proc.stderr
                return next(json.loads(line[4:]) for line in proc.stdout.splitlines()
                            if line.startswith("VAL:"))

            _wait_until(lambda: value() == "extension-42")
            phone.ime_compose(["zh", "中"], "中文")
            _wait_until(lambda: value() == "extension-42中文")
            phone.page.wait_for_timeout(600)
            assert value() == "extension-42中文", "IME must commit exactly once"
            shot = phone.screenshot(e2e_artifacts_dir / "takeover-extension-phone.png")
            assert shot.stat().st_size > 1000
            phone.hand_back()
            phone.wait_for_ws_closed()
        finally:
            phone.close()
        result = _cli(["handoff", "wait", h["id"], "--timeout", "5"], runtime)
        assert result.returncode == 0, result.stderr
        assert kb_site.base_url + "/stage" in result.stdout, result.stdout
        assert "Keyboard Stage" in result.stdout, result.stdout
    finally:
        _cli(["session", "end", sid], runtime)


def test_extension_other_group_never_shown_switched_or_receives_input(
    extension_workspace, e2e_chrome, patched_ext_dir, kb_site, takeover_phone,
    e2e_artifacts_dir,
):
    runtime = extension_workspace
    sid = _new_session(runtime, kb_site.base_url + "/stage", "extension-owner")
    other = _new_session(runtime, kb_site.base_url + "/outside", "extension-outsider")
    worker = _Worker(e2e_chrome, _extension_id_from_path(patched_ext_dir))
    try:
        outsider_tab = worker.eval(
            f"chrome.tabs.query({{}}).then(ts => ts.find(t => t.url === "
            f"{kb_site.base_url + '/outside'!r}).id)")
        outsider_target = f"ext-tab-{outsider_tab}"
        h = _start_handoff(sid, runtime, "Only my session's group")
        phone = takeover_phone(h["url"])
        try:
            phone.wait_for_frames(2)
            rows = phone.wait_for_tabs(lambda ts: len(ts) == 1)
            shown = phone.current_tab()["targetId"]
            assert {t["targetId"] for t in rows} == {shown}
            assert outsider_target not in {t["targetId"] for t in rows}
            # Instrument only this test browser's SW. No packet bodies retained.
            worker.eval(f"""(() => {{
                globalThis.__bw156Calls = [];
                globalThis.__bw156Original = chrome.debugger.sendCommand;
                chrome.debugger.sendCommand = function(source, method, ...args) {{
                    if (source.tabId === {outsider_tab} &&
                        (method.startsWith('Input.') || ['Page.bringToFront',
                         'Page.startScreencast', 'Page.navigate'].includes(method)))
                        __bw156Calls.push(method);
                    return __bw156Original.call(this, source, method, ...args);
                }};
                return true;
            }})()""")
            # Positive control for the observer itself: one harmless mouse move
            # on this harness outsider, before the isolation assertions. Avoid
            # coupling instrumentation to the executor's humanized click path.
            worker.eval(f"chrome.debugger.sendCommand({{tabId:{outsider_tab}}}, "
                        "'Input.dispatchMouseEvent', {type:'mouseMoved', x:200, y:60})")
            assert worker.eval("globalThis.__bw156Calls") == ["Input.dispatchMouseEvent"]
            worker.eval("globalThis.__bw156Calls = []")
            rejected = _send(h, {"type": "switch", "targetId": outsider_target})
            assert rejected["code"] == "invalid_target", rejected
            assert phone.current_tab()["targetId"] == shown
            assert outsider_target not in {t["targetId"] for t in phone.tabs()}
            phone.tap_editable(autocomplete="username")
            binding = phone.wait_for_proxy(lambda s: s.get("bindingId", 0) > 0)
            # Forged outsider input through the real phone websocket entrypoint.
            # Both target routing and owner/binding validation remain in force.
            for msg in (
                {"type": "tap", "x": 200, "y": 60, "editable": True},
                {"type": "insert", "text": "must-not-land", "bindingId": binding["bindingId"]},
            ):
                msg.update(targetId=outsider_target, focusGen=binding["focusGen"])
                response = _send(h, msg)
                assert response["code"] == "focus_moved", response
            assert keyboard._read_value(other, runtime, "#text-field") == ""
            assert worker.eval("globalThis.__bw156Calls") == []
            (e2e_artifacts_dir / "extension-isolation.json").write_text(json.dumps({
                "shown": shown, "outside": outsider_target, "switch_code": rejected["code"],
                "outside_dispatches": worker.eval("globalThis.__bw156Calls"),
            }, indent=2) + "\n")
            phone.decline()
            phone.wait_for_ws_closed()
        finally:
            phone.close()
        result = _cli(["handoff", "wait", h["id"], "--timeout", "5"], runtime)
        assert result.returncode == 4, (result.stdout, result.stderr)
    finally:
        worker.eval("""(() => {
            if (globalThis.__bw156Original)
                chrome.debugger.sendCommand = __bw156Original;
            delete globalThis.__bw156Original;
            delete globalThis.__bw156Calls;
        })()""")
        worker.close()
        _cli(["session", "end", sid], runtime)
        _cli(["session", "end", other], runtime)
