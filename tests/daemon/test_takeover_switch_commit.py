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
        assert workspace.live.dispatch_tap(10, 10, "a", workspace.live.focus_generation) is False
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
        assert result["guard_id"] is None, "reply would lock the executor on an ended handoff"
        # Reported gen is the post-cancel one; the daemon then advances once
        # more so an executor that ignores guard_id unlocks on its next call.
        assert result["gen"] + 1 == stamp["gen"]
    finally:
        await harness.close()


def _gate_enable(workspace, target_id):
    """Make `Page.enable` on ``target_id``'s *future* channel block."""
    gate = asyncio.Event()
    entered = asyncio.Event()
    open_real = workspace.open_channel

    async def open_channel(session, tid):
        channel = await open_real(session, tid)
        if tid == target_id:
            send_real = channel.send

            async def send(method, params=None, *, timeout=10.0):
                if method == "Page.enable":
                    entered.set()
                    await gate.wait()
                return await send_real(method, params, timeout=timeout)

            channel.send = send
        return channel

    workspace.manager._open_channel = open_channel
    workspace.live._open_channel = open_channel
    return gate, entered


@pytest.mark.asyncio
async def test_old_tab_takes_no_tap_while_the_new_tab_channel_is_still_opening():
    workspace = await Workspace().start()
    try:
        gate, entered = _gate_enable(workspace, "c")
        workspace.tabs.append({"targetId": "c", "url": "https://c.example/", "title": "C"})
        switch = asyncio.create_task(workspace.live.switch_to_session_tab("c"))
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
            assert workspace.live.dispatch_tap(10, 10, "a", workspace.live.focus_generation) is False
            await workspace.drain()
        finally:
            gate.set()
            await switch
        assert _clicks(workspace.channels["a"]) == []
        assert workspace.live.target_id == "c"
    finally:
        await workspace.close()


@pytest.mark.asyncio
async def test_abandoned_auto_switch_never_restores_a_tab_that_left_the_session():
    workspace = await Workspace().start()
    try:
        shown = workspace.channels["a"]
        background = workspace.channels["b"]
        shown.resume_stop = asyncio.Event()
        # B's prompt triggers a membership query that already says "only B".
        workspace.tabs = [tab for tab in workspace.tabs if tab["targetId"] == "b"]
        opening(background, "closes during stop; A is gone")
        await asyncio.wait_for(shown.stop_entered.wait(), timeout=2)
        background.emit("Page.javascriptDialogClosed", {"result": False})
        shown.resume_stop.set()
        await workspace.drain()
        assert workspace.live._channel is not shown, "restored a tab that left the session"
        assert workspace.live.dispatch_tap(10, 10, "a", workspace.live.focus_generation) is False
        assert _clicks(shown) == []
    finally:
        await workspace.close()


@pytest.mark.asyncio
async def test_cancelled_switch_restores_the_healthy_previous_tab():
    workspace = await Workspace().start()
    try:
        old = workspace.channels["a"]
        old.resume_stop = asyncio.Event()
        switch = asyncio.create_task(workspace.live.switch_to_session_tab("b"))
        await asyncio.wait_for(old.stop_entered.wait(), timeout=2)
        switch.cancel()
        with pytest.raises(asyncio.CancelledError):
            await switch
        old.resume_stop.set()
        # The handoff continues: the next poll re-checks membership and puts
        # the still-healthy A back, stream included.
        await workspace.live.refresh_tabs()
        assert workspace.live.target_id == "a"
        assert workspace.live._channel is old
        assert workspace.live.dispatch_tap(10, 10, "a", workspace.live.focus_generation) is True
        assert workspace.live._streaming, "poll did not restart the stream"
    finally:
        await workspace.close()


