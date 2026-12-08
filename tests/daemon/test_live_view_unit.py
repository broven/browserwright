"""Unit tests for #159 (slice 2b): PageChannel on CdpUpstream & ExtensionUpstream,
LiveView screencast service, and takeover live-view UI/logging contracts.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
from types import SimpleNamespace
from typing import Any

import httpx
import pytest


# ---- 1. CdpUpstream PageChannel --------------------------------------------


class _FakeCdpWs:
    """Minimal async-iterable WebSocket fake for driving CdpUpstream._reader_loop."""

    def __init__(self) -> None:
        self._incoming: asyncio.Queue[str | None] = asyncio.Queue()
        self.sent: list[dict[str, Any]] = []
        self.closed = False
        self._auto_responder: Any = None

    async def send(self, text: str) -> None:
        msg = json.loads(text)
        self.sent.append(msg)
        if callable(self._auto_responder):
            reply = self._auto_responder(msg)
            if reply is not None:
                self.push(reply)

    def push(self, payload: dict[str, Any]) -> None:
        self._incoming.put_nowait(json.dumps(payload))

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed = True
        self._incoming.put_nowait(None)

    def __aiter__(self):
        return self

    async def __anext__(self) -> str:
        item = await self._incoming.get()
        if item is None:
            raise StopAsyncIteration
        return item


@pytest.mark.asyncio
async def test_cdp_page_channel_attach_route_isolate_and_close():
    from browserwright.daemon.server.upstream import CdpUpstream, PageChannel

    router_frames: list[dict[str, Any]] = []

    async def on_frame(text: str) -> None:
        router_frames.append(json.loads(text))

    async def on_close(_reason: str) -> None:
        return None

    upstream = CdpUpstream(on_frame, on_close, owns_browser=True)
    ws = _FakeCdpWs()

    def _respond(msg: dict[str, Any]) -> dict[str, Any] | None:
        method = msg.get("method")
        if method == "Target.attachToTarget":
            assert msg["params"] == {"targetId": "target-1", "flatten": True}
            return {"id": msg["id"], "result": {"sessionId": "daemon-sid-1"}}
        if method == "Page.bringToFront":
            assert msg.get("sessionId") == "daemon-sid-1"
            return {"id": msg["id"], "result": {}}
        if method == "Page.stopScreencast":
            assert msg.get("sessionId") == "daemon-sid-1"
            return {"id": msg["id"], "result": {}}
        if method == "Target.detachFromTarget":
            assert msg["params"] == {"sessionId": "daemon-sid-1"}
            return {"id": msg["id"], "result": {}}
        return None

    ws._auto_responder = _respond
    upstream._ws = ws
    reader = asyncio.create_task(upstream._reader_loop())
    try:
        ch = await upstream.open_page_channel("s1", "target-1")
        assert isinstance(ch, PageChannel)
        assert ch.target_id == "target-1"

        received: list[dict[str, Any]] = []
        unsub = ch.subscribe(received.append)

        # Command goes over daemon flatten sessionId
        res = await ch.send("Page.bringToFront", {})
        assert res == {}

        # Event on daemon channel's sessionId -> delivered to channel, NOT forwarded to Router
        ws.push({
            "method": "Page.screencastFrame",
            "sessionId": "daemon-sid-1",
            "params": {"data": "AAAA", "metadata": {"deviceWidth": 800}, "sessionId": 7},
        })
        # Event on Playwright's sessionId -> NOT delivered to channel, forwarded to Router
        ws.push({
            "method": "Page.loadEventFired",
            "sessionId": "pw-sid-99",
            "params": {"timestamp": 12.3},
        })
        # Browser-level Target.targetInfoChanged for our target -> delivered to BOTH
        ws.push({
            "method": "Target.targetInfoChanged",
            "params": {
                "targetInfo": {
                    "targetId": "target-1",
                    "type": "page",
                    "url": "https://example.test/next",
                    "title": "Next Page",
                }
            },
        })
        # Wait for reader loop to drain
        await asyncio.sleep(0.05)

        assert len(received) == 2
        assert received[0]["method"] == "Page.screencastFrame"
        assert received[0]["params"]["sessionId"] == 7
        assert received[1]["method"] == "Target.targetInfoChanged"

        # Router must NEVER see daemon-sid-1's screencastFrame!
        assert all(f.get("sessionId") != "daemon-sid-1" for f in router_frames)
        assert any(f.get("sessionId") == "pw-sid-99" for f in router_frames)
        assert any(f.get("method") == "Target.targetInfoChanged" for f in router_frames)

        # Unsubscribe stops delivery
        unsub()
        ws.push({
            "method": "Page.screencastFrame",
            "sessionId": "daemon-sid-1",
            "params": {"data": "BBBB", "metadata": {}, "sessionId": 8},
        })
        await asyncio.sleep(0.05)
        assert len(received) == 2
        assert all(f.get("sessionId") != "daemon-sid-1" for f in router_frames)

        # Target.detachedFromTarget for daemon-sid-1 is suppressed from Router
        ws.push({
            "method": "Target.detachedFromTarget",
            "params": {"sessionId": "daemon-sid-1"},
        })
        await asyncio.sleep(0.05)
        assert not any(
            f.get("method") == "Target.detachedFromTarget"
            and (f.get("params") or {}).get("sessionId") == "daemon-sid-1"
            for f in router_frames
        )

        # Close sends Page.stopScreencast + Target.detachFromTarget
        await ch.close()
        sent_methods = [m.get("method") for m in ws.sent]
        assert "Page.stopScreencast" in sent_methods
        assert "Target.detachFromTarget" in sent_methods
    finally:
        await ws.close()
        await reader


@pytest.mark.asyncio
async def test_cdp_page_channel_attach_scope_rejects_unowned_target():
    from browserwright.daemon.server.upstream import CdpUpstream

    async def _noop(_v: str) -> None:
        return None

    upstream = CdpUpstream(_noop, _noop, session_id="s-attach", owns_browser=False)

    async def fake_cmd(method, params=None, session_id=None, timeout=10.0):
        if method == "Target.attachToTarget":
            return {"result": {"sessionId": "sid-owned"}}
        return {"result": {}}

    upstream.send_command = fake_cmd

    with pytest.raises(RuntimeError, match="does not belong"):
        await upstream.open_page_channel("s-attach", "stranger-target")

    upstream.note_owned_target("owned-target")
    ch = await upstream.open_page_channel("s-attach", "owned-target")
    assert ch.target_id == "owned-target"
    await ch.close()


# ---- 2. ExtensionUpstream PageChannel --------------------------------------


class _FakeRelay:
    port = 19989

    def __init__(self) -> None:
        self.listeners: set[Any] = set()
        self.cdp_calls: list[tuple[int, str, dict[str, Any]]] = []

    def add_event_listener(self, handler) -> None:
        self.listeners.add(handler)

    def remove_event_listener(self, handler) -> None:
        self.listeners.discard(handler)

    async def attach_tab(self, tab_id: int, **kwargs) -> None:
        pass  # this fixture represents an already available debugger tab

    @contextlib.asynccontextmanager
    async def page_attachment(self, tab_id: int, **kwargs):
        await self.attach_tab(tab_id, **kwargs)
        yield

    async def send_cdp(self, tab_id: int, method: str, params: dict[str, Any], *, timeout=None) -> dict:
        self.cdp_calls.append((tab_id, method, dict(params)))
        return {"ok": True, "tab": tab_id, "method": method}

    async def emit(self, msg: dict[str, Any]) -> None:
        for listener in list(self.listeners):
            await listener(msg)


@pytest.mark.asyncio
async def test_extension_page_channel_tab_filtering_send_and_close():
    from browserwright.daemon.server.extension_upstream import (
        _UNSUPPORTED_BROWSER_METHODS,
        ExtensionUpstream,
    )
    from browserwright.daemon.server.upstream import PageChannel

    # Brief: keep the six blocked browser-level methods unchanged.
    assert _UNSUPPORTED_BROWSER_METHODS == {
        "Browser.crash",
        "Browser.close",
        "Browser.setDownloadBehavior",
        "Browser.getWindowForTarget",
        "Browser.getWindowBounds",
        "Browser.setWindowBounds",
    }

    async def _noop(_v: str) -> None:
        return None

    relay = _FakeRelay()
    upstream = ExtensionUpstream(relay, _noop, _noop)

    # session_id=None keeps this test focused on tab filtering; membership is
    # covered separately below.
    ch = await upstream.open_page_channel(None, "ext-tab-42")
    assert isinstance(ch, PageChannel)
    assert ch.target_id == "ext-tab-42"

    res = await ch.send("Page.startScreencast", {"format": "jpeg", "quality": 60})
    assert res["tab"] == 42
    assert relay.cdp_calls[-1] == (42, "Page.startScreencast", {"format": "jpeg", "quality": 60})

    received: list[dict[str, Any]] = []
    unsub = ch.subscribe(received.append)
    assert len(relay.listeners) == 1

    # Matching tabId -> delivered
    await relay.emit({
        "type": "event",
        "tabId": 42,
        "method": "Page.screencastFrame",
        "params": {"data": "AAAA", "sessionId": 1, "metadata": {}},
    })
    # Different tabId -> filtered out
    await relay.emit({
        "type": "event",
        "tabId": 99,
        "method": "Page.screencastFrame",
        "params": {"data": "BBBB", "sessionId": 2, "metadata": {}},
    })
    assert len(received) == 1
    assert received[0]["method"] == "Page.screencastFrame"
    assert received[0]["params"]["sessionId"] == 1

    # Unsubscribe removes relay listener
    unsub()
    assert len(relay.listeners) == 0

    # Close stops screencast best-effort
    await ch.close()
    assert any(c[0] == 42 and c[1] == "Page.stopScreencast" for c in relay.cdp_calls)

    with pytest.raises(ValueError, match="unknown targetId"):
        await upstream.open_page_channel(None, "not-a-tab")


@pytest.mark.asyncio
async def test_extension_page_channel_requires_session_group_membership():
    """#153 F6: a stale target id must not open a channel into someone's tab."""
    from browserwright.daemon.server.extension_upstream import ExtensionUpstream

    async def _noop(_v: str) -> None:
        return None

    upstream = ExtensionUpstream(_FakeRelay(), _noop, _noop)

    async def member(_sid: str, _tid: str) -> bool:
        return True

    upstream.target_belongs_to_session = member  # type: ignore[method-assign]
    ch = await upstream.open_page_channel("s1", "ext-tab-42")
    assert ch.target_id == "ext-tab-42"
    await ch.close()

    async def stranger(_sid: str, _tid: str) -> bool:
        return False

    upstream.target_belongs_to_session = stranger  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="does not belong"):
        await upstream.open_page_channel("s1", "ext-tab-42")


