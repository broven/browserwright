"""Unit tests for #153 (slice 3): interactive takeover page —
coordinate mapping, URL normalization/rejection, tab list & popup following,
tap/navigate/switch/dialog WS actions, central pending gate, no-payload logging,
and executor dialog auto-dismiss guard.
"""
from __future__ import annotations

import asyncio
import json
import logging
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import websockets

from browserwright.daemon.server import takeover as takeover_module

_GEOM_JS = (
    Path(takeover_module.__file__).resolve().parent.parent
    / "takeover_static"
    / "takeover_geom.js"
)


def _run_geom(expr: str, payload: dict[str, Any]) -> Any:
    program = (
        f"const geom = require({json.dumps(str(_GEOM_JS))});\n"
        "const input = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));\n"
        f"const out = ({expr})(geom, input);\n"
        "process.stdout.write(JSON.stringify(out));\n"
    )
    proc = subprocess.run(
        ["node", "-e", program],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, f"node failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}"
    return json.loads(proc.stdout)


# ---- 1. Coordinate mapping & zoom/pan geometry (JS pure functions) ---------


def test_geom_map_client_point_unzoomed_and_zoomed():
    # Unzoomed 320x180 displayed frame of 1280x720 remote viewport
    pt = _run_geom(
        "(g, i) => g.mapClientPointToRemote(i.x, i.y, i.rect, i.meta, i.nw, i.nh)",
        {
            "x": 180,
            "y": 140,
            "rect": {"left": 20, "top": 50, "width": 320, "height": 180},
            "meta": {"deviceWidth": 1280, "deviceHeight": 720, "offsetTop": 0},
            "nw": 1280,
            "nh": 720,
        },
    )
    assert pt == {"x": 640, "y": 360}

    # Zoomed 2.5x and panned: imgRect is now 800x450 shifted to (-150, -80).
    # Remote center (640, 360) now sits at client (-150 + 400, -80 + 225) = (250, 145).
    pt_zoomed = _run_geom(
        "(g, i) => g.mapClientPointToRemote(i.x, i.y, i.rect, i.meta, i.nw, i.nh)",
        {
            "x": 250,
            "y": 145,
            "rect": {"left": -150, "top": -80, "width": 800, "height": 450},
            "meta": {"deviceWidth": 1280, "deviceHeight": 720, "offsetTop": 0},
            "nw": 1280,
            "nh": 720,
        },
    )
    assert pt_zoomed == {"x": 640, "y": 360}


def test_geom_map_client_point_offset_top_is_not_a_remote_offset():
    # The JPEG's first row is viewport y=0. `offsetTop` is DevTools' *display*
    # offset (where the image is drawn in its canvas), so it must not shift the
    # remote y: the same image fraction maps to the same remote point for any
    # offsetTop (reference: devtools-frontend InputModel.emitMouseEvent).
    expr = "(g, i) => g.mapClientPointToRemote(i.x, i.y, i.rect, i.meta, i.nw, i.nh)"
    base = {
        "rect": {"left": 0, "top": 0, "width": 400, "height": 360},
        "nw": 800,
        "nh": 720,
    }
    for offset_top, y_px in ((0, 180), (40, 180), (137, 180)):
        pt = _run_geom(
            expr,
            {
                **base,
                "x": 100,
                "y": y_px,
                "meta": {
                    "deviceWidth": 800,
                    "deviceHeight": 720,
                    "offsetTop": offset_top,
                },
            },
        )
        assert pt == {"x": 200, "y": 360}

    # Top row -> y=0; bottom row -> y=deviceHeight (independent of offsetTop).
    top = _run_geom(
        expr,
        {
            **base,
            "x": 200,
            "y": 0,
            "meta": {"deviceWidth": 800, "deviceHeight": 720, "offsetTop": 40},
        },
    )
    assert top == {"x": 400, "y": 0}
    bottom = _run_geom(
        expr,
        {
            **base,
            "x": 200,
            "y": 360,
            "meta": {"deviceWidth": 800, "deviceHeight": 720, "offsetTop": 40},
        },
    )
    assert bottom == {"x": 400, "y": 720}

    # DevTools uses the WIDTH-derived screenZoom on both axes. If a 40-DIP
    # browser toolbar is omitted, JPEG content is only 680px tall although
    # deviceHeight is 720. At 0.5 display zoom its middle is remote y=340,
    # computed independently as (190 - image.top=20) / 0.5.
    cropped = _run_geom(expr, {
        "x": 110, "y": 190,
        "rect": {"left": 10, "top": 20, "width": 400, "height": 340},
        "nw": 800, "nh": 680,
        "meta": {"deviceWidth": 800, "deviceHeight": 720, "offsetTop": 40},
    })
    assert cropped == {"x": 200, "y": 340}


def test_geom_map_client_point_letterbox_and_out_of_bounds():
    # Letterboxed container (object-fit: contain): box is 400x400, natural is 1280x640 (2:1)
    # Content sits at top=100, height=200. Tapping y=50 (letterbox bar) returns null.
    outside_letterbox = _run_geom(
        "(g, i) => g.mapClientPointToRemote(i.x, i.y, i.rect, i.meta, i.nw, i.nh)",
        {
            "x": 200,
            "y": 50,
            "rect": {"left": 0, "top": 0, "width": 400, "height": 400},
            "meta": {"deviceWidth": 1280, "deviceHeight": 640, "offsetTop": 0},
            "nw": 1280,
            "nh": 640,
        },
    )
    assert outside_letterbox is None

    # Tapping center of content (200, 200) hits remote center (640, 320).
    inside_letterbox = _run_geom(
        "(g, i) => g.mapClientPointToRemote(i.x, i.y, i.rect, i.meta, i.nw, i.nh)",
        {
            "x": 200,
            "y": 200,
            "rect": {"left": 0, "top": 0, "width": 400, "height": 400},
            "meta": {"deviceWidth": 1280, "deviceHeight": 640, "offsetTop": 0},
            "nw": 1280,
            "nh": 640,
        },
    )
    assert inside_letterbox == {"x": 640, "y": 320}

    # Out of bounds
    oob = _run_geom(
        "(g, i) => g.mapClientPointToRemote(i.x, i.y, i.rect, i.meta, i.nw, i.nh)",
        {
            "x": -5,
            "y": 100,
            "rect": {"left": 0, "top": 0, "width": 400, "height": 200},
            "meta": {"deviceWidth": 800, "deviceHeight": 400, "offsetTop": 0},
            "nw": 800,
            "nh": 400,
        },
    )
    assert oob is None


def test_geom_is_tab_switch_uses_shown_target_not_last_frame():
    # First tab message for a never-painted popup is a switch.
    assert _run_geom(
        "(g, i) => g.isTabSwitch(i.prev, i.next)", {"prev": "t-1", "next": "t-popup"},
    ) is True
    # Repeated tab messages for the same shown target are NOT switches.
    assert _run_geom(
        "(g, i) => g.isTabSwitch(i.prev, i.next)", {"prev": "t-popup", "next": "t-popup"},
    ) is False
    # Switching back to a tab that never produced a frame is a switch.
    assert _run_geom(
        "(g, i) => g.isTabSwitch(i.prev, i.next)", {"prev": "t-popup", "next": "t-1"},
    ) is True
    # No previous target -> initial attach, not a switch.
    assert _run_geom(
        "(g, i) => g.isTabSwitch(i.prev, i.next)", {"prev": "", "next": "t-1"},
    ) is False
    # "gone" tab message -> not a switch.
    assert _run_geom(
        "(g, i) => g.isTabSwitch(i.prev, i.next)", {"prev": "t-1", "next": ""},
    ) is False


# ---- 5. Shown target destroyed -> fallback / no-frames hint ----------------

class _FakeViewerConn:
    def __init__(self) -> None:
        self.messages: list[str | bytes] = []

    async def send(self, payload: str | bytes) -> None:
        self.messages.append(payload)


@pytest.mark.asyncio
async def test_live_view_switches_away_when_shown_target_destroyed():
    from browserwright.daemon.server.live_view import LiveViewManager

    channels: dict[str, list[_FakePageChannel]] = {}
    session_tabs: list[dict[str, Any]] = [
        {"targetId": "t-orig", "url": "https://app.example/", "title": "App"},
        {
            "targetId": "t-popup",
            "url": "https://idp.example/oauth",
            "title": "Popup",
            "openerId": "t-orig",
        },
    ]

    async def open_channel(_sid: str, tid: str):
        ch = _FakePageChannel(tid)
        channels.setdefault(tid, []).append(ch)
        return ch

    async def resolve_front_tab(_sid: str):
        return {"targetId": "t-popup", "url": "https://idp.example/oauth", "title": "Popup"}

    async def list_tabs(_sid: str):
        return [dict(t) for t in session_tabs]

    mgr = LiveViewManager(
        open_channel=open_channel,
        resolve_front_tab=resolve_front_tab,
        list_tabs=list_tabs,
    )
    conn = _FakeViewerConn()
    _v = await mgr.add_viewer("h-gone", "s-1", conn)
    lv = mgr.get("h-gone")
    assert lv is not None and lv.target_id == "t-popup"
    popup_ch = channels["t-popup"][-1]

    # Popup dies -> prefer its opener (t-orig), not a frozen dead channel.
    session_tabs.remove(next(t for t in session_tabs if t["targetId"] == "t-popup"))
    popup_ch.emit("Target.targetDestroyed", {"targetId": "t-popup"})
    deadline = asyncio.get_running_loop().time() + 3.0
    while lv.target_id != "t-orig" and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.02)
    assert lv.target_id == "t-orig"
    assert lv.is_active
    assert channels["t-orig"][-1].closed is False

    # Last tab dies -> live view stops streaming but stays active for the
    # viewers (no-frames hint), never spinning on a dead channel.
    orig_ch = channels["t-orig"][-1]
    session_tabs.clear()
    orig_ch.emit("Target.targetDestroyed", {"targetId": "t-orig"})
    deadline = asyncio.get_running_loop().time() + 3.0
    while lv.target_id != "" and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.02)
    assert lv.target_id == ""
    gone_msgs = [
        json.loads(m) for m in conn.messages
        if isinstance(m, str) and json.loads(m).get("type") == "tab"
    ]
    assert any(m.get("gone") is True for m in gone_msgs)
    await mgr.stop("h-gone")
    assert mgr.active_count() == 0


