"""handoff.start's response is a bounded Page.enable arming barrier."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from types import SimpleNamespace

import pytest

from browserwright.daemon.config import Config
from browserwright.daemon.server.handoff import HandoffRegistry
from browserwright.daemon.server.proxy import Router
from browserwright.daemon.server.state import DaemonState, UpstreamPhase
from browserwright.daemon.server.takeover import TakeoverServer

from .test_takeover_switch_races import Channel, Viewer


class Harness:
    def __init__(self, *, blocked=False):
        self.channel = None
        self.enable_gate = asyncio.Event()
        if not blocked:
            self.enable_gate.set()
        self.registry = HandoffRegistry()
        outer = self

        class ArmingChannel(Channel):
            def __init__(self, target_id):
                super().__init__(target_id)
                self.enabled = False

            async def send(self, method, params=None, *, timeout=10.0):
                if method == "Page.enable":
                    await outer.enable_gate.wait()
                    # Let a scheduled hook race an unguarded immediate reply.
                    await asyncio.sleep(0.02)
                    self.enabled = True
                return await super().send(method, params, timeout=timeout)

        async def open_channel(_session, target):
            self.channel = ArmingChannel(target)
            return self.channel

        async def front(_session):
            return {"targetId": "current", "url": "https://example.test/", "title": "Current"}

        async def tabs(session):
            return [await front(session)]

        self.daemon = SimpleNamespace(
            handoffs=self.registry,
            takeover_base_url="http://127.0.0.1:5555",
            open_session_page_channel=open_channel,
            resolve_session_front_tab=front,
            read_session_front_tab=front,
            list_session_tabs=tabs,
        )
        self.takeover = TakeoverServer(cfg=Config(takeover_port=0), daemon=self.daemon)
        self.state = DaemonState(backend_name="cdp")
        self.state.upstream_phase = UpstreamPhase.CONNECTED
        self.router = Router(self.state)
        self.router.daemon = self.daemon
        self.client = self.state.allocate_client("agent", session_id="session", session_name="Test")
        self.replies = []
        self.enabled_at_reply = []

        async def send(text):
            self.replies.append(json.loads(text))
            self.enabled_at_reply.append(self.channel is not None and self.channel.enabled)

        self.router.register_client(self.client.client_id, send)

    async def start(self):
        await self.router.route_from_client(self.client, json.dumps({
            "id": 1, "method": "BrowserwrightDaemon.handoff.start",
            "params": {"reason": "PRIVATE-REASON-MARKER"},
        }))
        assert "result" in self.replies[-1], self.replies
        return self.replies[-1]["result"]

    async def close(self):
        self.enable_gate.set()
        await self.registry.aclose()
        await self.takeover.stop()


@pytest.mark.asyncio
async def test_start_reply_waits_for_page_enable_then_immediate_prompt_is_answerable():
    harness = Harness()
    try:
        result = await harness.start()
        assert harness.enabled_at_reply == [True], "handoff.start replied before Page.enable completed"
        live = harness.takeover.live_views.get(result["id"])
        assert live is not None
        # Exactly the first thing after the RPC response: no readiness polling,
        # viewer, sleep, or agent read between handoff return and the prompt.
        harness.channel.emit("Page.javascriptDialogOpening", {
            "type": "prompt", "message": "Immediate after return", "defaultPrompt": "",
        })
        viewer = Viewer()
        await harness.takeover.live_views.add_viewer(result["id"], "session", viewer)
        await asyncio.sleep(0)
        dialog = next(message for message in viewer.messages if message["type"] == "dialog")
        assert dialog["message"] == "Immediate after return"
        await live.answer_dialog(
            target_id=dialog["targetId"], dialog_id=dialog["dialogId"],
            accept=True, prompt_text="human answer",
        )
        assert ("Page.handleJavaScriptDialog", {
            "accept": True, "promptText": "human answer",
        }) in harness.channel.sent
    finally:
        await harness.close()


@pytest.mark.asyncio
async def test_start_arming_bound_returns_without_cancelling_watchers_and_logs_count_only(caplog):
    harness = Harness(blocked=True)
    try:
        with caplog.at_level(logging.WARNING):
            started = time.monotonic()
            result = await asyncio.wait_for(harness.start(), timeout=0.9)
            elapsed = time.monotonic() - started
        assert 0.45 <= elapsed < 0.9, elapsed
        assert harness.enabled_at_reply == [False]
        messages = [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING]
        assert messages == ["handoff watcher arming timed out: count=1"]
        assert "PRIVATE-REASON-MARKER" not in caplog.text
        assert result["id"] not in caplog.text
        assert harness.channel is not None and not harness.channel.closed
        harness.enable_gate.set()
        await asyncio.wait_for(harness.takeover.live_views.start(result["id"], "session"), timeout=1)
        assert harness.channel.enabled, "the 0.5s RPC bound cancelled watcher initialization"
    finally:
        await harness.close()