@pytest.mark.asyncio
async def test_arming_retries_when_the_armed_instance_was_retired_concurrently():
    harness = Harness()
    manager = harness.takeover.live_views
    real_start = manager.start
    calls = {"n": 0}

    async def start_then_retired(handoff_id, session_id):
        calls["n"] += 1
        await real_start(handoff_id, session_id)
        if calls["n"] == 1:
            # A failing first viewer retires the instance right after arming.
            lv = manager._views.pop(handoff_id)
            await lv.stop()

    manager.start = start_then_retired
    try:
        result = await harness.start()
        for _ in range(40):
            if result["id"] in manager.watching_handoff_ids():
                break
            await asyncio.sleep(0.1)
        assert calls["n"] >= 2, "treated a retired instance as armed"
        assert result["id"] in manager.watching_handoff_ids()
    finally:
        await harness.close()


@pytest.mark.asyncio
async def test_ended_while_arming_never_locks_an_older_executor():
    from browserwright.repl import handoff_guard

    harness = Harness(blocked=True)
    try:
        task = asyncio.create_task(harness.start())
        for _ in range(50):
            if harness.channel is not None:
                break
            await asyncio.sleep(0.01)
        hid = next(iter(harness.registry._by_id))
        harness.registry.cancel(hid)
        result = await task
        # An older primitive ignores guard_id and locks on (id, gen).
        handoff_guard._active_handoff_id, handoff_guard._active_gen = None, 0
        handoff_guard.apply_stamp(result["id"], result["gen"])
        assert handoff_guard._active_handoff_id == hid
        nxt = harness.registry.stamp_for_session("session")
        assert handoff_guard.apply_stamp(nxt["id"], nxt["gen"]), "next request can't unlock it"
        assert handoff_guard._active_handoff_id is None
    finally:
        handoff_guard._active_handoff_id, handoff_guard._active_gen = None, 0
        await harness.close()


@pytest.mark.asyncio
async def test_tab_leaving_during_the_stop_is_not_regranted_input_after_an_abandoned_switch():
    workspace = await Workspace().start()
    try:
        # No background poll: this test owns every membership re-query.
        workspace.live._tab_poll_task.cancel()
        shown = workspace.channels["a"]
        background = workspace.channels["b"]
        shown.resume_stop = asyncio.Event()
        opening(background, "B prompt")  # membership query still says A, B
        await asyncio.wait_for(shown.stop_entered.wait(), timeout=2)
        # While A's stream is stopping, A leaves the session and B's dialog closes.
        workspace.tabs = [tab for tab in workspace.tabs if tab["targetId"] == "b"]
        background.emit("Page.javascriptDialogClosed", {"result": False})
        shown.resume_stop.set()
        await workspace.drain()
        # Before any poll re-queries membership, A must not be re-granted input.
        assert workspace.live.dispatch_tap(10, 10, "a", workspace.live.focus_generation) is False
        await workspace.live.refresh_tabs()
        assert workspace.live.target_id == "b"
        assert workspace.live.dispatch_tap(10, 10, "a", workspace.live.focus_generation) is False
        await workspace.drain()
        assert _clicks(shown) == []
    finally:
        await workspace.close()


@pytest.mark.asyncio
async def test_failed_open_of_the_new_tab_still_ends_with_a_stream_on_the_healed_tab():
    workspace = await Workspace().start()
    try:
        failing = {"left": 1}
        open_real = workspace.open_channel

        async def open_channel(session, tid):
            if tid == "c" and failing["left"]:
                failing["left"] -= 1
                raise RuntimeError("target not attachable yet")
            return await open_real(session, tid)

        workspace.manager._open_channel = open_channel
        workspace.live._open_channel = open_channel
        workspace.tabs = [{"targetId": "c", "url": "https://c.example/", "title": "C"}]
        with pytest.raises(RuntimeError):
            await workspace.live.switch_to_session_tab("c")
        for _ in range(3):
            await workspace.live.refresh_tabs()
        assert workspace.live.target_id == "c"
        assert ("Page.startScreencast" in [m for m, _ in workspace.channels["c"].sent]), \
            "healed tab never got a stream"
        assert workspace.live._streaming
    finally:
        await workspace.close()