# ---- 6. CdpPageChannel async subscribers: ordered, retained, not GC'd ------


@pytest.mark.asyncio
async def test_cdp_page_channel_async_subscribers_run_in_order_with_retained_tasks():
    import gc

    from browserwright.daemon.server.upstream import CdpUpstream

    async def _noop(_v: str) -> None:
        return None

    upstream = CdpUpstream(_noop, _noop, owns_browser=True)
    # Build the channel directly (no live ws needed for dispatch semantics).
    from browserwright.daemon.server.upstream import _CdpPageChannel

    ch = _CdpPageChannel(upstream, "t-1", "daemon-sid")

    order: list[int] = []
    started: list[int] = []

    async def slow(number: int) -> None:
        started.append(number)
        await asyncio.sleep(0.02)
        order.append(number)

    for i in range(6):
        ch.subscribe(lambda _ev, _i=i: slow(_i))

    ch._dispatch({"method": "Page.event"})
    assert ch._async_task is not None, "async drainer task must be retained"
    gc.collect()
    deadline = asyncio.get_running_loop().time() + 3.0
    while len(order) < 6 and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.01)
    # Sequential per channel: strict FIFO delivery preserves event order.
    assert order == [0, 1, 2, 3, 4, 5]
    assert started == order
    await ch.close()


