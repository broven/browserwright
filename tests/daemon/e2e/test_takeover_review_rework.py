"""Real-Chrome regressions found in the #153 review (no fake channel lifecycle).

Exercises extension watcher promotion, raw-CDP dialog ownership and stale
answers, pre-viewer dialogs, shared-attach Playwright observers, popup handback,
and real multi-touch gestures on the phone. Test sites and phone helpers are
shared with the main interactive takeover suite.
"""
from __future__ import annotations

import contextlib
import json
import time
from typing import Any
from urllib.parse import quote, urlsplit

import httpx
import pytest
from websockets.sync.client import connect

from . import test_takeover_interactive as interactive
from .conftest import TEST_CDP_PORT
from .test_takeover_interactive import (  # noqa: F401 - pytest fixtures
    _cli,
    _read_box_center,
    _start_handoff,
    _wait_remote_text,
    interactive_site,
)


def _wait_until(predicate, *, timeout=15.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.1)
    raise AssertionError("condition did not become true")


def _api(handoff):
    parsed = urlsplit(handoff["url"])
    with httpx.Client(trust_env=False, timeout=5) as client:
        return client.get(f"{parsed.scheme}://{parsed.netloc}/api/handoffs").json()


def _wait_watching(handoff):
    _wait_until(lambda: handoff["id"] in _api(handoff).get("watching_handoff_ids", []))


def _send(handoff, message):
    """A second viewer can change tabs while the first viewer sees a modal."""
    with connect(handoff["url"].replace("http://", "ws://", 1) + "/ws", proxy=None) as ws:
        ws.send(json.dumps(message))
        # Wait for the matching result/state on this connection, not just a
        # fire-and-close: the server must finish processing our action.
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            raw = ws.recv(timeout=max(0.1, deadline - time.monotonic()))
            if isinstance(raw, bytes):
                continue
            msg = json.loads(raw)
            if msg.get("type") == "error":
                return msg
            if message["type"] == "switch" and msg.get("type") == "tab" and msg.get("targetId") == message["targetId"]:
                return msg
        raise AssertionError("no action result")


@pytest.fixture(params=["cdp", "extension"])
def dialog_workspace(request, monkeypatch):
    if request.param == "extension":
        daemon = request.getfixturevalue("e2e_daemon")
        request.getfixturevalue("ext_ready")
        monkeypatch.setattr(interactive, "_BS_HOME", interactive._BS_HOME.parent / "extension")
        return daemon.runtime_dir, ["--backend=extension"]
    return request.getfixturevalue("e2e_cdp_daemon"), ["--backend=cdp", "--create"]


def test_dialog_before_first_viewer_and_watcher_switches(
    dialog_workspace, interactive_site, takeover_phone,
):
    """F2/F3/F4: keep the original Page-enabled channel throughout a handoff.

    The page raises a prompt after handoff starts but BEFORE a viewer exists;
    the phone must see and answer it, including after switching away/back.
    On extension, the promoted watcher must keep streaming after the switch.
    """
    runtime, flags = dialog_workspace
    created = _cli(["session", "new", *flags, "--name=review-watcher"], runtime)
    assert created.returncode == 0, created.stderr
    sid = created.stdout.strip()
    try:
        setup = _cli(["-s", sid, "--code-stdin"], runtime, stdin=(
            f"page.goto({interactive_site.base_url + '/waiting-dialog'!r}, wait_until='domcontentloaded')\n"
            "state['other'] = context.new_page()\n"
            f"state['other'].goto({interactive_site.base_url + '/other-tab'!r}, wait_until='domcontentloaded')\n"
        ))
        assert setup.returncode == 0, setup.stderr
        h = _start_handoff(sid, runtime, "Dialog before the first viewer")
        _wait_watching(h)
        assert _api(h)["active_screencasts"] == 0
        interactive_site.signals["/waiting-dialog"] = {
            "id": "first", "kind": "prompt", "message": "Before viewer",
        }
        # The page polls this HTTP signal itself; no agent mutation/read pumps
        # events before the first viewer attaches.
        time.sleep(1.3)
        phone = takeover_phone(h["url"])
        try:
            first = phone.wait_for_dialog()
            assert first["message"] == "Before viewer"
            assert first["dialogId"]
            origin = first["targetId"]
            tabs = phone.wait_for_tabs(lambda rows: len(rows) == 2)
            other = next(t["targetId"] for t in tabs if t["targetId"] != origin)

            _send(h, {"type": "switch", "targetId": other})
            _wait_until(lambda: phone.current_tab().get("targetId") == other)
            phone.wait_for_dialog_closed()
            count = phone.frame_count()
            phone.wait_for_frames(count + 2)
            # Click the other tab, proving both ongoing frames and input after
            # promoting a watcher (not only the initial compositor frame).
            phone.tap_remote(160, 95)
            read = _cli(["-s", sid, "-e", "print(state['other'].inner_text('#status'))"], runtime)
            _wait_until(lambda: "clicked:1" in _cli(
                ["-s", sid, "-e", "print(state['other'].inner_text('#status'))"], runtime,
            ).stdout)
            assert read.returncode == 0, read.stderr

            # An answer is bound to the record the viewer saw, not to whichever
            # tab happens to be showing when the answer arrives (F4).
            rejected = _send(h, {
                "type": "dialog-answer", "targetId": other,
                "dialogId": first["dialogId"], "accept": True,
            })
            assert rejected["code"] == "stale_dialog"

            _send(h, {"type": "switch", "targetId": origin})
            again = phone.wait_for_dialog()
            assert again["dialogId"] == first["dialogId"]
            assert again["targetId"] == origin
            phone.answer_dialog(accept=True, prompt_text="ANSWER-ON-OWNER")
            phone.wait_for_dialog_closed()
            _wait_remote_text(sid, runtime, "#dialog-result", "prompt:ANSWER-ON-OWNER")
            count = phone.frame_count()
            phone.wait_for_frames(count + 2)
            phone.hand_back()
            phone.wait_for_ws_closed()
        finally:
            phone.close()
        result = _cli(["handoff", "wait", h["id"], "--timeout", "5"], runtime)
        assert result.returncode == 0, result.stderr
    finally:
        _cli(["session", "end", sid], runtime)