@pytest.mark.asyncio
async def test_handoff_replaced_while_arming_advances_the_stamp_for_older_executors():
    from browserwright.repl import handoff_guard

    harness = Harness(blocked=True)
    try:
        task = asyncio.create_task(harness.start())
        for _ in range(50):
            if harness.channel is not None:
                break
            await asyncio.sleep(0.01)
        h1 = next(iter(harness.registry._by_id))
        harness.registry.cancel(h1)
        h2, _created, _gen = harness.registry.start("session", "Test", "second", timeout_s=60)
        result = await task
        handoff_guard._active_handoff_id, handoff_guard._active_gen = None, 0
        handoff_guard.apply_stamp(result["id"], result["gen"])  # older primitive
        nxt = harness.registry.stamp_for_session("session")
        assert nxt["id"] == h2.id
        assert handoff_guard.apply_stamp(nxt["id"], nxt["gen"]), "next request kept the cancelled H1"
        assert handoff_guard._active_handoff_id == h2.id
    finally:
        handoff_guard._active_handoff_id, handoff_guard._active_gen = None, 0
        await harness.close()


@pytest.mark.asyncio
async def test_heal_never_regrants_a_tab_that_left_while_another_watcher_was_syncing():
    workspace = await Workspace().start()
    try:
        workspace.live._tab_poll_task.cancel()
        a = workspace.channels["a"]
        # Abandon a switch so nothing is shown, then a poll sees A, B, C.
        workspace.live._channel = None
        workspace.live._channel_gen += 1
        c_tab = {"targetId": "c", "url": "https://c.example/", "title": "C", "openerId": ""}
        workspace.tabs.append(dict(c_tab))
        # C is already a known member whose watcher isn't up yet (not "new"),
        # so this poll's watcher sync is what awaits.
        workspace.live._tabs.append(dict(c_tab))
        workspace.live._known_tab_ids.add("c")
        gate, entered = _gate_enable(workspace, "c")
        poll = asyncio.create_task(workspace.live.refresh_tabs())
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
            # While C's watcher is being set up, A leaves the session.
            workspace.tabs = [t for t in workspace.tabs if t["targetId"] != "a"]
        finally:
            gate.set()
            await poll
        assert workspace.live.target_id != "a"
        assert workspace.live._channel is not a
        assert workspace.live.dispatch_tap(10, 10, "a", workspace.live.focus_generation) is False
    finally:
        await workspace.close()


@pytest.mark.asyncio
async def test_one_unattachable_member_does_not_block_healing_onto_a_healthy_one():
    workspace = await Workspace().start()
    try:
        workspace.live._tab_poll_task.cancel()
        open_real = workspace.open_channel

        async def open_channel(session, tid):
            if tid == "c":
                raise RuntimeError("never attachable")
            return await open_real(session, tid)

        workspace.manager._open_channel = open_channel
        workspace.live._open_channel = open_channel
        # A is gone; C (unattachable) is listed before the healthy B.
        workspace.tabs = [
            {"targetId": "c", "url": "https://c.example/", "title": "C"},
            {"targetId": "b", "url": "https://b.example/", "title": "B"},
        ]
        for _ in range(2):
            await workspace.live.refresh_tabs()
        assert workspace.live.target_id == "b"
        assert workspace.live._channel is workspace.channels["b"]
        assert workspace.live._streaming
    finally:
        await workspace.close()


@pytest.mark.asyncio
async def test_abandoned_switch_tells_the_page_the_picture_stopped():
    workspace = await Workspace().start()
    try:
        shown = workspace.channels["a"]
        background = workspace.channels["b"]
        shown.resume_stop = asyncio.Event()
        workspace.live._tab_poll_task.cancel()
        opening(background, "closes during stop")
        await asyncio.wait_for(shown.stop_entered.wait(), timeout=2)
        background.emit("Page.javascriptDialogClosed", {"result": False})
        shown.resume_stop.set()
        await workspace.drain()
        assert {"type": "stream", "active": False} in workspace.viewer.messages
    finally:
        await workspace.close()