def test_geom_pinch_and_double_tap_zoom():
    # Double-tap from 1x zooms to 2.5x centered around tap point and clamps pan
    z1 = _run_geom(
        "(g, i) => g.doubleTapZoom(i.state, i.pt, i.w, i.h)",
        {"state": {"scale": 1, "tx": 0, "ty": 0}, "pt": {"x": 160, "y": 90}, "w": 320, "h": 180},
    )
    assert z1["scale"] == 2.5
    assert z1["tx"] == pytest.approx(-240.0)
    assert z1["ty"] == pytest.approx(-135.0)

    # Double-tap when zoomed resets to 1x
    z2 = _run_geom(
        "(g, i) => g.doubleTapZoom(i.state, i.pt, i.w, i.h)",
        {"state": z1, "pt": {"x": 160, "y": 90}, "w": 320, "h": 180},
    )
    assert z2 == {"scale": 1, "tx": 0, "ty": 0}

    # Pinch scales around midpoint and clamps to stage bounds
    pz = _run_geom(
        "(g, i) => g.pinchTransform(i.start, i.startMid, i.curMid, i.ratio, i.w, i.h)",
        {
            "start": {"scale": 1, "tx": 0, "ty": 0},
            "startMid": {"x": 100, "y": 50},
            "curMid": {"x": 100, "y": 50},
            "ratio": 2.0,
            "w": 320,
            "h": 180,
        },
    )
    assert pz["scale"] == 2.0
    assert pz["tx"] == pytest.approx(-100.0)
    assert pz["ty"] == pytest.approx(-50.0)


