"""Review regressions for takeover input binding and bounded hand-back drain.

Exercise the real takeover WebSocket and registry against a slow page-channel
boundary; no browser or mocked internal queue is needed.
"""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
import websockets

from browserwright.daemon.config import Config
from browserwright.daemon.server.handoff import HandoffRegistry
from browserwright.daemon.server.takeover import TakeoverServer


class SlowPage:
    def __init__(self, target_id):
        self.target_id = target_id
        self.delivered = []
        self.keys = []
        self.subscribers = []
        self.release = None
        self.inserted = asyncio.Event()
        self.insert_started = asyncio.Event()
        self.fail_mouse = None
        self.mouse_gate = None
        self.mouse_entered = asyncio.Event()
        self.fail_insert = False
        self.fail_texts = set()
        self.focused = "previous-field"
        self.focused_type = "text"
        self.delivery_focus = []
        # A page that cancels mousedown: the click "succeeds" but focus stays.
        self.cancel_focus = False
        self.unknown_focus = False  # e.g. a cross-origin frame: can't tell
        self.watch_bound = None
        self.watch_after_input = False
        self.fail_keys = False

    async def send(self, method, params=None, *, timeout=10, guard=None):
        if guard is not None and not guard():
            raise RuntimeError("send guard rejected")
        params = params or {}
        if method == "Input.insertText":
            self.insert_started.set()
            if self.release is not None:
                await self.release.wait()
            if self.fail_insert or params["text"] in self.fail_texts:
                raise RuntimeError("fake insert failure")
            await asyncio.sleep(0.02)
            self.delivery_focus.append((params["text"], self.focused))
            self.delivered.append(params["text"])
            # Browser metadata changes are observed through the channel; hand
            # back snapshots the shown tab rather than the ledger's anchor.
            self.emit("Target.targetInfoChanged", {"targetInfo": {
                "targetId": self.target_id, "url": f"https://example.test/{self.target_id}",
                "title": "".join(self.delivered),
            }})
            self.inserted.set()
        elif method == "Input.dispatchMouseEvent":
            if params["type"] == "mousePressed":
                self.mouse_entered.set()
                if self.mouse_gate is not None:
                    await self.mouse_gate.wait()
            if params["type"] == self.fail_mouse:
                raise RuntimeError("fake focus failure")
            if params["type"] == "mouseReleased" and not self.cancel_focus:
                self.focused = f"field-at-{params['x']}"
        elif method == "Input.dispatchKeyEvent":
            if self.fail_keys:
                raise RuntimeError("fake key failure")
            self.keys.append(params)
            if params.get("key") == "Tab" and params.get("type") == "keyUp":
                self.focused = "next-field"
        elif method == "Page.getFrameTree":
            return {"frameTree": {"frame": {"id": "main"}}}
        elif method == "Page.createIsolatedWorld":
            return {"executionContextId": 1}
        elif method == "Page.getLayoutMetrics":
            return {"cssVisualViewport": {"pageX": 0, "pageY": 0}}
        elif method == "DOM.getNodeForLocation":
            return {"backendNodeId": 7}
        elif method == "DOM.resolveNode":
            return {"object": {"objectId": "hit"}}
        elif method == "Runtime.callFunctionOn":
            # The focus verdict for the last tap (see live_view.focus_verdict).
            if self.unknown_focus:
                return {"result": {"value": "unknown"}}
            return {"result": {"value": "match" if self.focused.startswith("field-at-") else "mismatch"}}
        elif method == "Runtime.evaluate":
            expr = params.get("expression", "")
            if "bw-focused-type" in expr:
                return {"result": {"value": self.focused_type}}
            if "__bwFocusWatch" in expr:
                return {"result": {"value": self._focus_watch(expr)}}
            return {"result": {"value": []}}
        return {}

    def _focus_watch(self, expr):
        # Mirrors live_view.FOCUS_WATCH_JS: bound field, follow focus moves
        # caused by our own input, revoke on any other change.
        if "w.bound = w.deep()" in expr:
            self.watch_bound, self.watch_after_input = self.focused, False
            return True
        if "const a = w.deep()" in expr:  # check-and-mark
            if self.focused != self.watch_bound:
                if not self.watch_after_input:
                    return False
                self.watch_bound = self.focused
            self.watch_after_input = True
            return True
        return True  # install

    def subscribe(self, callback):
        self.subscribers.append(callback)
        return lambda: self.subscribers.remove(callback)

    def emit(self, method, params):
        for callback in list(self.subscribers):
            callback({"method": method, "params": params})

    async def close(self):
        self.subscribers.clear()