@pytest.mark.asyncio
async def test_manual_switch_target_leaving_during_the_stop_is_not_published():
    workspace = await Workspace().start()
    try:
        workspace.live._tab_poll_task.cancel()
        a = workspace.channels["a"]
        a.resume_stop = asyncio.Event()
        switch = asyncio.create_task(workspace.live.switch_to_session_tab("b"))
        try:
            await asyncio.wait_for(a.stop_entered.wait(), timeout=2)
            # B leaves the session while A's stream is stopping.
            workspace.tabs = [t for t in workspace.tabs if t["targetId"] != "b"]
        finally:
            a.resume_stop.set()
            await switch
        assert workspace.live.target_id != "b"
        assert workspace.live._channel is not workspace.channels["b"]
        assert workspace.live.dispatch_tap(10, 10, "b", workspace.live.focus_generation) is False
    finally:
        await workspace.close()


@pytest.mark.asyncio
async def test_heal_skips_a_candidate_that_left_while_an_earlier_one_was_failing():
    workspace = await Workspace().start()
    try:
        workspace.live._tab_poll_task.cancel()
        workspace.live._channel = None
        workspace.live._channel_gen += 1
        open_real = workspace.open_channel

        async def open_channel(session, tid):
            if tid == "c":
                # While C fails, B leaves the session.
                workspace.tabs = [t for t in workspace.tabs if t["targetId"] != "b"]
                raise RuntimeError("never attachable")
            return await open_real(session, tid)

        workspace.manager._open_channel = open_channel
        workspace.live._open_channel = open_channel
        workspace.tabs = [
            {"targetId": "c", "url": "https://c.example/", "title": "C"},
            {"targetId": "b", "url": "https://b.example/", "title": "B"},
            {"targetId": "a", "url": "https://a.example/", "title": "A"},
        ]
        workspace.live._target_id = "c"
        await workspace.live._heal_shown_channel_locked()
        assert workspace.live._channel is not workspace.channels["b"]
        assert workspace.live.target_id != "b"
    finally:
        await workspace.close()


@pytest.mark.asyncio
async def test_heal_leaves_a_newly_seen_popup_for_the_next_poll_to_follow():
    workspace = await Workspace().start()
    try:
        workspace.live._tab_poll_task.cancel()
        workspace.live._channel = None
        workspace.live._channel_gen += 1
        workspace.tabs.append(
            {"targetId": "p", "url": "https://a.example/popup", "title": "P", "openerId": "a"}
        )
        await workspace.live._heal_shown_channel_locked()
        assert workspace.live.target_id == "a"
        await workspace.live.refresh_tabs()
        assert workspace.live.target_id == "p", "popup seen during heal was never followed"
    finally:
        await workspace.close()


@pytest.mark.asyncio
async def test_stream_gap_drops_a_frame_still_queued_for_a_slow_viewer():
    workspace = await Workspace().start()
    try:
        live = workspace.live
        viewer = next(iter(live._viewers))
        viewer.enqueue_frame('{"type":"frame","seq":99}', b"old-jpeg")
        live._announce_stream_gap()
        assert viewer._pending_frame is None
    finally:
        await workspace.close()