# ---- 2. URL normalization & rejection in daemon ----------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://example.com", "https://example.com"),
        ("http://127.0.0.1:8080/page2?a=1#top", "http://127.0.0.1:8080/page2?a=1#top"),
        ("HTTP://Example.COM/Path", "http://Example.COM/Path"),
        ("example.com", "https://example.com"),
        ("  example.com/login?next=1  ", "https://example.com/login?next=1"),
        ("sub.domain.co.uk:8443/app", "https://sub.domain.co.uk:8443/app"),
        ("localhost:3000/test", "https://localhost:3000/test"),
        (
            "example.com/return?next=https://example.org",
            "https://example.com/return?next=https://example.org",
        ),
        (
            "https://example.com/return?next=https://example.org",
            "https://example.com/return?next=https://example.org",
        ),
        ("bücher.example", "https://xn--bcher-kva.example"),
        ("bücher.example/path?q=1", "https://xn--bcher-kva.example/path?q=1"),
        ("BÜCHER.Example", "https://xn--bcher-kva.example"),
        ("faß.de", "https://xn--fa-hia.de"),
        ("faß.de:8443/path", "https://xn--fa-hia.de:8443/path"),
    ],
)
def test_normalize_navigation_url_valid(raw: str, expected: str):
    from browserwright.daemon.server.takeover import normalize_navigation_url

    assert normalize_navigation_url(raw) == expected


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "   ",
        "javascript:alert(1)",
        "JAVASCRIPT:alert(1)",
        "  javascript:void(0)",
        "file:///etc/passwd",
        "chrome://settings",
        "chrome-extension://abcdef/popup.html",
        "data:text/html,<script>alert(1)</script>",
        "about:blank",
        "blob:https://example.com/123",
        "ftp://files.example.com/a.txt",
        "mailto:user@example.com",
        "//evil.example.com/path",
        "http://",
        "https://",
        "not a url",
        "https://example.com/foo bar",
        "https://example.com/\nnewline",
    ],
)
def test_normalize_navigation_url_rejects_unsafe(bad: str):
    from browserwright.daemon.server.takeover import normalize_navigation_url

    with pytest.raises(ValueError):
        normalize_navigation_url(bad)


# ---- 3. Daemon LiveView + TakeoverServer interactive actions ---------------


class _FakePageChannel:
    def __init__(self, target_id: str) -> None:
        self.target_id = target_id
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.subscribers: list[Any] = []
        self.closed = False

    async def send(
        self, method: str, params: dict[str, Any] | None = None, *, timeout: float = 10.0,
    ) -> dict[str, Any]:
        self.sent.append((method, dict(params or {})))
        return {}

    def subscribe(self, callback):
        self.subscribers.append(callback)

        def _unsub():
            if callback in self.subscribers:
                self.subscribers.remove(callback)

        return _unsub

    def emit(self, method: str, params: dict[str, Any]) -> None:
        ev = {"method": method, "params": params}
        for cb in list(self.subscribers):
            cb(ev)

    async def close(self) -> None:
        self.closed = True
        self.subscribers.clear()