def test_popup_handback_reports_shown_target(e2e_cdp_daemon, interactive_site, takeover_phone):
    created = _cli(
        ["session", "new", "--backend=cdp", "--create", "--name=popup-final"], e2e_cdp_daemon,
    )
    assert created.returncode == 0, created.stderr
    sid = created.stdout.strip()
    try:
        nav = _cli(["-s", sid, "-e", f"page.goto({interactive_site.base_url + '/stage'!r})"], e2e_cdp_daemon)
        assert nav.returncode == 0, nav.stderr
        h = _start_handoff(sid, e2e_cdp_daemon, "Follow popup and hand back")
        phone = takeover_phone(h["url"])
        try:
            phone.wait_for_frames(2)
            phone.tap_remote(440, 95)
            phone.wait_for_tabs(lambda rows: any(t.get("shown") and "/popup" in t["url"] for t in rows))
            _wait_until(lambda: "/popup" in phone.current_tab().get("url", ""))
            phone.hand_back()
            phone.wait_for_ws_closed()
        finally:
            phone.close()
        result = _cli(["handoff", "wait", h["id"], "--timeout", "5"], e2e_cdp_daemon)
        assert result.returncode == 0, result.stderr
        assert "/popup" in result.stdout, result.stdout
    finally:
        _cli(["session", "end", sid], e2e_cdp_daemon)


def test_phone_real_pinch_drag_then_tap(e2e_cdp_daemon, interactive_site, takeover_phone):
    created = _cli(
        ["session", "new", "--backend=cdp", "--create", "--name=real-pinch"], e2e_cdp_daemon,
    )
    assert created.returncode == 0, created.stderr
    sid = created.stdout.strip()
    try:
        nav = _cli(["-s", sid, "-e", f"page.goto({interactive_site.base_url + '/stage'!r})"], e2e_cdp_daemon)
        assert nav.returncode == 0, nav.stderr
        xy = _read_box_center(sid, e2e_cdp_daemon, "#click-btn")
        h = _start_handoff(sid, e2e_cdp_daemon, "Real two-finger pinch")
        phone = takeover_phone(h["url"])
        try:
            phone.wait_for_frames(2)
            pinched = phone.pinch(2.5)
            assert pinched["scale"] > 2.0, pinched
            dragged = phone.drag(120, 70)
            assert dragged["tx"] != pinched["tx"] or dragged["ty"] != pinched["ty"]
            phone.tap_remote(*xy)
            _wait_remote_text(sid, e2e_cdp_daemon, "#status", "clicked:1")
            phone.hand_back()
            phone.wait_for_ws_closed()
        finally:
            phone.close()
    finally:
        _cli(["session", "end", sid], e2e_cdp_daemon)


class _RawPage:
    """One test-owned raw CDP channel. No Playwright auto-dismiss behavior."""
    def __init__(self, browser_ws, target_id):
        self.ws = connect(browser_ws, proxy=None, max_size=16 * 1024 * 1024)
        self.next_id = 0
        self.events: list[dict[str, Any]] = []
        self.session_id = None
        attached = self.call("Target.attachToTarget", {"targetId": target_id, "flatten": True})
        self.session_id = attached["sessionId"]

    def call(self, method, params=None):
        self.next_id += 1
        cid = self.next_id
        msg = {"id": cid, "method": method, "params": params or {}}
        if self.session_id:
            msg["sessionId"] = self.session_id
        self.ws.send(json.dumps(msg))
        deadline = time.monotonic() + 5
        while True:
            response = json.loads(self.ws.recv(timeout=max(0.1, deadline - time.monotonic())))
            if response.get("id") == cid:
                assert "error" not in response, response
                return response.get("result", {})
            self.events.append(response)

    def wait_event(self, method):
        deadline = time.monotonic() + 10
        while True:
            for index, item in enumerate(self.events):
                if item.get("method") == method:
                    return self.events.pop(index)
            item = json.loads(self.ws.recv(timeout=max(0.1, deadline - time.monotonic())))
            self.events.append(item)

    def close(self):
        # Direct Target.detach avoids Playwright's renderer-dependent
        # Runtime.runIfWaitingForDebugger prelude when a dialog is open.
        sid = self.session_id
        self.session_id = None
        with contextlib.suppress(Exception):
            self.call("Target.detachFromTarget", {"sessionId": sid})
        self.ws.close()