@pytest.mark.asyncio
async def test_ending_the_view_does_not_wait_for_a_slow_heal():
    workspace = await Workspace().start()
    try:
        live = workspace.live
        live._channel = None
        live._channel_gen += 1
        slow = asyncio.Event()

        async def open_channel(session, tid):
            await slow.wait()  # an attach that would take its full CDP timeout
            raise RuntimeError("timeout")

        workspace.manager._open_channel = open_channel
        live._open_channel = open_channel
        # Only C is left, and attaching it hangs.
        workspace.tabs = [{"targetId": "c", "url": "https://c.example/", "title": "C"}]
        live._known_tab_ids = {"c"}
        live._tabs = [{"targetId": "c", "url": "https://c.example/", "title": "C", "openerId": ""}]
        live._target_id = "c"
        # Drive the real poll task (the one `stop()` must not queue behind).
        live._tab_poll_interval_s = 0.05
        if live._tab_poll_task is None or live._tab_poll_task.done():
            live._tab_poll_task = asyncio.create_task(live._tab_poll_loop())
        live._tab_poll_wake.set()
        for _ in range(100):  # wait until the poll is inside the hanging attach
            if live._lock.locked():
                break
            await asyncio.sleep(0.01)
        assert live._lock.locked(), "poll never reached the hanging attach"
        await asyncio.wait_for(workspace.manager.stop("handoff"), timeout=1.0)
        assert live._stopped
    finally:
        await workspace.close()


@pytest.mark.asyncio
async def test_reselecting_a_shown_tab_that_left_revokes_its_input():
    workspace = await Workspace().start()
    try:
        workspace.live._tab_poll_task.cancel()
        a = workspace.channels["a"]
        workspace.tabs = [t for t in workspace.tabs if t["targetId"] != "a"]
        async with workspace.live._lock:
            published = await workspace.live._attach_target_locked("a")
        assert published is False
        assert workspace.live.dispatch_tap(10, 10, "a", workspace.live.focus_generation) is False
        await workspace.drain()
        assert _clicks(a) == []
    finally:
        await workspace.close()


@pytest.mark.asyncio
async def test_dialog_of_a_tab_first_seen_by_a_heal_is_kept_and_shown_when_followed():
    workspace = await Workspace().start()
    try:
        live = workspace.live
        live._tab_poll_task.cancel()
        live._channel = None
        live._channel_gen += 1
        workspace.tabs.append(
            {"targetId": "p", "url": "https://a.example/popup", "title": "P", "openerId": "a"}
        )
        await live._heal_shown_channel_locked()
        popup = workspace.channels["p"]
        opening(popup, "popup prompt")
        await workspace.drain()
        await live.refresh_tabs()  # the poll follows the popup
        assert live.target_id == "p"
        shown = [m for m in workspace.viewer.messages
                 if m.get("type") == "dialog" and m.get("targetId") == "p"]
        assert shown, "dialog of a heal-discovered tab was dropped"
    finally:
        await workspace.close()


@pytest.mark.asyncio
async def test_failed_membership_check_on_first_attach_keeps_the_watcher_and_its_dialog():
    workspace = Workspace()
    calls = {"n": 0}
    list_real = workspace.list_tabs

    async def list_tabs(session):
        calls["n"] += 1
        if calls["n"] == 1:
            # The first attach's commit check times out right after Page.enable,
            # by which time the tab has already raised a prompt.
            opening(workspace.channels["a"], "raised during start")
            raise asyncio.TimeoutError()
        return await list_real(session)

    workspace.manager._list_tabs = list_tabs
    await workspace.start()
    try:
        live = workspace.live
        live._list_tabs = list_tabs
        a = workspace.channels["a"]
        assert not a.closed, "query failure destroyed the watcher"
        await live.refresh_tabs()
        assert live._channel is a
        for _ in range(5):  # let the viewer's sender loop flush
            await asyncio.sleep(0)
        assert any(m.get("type") == "dialog" and m.get("targetId") == "a"
                   for m in workspace.viewer.messages)
    finally:
        await workspace.close()


@pytest.mark.asyncio
async def test_phone_reselecting_a_shown_tab_that_left_revokes_it():
    workspace = await Workspace().start()
    try:
        workspace.live._tab_poll_task.cancel()
        a = workspace.channels["a"]
        workspace.tabs = [t for t in workspace.tabs if t["targetId"] != "a"]
        with pytest.raises(ValueError):
            await workspace.live.switch_to_session_tab("a")
        assert workspace.live.dispatch_tap(10, 10, "a", workspace.live.focus_generation) is False
        await workspace.drain()
        assert _clicks(a) == []
    finally:
        await workspace.close()