@pytest.mark.asyncio
async def test_takeover_ws_tap_navigate_switch_popup_dialog_and_gate(caplog):
    from browserwright.daemon.config import Config
    from browserwright.daemon.server.handoff import HandoffRegistry
    from browserwright.daemon.server.takeover import TakeoverServer

    registry = HandoffRegistry()
    channels: dict[str, list[_FakePageChannel]] = {}
    session_tabs: list[dict[str, Any]] = [
        {"targetId": "t-1", "url": "https://app.example/start", "title": "Start"},
    ]

    async def open_channel(_sid: str, tid: str):
        ch = _FakePageChannel(tid)
        channels.setdefault(tid, []).append(ch)
        return ch

    async def resolve_front_tab(_sid: str):
        return dict(session_tabs[0])

    async def list_session_tabs(_sid: str):
        return [dict(t) for t in session_tabs]

    fake_daemon = SimpleNamespace(
        handoffs=registry,
        read_session_front_tab=resolve_front_tab,
        resolve_session_front_tab=resolve_front_tab,
        open_session_page_channel=open_channel,
        list_session_tabs=list_session_tabs,
    )
    cfg = Config(takeover_port=0, takeover_host="127.0.0.1")
    srv = TakeoverServer(cfg=cfg, daemon=fake_daemon)
    port = await srv.start()
    try:
        h, _, _ = registry.start("s1", "demo", "Interactive test", timeout_s=60)
        ws_url = f"ws://127.0.0.1:{port}/h/{h.id}/ws"

        with caplog.at_level(logging.DEBUG):
            async with websockets.connect(ws_url, proxy=None) as ws:
                # Receive initial state, tab, tabs
                received: list[dict[str, Any]] = []
                for _ in range(3):
                    raw = await asyncio.wait_for(ws.recv(), timeout=2.0)
                    received.append(json.loads(raw))
                types = [m["type"] for m in received]
                assert "state" in types
                assert "tab" in types
                assert "tabs" in types
                tabs_msg = next(m for m in received if m["type"] == "tabs")
                assert len(tabs_msg["tabs"]) == 1
                assert tabs_msg["tabs"][0]["targetId"] == "t-1"
                assert tabs_msg["tabs"][0]["shown"] is True

                ch1 = channels["t-1"][-1]
                initial_tab = next(m for m in received if m["type"] == "tab")
                focus_gen = initial_tab["focusGen"]

                # 1. Tap on current tab -> mouseMoved, mousePressed, mouseReleased
                await ws.send(json.dumps({
                    "type": "tap", "x": 120.5, "y": 240.0, "targetId": "t-1", "focusGen": focus_gen,
                    "requestId": 1,
                }))
                binding = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
                assert binding["type"] == "binding" and binding["requestId"] == 1
                await asyncio.sleep(0.08)
                mouse_calls = [
                    p for m, p in ch1.sent if m == "Input.dispatchMouseEvent"
                ]
                assert [c["type"] for c in mouse_calls] == [
                    "mouseMoved", "mousePressed", "mouseReleased",
                ]
                assert mouse_calls[1]["button"] == "left"
                assert mouse_calls[1]["clickCount"] == 1
                assert mouse_calls[1]["x"] == 120.5
                assert mouse_calls[1]["y"] == 240.0

                # Stale targetId tap is rejected and reported to the page.
                before_len = len(ch1.sent)
                await ws.send(json.dumps({
                    "type": "tap", "x": 50, "y": 50, "targetId": "t-stale", "focusGen": focus_gen,
                }))
                stale = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
                assert stale["code"] == "focus_moved"
                await asyncio.sleep(0.05)
                assert len(ch1.sent) == before_len

                # 2. Navigate: unsafe scheme rejected with error; bare domain normalized
                await ws.send(json.dumps({"type": "navigate", "url": "javascript:alert(1)"}))
                err = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
                assert err["type"] == "error"
                assert not any(m == "Page.navigate" for m, _ in ch1.sent)

                await ws.send(json.dumps({"type": "navigate", "url": "example.com/next"}))
                await asyncio.sleep(0.08)
                nav_calls = [p for m, p in ch1.sent if m == "Page.navigate"]
                assert nav_calls == [{"url": "https://example.com/next"}]

                # 3. Popup appears -> auto-followed and broadcast in tabs
                session_tabs.append({
                    "targetId": "t-popup",
                    "url": "https://idp.example/oauth",
                    "title": "Sign in",
                    "openerId": "t-1",
                })
                lv = srv.live_views.get(h.id)
                assert lv is not None
                await lv.refresh_tabs()
                msgs = []
                for _ in range(2):
                    msgs.append(json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0)))
                assert lv.target_id == "t-popup"
                tabs_upd = next(m for m in msgs if m["type"] == "tabs")
                by_id = {t["targetId"]: t for t in tabs_upd["tabs"]}
                assert by_id["t-popup"]["shown"] is True
                assert by_id["t-1"]["shown"] is False

                # Switch to foreign targetId -> rejected
                await ws.send(json.dumps({"type": "switch", "targetId": "t-other-session"}))
                err2 = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
                assert err2["type"] == "error"
                assert lv.target_id == "t-popup"

                # Switch back to t-1
                await ws.send(json.dumps({"type": "switch", "targetId": "t-1"}))
                msgs = []
                for _ in range(2):
                    msgs.append(json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0)))
                assert lv.target_id == "t-1"

                # 4. JS dialog on shown tab -> dialog msg, answer -> handleJavaScriptDialog, closed -> dialog-closed
                ch1_cur = channels["t-1"][-1]
                ch1_cur.emit("Page.javascriptDialogOpening", {
                    "type": "prompt",
                    "message": "SECRET-PROMPT-MSG",
                    "defaultPrompt": "default-val",
                })
                dlg = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
                assert dlg["type"] == "dialog"
                assert dlg["dialogType"] == "prompt"
                assert dlg["message"] == "SECRET-PROMPT-MSG"
                assert dlg["defaultPrompt"] == "default-val"
                assert dlg["targetId"] == "t-1"
                assert isinstance(dlg["dialogId"], str) and dlg["dialogId"]

                await ws.send(json.dumps({
                    "type": "dialog-answer",
                    "accept": True,
                    "promptText": "SUPER-SECRET-ANSWER-999",
                    "targetId": dlg["targetId"],
                    "dialogId": dlg["dialogId"],
                }))
                await asyncio.sleep(0.08)
                dlg_calls = [p for m, p in ch1_cur.sent if m == "Page.handleJavaScriptDialog"]
                assert dlg_calls == [{"accept": True, "promptText": "SUPER-SECRET-ANSWER-999"}]

                ch1_cur.emit("Page.javascriptDialogClosed", {"result": True, "userInput": "SUPER-SECRET-ANSWER-999"})
                closed_msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
                assert closed_msg["type"] == "dialog-closed"

                # 5. Dialog on a NON-shown session tab -> switches to that tab first
                ch_popup_bg = channels["t-popup"][-1]
                ch_popup_bg.emit("Page.javascriptDialogOpening", {
                    "type": "alert",
                    "message": "From background popup",
                    "defaultPrompt": "",
                })
                # Expect a switch (tab/tabs) and the dialog message
                got_dlg: dict[str, Any] | None = None
                deadline = asyncio.get_running_loop().time() + 3.0
                while got_dlg is None and asyncio.get_running_loop().time() < deadline:
                    m = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
                    if m["type"] == "dialog":
                        got_dlg = m
                assert lv.target_id == "t-popup"
                assert got_dlg is not None
                assert got_dlg["dialogType"] == "alert"
                assert got_dlg["message"] == "From background popup"

        # Verify no secrets / payloads leaked into the daemon's own logs (the
        # test client's websockets debug logger dumps its own outbound frames;
        # that is harness logging, not the takeover server's).
        all_logs = "\n".join(
            r.getMessage() for r in caplog.records
            if not r.name.startswith("websockets.client")
        )
        assert "SUPER-SECRET-ANSWER-999" not in all_logs
        assert "SECRET-PROMPT-MSG" not in all_logs
        assert "example.com/next" not in all_logs
    finally:
        await srv.stop()
        registry.close()