def test_shared_attach_dialogs_respect_session_and_user_ownership(
    e2e_cdp_daemon, e2e_chrome_cdp, interactive_site, takeover_phone,
):
    """F1: idle B must not dismiss A's prompt or a user tab's confirm;
    B's own unhandled alert still follows Playwright's ordinary default.
    """
    runtime = e2e_cdp_daemon
    sessions = []
    user_id = None
    raw_user = None
    raw_b = None
    try:
        for label in ("A", "B"):
            proc = _cli([
                "session", "new", "--backend=cdp", f"--attach={TEST_CDP_PORT}",
                f"--name=shared-dialog-{label}",
            ], runtime)
            assert proc.returncode == 0, proc.stderr
            sessions.append(proc.stdout.strip())
        a, b = sessions
        for sid, path in ((a, "/agent-a"), (b, "/agent-b")):
            nav = _cli(["-s", sid, "-e", f"page.goto({interactive_site.base_url + path!r})"], runtime)
            assert nav.returncode == 0, nav.stderr

        h = _start_handoff(a, runtime, "A prompt with B idle")
        phone = takeover_phone(h["url"])
        try:
            phone.wait_for_frames(2)
            interactive_site.signals["/agent-a"] = {
                "id": "a-prompt", "kind": "prompt", "message": "Session A only",
            }
            dialog = phone.wait_for_dialog()
            assert dialog["message"] == "Session A only"
            read = _cli(["-s", a, "-e", "print(page.title())"], runtime)
            assert read.returncode == 0, read.stderr
            phone.answer_dialog(accept=True, prompt_text="FROM-A-PHONE")
            phone.wait_for_dialog_closed()
            _wait_remote_text(a, runtime, "#dialog-result", "prompt:FROM-A-PHONE")
            phone.hand_back()
            phone.wait_for_ws_closed()
        finally:
            phone.close()

        # Observe B's own dialog through CDP, proving it really opened before
        # B's next read (no timing assumption about the site's polling phase).
        with httpx.Client(trust_env=False, timeout=5) as client:
            targets = client.get(f"http://127.0.0.1:{TEST_CDP_PORT}/json/list").json()
        b_target = next(t["id"] for t in targets if t.get("url") == interactive_site.base_url + "/agent-b")
        raw_b = _RawPage(e2e_chrome_cdp.ws_url, b_target)
        raw_b.call("Page.enable")
        interactive_site.signals["/agent-b"] = {
            "id": "b-alert", "kind": "alert", "message": "B own default",
        }
        b_opened = raw_b.wait_event("Page.javascriptDialogOpening")
        assert b_opened["params"]["message"] == "B own default"
        # B remained idle until this read: the event pump must dismiss B's own
        # alert so its DOM read completes (without 90s fail-stop fallback).
        read_b = _cli(["-s", b, "--timeout", "12", "-e", "print(page.inner_text('#dialog-result'))"], runtime)
        assert read_b.returncode == 0, f"{read_b.stdout}\n{read_b.stderr}"
        assert "alert:ok" in read_b.stdout, read_b.stdout

        # A third, explicitly unowned tab is created directly on the shared
        # browser (not through a session). Both executors stay connected.
        with httpx.Client(trust_env=False, timeout=5) as client:
            row = client.put(
                f"http://127.0.0.1:{TEST_CDP_PORT}/json/new?"
                + quote(interactive_site.base_url + "/user-confirm", safe="")
            ).json()
        user_id = row["id"]
        raw_user = _RawPage(e2e_chrome_cdp.ws_url, user_id)
        raw_user.call("Page.enable")
        interactive_site.signals["/user-confirm"] = {
            "id": "user-confirm", "kind": "confirm", "message": "User choice",
        }
        opened = raw_user.wait_event("Page.javascriptDialogOpening")
        assert opened["params"]["message"] == "User choice"
        # Force both Python clients to pump their queued events. Neither owns
        # this tab, so neither may answer its confirm.
        for sid in sessions:
            proc = _cli(["-s", sid, "-e", "print(page.url)"], runtime)
            assert proc.returncode == 0, proc.stderr
        time.sleep(0.3)
        raw_user.call("Page.handleJavaScriptDialog", {"accept": True})
        value = raw_user.call("Runtime.evaluate", {
            "expression": "document.getElementById('dialog-result').textContent",
            "returnByValue": True,
        })
        assert value["result"]["value"] == "confirm:true", value
    finally:
        if raw_b is not None:
            raw_b.close()
        if raw_user is not None:
            raw_user.close()
        if user_id is not None:
            with httpx.Client(trust_env=False, timeout=5) as client:
                client.get(f"http://127.0.0.1:{TEST_CDP_PORT}/json/close/{user_id}")
        for sid in sessions:
            _cli(["session", "end", sid], runtime)