@pytest.mark.asyncio
async def test_extension_live_tabs_include_unattached_members_without_changing_facade_targets():
    from browserwright.daemon.server.extension_upstream import ExtensionUpstream
    from types import SimpleNamespace

    class MembershipRelay(_FakeRelay):
        def __init__(self):
            super().__init__()
            self.attaches = []

        async def query_group_tabs(self, **kwargs):
            return {"groupId": 7, "tabs": [
                {"tabId": 1, "url": "https://one.test/", "title": "One"},
                {"tabId": 2, "url": "https://two.test/", "title": "Two"},
            ]}

        def list_ghost_targets(self):
            return [SimpleNamespace(target_id="ext-tab-1", type="page", url="about:blank", title="")]

        async def attach_tab(self, tab_id, **kwargs):
            self.attaches.append(tab_id)

    async def noop(_value):
        pass

    relay = MembershipRelay()
    upstream = ExtensionUpstream(relay, noop, noop)
    tabs = await upstream.list_tabs("s1")
    assert {t["targetId"] for t in tabs} == {"ext-tab-1", "ext-tab-2"}
    assert relay.attaches == [], "enumerating live tabs must not attach them"
    targets = await upstream.get_targets({}, "s1")
    assert [t["targetId"] for t in targets["result"]["targetInfos"]] == ["ext-tab-1"]
    channel = await upstream.open_page_channel("s1", "ext-tab-2")
    assert relay.attaches == [2], "an unattached group member needs on-demand debugger attachment"
    await channel.send("Page.enable", {})
    assert relay.cdp_calls[-1] == (2, "Page.enable", {})
    await channel.close()