@pytest.mark.asyncio
async def test_switch_away_and_back_reuses_the_tabs_open_dialog():
    """A JS dialog survives switching tabs (it lives in its tab); the modal is
    hidden on switch-away and re-shown on switch-back so it stays answerable."""
    from browserwright.daemon.config import Config
    from browserwright.daemon.server.handoff import HandoffRegistry
    from browserwright.daemon.server.takeover import TakeoverServer

    registry = HandoffRegistry()
    channels: dict[str, list[_FakePageChannel]] = {}
    session_tabs: list[dict[str, Any]] = [
        {"targetId": "t-a", "url": "https://a.example/", "title": "A"},
        {"targetId": "t-b", "url": "https://b.example/", "title": "B"},
    ]

    async def open_channel(_sid: str, tid: str):
        ch = _FakePageChannel(tid)
        channels.setdefault(tid, []).append(ch)
        return ch

    async def resolve_front_tab(_sid: str):
        return dict(session_tabs[0])

    async def list_session_tabs(_sid: str):
        return [dict(t) for t in session_tabs]

    fake_daemon = SimpleNamespace(
        handoffs=registry,
        read_session_front_tab=resolve_front_tab,
        resolve_session_front_tab=resolve_front_tab,
        open_session_page_channel=open_channel,
        list_session_tabs=list_session_tabs,
    )
    srv = TakeoverServer(cfg=Config(takeover_port=0, takeover_host="127.0.0.1"),
                         daemon=fake_daemon)
    port = await srv.start()
    try:
        h, _, _ = registry.start("s1", "demo", "Dialog tab switch", timeout_s=60)
        ws_url = f"ws://127.0.0.1:{port}/h/{h.id}/ws"
        async with websockets.connect(ws_url, proxy=None) as ws:
            for _ in range(3):
                await asyncio.wait_for(ws.recv(), timeout=2.0)

            ch_a = channels["t-a"][-1]
            ch_a.emit("Page.javascriptDialogOpening", {
                "type": "prompt", "message": "Enter code", "defaultPrompt": "d",
            })
            dlg = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
            assert dlg["type"] == "dialog" and dlg["targetId"] == "t-a"

            # Switch away: modal hides (dialog-closed) but is remembered.
            await ws.send(json.dumps({"type": "switch", "targetId": "t-b"}))
            hid_back = False
            deadline = asyncio.get_running_loop().time() + 3.0
            while not hid_back and asyncio.get_running_loop().time() < deadline:
                m = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
                if m["type"] == "dialog-closed" and m["targetId"] == "t-a":
                    hid_back = True
            assert hid_back

            # Switch back: the open dialog is re-shown.
            await ws.send(json.dumps({"type": "switch", "targetId": "t-a"}))
            shown_again = None
            deadline = asyncio.get_running_loop().time() + 3.0
            while shown_again is None and asyncio.get_running_loop().time() < deadline:
                m = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
                if m["type"] == "dialog":
                    shown_again = m
            assert shown_again is not None
            assert shown_again["targetId"] == "t-a"
            assert shown_again["message"] == "Enter code"

            # Answering reaches the tab that owns the dialog (switching away
            # demoted its channel, switching back promoted the same session).
            ch_a_now = channels["t-a"][-1]
            await ws.send(json.dumps({
                "type": "dialog-answer",
                "accept": True,
                "promptText": "ABC",
                "targetId": shown_again["targetId"],
                "dialogId": shown_again["dialogId"],
            }))
            await asyncio.sleep(0.1)
            calls = [p for mth, p in ch_a_now.sent if mth == "Page.handleJavaScriptDialog"]
            assert calls == [{"accept": True, "promptText": "ABC"}]
            ch_a_now.emit("Page.javascriptDialogClosed", {"result": True, "userInput": "ABC"})
            closed = None
            deadline = asyncio.get_running_loop().time() + 3.0
            while closed is None and asyncio.get_running_loop().time() < deadline:
                m = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
                if m["type"] == "dialog-closed":
                    closed = m
            assert closed is not None
    finally:
        await srv.stop()
        registry.close()