@pytest.mark.asyncio
async def test_first_attach_withdraws_a_front_tab_the_tab_list_says_left():
    workspace = Workspace()
    calls = {"n": 0}
    list_real = workspace.list_tabs

    async def list_tabs(session):
        calls["n"] += 1
        if calls["n"] >= 2:  # after the commit check, A is gone
            workspace.tabs = [t for t in workspace.tabs if t["targetId"] != "a"]
        return await list_real(session)

    workspace.manager._list_tabs = list_tabs
    await workspace.start()
    try:
        live = workspace.live
        assert "a" not in live._known_tab_ids
        assert live.dispatch_tap(10, 10, "a", live.focus_generation) is False
    finally:
        await workspace.close()


@pytest.mark.asyncio
async def test_revoked_tab_does_not_block_the_stream_on_the_healed_tab():
    workspace = await Workspace().start()
    try:
        live = workspace.live
        live._tab_poll_task.cancel()
        assert live._streaming
        workspace.tabs = [t for t in workspace.tabs if t["targetId"] != "a"]
        async with live._lock:
            await live._attach_target_locked("a")  # re-select: A left -> revoke
        await live.refresh_tabs()
        assert live.target_id == "b"
        assert "Page.startScreencast" in [m for m, _ in workspace.channels["b"].sent]
        assert live._streaming
    finally:
        await workspace.close()


@pytest.mark.asyncio
async def test_failed_query_after_the_shown_tab_dies_keeps_other_watchers_and_dialogs():
    workspace = await Workspace().start()
    try:
        live = workspace.live
        live._tab_poll_task.cancel()
        a = workspace.channels["a"]
        opening(a, "still open in A")  # while A is shown
        await workspace.drain()
        record = live._open_dialogs["a"]
        await live.switch_to_session_tab("b")  # the user looks at B; A's prompt stays open
        failing = {"on": True}
        list_real = workspace.list_tabs

        async def list_tabs(session):
            if failing["on"]:
                raise asyncio.TimeoutError()
            return await list_real(session)

        live._list_tabs = list_tabs
        workspace.tabs = [t for t in workspace.tabs if t["targetId"] != "b"]
        await live._handle_shown_target_gone(live._channel_gen)
        assert not a.closed, "a failed query closed a member's watcher"
        failing["on"] = False
        await live.refresh_tabs()
        await live.answer_dialog(target_id="a", dialog_id=record["dialogId"], accept=True,
                                 prompt_text="ok")
        assert ("Page.handleJavaScriptDialog", {"accept": True, "promptText": "ok"}) in a.sent
    finally:
        await workspace.close()


@pytest.mark.asyncio
async def test_shown_tab_dying_with_a_failed_query_clears_it_and_tells_the_page():
    workspace = await Workspace().start()
    try:
        live = workspace.live
        live._tab_poll_task.cancel()

        async def failing(session):
            raise asyncio.TimeoutError()

        live._list_tabs = failing
        await live._handle_shown_target_gone(live._channel_gen)
        for _ in range(5):
            await asyncio.sleep(0)
        assert live.target_id == "" and live.tab_url == "", "dead tab kept as hand-back result"
        assert any(m.get("type") == "tab" and m.get("gone") for m in workspace.viewer.messages)
        assert not workspace.channels["b"].closed, "other watchers must survive"
    finally:
        await workspace.close()


@pytest.mark.asyncio
async def test_one_gap_notice_per_gap():
    workspace = await Workspace().start()
    try:
        live = workspace.live
        live._announce_stream_gap()
        live._revoke_shown_locked()
        for _ in range(5):
            await asyncio.sleep(0)
        gaps = [m for m in workspace.viewer.messages if m.get("type") == "stream"]
        assert len(gaps) == 1, gaps
    finally:
        await workspace.close()