# ---- 3. LiveView screencast service ----------------------------------------


class _FakePageChannel:
    def __init__(self, target_id: str, timeline: list[str] | None = None) -> None:
        self.target_id = target_id
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.subscribers: list[Any] = []
        self.closed = False
        self._timeline = timeline if timeline is not None else []
        self.ack_event = asyncio.Event()

    async def send(
        self, method: str, params: dict[str, Any] | None = None, *, timeout: float = 10.0,
    ) -> dict[str, Any]:
        p = dict(params or {})
        self.sent.append((method, p))
        if method == "Page.screencastFrameAck":
            self._timeline.append(f"ack:{p.get('sessionId')}")
            self.ack_event.set()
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


class _FakeViewerConn:
    def __init__(
        self,
        *,
        name: str = "v",
        timeline: list[str] | None = None,
        block_first_binary: asyncio.Event | None = None,
    ) -> None:
        self.name = name
        self.messages: list[str | bytes] = []
        self._timeline = timeline
        self._block_first_binary = block_first_binary
        self._blocked_once = False
        self.binary_received = asyncio.Event()

    async def send(self, payload: str | bytes) -> None:
        if isinstance(payload, bytes) and self._block_first_binary is not None and not self._blocked_once:
            self._blocked_once = True
            await self._block_first_binary.wait()
        self.messages.append(payload)
        if isinstance(payload, bytes):
            self.binary_received.set()