# ---- 7. Watcher/session cleanup (S1) and async close (S2) ------------------


@pytest.mark.asyncio
async def test_first_viewer_cancel_mid_init_reclaims_all_channels():
    """S1: a cancelled first connect must not leak the shown channel or a
    watcher whose Page.enable was still in flight (relay listeners included)."""
    from browserwright.daemon.server.live_view import LiveViewManager

    channels: dict[str, list[_FakePageChannel]] = {}
    block_enable = asyncio.Event()

    class _BlockingChannel(_FakePageChannel):
        async def send(self, method, params=None, *, timeout=10.0):
            self.sent.append((method, dict(params or {})))
            if method == "Page.enable" and self.target_id == "t-watch":
                await block_enable.wait()
            return {}

    async def open_channel(_sid: str, tid: str):
        ch = _BlockingChannel(tid)
        channels.setdefault(tid, []).append(ch)
        return ch

    async def resolve_front_tab(_sid: str):
        return {"targetId": "t-front", "url": "https://front.example/", "title": "Front"}

    async def list_tabs(_sid: str):
        return [
            {"targetId": "t-front", "url": "https://front.example/", "title": "Front"},
            {"targetId": "t-watch", "url": "https://watch.example/", "title": "Watch"},
        ]

    mgr = LiveViewManager(
        open_channel=open_channel,
        resolve_front_tab=resolve_front_tab,
        list_tabs=list_tabs,
    )
    conn = _FakeViewerConn()
    task = asyncio.create_task(mgr.add_viewer("h-cancel", "s-1", conn))
    deadline = asyncio.get_running_loop().time() + 3.0
    while "t-watch" not in channels and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.01)
    assert "t-watch" in channels, "watcher channel was never opened"
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    block_enable.set()
    await mgr.stop_all()

    front = channels["t-front"][-1]
    watcher = channels["t-watch"][-1]
    assert front.closed, "shown channel leaked after a cancelled first connect"
    assert watcher.closed, "watcher channel leaked after a cancelled first connect"
    assert mgr.active_count() == 0


