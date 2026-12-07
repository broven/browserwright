"""Deterministic #153 re-review reproducers at PageChannel await boundaries.

The fake's blocking events reproduce the actual cancellation/interleaving;
real extension/raw-CDP ownership is separately exercised by the phone E2Es.
"""
from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from browserwright.daemon.server.live_view import LiveViewManager


class Channel:
    def __init__(self, target_id):
        self.target_id = target_id
        self.callbacks = []
        self.sent = []
        self.closed = False
        self.stop_entered = asyncio.Event()
        self.resume_stop: asyncio.Event | None = None

    async def send(self, method, params=None, *, timeout=10.0):
        self.sent.append((method, dict(params or {})))
        if method == "Page.stopScreencast" and self.resume_stop is not None:
            self.stop_entered.set()
            await self.resume_stop.wait()
        return {}

    def subscribe(self, callback):
        self.callbacks.append(callback)

        def unsubscribe():
            if callback in self.callbacks:
                self.callbacks.remove(callback)

        return unsubscribe

    def emit(self, method, params=None):
        for callback in list(self.callbacks):
            callback({"method": method, "params": params or {}})

    async def close(self):
        self.closed = True
        self.callbacks.clear()


class Viewer:
    def __init__(self):
        self.messages: list[dict[str, Any]] = []

    async def send(self, payload):
        if isinstance(payload, str):
            self.messages.append(json.loads(payload))


class Workspace:
    def __init__(self):
        self.tabs = [
            {"targetId": "a", "url": "https://a.example/", "title": "A"},
            {"targetId": "b", "url": "https://b.example/", "title": "B"},
        ]
        self.channels = {}
        self.query_entered = asyncio.Event()
        self.resume_query: asyncio.Event | None = None
        self.manager = LiveViewManager(
            open_channel=self.open_channel,
            resolve_front_tab=self.front,
            list_tabs=self.list_tabs,
        )
        self.viewer = Viewer()

    async def open_channel(self, _session, target_id):
        channel = Channel(target_id)
        self.channels[target_id] = channel
        return channel

    async def front(self, _session):
        return dict(self.tabs[0])

    async def list_tabs(self, _session):
        if self.resume_query is not None:
            self.query_entered.set()
            await self.resume_query.wait()
        return [dict(tab) for tab in self.tabs]

    async def start(self):
        await self.manager.start("handoff", "session")
        self.live = self.manager.get("handoff")
        assert self.live is not None
        # Disable incidental polling so each test controls the only relevant
        # query and await boundary, not wall-clock scheduling.
        self.live._tab_poll_interval_s = 60
        await self.manager.add_viewer("handoff", "session", self.viewer)
        return self

    async def close(self):
        if self.resume_query is not None:
            self.resume_query.set()
        for channel in self.channels.values():
            if channel.resume_stop is not None:
                channel.resume_stop.set()
        await self.manager.stop_all()

    async def drain(self):
        # Join the finite set of event handlers, not a sleep/poll assumption.
        while self.live._bg_tasks:
            await asyncio.gather(*list(self.live._bg_tasks))
        await asyncio.sleep(0)


def opening(channel, message="prompt"):
    channel.emit("Page.javascriptDialogOpening", {
        "type": "prompt", "message": message, "defaultPrompt": "",
    })


@pytest.mark.asyncio
async def test_cancel_during_role_switch_keeps_both_channels_reclaimable():
    workspace = await Workspace().start()
    try:
        old = workspace.channels["a"]
        new = workspace.channels["b"]
        old.resume_stop = asyncio.Event()
        switch = asyncio.create_task(workspace.live.switch_to_session_tab("b"))
        await asyncio.wait_for(old.stop_entered.wait(), timeout=2)
        switch.cancel()
        with pytest.raises(asyncio.CancelledError):
            await switch
        # Ending the handoff after cancellation must close BOTH channels,
        # including the popped watcher and the old channel being demoted.
        old.resume_stop.set()
        await workspace.manager.stop("handoff")
        assert old.closed, "old shown channel lost cleanup ownership"
        assert new.closed, "promoted watcher lost cleanup ownership"
    finally:
        await workspace.close()


@pytest.mark.asyncio
async def test_tab_leaving_session_drops_its_pending_dialog_and_channel():
    workspace = await Workspace().start()
    try:
        original = workspace.channels["a"]
        opening(original, "owned before removal")
        record = dict(workspace.live._open_dialogs["a"])
        await workspace.live.switch_to_session_tab("b")
        workspace.tabs = [tab for tab in workspace.tabs if tab["targetId"] != "a"]
        await workspace.live.refresh_tabs()
        assert original.closed, "out-of-session watcher retained an open dialog"
        assert "a" not in workspace.live._open_dialogs
        with pytest.raises(ValueError, match="no longer open|session"):
            await workspace.live.answer_dialog(
                target_id="a", dialog_id=record["dialogId"], accept=True,
                prompt_text="must-not-be-sent",
            )
        assert all(method != "Page.handleJavaScriptDialog" for method, _ in original.sent)
    finally:
        await workspace.close()


@pytest.mark.asyncio
async def test_dialog_opening_during_stop_is_retained_across_the_role_change():
    workspace = await Workspace().start()
    try:
        original = workspace.channels["a"]
        original.resume_stop = asyncio.Event()
        switch = asyncio.create_task(workspace.live.switch_to_session_tab("b"))
        await asyncio.wait_for(original.stop_entered.wait(), timeout=2)
        opening(original, "opened during stop")
        original.resume_stop.set()
        await switch
        await workspace.drain()
        await workspace.live.switch_to_session_tab("a")
        record = workspace.live._open_dialogs.get("a")
        assert record is not None, "role-switch subscription gap lost the prompt"
        assert record["message"] == "opened during stop"
        await workspace.live.answer_dialog(
            target_id="a", dialog_id=record["dialogId"], accept=True,
            prompt_text="same-owner",
        )
        assert ("Page.handleJavaScriptDialog", {"accept": True, "promptText": "same-owner"}) in original.sent
    finally:
        await workspace.close()


@pytest.mark.asyncio
async def test_dialog_closed_during_membership_query_is_not_shown_or_followed():
    workspace = await Workspace().start()
    try:
        background = workspace.channels["b"]
        workspace.resume_query = asyncio.Event()
        opening(background, "closes while checking membership")
        await asyncio.wait_for(workspace.query_entered.wait(), timeout=2)
        background.emit("Page.javascriptDialogClosed", {"result": False})
        workspace.resume_query.set()
        await workspace.drain()
        assert workspace.live.target_id == "a", "followed a dialog that already closed"
        assert "b" not in workspace.live._open_dialogs
        assert not any(
            message.get("type") == "dialog" and message.get("targetId") == "b"
            for message in workspace.viewer.messages
        )
    finally:
        await workspace.close()


@pytest.mark.asyncio
async def test_answer_revalidates_membership_before_sending_to_dialog_owner():
    workspace = await Workspace().start()
    try:
        original = workspace.channels["a"]
        opening(original)
        record = workspace.live._open_dialogs["a"]
        # Removal happens after the last poll, before the answer. The action
        # must not rely on the stale cached tab set, especially on extension.
        workspace.tabs = [tab for tab in workspace.tabs if tab["targetId"] != "a"]
        with pytest.raises(ValueError, match="no longer open|session"):
            await workspace.live.answer_dialog(
                target_id="a", dialog_id=record["dialogId"], accept=True,
            )
        assert all(method != "Page.handleJavaScriptDialog" for method, _ in original.sent)
    finally:
        await workspace.close()