@asynccontextmanager
async def takeover():
    pages = {}
    tabs = [{"targetId": "a", "url": "https://example.test/a", "title": "A"}]

    async def open_page(_sid, tid):
        page = SlowPage(tid)
        pages[tid] = page
        return page

    async def front(_sid):
        return dict(tabs[0])

    async def final(_sid):
        return {"url": tabs[0]["url"], "title": "".join(pages["a"].delivered)}

    async def list_tabs(_sid):
        return [dict(tab) for tab in tabs]

    registry = HandoffRegistry(read_front_tab=final)
    server = TakeoverServer(
        cfg=Config(takeover_port=0),
        daemon=SimpleNamespace(
            handoffs=registry,
            read_session_front_tab=front,
            resolve_session_front_tab=front,
            open_session_page_channel=open_page,
            list_session_tabs=list_tabs,
        ),
    )
    await server.start()
    handoff, _, _ = registry.start("s", "test", "input", timeout_s=60)
    try:
        async with websockets.connect(
            f"ws://127.0.0.1:{server.port}/h/{handoff.id}/ws", proxy=None,
        ) as ws:
            tab = await receive(ws, lambda msg: msg.get("type") == "tab")
            binding = await request_binding(ws, {"targetId": tab["targetId"], "focusGen": tab.get("focusGen", 0)}, 1)
            yield server, registry, handoff, ws, pages, tabs, binding
    finally:
        await server.stop()
        await registry.aclose()


async def receive(ws, predicate, timeout=5):
    async with asyncio.timeout(timeout):
        while True:
            msg = json.loads(await ws.recv())
            if predicate(msg):
                return msg


async def request_binding(ws, context, request_id):
    await ws.send(json.dumps({"type": "bind", "requestId": request_id,
        "targetId": context["targetId"], "focusGen": context["focusGen"]}))
    result = await receive(ws, lambda msg: msg.get("type") == "binding" and msg.get("requestId") == request_id)
    return {"targetId": result["targetId"], "focusGen": result["focusGen"], "bindingId": result["bindingId"]}


@pytest.mark.parametrize("action,state", [("handback", "handed_back"), ("decline", "declined")])
async def test_accepted_text_is_drained_before_ending_handoff(action, state):
    async with takeover() as (_server, _registry, handoff, ws, pages, _tabs, binding):
        for text in "abc":
            await ws.send(json.dumps({"type": "insert", "text": text, **binding}))
        await ws.send(json.dumps({"type": action}))
        await receive(ws, lambda msg: msg.get("type") == "state" and msg["state"] != "pending")
        assert pages["a"].delivered == ["a", "b", "c"]
        assert handoff.state == state
        if action == "handback":
            assert handoff.final["title"] == "abc"


async def test_input_drain_timeout_stays_pending_and_can_be_retried():
    async with takeover() as (_server, _registry, handoff, ws, pages, _tabs, binding):
        pages["a"].release = asyncio.Event()
        await ws.send(json.dumps({"type": "insert", "text": "a", **binding}))
        await ws.send(json.dumps({"type": "handback"}))
        error = await receive(ws, lambda msg: msg.get("type") == "error", timeout=3)
        assert error["message"] == "Still sending input; try again"
        assert handoff.state == "pending"
        pages["a"].release.set()
        await asyncio.wait_for(pages["a"].inserted.wait(), 1)
        await ws.send(json.dumps({"type": "handback"}))
        await receive(ws, lambda msg: msg.get("state") == "handed_back")
        assert pages["a"].delivered == ["a"]