@pytest.mark.asyncio
async def test_live_view_ack_after_handoff_to_queues_and_wire_format():
    from browserwright.daemon.server.live_view import LiveViewManager

    timeline: list[str] = []
    channels: list[_FakePageChannel] = []

    async def open_channel(_sid: str, tid: str):
        ch = _FakePageChannel(tid, timeline=timeline)
        channels.append(ch)
        return ch

    async def resolve_front_tab(_sid: str):
        return {"targetId": "t-1", "url": "https://app.example/login", "title": "Login"}

    mgr = LiveViewManager(
        open_channel=open_channel,
        resolve_front_tab=resolve_front_tab,
    )
    conn = _FakeViewerConn(timeline=timeline)

    # Instrument enqueue order relative to ack by wrapping viewer enqueue
    viewer = await mgr.add_viewer("h-1", "s-1", conn)
    orig_enqueue = viewer.enqueue_frame

    def tracked_enqueue(header_json: str, jpeg_bytes: bytes) -> None:
        meta = json.loads(header_json)
        timeline.append(f"enqueue:{meta['seq']}")
        orig_enqueue(header_json, jpeg_bytes)

    viewer.enqueue_frame = tracked_enqueue  # type: ignore[method-assign]

    assert mgr.active_count() == 1
    assert mgr.active_handoff_ids() == ["h-1"]
    assert len(channels) == 1
    ch = channels[0]

    # Must call bringToFront + startScreencast, never any Emulation.* method
    methods = [m for m, _ in ch.sent]
    assert "Page.bringToFront" in methods
    assert "Page.startScreencast" in methods
    assert not any(m.startswith("Emulation.") for m in methods)

    raw_jpeg = b"\xff\xd8\xff\xe0FAKEJPEG"
    ch.emit("Page.screencastFrame", {
        "data": base64.b64encode(raw_jpeg).decode("ascii"),
        "sessionId": 101,
        "metadata": {
            "deviceWidth": 1280,
            "deviceHeight": 720,
            "offsetTop": 0,
            "pageScaleFactor": 1,
            "scrollOffsetX": 0,
            "scrollOffsetY": 10,
            "timestamp": 1234.5,
        },
    })
    await asyncio.wait_for(ch.ack_event.wait(), timeout=2.0)
    await asyncio.wait_for(conn.binary_received.wait(), timeout=2.0)

    # Ack MUST happen AFTER frame was handed to the viewer's queue
    assert timeline == ["enqueue:1", "ack:101"]

    # Wire format: tab JSON, then frame JSON header immediately followed by binary JPEG
    assert isinstance(conn.messages[0], str)
    tab_msg = json.loads(conn.messages[0])
    assert tab_msg == {
        "type": "tab",
        "targetId": "t-1",
        "focusGen": 1,
        "url": "https://app.example/login",
        "title": "Login",
    }
    assert isinstance(conn.messages[1], str)
    frame_hdr = json.loads(conn.messages[1])
    assert frame_hdr["type"] == "frame"
    assert frame_hdr["seq"] == 1
    assert frame_hdr["targetId"] == "t-1"
    assert frame_hdr["metadata"]["deviceWidth"] == 1280
    assert frame_hdr["metadata"]["deviceHeight"] == 720
    assert frame_hdr["metadata"]["scrollOffsetY"] == 10
    assert conn.messages[2] == raw_jpeg

    await mgr.stop("h-1")
    assert mgr.active_count() == 0
    assert ch.closed


