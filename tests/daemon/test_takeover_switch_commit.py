"""#153 final re-review reproducers: what may happen *during* a shown-tab switch.

Same deterministic fakes as `test_takeover_switch_races.py`: the switch is
held inside `Page.stopScreencast` on the old channel, and each test acts in
that window.
"""
from __future__ import annotations

import asyncio

import pytest

from .test_takeover_switch_races import Workspace, opening
from .test_handoff_arming_barrier import Harness


def _clicks(channel):
    return [p for m, p in channel.sent if m == "Input.dispatchMouseEvent"]


@pytest.mark.asyncio
async def test_old_tab_takes_no_tap_or_navigation_while_the_switch_stops_it():
    workspace = await Workspace().start()
    try:
        old = workspace.channels["a"]
        old.resume_stop = asyncio.Event()
        switch = asyncio.create_task(workspace.live.switch_to_session_tab("b"))
        await asyncio.wait_for(old.stop_entered.wait(), timeout=2)
        # The phone still shows A; its tap and URL must not reach A any more.
        assert workspace.live.dispatch_tap(10, 10, "a") is False
        with pytest.raises(RuntimeError):
            workspace.live.dispatch_navigate("https://evil.example/")
        await workspace.drain()
        old.resume_stop.set()
        await switch
        assert _clicks(old) == []
        assert all(m != "Page.navigate" for m, _ in old.sent)
    finally:
        await workspace.close()


@pytest.mark.asyncio
async def test_background_dialog_closing_while_the_old_stream_stops_cancels_the_auto_switch():
    workspace = await Workspace().start()
    try:
        shown = workspace.channels["a"]
        background = workspace.channels["b"]
        shown.resume_stop = asyncio.Event()
        opening(background, "closes during stop")
        await asyncio.wait_for(shown.stop_entered.wait(), timeout=2)
        background.emit("Page.javascriptDialogClosed", {"result": False})
        shown.resume_stop.set()
        await workspace.drain()
        assert workspace.live.target_id == "a", "followed a dialog that closed mid-switch"
        assert workspace.live._channel is shown
        assert workspace.live._streaming, "abandoned switch left the shown tab without a stream"
        assert "b" not in workspace.live._open_dialogs
    finally:
        await workspace.close()


@pytest.mark.asyncio
async def test_background_dialog_is_announced_once_when_the_view_follows_it():
    workspace = await Workspace().start()
    try:
        background = workspace.channels["b"]
        opening(background, "announce once")
        await workspace.drain()
        assert workspace.live.target_id == "b"
        dialogs = [m for m in workspace.viewer.messages
                   if m.get("type") == "dialog" and m.get("targetId") == "b"]
        assert len(dialogs) == 1, dialogs
    finally:
        await workspace.close()


@pytest.mark.asyncio
async def test_stream_that_failed_to_start_on_switch_is_restarted_by_the_tab_poll():
    workspace = await Workspace().start()
    try:
        target = workspace.channels["b"]
        real_send = target.send
        failures = {"left": 1}

        async def flaky_send(method, params=None, *, timeout=10.0):
            if method == "Page.startScreencast" and failures["left"]:
                failures["left"] -= 1
                target.sent.append((method, dict(params or {})))
                raise RuntimeError("transient")
            return await real_send(method, params, timeout=timeout)

        target.send = flaky_send
        # The switch itself completes; only the stream start failed.
        await workspace.live.switch_to_session_tab("b")
        assert workspace.live.target_id == "b"
        assert not workspace.live._streaming
        await workspace.live.refresh_tabs()
        starts = [m for m, _ in target.sent if m == "Page.startScreencast"]
        assert len(starts) == 2, starts
        assert workspace.live._streaming
    finally:
        await workspace.close()


@pytest.mark.asyncio
async def test_watcher_arming_retries_after_a_transient_front_tab_failure():
    harness = Harness()
    calls = {"n": 0}
    front = harness.takeover.live_views._resolve_front_tab

    async def flaky_front(session):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("upstream reconnecting")
        return await front(session)

    harness.takeover.live_views._resolve_front_tab = flaky_front
    try:
        result = await harness.start()
        for _ in range(40):
            if harness.takeover.live_views.get(result["id"]) is not None and harness.channel is not None and harness.channel.enabled:
                break
            await asyncio.sleep(0.1)
        assert calls["n"] >= 2, "arming gave up after one failed attempt"
        assert harness.channel is not None and harness.channel.enabled
        assert result["id"] in harness.takeover.live_views.watching_handoff_ids()
    finally:
        await harness.close()


@pytest.mark.asyncio
async def test_start_reply_carries_the_stamp_after_arming_not_before():
    harness = Harness(blocked=True)
    try:
        task = asyncio.create_task(harness.start())
        for _ in range(50):
            if harness.channel is not None:
                break
            await asyncio.sleep(0.01)
        # The handoff ends while handoff.start is still waiting for arming.
        hid = next(iter(harness.registry._by_id))
        harness.registry.cancel(hid)
        result = await task
        stamp = harness.registry.stamp_for_session("session")
        assert result["gen"] == stamp["gen"]
        assert result["guard_id"] is None, "reply would lock the executor on an ended handoff"
    finally:
        await harness.close()