@pytest.mark.parametrize("change", ["switch", "navigation"])
async def test_old_proxy_binding_cannot_insert_or_press_keys_in_a_new_focus_generation(change):
    async with takeover() as (server, _registry, handoff, ws, pages, tabs, binding):
        live = server.live_views.get(handoff.id)
        if change == "switch":
            tabs.append({"targetId": "b", "url": "https://example.test/b", "title": "B"})
            await live.refresh_tabs()
        else:
            pages["a"].emit("Page.frameNavigated", {"frame": {"id": "main", "url": "https://example.test/new"}})
        tab = await receive(ws, lambda msg: msg.get("type") == "tab")
        fresh = {"targetId": tab["targetId"], "focusGen": tab.get("focusGen", 0)}
        await ws.send(json.dumps({"type": "insert", "text": "stale", **binding}))
        await ws.send(json.dumps({"type": "key", "key": "Enter", **binding}))
        await asyncio.sleep(0.1)
        shown = pages[tab["targetId"]]
        assert shown.delivered == []
        assert shown.keys == []
        assert fresh["focusGen"] > binding["focusGen"]
        error = await receive(ws, lambda msg: msg.get("type") == "error")
        assert error["message"] == "Focus moved; tap the field again"
        fresh = await request_binding(ws, fresh, 2)
        await ws.send(json.dumps({"type": "insert", "text": "fresh", **fresh}))
        await asyncio.wait_for(shown.inserted.wait(), 1)
        assert shown.delivered == ["fresh"]


async def test_retired_focus_does_not_block_new_tab_input_or_handback():
    async with takeover() as (server, _registry, _handoff, ws, pages, tabs, binding):
        old_page = pages["a"]
        old_page.release = asyncio.Event()
        await ws.send(json.dumps({"type": "insert", "text": "old", **binding}))
        await asyncio.wait_for(old_page.insert_started.wait(), 1)
        tabs.append({"targetId": "b", "url": "https://example.test/b", "title": "B"})
        await server.live_views.get(_handoff.id).refresh_tabs()
        tab = await receive(ws, lambda msg: msg.get("type") == "tab" and msg["targetId"] == "b")
        fresh = await request_binding(ws, {"targetId": "b", "focusGen": tab["focusGen"]}, 2)
        await ws.send(json.dumps({"type": "insert", "text": "fresh", **fresh}))
        await asyncio.wait_for(pages["b"].inserted.wait(), 1)
        assert old_page.delivered == []
        assert pages["b"].delivered == ["fresh"]
        # "old" was accepted and dropped: input on B doesn't prove it arrived.
        await ws.send(json.dumps({"type": "handback"}))
        await receive(ws, lambda msg: msg.get("code") == "undelivered_input", timeout=1)
        await ws.send(json.dumps({"type": "handback"}))
        await receive(ws, lambda msg: msg.get("state") == "handed_back", timeout=1)


async def test_withdrawn_shown_tab_retires_its_input_without_waiting_for_a_heal():
    async with takeover() as (server, _registry, handoff, ws, pages, tabs, binding):
        live = server.live_views.get(handoff.id)
        live._tab_poll_task.cancel()  # this test owns membership refresh/healing
        old_page = pages["a"]
        old_page.release = asyncio.Event()
        await ws.send(json.dumps({"type": "insert", "text": "old", **binding}))
        await asyncio.wait_for(old_page.insert_started.wait(), 1)
        tabs.clear()
        with pytest.raises(ValueError):
            await live.switch_to_session_tab("a")
        await ws.send(json.dumps({"type": "handback"}))
        await receive(ws, lambda msg: msg.get("code") == "undelivered_input", timeout=1)
        assert handoff.state == "pending"
        await ws.send(json.dumps({"type": "handback"}))
        await receive(ws, lambda msg: msg.get("state") == "handed_back", timeout=1)
        assert old_page.delivered == []