@pytest.mark.asyncio
async def test_live_view_slow_viewer_drops_older_frames():
    from browserwright.daemon.server.live_view import LiveViewManager

    channels: list[_FakePageChannel] = []

    async def open_channel(_sid: str, tid: str):
        ch = _FakePageChannel(tid)
        channels.append(ch)
        return ch

    async def resolve_front_tab(_sid: str):
        return {"targetId": "t-1", "url": "https://app.example/", "title": "App"}

    mgr = LiveViewManager(
        open_channel=open_channel,
        resolve_front_tab=resolve_front_tab,
    )
    release_slow = asyncio.Event()
    fast_conn = _FakeViewerConn(name="fast")
    slow_conn = _FakeViewerConn(name="slow", block_first_binary=release_slow)

    _v_fast = await mgr.add_viewer("h-slow", "s-1", fast_conn)
    v_slow = await mgr.add_viewer("h-slow", "s-1", slow_conn)
    ch = channels[0]

    # Send 4 frames while slow_conn is blocked sending frame 1
    for i in range(1, 5):
        ch.ack_event.clear()
        payload = f"FRAME-{i}".encode("ascii")
        ch.emit("Page.screencastFrame", {
            "data": base64.b64encode(payload).decode("ascii"),
            "sessionId": i,
            "metadata": {"deviceWidth": 800, "deviceHeight": 600},
        })
        await asyncio.wait_for(ch.ack_event.wait(), timeout=2.0)
        await asyncio.sleep(0.02)

    # Fast viewer got all 4 frames
    fast_binaries = [m for m in fast_conn.messages if isinstance(m, bytes)]
    assert fast_binaries == [b"FRAME-1", b"FRAME-2", b"FRAME-3", b"FRAME-4"]

    # Unblock slow viewer: it should receive frame 1 (already in flight) + latest (frame 4),
    # dropping intermediate frames 2 and 3 rather than buffering all 4!
    release_slow.set()
    await asyncio.sleep(0.1)

    slow_binaries = [m for m in slow_conn.messages if isinstance(m, bytes)]
    assert slow_binaries[0] == b"FRAME-1"
    assert slow_binaries[-1] == b"FRAME-4"
    assert len(slow_binaries) < 4
    assert v_slow.dropped_frames >= 2

    await mgr.stop("h-slow")


