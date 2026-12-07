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

    async def send(self, method, params=None, *, timeout=10):
        params = params or {}
        if method == "Input.insertText":
            self.insert_started.set()
            if self.release is not None:
                await self.release.wait()
            await asyncio.sleep(0.02)
            self.delivered.append(params["text"])
            # Browser metadata changes are observed through the channel; hand
            # back snapshots the shown tab rather than the ledger's anchor.
            self.emit("Target.targetInfoChanged", {"targetInfo": {
                "targetId": self.target_id, "url": f"https://example.test/{self.target_id}",
                "title": "".join(self.delivered),
            }})
            self.inserted.set()
        elif method == "Input.dispatchKeyEvent":
            self.keys.append(params)
        elif method == "Page.getFrameTree":
            return {"frameTree": {"frame": {"id": "main"}}}
        elif method == "Page.createIsolatedWorld":
            return {"executionContextId": 1}
        elif method == "Runtime.evaluate":
            return {"result": {"value": []}}
        return {}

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
            binding = {"targetId": tab["targetId"], "focusGen": tab.get("focusGen", 0)}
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
        assert error["message"] == "Tab changed, tap the field again"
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
        await ws.send(json.dumps({"type": "insert", "text": "fresh",
            "targetId": "b", "focusGen": tab["focusGen"]}))
        await asyncio.wait_for(pages["b"].inserted.wait(), 1)
        assert old_page.delivered == []
        assert pages["b"].delivered == ["fresh"]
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
        await receive(ws, lambda msg: msg.get("state") == "handed_back", timeout=1)
        assert old_page.delivered == []