@pytest.mark.asyncio
async def test_cdp_page_channel_close_from_async_subscriber_sends_both_commands():
    """S2: awaiting close() from inside an async subscriber must not cut the
    wire cleanup short (stopScreencast AND detachFromTarget)."""
    from browserwright.daemon.server.upstream import _CdpPageChannel

    sent: list[str] = []

    class _Upstream:
        def __init__(self) -> None:
            self._page_channels: dict[str, Any] = {}

        async def send_command(self, method, params=None, session_id=None, timeout=10.0):
            sent.append(method)
            await asyncio.sleep(0.01)
            return {"result": {}}

    upstream = _Upstream()
    ch = _CdpPageChannel(upstream, "t-close", "daemon-sid-close")  # type: ignore[arg-type]
    upstream._page_channels["daemon-sid-close"] = ch
    closed = asyncio.Event()

    async def subscriber(_ev: dict[str, Any]) -> None:
        await ch.close()
        closed.set()

    ch.subscribe(subscriber)
    ch._dispatch({"method": "Page.event"})
    await asyncio.wait_for(closed.wait(), timeout=3.0)
    await asyncio.sleep(0.1)

    assert "Page.stopScreencast" in sent
    assert "Target.detachFromTarget" in sent
    assert "daemon-sid-close" not in upstream._page_channels


# ---- 8. Background dialog for a non-member target is ignored (F6) ----------


@pytest.mark.asyncio
async def test_bg_dialog_for_non_member_target_never_attaches():
    from browserwright.daemon.server.live_view import LiveViewManager

    channels: dict[str, list[_FakePageChannel]] = {}
    session_tabs: list[dict[str, Any]] = [
        {"targetId": "t-1", "url": "https://one.example/", "title": "One"},
        {"targetId": "t-2", "url": "https://two.example/", "title": "Two"},
    ]

    async def open_channel(_sid: str, tid: str):
        ch = _FakePageChannel(tid)
        channels.setdefault(tid, []).append(ch)
        return ch

    async def resolve_front_tab(_sid: str):
        return dict(session_tabs[0])

    async def list_tabs(_sid: str):
        return [dict(t) for t in session_tabs]

    mgr = LiveViewManager(
        open_channel=open_channel,
        resolve_front_tab=resolve_front_tab,
        list_tabs=list_tabs,
    )
    conn = _FakeViewerConn()
    await mgr.add_viewer("h-member", "s-1", conn)
    lv = mgr.get("h-member")
    assert lv is not None
    watcher_two = channels["t-2"][-1]

    # t-2 leaves the session's tab set; its stale watcher raises a dialog.
    session_tabs.remove(next(t for t in session_tabs if t["targetId"] == "t-2"))
    watcher_two.emit("Page.javascriptDialogOpening", {
        "type": "alert", "message": "stale", "defaultPrompt": "",
    })
    await asyncio.sleep(0.3)

    assert lv.target_id == "t-1"
    dialog_msgs = [
        json.loads(m) for m in conn.messages
        if isinstance(m, str) and json.loads(m).get("type") == "dialog"
    ]
    assert dialog_msgs == []
    await mgr.stop("h-member")


@pytest.mark.asyncio
async def test_reselect_shown_tab_never_opens_a_second_channel():
    from browserwright.daemon.server.live_view import LiveViewManager

    channels = []

    async def open_channel(_sid, tid):
        ch = _FakePageChannel(tid)
        channels.append(ch)
        return ch

    async def resolve(_sid):
        return {"targetId": "t-1", "url": "https://one.example/", "title": "One"}

    async def list_tabs(sid):
        return [await resolve(sid)]

    mgr = LiveViewManager(open_channel=open_channel, resolve_front_tab=resolve, list_tabs=list_tabs)
    await mgr.add_viewer("h-same", "s-1", _FakeViewerConn())
    lv = mgr.get("h-same")
    assert lv is not None
    try:
        await lv.switch_to("t-1")
        assert len(channels) == 1
        assert not channels[0].closed
        assert lv.is_active
    finally:
        await mgr.stop("h-same")