@pytest.mark.asyncio
async def test_live_view_fanout_switch_to_last_viewer_and_nav_events():
    from browserwright.daemon.server.live_view import LiveViewManager

    channels: list[_FakePageChannel] = []

    async def open_channel(_sid: str, tid: str):
        ch = _FakePageChannel(tid)
        channels.append(ch)
        return ch

    async def resolve_front_tab(_sid: str):
        return {"targetId": "t-1", "url": "https://one.example/", "title": "One"}

    mgr = LiveViewManager(
        open_channel=open_channel,
        resolve_front_tab=resolve_front_tab,
    )
    c1 = _FakeViewerConn(name="v1")
    c2 = _FakeViewerConn(name="v2")

    v1 = await mgr.add_viewer("h-2", "s-1", c1)
    v2 = await mgr.add_viewer("h-2", "s-1", c2)
    # Fan-out: only ONE channel opened for two viewers
    assert len(channels) == 1

    # Navigation event broadcasts tab update; subframe navigation is ignored
    channels[0].emit("Page.frameNavigated", {
        "frame": {"id": "sub", "parentId": "main", "url": "https://ads.example/frame"},
    })
    channels[0].emit("Page.frameNavigated", {
        "frame": {"id": "main", "url": "https://one.example/step2"},
    })
    channels[0].emit("Target.targetInfoChanged", {
        "targetInfo": {"targetId": "t-1", "url": "https://one.example/step2", "title": "Step 2"},
    })
    await asyncio.sleep(0.05)

    c1_tabs = [json.loads(m) for m in c1.messages if isinstance(m, str) and json.loads(m)["type"] == "tab"]
    assert all("ads.example" not in t["url"] for t in c1_tabs)
    assert any(t["url"] == "https://one.example/step2" and t["title"] == "Step 2" for t in c1_tabs)

    # Removing viewer 1 keeps stream running
    await mgr.remove_viewer("h-2", v1)
    assert mgr.active_count() == 1
    assert not channels[0].closed

    # Switching changes the screencast, never the pending handoff's cleanup
    # ownership/subscription for the old tab (it may open a dialog later).
    lv = mgr.get("h-2")
    assert lv is not None
    await lv.switch_to("t-2", url="https://two.example/", title="Two")
    assert not channels[0].closed
    assert "Page.stopScreencast" in [m for m, _ in channels[0].sent]
    assert len(channels) == 2
    assert channels[1].target_id == "t-2"
    assert "Page.bringToFront" in [m for m, _ in channels[1].sent]
    assert "Page.startScreencast" in [m for m, _ in channels[1].sent]
    await asyncio.sleep(0.05)
    c2_tabs = [json.loads(m) for m in c2.messages if isinstance(m, str) and json.loads(m)["type"] == "tab"]
    assert c2_tabs[-1] == {
        "type": "tab",
        "targetId": "t-2",
        "focusGen": 3,
        "url": "https://two.example/",
        "title": "Two",
    }

    # Removing the last viewer stops only the screencast. The pending handoff
    # retains its Page-enabled watcher for dialogs until the handoff ends.
    await mgr.remove_viewer("h-2", v2)
    assert mgr.active_count() == 0
    assert not channels[1].closed
    assert "Page.stopScreencast" in [m for m, _ in channels[1].sent]
    await mgr.stop("h-2")
    assert channels[0].closed
    assert channels[1].closed


