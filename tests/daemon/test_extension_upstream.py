"""ExtensionUpstream adapter tests (v0.4).

Verifies CDP→relay translation, Target.* interception, unsupported
Browser.* surfacing as -32601, and event fan-in from the relay back through
`on_frame`.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import AsyncIterator

import pytest
import websockets

from browserwright.daemon.server.extension_upstream import (
    ExtensionUpstream, _tab_id_from_session_id, _tab_id_from_target_id,
)
from browserwright.daemon.server.relay import RelayServer

@asynccontextmanager
async def _relay_running() -> AsyncIterator[RelayServer]:
    relay = RelayServer(port=0)
    await relay.start()
    try:
        yield relay
    finally:
        await relay.stop()


class _MockExtension:
    def __init__(self):
        self.ws: websockets.ClientConnection | None = None
        self.received: list[dict] = []
        self.recv_task: asyncio.Task | None = None
        self._inbox: asyncio.Queue[dict] = asyncio.Queue()

    async def connect(self, port: int, *, install_id: str = "test-ext-1") -> None:
        self.ws = await websockets.connect(
            f"ws://127.0.0.1:{port}/", compression=None)
        await self.ws.send(json.dumps({
            "type": "hello",
            "installId": install_id,
            "browser": "chrome",
            "version": "120.0.0.0",
        }))
        self.recv_task = asyncio.create_task(self._reader())

    async def _reader(self) -> None:
        assert self.ws is not None
        try:
            async for raw in self.ws:
                if isinstance(raw, (str, bytes)):
                    text = raw if isinstance(raw, str) else raw.decode()
                    msg = json.loads(text)
                    if msg.get("type") == "ping":
                        await self.ws.send(json.dumps({
                            "type": "pong",
                            "ts": msg.get("ts"),
                        }))
                        continue
                    if msg.get("type") == "helloAck":
                        continue
                    self.received.append(msg)
                    await self._inbox.put(msg)
        except websockets.exceptions.ConnectionClosed:
            pass

    async def next_command(self, *, timeout: float = 2.0) -> dict:
        return await asyncio.wait_for(self._inbox.get(), timeout=timeout)

    async def respond(
        self, cmd_id: int, *, result: dict | None = None,
        error: dict | None = None,
    ) -> None:
        assert self.ws is not None
        msg: dict = {"type": "response", "id": cmd_id}
        if error is not None:
            msg["error"] = error
        else:
            msg["result"] = result or {}
        await self.ws.send(json.dumps(msg))

    async def push_event(
        self, *, tab_id: int, method: str, params: dict | None = None,
    ) -> None:
        assert self.ws is not None
        await self.ws.send(json.dumps({
            "type": "event",
            "tabId": tab_id,
            "method": method,
            "params": params or {},
        }))

    async def announce_attached(
        self, *, tab_id: int, url: str = "https://x/", title: str = "x",
    ) -> None:
        assert self.ws is not None
        await self.ws.send(json.dumps({
            "type": "attached",
            "tabId": tab_id,
            "targetInfo": {"url": url, "title": title},
        }))

    async def close(self) -> None:
        if self.ws is not None:
            await self.ws.close()
        if self.recv_task is not None:
            self.recv_task.cancel()

    async def wait_closed(self, *, timeout: float = 2.0) -> None:
        assert self.ws is not None
        await asyncio.wait_for(self.ws.wait_closed(), timeout=timeout)


# ---- helper: build a wired-up ExtensionUpstream -------------------------


@asynccontextmanager
async def _ext_upstream(
) -> AsyncIterator[tuple[RelayServer, ExtensionUpstream, list[dict], _MockExtension]]:
    """Yields (relay, upstream, captured_downstream_frames, mock_extension).

    `captured_downstream_frames` is what the upstream's `on_frame` callback
    received — i.e., everything the daemon would relay back to a client.
    """
    captured: list[dict] = []

    async def on_frame(text: str) -> None:
        captured.append(json.loads(text))

    async def on_close(reason: str) -> None:
        pass

    async with _relay_running() as relay:
        ext = _MockExtension()
        await ext.connect(relay.port)
        await relay.wait_ready(timeout=2.0)
        upstream = ExtensionUpstream(relay, on_frame, on_close)
        await upstream.open(timeout=2.0)
        try:
            yield relay, upstream, captured, ext
        finally:
            await upstream.close()
            await ext.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("preexisting", [False, True], ids=["created-by-call", "shared-before-call"])
async def test_rejected_page_channel_detaches_only_its_new_attachment(preexisting):
    async with _ext_upstream() as (relay, upstream, _captured, ext):
        if preexisting:
            await ext.announce_attached(tab_id=42)
            await asyncio.sleep(0.05)
        original = next((g for g in relay.list_ghost_targets() if g.tab_id == 42), None)
        checks = 0

        async def member(_sid, _target):
            nonlocal checks
            checks += 1
            return checks == 1  # ownership changed while attach was in flight

        upstream.target_belongs_to_session = member
        opened = asyncio.create_task(upstream.open_page_channel("s1", "ext-tab-42"))
        try:
            if not preexisting:
                attach = await ext.next_command()
                assert attach["type"] == "attach" and attach["tabId"] == 42
                await ext.respond(attach["id"], result={"targetInfo": {"url": "https://one.test/"}})
                detach = await ext.next_command(timeout=0.3)
                assert detach["type"] == "detach" and detach["tabId"] == 42
                await ext.respond(detach["id"])
            with pytest.raises(RuntimeError, match="does not belong"):
                await asyncio.wait_for(opened, 1)
            if preexisting:
                assert not any(m["type"] == "detach" for m in ext.received)
                assert next(g for g in relay.list_ghost_targets() if g.tab_id == 42) is original
            else:
                assert all(g.tab_id != 42 for g in relay.list_ghost_targets())
        finally:
            if not opened.done():
                opened.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await opened


@pytest.mark.asyncio
async def test_waiting_attach_cannot_reuse_a_page_channels_rejected_attachment():
    async with _ext_upstream() as (relay, upstream, _captured, ext):
        entered, release = asyncio.Event(), asyncio.Event()
        checks = 0

        async def member(_sid, _target):
            nonlocal checks
            checks += 1
            if checks == 1:
                return True
            entered.set()
            await release.wait()
            return False

        upstream.target_belongs_to_session = member
        opened = asyncio.create_task(upstream.open_page_channel("s1", "ext-tab-42"))
        waiting = None
        try:
            attach = await ext.next_command()
            await ext.respond(attach["id"], result={"targetInfo": {"url": "https://one.test/"}})
            await asyncio.wait_for(entered.wait(), 1)
            original = next(g for g in relay.list_ghost_targets() if g.tab_id == 42)
            waiting = asyncio.create_task(relay.attach_tab(42))
            await asyncio.sleep(0.01)
            release.set()
            detach = await ext.next_command(timeout=0.3)
            assert detach["type"] == "detach"
            await ext.respond(detach["id"])
            with pytest.raises(RuntimeError, match="does not belong"):
                await asyncio.wait_for(opened, 1)
            fresh_attach = await ext.next_command(timeout=0.3)
            assert fresh_attach["type"] == "attach"
            await ext.respond(fresh_attach["id"], result={"targetInfo": {"url": "https://two.test/"}})
            assert await asyncio.wait_for(waiting, 1) is not original
        finally:
            release.set()
            for task in (opened, waiting):
                if task is not None:
                    if not task.done():
                        task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await task


# ---- naming helpers (low-level) ------------------------------------------


def test_tab_id_extraction_helpers():
    assert _tab_id_from_target_id("ext-tab-42") == 42
    assert _tab_id_from_target_id("ext-tab-bad") is None
    assert _tab_id_from_target_id("FAKE-T") is None
    assert _tab_id_from_session_id("ext-sid-99-AABBCC") == 99
    assert _tab_id_from_session_id("regular-session") is None


# ---- Target.* interception ------------------------------------------------


@pytest.mark.asyncio
async def test_target_get_targets_returns_ghosts_from_relay():
    async with _ext_upstream() as (relay, upstream, captured, ext):
        await ext.announce_attached(tab_id=1, url="https://a/", title="A")
        await ext.announce_attached(tab_id=2, url="https://b/", title="B")
        # Give the relay a tick to ingest the announcements.
        await asyncio.sleep(0.05)

        await upstream.send_text(json.dumps({
            "id": 100, "method": "Target.getTargets",
        }))
        # The interception produces an immediate downstream frame.
        assert len(captured) == 1
        resp = captured[0]
        assert resp["id"] == 100
        target_ids = {ti["targetId"] for ti in resp["result"]["targetInfos"]}
        assert target_ids == {"ext-tab-1", "ext-tab-2"}


@pytest.mark.asyncio
async def test_stale_extension_connection_is_closed_and_request_retries(monkeypatch):
    async with _relay_running() as relay:
        monkeypatch.setattr("browserwright.daemon.server.relay.STALE_FRAME_AFTER", 0.01)
        monkeypatch.setattr("browserwright.daemon.server.relay.RECONNECT_WAIT_TIMEOUT", 2.0)
        ext1 = _MockExtension()
        await ext1.connect(relay.port, install_id="same-ext")
        await relay.wait_ready(timeout=2.0)
        await asyncio.sleep(0.03)

        async def reconnect():
            await ext1.wait_closed()
            ext2 = _MockExtension()
            await ext2.connect(relay.port, install_id="same-ext")
            cmd = await ext2.next_command()
            assert cmd["type"] == "queryGroup"
            await ext2.respond(cmd["id"], result={"groupId": 9, "tabs": []})
            return ext2

        reconnect_task = asyncio.create_task(reconnect())
        result = await relay.query_group_tabs(group_name="g", timeout=1.0)
        ext2 = await reconnect_task
        try:
            assert result == {"groupId": 9, "tabs": []}
            assert ext1.ws is not None and ext1.ws.close_code is not None
            active = relay._pick_active_extension()
            assert active is not None
            assert active.install_id == "same-ext"
        finally:
            await ext2.close()
            await ext1.close()


@pytest.mark.asyncio
async def test_live_extension_request_timeout_does_not_retry(monkeypatch):
    async with _relay_running() as relay:
        monkeypatch.setattr("browserwright.daemon.server.relay.RECONNECT_WAIT_TIMEOUT", 0.2)
        ext = _MockExtension()
        await ext.connect(relay.port, install_id="live-ext")
        await relay.wait_ready(timeout=2.0)

        try:
            with pytest.raises(asyncio.TimeoutError):
                await relay.query_group_tabs(group_name="g", timeout=0.01)
            await asyncio.sleep(0.05)
            assert len([
                msg for msg in ext.received
                if msg.get("type") == "queryGroup"
            ]) == 1
            active = relay._pick_active_extension()
            assert active is not None
            assert active.install_id == "live-ext"
        finally:
            await ext.close()


@pytest.mark.asyncio
async def test_target_attach_via_extension_returns_synthetic_session_id():
    async with _ext_upstream() as (relay, upstream, captured, ext):
        async def respond_attach():
            cmd = await ext.next_command()
            assert cmd["type"] == "attach"
            assert cmd["tabId"] == 7
            await ext.respond(cmd["id"], result={
                "targetInfo": {"url": "https://x/", "title": "X"},
            })

        responder = asyncio.create_task(respond_attach())
        await upstream.send_text(json.dumps({
            "id": 1, "method": "Target.attachToTarget",
            "params": {"targetId": "ext-tab-7"},
        }))
        await responder

        # Find the response (might not be at [0] if other things happened).
        resps = [m for m in captured if m.get("id") == 1]
        assert len(resps) == 1
        sid = resps[0]["result"]["sessionId"]
        assert sid.startswith("ext-sid-7-")


@pytest.mark.asyncio
async def test_target_attach_unknown_target_id_returns_invalid_params():
    async with _ext_upstream() as (relay, upstream, captured, ext):
        await upstream.send_text(json.dumps({
            "id": 1, "method": "Target.attachToTarget",
            "params": {"targetId": "ext-tab-not-a-number"},
        }))
        err = [m for m in captured if m.get("id") == 1][0]
        assert err["error"]["code"] == -32602


# ---- Browser.* unsupported -----------------------------------------------


@pytest.mark.asyncio
async def test_browser_crash_returns_method_not_found():
    """Spec §8.4: unsupported browser-level commands → -32601 with
    'method not implemented in extension backend'."""
    async with _ext_upstream() as (relay, upstream, captured, ext):
        await upstream.send_text(json.dumps({
            "id": 1, "method": "Browser.crash",
        }))
        err = [m for m in captured if m.get("id") == 1][0]
        assert err["error"]["code"] == -32601
        assert "extension backend" in err["error"]["message"]


@pytest.mark.asyncio
async def test_target_set_discover_targets_is_silent_ack():
    """The daemon's own setDiscoverTargets call during ensure_open must not
    crash on extension backend — we silently ack since the extension pushes
    ghost targets via its own `attached`/`detached` event stream."""
    async with _ext_upstream() as (relay, upstream, captured, ext):
        await upstream.send_text(json.dumps({
            "id": 1, "method": "Target.setDiscoverTargets",
            "params": {"discover": True},
        }))
        resp = [m for m in captured if m.get("id") == 1][0]
        assert resp["result"] == {}


# ---- session-scoped CDP forwarding ---------------------------------------


@pytest.mark.asyncio
async def test_session_scoped_command_forwarded_via_relay():
    """After Target.attachToTarget gives us a synthetic sessionId, sending a
    Page.navigate on that session translates to relay.send_cdp(tabId, ...)."""
    async with _ext_upstream() as (relay, upstream, captured, ext):
        # Step 1: attach via the upstream so we have a registered sessionId.
        async def respond_attach():
            cmd = await ext.next_command()
            await ext.respond(cmd["id"], result={
                "targetInfo": {"url": "https://x/", "title": "X"},
            })

        a = asyncio.create_task(respond_attach())
        await upstream.send_text(json.dumps({
            "id": 1, "method": "Target.attachToTarget",
            "params": {"targetId": "ext-tab-5"},
        }))
        await a
        attach_resp = [m for m in captured if m.get("id") == 1][0]
        sid = attach_resp["result"]["sessionId"]

        # Step 2: send a session-scoped command and expect the relay to
        # see a "command" frame for tab 5.
        async def respond_navigate():
            cmd = await ext.next_command()
            assert cmd["type"] == "command"
            assert cmd["tabId"] == 5
            assert cmd["method"] == "Page.navigate"
            await ext.respond(cmd["id"], result={"frameId": "F-100"})

        r = asyncio.create_task(respond_navigate())
        await upstream.send_text(json.dumps({
            "id": 2, "method": "Page.navigate",
            "sessionId": sid,
            "params": {"url": "https://destination/"},
        }))
        await r

        nav_resp = [m for m in captured if m.get("id") == 2][0]
        assert nav_resp["result"] == {"frameId": "F-100"}


@pytest.mark.asyncio
async def test_session_scoped_command_with_unknown_session_id_errors():
    async with _ext_upstream() as (relay, upstream, captured, ext):
        await upstream.send_text(json.dumps({
            "id": 1, "method": "Page.navigate",
            "sessionId": "totally-unknown",
            "params": {"url": "https://x/"},
        }))
        err = [m for m in captured if m.get("id") == 1][0]
        assert err["error"]["code"] == -32602


# ---- attach_active_tab (v0.5.4) ------------------------------------------


@pytest.mark.asyncio
async def test_attach_active_tab_returns_fabricated_session_id():
    """ExtensionUpstream.attach_active_tab() drives the relay's
    attach_active_tab and synthesises a sessionId in the same shape as
    Target.attachToTarget would. The session is registered in
    upstream._sessions so subsequent session-scoped commands route through
    the relay for the same tab."""
    async with _ext_upstream() as (relay, upstream, captured, ext):
        async def respond_attach_active():
            cmd = await ext.next_command()
            assert cmd["type"] == "attachActive"
            await ext.respond(cmd["id"], result={
                "tabId": 99,
                "url": "https://active.example/",
                "title": "Active",
            })

        r = asyncio.create_task(respond_attach_active())
        info = await upstream.attach_active_tab()
        await r

        assert info["tabId"] == 99
        assert info["url"] == "https://active.example/"
        assert info["title"] == "Active"
        assert info["targetId"] == "ext-tab-99"
        sid = info["sessionId"]
        assert sid.startswith("ext-sid-99-")
        # The session is registered so a follow-up Page.navigate routes via
        # the relay to tabId=99 (matches the standard attach behaviour).
        assert upstream._sessions.get(sid) == 99


# ---- event push-back through on_frame ------------------------------------


@pytest.mark.asyncio
async def test_extension_event_translated_to_cdp_frame_with_session_id():
    """When the extension pushes a `{"type":"event",...}` for a tab we have
    an open session on, ExtensionUpstream surfaces it as a CDP event with
    our synthetic sessionId substituted in.
    """
    async with _ext_upstream() as (relay, upstream, captured, ext):
        # Attach session.
        async def respond_attach():
            cmd = await ext.next_command()
            await ext.respond(cmd["id"], result={
                "targetInfo": {"url": "https://x/", "title": "X"},
            })

        a = asyncio.create_task(respond_attach())
        await upstream.send_text(json.dumps({
            "id": 1, "method": "Target.attachToTarget",
            "params": {"targetId": "ext-tab-9"},
        }))
        await a
        sid = [m for m in captured if m.get("id") == 1][0]["result"]["sessionId"]
        captured.clear()

        # Push an event.
        await ext.push_event(
            tab_id=9, method="Page.loadEventFired",
            params={"timestamp": 12.34})
        # Tick.
        for _ in range(20):
            if captured:
                break
            await asyncio.sleep(0.02)

        assert len(captured) == 1
        evt = captured[0]
        assert evt["method"] == "Page.loadEventFired"
        assert evt["sessionId"] == sid
        assert evt["params"]["timestamp"] == 12.34


# ---- Phase B: open_background_tab + close_tab ------------------------------


@pytest.mark.asyncio
async def test_open_background_tab_returns_fabricated_session():
    """upstream.open_background_tab fans out to relay.create_background_tab
    and surfaces the synthetic sessionId + tabId + groupId."""
    async with _ext_upstream() as (relay, upstream, captured, ext):

        async def respond():
            cmd = await ext.next_command()
            assert cmd["type"] == "createTab"
            assert cmd["url"] == "https://example.com/"
            assert cmd["groupName"] == "Agent"
            assert "skipPostAttachCommands" not in cmd
            await ext.respond(cmd["id"], result={
                "tabId": 12,
                "url": "https://example.com/",
                "title": "Example",
                "groupId": 4,
            })

        r = asyncio.create_task(respond())
        result = await upstream.open_background_tab(
            "https://example.com/", group_name="Agent")
        await r

        assert result["targetId"] == "ext-tab-12"
        assert result["tabId"] == 12
        assert result["url"] == "https://example.com/"
        assert result["title"] == "Example"
        assert result["groupId"] == 4
        sid = result["sessionId"]
        assert sid.startswith("ext-sid-12-")
        # Session is registered for future relay routing.
        assert upstream._sessions[sid] == 12


@pytest.mark.asyncio
async def test_open_background_tab_can_skip_post_attach_commands():
    async with _ext_upstream() as (_relay, upstream, _captured, ext):

        async def respond():
            cmd = await ext.next_command()
            assert cmd["type"] == "createTab"
            assert cmd["skipPostAttachCommands"] is True
            await ext.respond(cmd["id"], result={
                "tabId": 12,
                "url": "https://example.com/",
                "title": "Example",
                "groupId": 4,
            })

        r = asyncio.create_task(respond())
        await upstream.open_background_tab(
            "https://example.com/",
            group_name="Agent",
            skip_post_attach_commands=True,
        )
        await r


@pytest.mark.asyncio
async def test_close_tab_removes_session():
    """upstream.close_tab pops the upstream sessionId mapping after the relay
    has confirmed the chrome.tabs.remove call."""
    async with _ext_upstream() as (relay, upstream, captured, ext):
        # First open a background tab so we have a sessionId to close.
        async def respond_create():
            cmd = await ext.next_command()
            await ext.respond(cmd["id"], result={
                "tabId": 21, "url": "https://x/", "title": "x", "groupId": 1,
            })

        c = asyncio.create_task(respond_create())
        opened = await upstream.open_background_tab("https://x/", group_name="Agent")
        await c
        sid = opened["sessionId"]
        assert sid in upstream._sessions

        async def respond_close():
            cmd = await ext.next_command()
            assert cmd["type"] == "closeTab"
            assert cmd["tabId"] == 21
            await ext.respond(cmd["id"], result={"ok": True, "tabId": 21})

        cl = asyncio.create_task(respond_close())
        result = await upstream.close_tab(sid)
        await cl

        assert result == {"ok": True, "tabId": 21}
        assert sid not in upstream._sessions


@pytest.mark.asyncio
async def test_close_tab_unknown_session_raises_value_error():
    async with _ext_upstream() as (relay, upstream, captured, ext):
        with pytest.raises(ValueError):
            await upstream.close_tab("not-a-real-session-id")


@pytest.mark.asyncio
async def test_relay_close_failure_propagates_and_preserves_ghost(monkeypatch):
    async with _ext_upstream() as (relay, _upstream, _captured, ext):
        await ext.announce_attached(tab_id=22, url="https://still-open/")
        await asyncio.sleep(0.05)

        async def fail_request(*args, **kwargs):
            raise RuntimeError("chrome.tabs.remove failed")

        monkeypatch.setattr(relay, "_request", fail_request)
        with pytest.raises(RuntimeError, match="chrome.tabs.remove failed"):
            await relay.close_tab(22)
        assert any(g.tab_id == 22 for g in relay.list_ghost_targets())


@pytest.mark.asyncio
async def test_upstream_close_failure_preserves_session_binding():
    class _FailingRelay:
        port = 19989

        async def close_tab(self, tab_id, **_kwargs):
            raise RuntimeError(f"close failed for {tab_id}")

    async def _noop(_value):
        return None

    upstream = ExtensionUpstream(_FailingRelay(), _noop, _noop)
    upstream.register_session(23, "ext-sid-23-known")

    with pytest.raises(RuntimeError, match="close failed"):
        await upstream.close_tab("ext-sid-23-known")
    assert upstream.resolve_tab_id("ext-sid-23-known") == 23


# ---- tab-group = browser: groupId binding + close-whole-group -------------


async def _open_in_group(upstream, ext, url, tab_id, group_id, session_id):
    async def respond():
        cmd = await ext.next_command()
        await ext.respond(cmd["id"], result={
            "tabId": tab_id, "url": url, "title": "t", "groupId": group_id,
        })
    r = asyncio.create_task(respond())
    out = await upstream.open_background_tab(url, group_name="Agent",
                                            session_id=session_id)
    await r
    return out


@pytest.mark.asyncio
async def test_sessions_bind_distinct_groups():
    """Each session binds to its own durable groupId (the session = group);
    there is no _owned/_borrowed bookkeeping anymore."""
    async with _ext_upstream() as (relay, upstream, captured, ext):
        await _open_in_group(upstream, ext, "https://a/", 10, 100, "A")
        await _open_in_group(upstream, ext, "https://b/", 20, 200, "B")
        assert upstream._groups["A"] == 100
        assert upstream._groups["B"] == 200
        # owned/borrowed sets are gone entirely.
        assert not hasattr(upstream, "_owned")
        assert not hasattr(upstream, "_borrowed")


@pytest.mark.asyncio
async def test_attach_active_adopts_into_group():
    """attach_active = adopt: the focused tab is moved into the session's group
    and the returned groupId is bound to the session (no borrowed flag)."""
    async with _ext_upstream() as (relay, upstream, captured, ext):
        async def respond_attach():
            cmd = await ext.next_command()
            assert cmd["type"] == "attachActive"
            await ext.respond(cmd["id"], result={
                "tabId": 77, "url": "https://focused/", "title": "F",
                "groupId": 55})
        r = asyncio.create_task(respond_attach())
        info = await upstream.attach_active_tab(session_id="A", group_name="A")
        await r
        assert info["tabId"] == 77
        assert info["groupId"] == 55
        assert upstream._groups["A"] == 55


@pytest.mark.asyncio
async def test_end_session_closes_whole_group(monkeypatch):
    """DECIDED: end_session closes the WHOLE group — every member tab resolved
    from live membership — and `kept` is always empty (no borrowed)."""
    record = {
        "id": "A", "name": "Agent",
        "runtime": {},
    }
    monkeypatch.setattr(
        "browserwright.session_registry.get", lambda _session_id: record)

    def update(_session_id, **fields):
        record.update(fields)
        return record

    monkeypatch.setattr("browserwright.session_registry.update", update)

    async with _ext_upstream() as (relay, upstream, captured, ext):
        await _open_in_group(upstream, ext, "https://a/", 30, 300, "A")

        async def responder():
            # end_session re-resolves live membership via queryGroup, then
            # closes each member.
            q = await ext.next_command()
            assert q["type"] == "queryGroup"
            assert q["groupName"] == "Agent-BWA"  # the title IS the binding
            await ext.respond(q["id"], result={
                "groupId": 300,
                "tabs": [
                    {"tabId": 30, "url": "https://a/", "title": "t",
                     "active": True, "lastAccessed": 2},
                    {"tabId": 31, "url": "https://b/", "title": "t",
                     "active": False, "lastAccessed": 1},
                ],
            })
            for _ in range(2):
                c = await ext.next_command()
                assert c["type"] == "closeTab"
                await ext.respond(c["id"], result={"ok": True, "tabId": c["tabId"]})

        r = asyncio.create_task(responder())
        result = await upstream.end_session("A")  # group 300 is bound to "A"
        await r

        assert sorted(result["closed"]) == [30, 31]
        assert result["kept"] == []
        assert "A" not in upstream._groups


@pytest.mark.asyncio
async def test_reconnect_invalidates_live_group_fast_path(monkeypatch):
    """A reconnect retires the cached numeric binding; the title re-resolves it.

    Chrome reassigns group ids across a browser restart, so the id cached from
    the previous connection can point at a stranger's group. The adapter must
    not reuse it — it re-asks by title, and whatever id currently carries this
    session's title is the group (ADR-0009).
    """
    asked: list[str | None] = []

    class _ReconnectedRelay:
        port = 19989
        connection_generation = 1

        def reset_session_announce(self, _session_id):
            return None

        async def query_group_tabs(self, group_name=None, *, timeout=10.0):
            asked.append(group_name)
            # Behaves like the extension: only a title match is our group.
            if group_name != "Agent-BWA":
                return {"groupId": -1, "tabs": []}
            return {"groupId": 250, "groupTitle": group_name,
                    "tabs": [{"tabId": 99}]}

        async def create_background_tab(self, url, *, group_name, **kwargs):
            return SimpleNamespace(
                tab_id=41, target_id="ext-tab-41", url=url, title="new",
                group_id=250)

    record = {
        "id": "A",
        "name": "Agent",
        "runtime": {"current_target_id": "ext-tab-10"},
    }
    monkeypatch.setattr(
        "browserwright.session_registry.get", lambda _session_id: record)
    monkeypatch.setattr(
        "browserwright.session_registry.update",
        lambda _sid, **f: (record.update(f), record)[1])
    monkeypatch.setattr("browserwright.session_registry.list_all", lambda: [])

    async def _noop(_value):
        return None

    relay = _ReconnectedRelay()
    upstream = ExtensionUpstream(relay, _noop, _noop)
    upstream._bind_group("A", 100)   # id cached on the OLD connection
    relay.connection_generation = 2  # ...which this reconnect retires

    result = await upstream.open_background_tab(
        "https://new/", group_name="Agent", session_id="A")

    # No pre-resolve round trip: the daemon sends the title and the extension
    # does the lookup, so the stale id 100 is never consulted, let alone reused.
    assert asked == []
    assert result["groupId"] == 250
    assert upstream._groups["A"] == 250, "the live id replaces the stale one"


@pytest.mark.asyncio
async def test_concurrent_first_opens_share_one_group_across_adapters(monkeypatch):
    calls: list[str | None] = []
    groups_by_title: dict[str, int] = {}

    class _ConcurrentRelay:
        port = 19989

        def reset_session_announce(self, _session_id):
            return None

        async def create_background_tab(self, url, *, group_name,
                                        background,
                                        skip_post_attach_commands,
                                        expected_generation=None):
            calls.append(group_name)
            await asyncio.sleep(0)
            # Like the extension: one group per title, created on first use.
            final_group = groups_by_title.setdefault(
                group_name, 100 + len(groups_by_title))
            tab_id = 40 + len(calls)
            return SimpleNamespace(
                tab_id=tab_id, target_id=f"ext-tab-{tab_id}", url=url,
                title="new", group_id=final_group)

    record = {"id": "A", "name": "Agent", "runtime": {}}
    monkeypatch.setattr(
        "browserwright.session_registry.get", lambda _sid: record)
    monkeypatch.setattr(
        "browserwright.session_registry.update",
        lambda _sid, **f: (record.update(f), record)[1])

    async def _noop(_value):
        return None

    owner = ExtensionUpstream(_ConcurrentRelay(), _noop, _noop)
    facade_adapter = ExtensionUpstream(
        _ConcurrentRelay(), _noop, _noop, group_owner=owner)
    first, second = await asyncio.gather(
        owner.open_background_tab(
            "https://one/", group_name="Agent", session_id="A"),
        facade_adapter.open_background_tab(
            "https://two/", group_name="Agent", session_id="A"),
    )

    # Both adapters carry the session's title, so the extension lands them in
    # the same group — the shared lock no longer has to thread an id through.
    assert calls == ["Agent-BWA", "Agent-BWA"]
    assert first["groupId"] == second["groupId"]


@pytest.mark.asyncio
async def test_recover_session_reattaches_tabs_and_rebuilds_state(monkeypatch):
    """recover_session queries the group, re-attaches each tab, rebuilds
    _sessions/_owned/_groups, and returns the representative target."""
    async with _ext_upstream() as (relay, upstream, captured, ext):
        async def responder():
            # 1) queryGroup
            q = await ext.next_command()
            assert q["type"] == "queryGroup"
            # ADR-0009: recovery asks by title, which is what makes it work
            # across a browser restart — the numeric id would not have survived.
            assert q["groupName"] == "Recovery-BWbs-session-1"
            await ext.respond(q["id"], result={
                "groupId": 9,
                "groupTitle": "Recovery",
                "tabs": [
                    {"tabId": 50, "url": "https://a/", "title": "A",
                     "active": False, "lastAccessed": 100},
                    {"tabId": 51, "url": "https://b/", "title": "B",
                     "active": True, "lastAccessed": 300},
                ],
            })
            # 2) attach for each tab (order may vary; just ack twice).
            for _ in range(2):
                a = await ext.next_command()
                assert a["type"] == "attach"
                await ext.respond(a["id"], result={
                    "targetInfo": {"url": "", "title": ""}})

        monkeypatch.setattr(
            "browserwright.session_registry.get",
            lambda session_id: {
                "id": session_id,
                "name": "Recovery",
                "runtime": {
                    "group_id": 9,
                    "current_target_id": "ext-tab-50",
                },
            },
        )
        monkeypatch.setattr(
            "browserwright.session_registry.list_all", lambda: [])
        r = asyncio.create_task(responder())
        result = await upstream.recover_session("bs-session-1")
        await r

        assert sorted(result["recovered"]) == [50, 51]
        assert result["groupId"] == 9
        # representative = max lastAccessed = tab 51
        assert result["tabId"] == 51
        assert result["targetId"] == "ext-tab-51"
        assert result["sessionId"].startswith("ext-sid-51-")
        # state rebuilt: the session is re-bound to the recovered groupId and
        # each tab gets a fabricated CDP session (membership is the truth).
        assert upstream._groups["bs-session-1"] == 9
        assert set(upstream._sessions.values()) >= {50, 51}


@pytest.mark.asyncio
async def test_recover_session_empty_group_raises(monkeypatch):
    async with _ext_upstream() as (relay, upstream, captured, ext):
        _ledger(monkeypatch, "bs-x", "Gone")

        async def responder():
            q = await ext.next_command()
            await ext.respond(q["id"], result={"groupId": -1, "tabs": []})

        r = asyncio.create_task(responder())
        with pytest.raises((RuntimeError, ValueError)):
            await upstream.recover_session("bs-x")
        await r



def _ledger(monkeypatch, session_id, name):
    """Give a session a ledger row so `session_group_title` can derive its
    group title. ADR-0009 makes the row a precondition for every group
    operation — in production `session new --name` guarantees one."""
    record = {"id": session_id, "name": name, "runtime": {}}
    monkeypatch.setattr(
        "browserwright.session_registry.get",
        lambda sid, _r=record: _r if sid == session_id else None)
    monkeypatch.setattr(
        "browserwright.session_registry.update",
        lambda sid, **f: (record.update(f), record)[1])
    return record

@pytest.mark.asyncio
async def test_scoped_target_infos_filters_ghosts_to_session_group(monkeypatch):
    """#2: scoped_target_infos returns CDP target infos only for ghosts whose
    tab is a live member of the session's group — another session's attached
    tab (ext-tab-2) is excluded. This is the source-of-truth filter that makes
    sessions mutually invisible at enumeration."""
    async with _ext_upstream() as (relay, upstream, captured, ext):
        await ext.announce_attached(tab_id=1, url="https://a/", title="A")
        await ext.announce_attached(tab_id=2, url="https://b/", title="B")
        await asyncio.sleep(0.05)

        _ledger(monkeypatch, "A", "Agent")
        upstream._bind_group("A", 100)  # session A's browser = groupId 100

        async def respond_query():
            cmd = await ext.next_command()
            assert cmd["type"] == "queryGroup"
            assert cmd.get("groupName") == "Agent-BWA"  # scoped by title
            await ext.respond(cmd["id"], result={
                "groupId": 100,
                "tabs": [{"tabId": 1, "url": "https://a/", "title": "A",
                          "active": True, "lastAccessed": 1}],
            })

        r = asyncio.create_task(respond_query())
        infos = await upstream.scoped_target_infos(session_id="A")
        await r
        assert {ti["targetId"] for ti in infos} == {"ext-tab-1"}


@pytest.mark.asyncio
async def test_scoped_target_infos_reports_live_url_not_stale_ghost(
    monkeypatch,
):
    """GH#116: a tab navigated after attach must enumerate with its LIVE url.

    The relay's per-tab record (GhostTarget) only captures url/title at
    create/attach time, so a tab parked on ``about:blank`` and then navigated
    is cached as ``about:blank`` forever. scoped_target_infos must take the
    url/title from the live group query, not that cache — otherwise
    ``session_tabs(include_internal=False)`` drops every navigated tab as
    internal and ``tabs()`` returns [] while real tabs exist.
    """
    async with _ext_upstream() as (relay, upstream, captured, ext):
        # Attached while still blank — the cache now says about:blank. It will
        # never be updated by the navigation that follows.
        await ext.announce_attached(tab_id=1, url="about:blank", title="")
        await asyncio.sleep(0.05)

        _ledger(monkeypatch, "A", "Agent")
        upstream._bind_group("A", 100)

        async def respond_query():
            cmd = await ext.next_command()
            assert cmd["type"] == "queryGroup"
            assert cmd.get("groupName") == "Agent-BWA"
            await ext.respond(cmd["id"], result={
                "groupId": 100,
                "tabs": [{"tabId": 1, "url": "https://landed.example/x",
                          "title": "Landed", "active": True,
                          "lastAccessed": 2}],
            })

        r = asyncio.create_task(respond_query())
        infos = await upstream.scoped_target_infos(session_id="A")
        await r

        assert len(infos) == 1
        assert infos[0]["targetId"] == "ext-tab-1"
        assert infos[0]["url"] == "https://landed.example/x"
        assert infos[0]["title"] == "Landed"


@pytest.mark.asyncio
async def test_end_session_refuses_to_treat_unknown_membership_as_empty():
    class _DisconnectedRelay:
        port = 19989
        connection_generation = 1
        # The extension socket is up; it is the membership answer that is
        # missing.
        is_ready = True

        async def query_group_tabs(self, group_name=None, *, timeout=10.0):
            return None

    async def _noop(_value):
        return None

    upstream = ExtensionUpstream(_DisconnectedRelay(), _noop, _noop)
    upstream._bind_group("A", 300)

    with pytest.raises(RuntimeError, match="membership.*unknown"):
        await upstream.end_session("A")

    assert upstream.group_for_session("A") == 300


@pytest.mark.asyncio
async def test_non_replayable_relay_request_does_not_use_replacement(monkeypatch):
    from browserwright.daemon.server.relay import _ExtensionConn

    class _BrokenConn:
        def __init__(self):
            self.sent: list[str] = []

        async def send(self, payload):
            self.sent.append(payload)
            raise ConnectionError("old epoch disappeared")

        async def close(self, **_kwargs):
            return None

    relay = RelayServer(port=0)
    conn = _BrokenConn()
    ext = _ExtensionConn(conn=conn)
    ext.install_id = "same-install"
    ext.hello_received.set()
    relay._extensions[ext.install_id] = ext

    async def forbidden_retry(*_args, **_kwargs):
        raise AssertionError("write request crossed into a replacement epoch")

    monkeypatch.setattr(relay, "_retry_request_on_replacement", forbidden_retry)

    with pytest.raises(ConnectionError, match="not retried"):
        await relay.create_background_tab("https://example.test/")
    assert len(conn.sent) == 1


@pytest.mark.asyncio
async def test_stale_preflight_does_not_send_write_on_replacement(monkeypatch):
    from browserwright.daemon.server.relay import _ExtensionConn

    class _Conn:
        def __init__(self):
            self.sent: list[str] = []

        async def send(self, payload):
            self.sent.append(payload)

        async def close(self, **_kwargs):
            return None

    relay = RelayServer(port=0)
    old = _ExtensionConn(conn=_Conn())
    replacement = _ExtensionConn(conn=_Conn())
    old.install_id = replacement.install_id = "same-install"
    old.hello_received.set()
    replacement.hello_received.set()
    relay._extensions[old.install_id] = old

    async def replace(_ext, **_kwargs):
        return replacement

    monkeypatch.setattr(relay, "_ensure_extension_fresh", replace)

    with pytest.raises(ConnectionError, match="not sent on the replacement"):
        await relay.create_background_tab("https://example.test/")
    assert replacement.conn.sent == []


@pytest.mark.asyncio
async def test_validated_generation_refuses_write_before_send():
    from browserwright.daemon.server.relay import _ExtensionConn

    class _Conn:
        def __init__(self):
            self.sent: list[str] = []

        async def send(self, payload):
            self.sent.append(payload)

    relay = RelayServer(port=0)
    ext = _ExtensionConn(conn=_Conn())
    ext.install_id = "install"
    ext.hello_received.set()
    relay._extensions[ext.install_id] = ext
    relay._connection_generation = 2

    with pytest.raises(ConnectionError, match="ownership validation"):
        await relay.close_tab(7, expected_generation=1)
    assert ext.conn.sent == []


@pytest.mark.asyncio
async def test_attach_target_carries_validation_generation_to_relay():
    class ReconnectingRelay:
        port = 19989

        def __init__(self):
            self.connection_generation = 7
            self.expected_generation = None

        async def attach_tab(
            self, tab_id, *, expected_generation, timeout=5.0,
        ):
            assert tab_id == 42
            self.expected_generation = expected_generation
            self.connection_generation += 1
            if expected_generation != self.connection_generation:
                raise ConnectionError("generation changed before attach")

    async def noop(_value):
        return None

    relay = ReconnectingRelay()
    upstream = ExtensionUpstream(relay, noop, noop)

    with pytest.raises(ConnectionError, match="generation changed"):
        await upstream.attach_target(42)

    assert relay.expected_generation == 7
    assert upstream.session_for_tab(42) is None


@pytest.mark.asyncio
async def test_group_query_timeout_is_end_to_end_across_stale_preflight(
    monkeypatch,
):
    from browserwright.daemon.server.relay import _ExtensionConn

    class _Conn:
        async def send(self, _payload):
            return None

    relay = RelayServer(port=0)
    old = _ExtensionConn(conn=_Conn())
    replacement = _ExtensionConn(conn=_Conn())
    old.install_id = replacement.install_id = "install"
    old.hello_received.set()
    replacement.hello_received.set()
    relay._extensions[old.install_id] = old

    async def delayed_preflight(_ext, **_kwargs):
        await asyncio.sleep(0.03)
        return replacement

    remaining: list[float] = []

    async def capture_request(_ext, _body, *, timeout, **_kwargs):
        remaining.append(timeout)
        raise asyncio.TimeoutError

    monkeypatch.setattr(relay, "_ensure_extension_fresh", delayed_preflight)
    monkeypatch.setattr(relay, "_request", capture_request)
    with pytest.raises(asyncio.TimeoutError):
        await relay.query_group_tabs(group_name="g", timeout=0.04)
    assert 0 < remaining[0] < 0.02


@pytest.mark.asyncio
async def test_end_session_stops_writes_at_generation_boundary(monkeypatch):
    record = {
        "id": "A", "name": "Agent",
        "runtime": {"group_id": 300, "current_target_id": "ext-tab-1"},
    }
    monkeypatch.setattr(
        "browserwright.session_registry.get", lambda _session_id: record)
    monkeypatch.setattr(
        "browserwright.session_registry.update",
        lambda _session_id, **fields: record.update(fields) or record)

    class _Relay:
        port = 19989
        connection_generation = 1
        is_ready = True

        def __init__(self):
            self.sent: list[int] = []

        async def query_group_tabs(self, group_name=None, *, timeout=10.0):
            return {"groupId": 100, "groupTitle": "Agent",
                    "tabs": [{"tabId": 1}, {"tabId": 2}]}

        async def close_tab(self, tab_id, *, expected_generation=None,
                            timeout=5.0):
            if expected_generation != self.connection_generation:
                raise ConnectionError("generation boundary")
            self.sent.append(tab_id)
            self.connection_generation += 1

    async def _noop(_value):
        return None

    relay = _Relay()
    upstream = ExtensionUpstream(relay, _noop, _noop)
    upstream._bind_group("A", 300)

    result = await upstream.end_session("A")

    assert relay.sent == [1]
    assert result["ok"] is False
    assert result["closed"] == [1]
    assert result["failed"] == [2]
    # ADR-0009 removed the retry_target_ids checkpoint: the retry finds the
    # group again by title and re-queries it, so the only thing worth recording
    # is which tab the session is now on — the one Chrome refused to close.
    assert record["runtime"]["current_target_id"] == "ext-tab-2"
    assert "retry_target_ids" not in record["runtime"]


@pytest.mark.asyncio
async def test_relay_detached_reaches_primary_event_handler():
    from browserwright.daemon.server.relay import GhostTarget, _ExtensionConn

    class _Conn:
        async def send(self, _payload):
            return None

    relay = RelayServer(port=0)
    received: list[dict] = []

    async def primary(msg):
        received.append(msg)

    relay.set_event_handler(primary)
    ext = _ExtensionConn(conn=_Conn())
    ext.tabs[7] = GhostTarget("ext-tab-7", 7)

    await relay._dispatch_from_extension(
        ext, "pending", {"type": "detached", "tabId": 7})

    assert received == [{"type": "detached", "tabId": 7}]
    assert 7 not in ext.tabs


@pytest.mark.asyncio
async def test_unbound_tab_event_is_dropped_instead_of_browser_broadcast():
    captured: list[dict] = []

    async def _capture(text):
        captured.append(json.loads(text))

    async def _noop(_value):
        return None

    upstream = ExtensionUpstream(SimpleNamespace(port=19989), _capture, _noop)
    await upstream._handle_extension_event({
        "type": "event",
        "tabId": 77,
        "method": "Runtime.consoleAPICalled",
        "params": {"args": [{"value": "tenant secret"}]},
    })

    assert captured == []


@pytest.mark.asyncio
async def test_extension_get_targets_honors_target_filter():
    async def _noop(_value):
        return None

    class _Relay:
        port = 19989
        connection_generation = 1

        async def query_group_tabs(self, group_name=None, *, timeout=10.0):
            return {"groupId": 7, "tabs": [{"tabId": 1}]}

        def list_ghost_targets(self):
            return [SimpleNamespace(
                target_id="ext-tab-1", type="page", url="https://mine/",
                title="Mine")]

    upstream = ExtensionUpstream(_Relay(), _noop, _noop)
    upstream._bind_group("A", 100)

    envelope = await upstream.get_targets({
        "filter": [{"type": "page", "exclude": True}, {}],
    }, "A")

    assert envelope == {"result": {"targetInfos": []}}


@pytest.mark.asyncio
async def test_stale_attach_reply_never_claims_a_newer_announced_attachment():
    """A newer attachment announced while our attach waited is not ours to roll back."""
    async with _ext_upstream() as (relay, _upstream, _captured, ext):
        attaching = asyncio.create_task(relay._attach_tab_unlocked(42))
        cmd = await ext.next_command()
        assert cmd["type"] == "attach"
        # Before our reply: the old attachment is gone and a new one announced.
        await ext.announce_attached(tab_id=42, title="replacement")
        await asyncio.sleep(0.05)
        replacement = next(g for g in relay.list_ghost_targets() if g.tab_id == 42)
        await ext.respond(cmd["id"], result={"targetInfo": {"url": "https://x/", "title": "old"}})
        ghost, created = await asyncio.wait_for(attaching, 2)
        assert created is False
        assert ghost is replacement