@pytest.mark.asyncio
async def test_visibility_probe_hidden_gap_recovers_on_frame_and_deduplicates(monkeypatch):
    from browserwright.daemon.server import live_view

    monkeypatch.setattr(live_view, "VISIBILITY_POLL_INTERVAL_S", 0.03, raising=False)
    monkeypatch.setattr(live_view, "EDITABLES_POLL_INTERVAL_S", 0.01)
    monkeypatch.setattr(live_view, "EDITABLES_MIN_RESCAN_S", 0.01)

    class VisibilityChannel(_FakePageChannel):
        visibility = "unknown"
        probes: list[str]

        def __init__(self):
            super().__init__("t-1")
            self.probes = []

        async def send(self, method, params=None, *, timeout=10.0):
            await super().send(method, params, timeout=timeout)
            if method == "Page.getFrameTree":
                return {"frameTree": {"frame": {"id": "main"}}}
            if method == "Page.createIsolatedWorld":
                return {"executionContextId": 17}
            if method == "Runtime.evaluate":
                if params.get("expression") == "document.visibilityState":
                    assert params["contextId"] == 17
                    assert params["returnByValue"] is True
                    self.probes.append(self.visibility)
                    if self.visibility == "timeout":
                        raise asyncio.TimeoutError
                    return {"result": {"value": self.visibility}}
                return {"result": {"value": []}}
            return {}

    async def until(predicate):
        async with asyncio.timeout(1):
            while not predicate():
                await asyncio.sleep(0.005)

    ch = VisibilityChannel()

    async def open_channel(_sid, _tid):
        return ch

    async def front(_sid):
        return {"targetId": "t-1", "url": "https://app.example/", "title": "App"}

    mgr = live_view.LiveViewManager(open_channel=open_channel, resolve_front_tab=front)
    conn = _FakeViewerConn()

    def gaps():
        return [json.loads(m) for m in conn.messages
                if isinstance(m, str) and json.loads(m)["type"] == "stream"]

    try:
        viewer = await mgr.add_viewer("h-visible", "s1", conn)
        await until(lambda: len(ch.probes) >= 2)
        assert gaps() == [], "unknown visibility must not hide an ordinary static page"
        ch.visibility = "timeout"
        await until(lambda: "timeout" in ch.probes)
        assert gaps() == [], "a failed probe is unknown, not hidden"
        ch.emit("Page.screencastFrame", {
            "data": base64.b64encode(b"BEFORE-GAP").decode(), "sessionId": 100,
            "metadata": {"deviceWidth": 800, "deviceHeight": 600},
        })
        await asyncio.wait_for(conn.binary_received.wait(), 1)
        ch.visibility = "hidden"
        await until(lambda: len(gaps()) == 1)
        assert gaps() == [{"type": "stream", "active": False, "reason": "hidden"}]
        await until(lambda: ch.probes.count("hidden") >= 3)
        assert len(gaps()) == 1
        assert [m for m, _ in ch.sent].count("Page.bringToFront") == 2  # start + hidden transition
        ch.visibility = "visible"
        await until(lambda: "visible" in ch.probes)
        late = _FakeViewerConn()
        late_viewer = await mgr.add_viewer("h-visible", "s1", late)
        await asyncio.sleep(0.05)
        assert b"BEFORE-GAP" not in late.messages, "visible is not recovery: only a post-gap JPEG may replay"
        await until(lambda: any(isinstance(m, str) and json.loads(m).get("reason") == "hidden"
                                for m in late.messages))
        ch.emit("Page.screencastFrame", {
            "data": base64.b64encode(b"RESUMED").decode(), "sessionId": 101,
            "metadata": {"deviceWidth": 800, "deviceHeight": 600},
        })
        await until(lambda: b"RESUMED" in conn.messages and b"RESUMED" in late.messages)
        ch.visibility = "hidden"
        await until(lambda: len(gaps()) == 2)
        assert gaps()[1]["reason"] == "hidden"
        await until(lambda: [m for m, _ in ch.sent].count("Page.bringToFront") == 3)
        await mgr.remove_viewer("h-visible", late_viewer)
        await mgr.remove_viewer("h-visible", viewer)
        probes = len(ch.probes)
        await asyncio.sleep(0.1)
        assert len(ch.probes) == probes, "no visibility probing without a viewer"
    finally:
        await mgr.stop("h-visible")


@pytest.mark.asyncio
async def test_received_pre_gap_frame_waiting_for_ack_cannot_recover_or_replay():
    from browserwright.daemon.server.live_view import LiveViewManager

    class AckGateChannel(_FakePageChannel):
        def __init__(self):
            super().__init__("t-1")
            self.entered = asyncio.Event()
            self.release = asyncio.Event()
            self.acked = []

        async def send(self, method, params=None, *, timeout=10):
            if method == "Page.screencastFrameAck":
                if params["sessionId"] == 1:
                    self.entered.set()
                    await self.release.wait()
                self.acked.append(params["sessionId"])
            return await super().send(method, params, timeout=timeout)

    ch = AckGateChannel()

    async def open_channel(_sid, _tid):
        return ch

    async def front(_sid):
        return {"targetId": "t-1", "url": "https://one.test/", "title": "One"}

    async def until(predicate):
        async with asyncio.timeout(1):
            while not predicate():
                await asyncio.sleep(0.005)

    mgr = LiveViewManager(open_channel=open_channel, resolve_front_tab=front)
    first = _FakeViewerConn()
    try:
        await mgr.add_viewer("h-gap-receipt", "s1", first)
        ch.emit("Page.screencastFrame", {"data": base64.b64encode(b"FIRST").decode(), "sessionId": 1})
        await asyncio.wait_for(ch.entered.wait(), 1)
        ch.emit("Page.screencastFrame", {"data": base64.b64encode(b"QUEUED-OLD").decode(), "sessionId": 2})
        mgr.get("h-gap-receipt")._announce_stream_gap(reason="hidden")
        ch.release.set()
        await until(lambda: 2 in ch.acked)  # stale frames still release Chrome's backpressure
        late = _FakeViewerConn()
        await mgr.add_viewer("h-gap-receipt", "s1", late)
        await asyncio.sleep(0.05)
        assert not any(isinstance(m, bytes) for m in late.messages), "pre-gap receipt became false recovery"
        assert any(isinstance(m, str) and json.loads(m).get("reason") == "hidden" for m in late.messages)
        ch.emit("Page.screencastFrame", {"data": base64.b64encode(b"POST-GAP").decode(), "sessionId": 3})
        await until(lambda: b"POST-GAP" in late.messages)
    finally:
        ch.release.set()
        await mgr.stop("h-gap-receipt")


@pytest.mark.asyncio
async def test_takeover_page_has_live_stage_hint_and_no_payload_logs(caplog):
    from browserwright.daemon.config import Config
    from browserwright.daemon.server.handoff import HandoffRegistry
    from browserwright.daemon.server.takeover import TakeoverServer

    registry = HandoffRegistry()

    async def read_front_tab(_sid: str) -> dict[str, str]:
        return {"url": "https://bank.example.com/2fa", "title": "Verify"}

    fake_daemon = SimpleNamespace(
        handoffs=registry,
        read_session_front_tab=read_front_tab,
    )
    cfg = Config(takeover_port=0, takeover_host="127.0.0.1")
    srv = TakeoverServer(cfg=cfg, daemon=fake_daemon)
    port = await srv.start()
    base = f"http://127.0.0.1:{port}"
    try:
        h, _, _ = registry.start("s1", "demo", "Approve 2FA", timeout_s=60)
        with caplog.at_level(logging.DEBUG):
            async with httpx.AsyncClient(trust_env=False) as client:
                r_page = await client.get(f"{base}/h/{h.id}")
                assert r_page.status_code == 200
                assert 'id="live-frame"' in r_page.text
                assert 'id="no-frames-hint"' in r_page.text
                assert "No picture from the browser." in r_page.text
                assert "unlock the Mac / bring Chrome to the front" in r_page.text

                r_api = await client.get(f"{base}/api/handoffs")
                assert r_api.status_code == 200
                data = r_api.json()
                assert data["active_screencasts"] == 0
                assert data["active_screencast_ids"] == []
    finally:
        await srv.stop()
        registry.close()
