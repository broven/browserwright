"""Focus bindings are per viewer and per displayed document, never shared."""
from __future__ import annotations

import asyncio
import base64
import json

import pytest
import websockets

from .test_takeover_keyboard_unit import receive, takeover


async def tap_binding(ws, context, request_id, x=10, *, editable=False):
    await ws.send(json.dumps({"type": "tap", "x": x, "y": 10, "editable": editable,
        "requestId": request_id, "targetId": context["targetId"], "focusGen": context["focusGen"]}))
    reply = await receive(ws, lambda msg: msg.get("type") == "binding" and msg.get("requestId") == request_id)
    return {"targetId": reply["targetId"], "focusGen": reply["focusGen"], "bindingId": reply["bindingId"]}


@pytest.mark.parametrize("kind", ["insert", "key", "tap"])
async def test_dispatch_rechecks_membership_after_the_binding(kind):
    async with takeover() as (server, _registry, handoff, ws, pages, tabs, binding):
        live = server.live_views.get(handoff.id)
        live._tab_poll_task.cancel()  # membership must be checked by dispatch, not the poll
        calls = []
        page = pages["a"]
        original = page.send

        async def record(method, params=None, *, timeout=10):
            if method.startswith("Input."):
                calls.append(method)
            return await original(method, params, timeout=timeout)

        page.send = record
        tabs.clear()  # ADR-0009: the group title changed after a valid binding
        packet = {"type": kind, **binding}
        if kind == "insert":
            packet["text"] = "must-not-land"
        elif kind == "key":
            packet["key"] = "Enter"
        else:
            packet.update(x=10, y=10, requestId=99)
        await ws.send(json.dumps(packet))
        await asyncio.sleep(0.1)
        assert calls == [], "a still-valid binding bypassed live session membership"
        error = await receive(ws, lambda msg: msg.get("type") == "error")
        assert error["message"] == "Focus moved; tap the field again"
        if kind in ("insert", "key"):
            await ws.send(json.dumps({"type": "handback"}))
            await receive(ws, lambda msg: msg.get("code") == "undelivered_input")
            assert handoff.state == "pending"


async def test_dispatch_membership_is_shared_for_a_burst_but_expires_within_300ms():
    async with takeover() as (server, _registry, handoff, ws, pages, tabs, binding):
        live = server.live_views.get(handoff.id)
        live._tab_poll_task.cancel()
        original = live._list_tabs
        queries = 0

        async def counted(sid):
            nonlocal queries
            queries += 1
            return await original(sid)

        live._list_tabs = counted
        for text in ("a", "b"):
            await ws.send(json.dumps({"type": "insert", "text": text, **binding}))
        async with asyncio.timeout(1):
            while pages["a"].delivered != ["a", "b"]:
                await asyncio.sleep(0.005)
        assert queries == 1, "a short typing burst should share one membership query"
        tabs.clear()
        await asyncio.sleep(0.35)
        await ws.send(json.dumps({"type": "insert", "text": "stale", **binding}))
        await asyncio.sleep(0.1)
        assert pages["a"].delivered == ["a", "b"], "the cache outlived its 300ms limit"
        assert queries == 2
        await receive(ws, lambda msg: msg.get("code") == "focus_moved")


async def test_a_slow_membership_reply_cannot_authorise_a_fresh_insert():
    async with takeover() as (server, _registry, handoff, ws, pages, _tabs, binding):
        live = server.live_views.get(handoff.id)
        live._tab_poll_task.cancel()
        original = live._list_tabs

        async def slow(sid):
            await asyncio.sleep(0.35)
            return await original(sid)

        live._list_tabs = slow
        await ws.send(json.dumps({"type": "insert", "text": "stale-result", **binding}))
        await asyncio.sleep(0.5)
        assert pages["a"].delivered == [], "query latency escaped the 300ms authorisation budget"
        await receive(ws, lambda msg: msg.get("code") == "focus_moved")
        await ws.send(json.dumps({"type": "handback"}))
        await receive(ws, lambda msg: msg.get("code") == "undelivered_input")


async def test_failed_membership_for_a_focus_tap_revokes_its_queued_text_but_not_the_tab():
    async with takeover() as (server, _registry, handoff, ws, pages, _tabs, context):
        live = server.live_views.get(handoff.id)
        live._tab_poll_task.cancel()
        original = live._list_tabs
        entered, release = asyncio.Event(), asyncio.Event()
        queries = 0

        async def transient(sid):
            nonlocal queries
            queries += 1
            if queries == 1:
                entered.set()
                await release.wait()
                raise RuntimeError("membership temporarily unknown")
            return await original(sid)

        live._list_tabs = transient
        binding = await tap_binding(ws, context, 701)
        await asyncio.wait_for(entered.wait(), 1)
        await ws.send(json.dumps({"type": "insert", "text": "must-not-land", **binding}))
        await ws.send(json.dumps({"type": "receipt-barrier"}))
        await receive(ws, lambda msg: msg.get("code") == "unknown_type")
        release.set()
        await asyncio.sleep(0.1)
        assert pages["a"].delivered == [], "a failed focus tap left its input binding authorised"
        assert live.target_id == context["targetId"] and pages["a"].subscribers
        await receive(ws, lambda msg: msg.get("code") == "focus_moved")
        await ws.send(json.dumps({"type": "handback"}))
        await receive(ws, lambda msg: msg.get("code") == "undelivered_input")


async def test_two_viewers_cannot_share_or_reuse_the_focus_binding():
    async with takeover() as (server, _registry, handoff, first, pages, _tabs, context):
        async with websockets.connect(f"ws://127.0.0.1:{server.port}/h/{handoff.id}/ws", proxy=None) as second:
            second_tab = await receive(second, lambda msg: msg.get("type") == "tab")
            first_binding = await tap_binding(first, context, 11, x=10)
            second_binding = await tap_binding(second, second_tab, 22, x=20)
            assert first_binding["bindingId"] != second_binding["bindingId"]
            # Old token and a guessed current token both fail on the first connection.
            await first.send(json.dumps({"type": "insert", "text": "old-owner", **first_binding}))
            await first.send(json.dumps({"type": "insert", "text": "borrowed-token", **second_binding}))
            await first.send(json.dumps({"type": "key", "key": "Enter", **first_binding}))
            await asyncio.sleep(0.1)
            assert pages["a"].delivered == []
            assert pages["a"].keys == []
            error = await receive(first, lambda msg: msg.get("type") == "error")
            assert error["message"] == "Focus moved; tap the field again"
            await second.send(json.dumps({"type": "insert", "text": "right-owner", **second_binding}))
            await asyncio.wait_for(pages["a"].inserted.wait(), 1)
            assert pages["a"].delivered == ["right-owner"]


async def test_frame_header_carries_the_generation_of_its_jpeg():
    async with takeover() as (_server, _registry, _handoff, ws, pages, _tabs, context):
        pages["a"].emit("Page.screencastFrame", {
            "data": base64.b64encode(b"jpeg").decode(), "sessionId": 1,
            "metadata": {"deviceWidth": 800, "deviceHeight": 600},
        })
        header = await receive(ws, lambda msg: msg.get("type") == "frame")
        assert header["targetId"] == context["targetId"]
        assert header["focusGen"] == context["focusGen"]
        assert await ws.recv() == b"jpeg"


@pytest.mark.parametrize("failed_phase", ["mousePressed", "mouseReleased"])
async def test_failed_slow_focus_tap_never_types_in_the_previous_field(failed_phase):
    async with takeover() as (_server, _registry, _handoff, ws, pages, _tabs, context):
        page = pages["a"]
        page.fail_mouse = failed_phase
        page.mouse_gate = asyncio.Event()
        binding = await tap_binding(ws, context, 33, x=100)
        await asyncio.wait_for(page.mouse_entered.wait(), 1)
        await ws.send(json.dumps({"type": "insert", "text": "must-not-land", **binding}))
        await asyncio.sleep(0.05)
        assert page.delivered == []  # a slow focus tap must remain before text
        page.mouse_gate.set()
        await asyncio.sleep(0.1)
        assert page.delivery_focus == []
        error = await receive(ws, lambda msg: msg.get("type") == "error")
        assert error["message"] == "Focus moved; tap the field again"
        await ws.send(json.dumps({"type": "insert", "text": "late", **binding}))
        await asyncio.sleep(0.05)
        assert page.delivery_focus == []


async def test_failed_insert_is_reported_and_handback_requires_explicit_second_press():
    async with takeover() as (_server, _registry, handoff, ws, pages, _tabs, binding):
        pages["a"].fail_insert = True
        await ws.send(json.dumps({"type": "insert", "text": "lost", **binding}))
        error = await receive(ws, lambda msg: msg.get("code") == "input_failed")
        assert error["message"] == "Some typed text didn't reach the page; check the field"
        await ws.send(json.dumps({"type": "handback"}))
        warning = await receive(ws, lambda msg: msg.get("code") == "undelivered_input")
        assert warning["message"] == "Some input didn't reach the page — check it, then hand back again"
        assert handoff.state == "pending"
        assert pages["a"].delivered == []
        await ws.send(json.dumps({"type": "handback"}))
        await receive(ws, lambda msg: msg.get("state") == "handed_back")


@pytest.mark.parametrize("ending", ["retype", "decline"])
async def test_lost_text_warns_once_even_after_a_retype_and_decline_is_not_blocked(ending):
    async with takeover() as (_server, _registry, handoff, ws, pages, _tabs, context):
        pages["a"].fail_insert = True
        binding = await tap_binding(ws, context, 41)
        await ws.send(json.dumps({"type": "insert", "text": "lost", **binding}))
        await receive(ws, lambda msg: msg.get("code") == "input_failed")
        pages["a"].fail_insert = False
        if ending == "decline":
            await ws.send(json.dumps({"type": "decline"}))
            await receive(ws, lambda msg: msg.get("state") == "declined")
            return
        # The failure revoked the binding: the old token can't type any more.
        await ws.send(json.dumps({"type": "insert", "text": "stale", **binding}))
        await asyncio.sleep(0.05)
        assert pages["a"].delivered == []
        # A re-type needs a fresh tap; it lands, but no later success proves
        # the lost text arrived, so the first Hand back still warns.
        fresh = await tap_binding(ws, context, 42)
        await ws.send(json.dumps({"type": "insert", "text": "corrected", **fresh}))
        await asyncio.wait_for(pages["a"].inserted.wait(), 1)
        assert pages["a"].delivered == ["corrected"]
        await ws.send(json.dumps({"type": "handback"}))
        await receive(ws, lambda msg: msg.get("code") == "undelivered_input")
        assert handoff.state == "pending"
        await ws.send(json.dumps({"type": "handback"}))
        await receive(ws, lambda msg: msg.get("state") == "handed_back")


async def test_already_queued_success_does_not_erase_a_failed_character():
    async with takeover() as (_server, _registry, handoff, ws, pages, _tabs, binding):
        page = pages["a"]
        page.fail_texts = {"a"}
        page.release = asyncio.Event()
        for text in "abc":
            await ws.send(json.dumps({"type": "insert", "text": text, **binding}))
        await asyncio.wait_for(page.insert_started.wait(), 1)
        await ws.send(json.dumps({"type": "receipt-barrier"}))
        await receive(ws, lambda msg: msg.get("code") == "unknown_type")
        page.release.set()
        await receive(ws, lambda msg: msg.get("code") == "input_failed")
        await asyncio.sleep(0.1)
        # 'a' failed, so the binding is revoked: "bc" without "a" would be
        # wrong text in the field, so neither is sent.
        assert page.delivered == []
        await ws.send(json.dumps({"type": "handback"}))
        await receive(ws, lambda msg: msg.get("code") == "undelivered_input")
        assert handoff.state == "pending"


async def test_superseded_accepted_text_cannot_be_silently_handed_back():
    async with takeover() as (_server, _registry, handoff, ws, pages, _tabs, binding):
        page = pages["a"]
        page.release = asyncio.Event()
        await ws.send(json.dumps({"type": "insert", "text": "old", **binding}))
        await asyncio.wait_for(page.insert_started.wait(), 1)
        await tap_binding(ws, binding, 55)
        await ws.send(json.dumps({"type": "handback"}))
        await receive(ws, lambda msg: msg.get("code") == "undelivered_input")
        assert handoff.state == "pending"
        assert page.delivered == []


async def test_manual_keyboard_binding_cannot_resurrect_a_failed_focus_tap():
    async with takeover() as (_server, _registry, _handoff, ws, pages, _tabs, context):
        page = pages["a"]
        page.fail_mouse = "mousePressed"
        page.mouse_gate = asyncio.Event()
        await tap_binding(ws, context, 88)
        await asyncio.wait_for(page.mouse_entered.wait(), 1)
        await ws.send(json.dumps({"type": "bind", "requestId": 89,
            "targetId": context["targetId"], "focusGen": context["focusGen"]}))
        await asyncio.sleep(0.05)
        page.mouse_gate.set()
        error = await receive(ws, lambda msg: msg.get("requestId") == 89)
        assert error["type"] == "error"
        assert error["message"] == "Focus moved; tap the field again"


async def editable_tap(ws, context, request_id, x):
    await ws.send(json.dumps({"type": "tap", "x": x, "y": 10, "editable": True,
        "requestId": request_id, "targetId": context["targetId"], "focusGen": context["focusGen"]}))
    reply = await receive(ws, lambda msg: msg.get("type") == "binding" and msg.get("requestId") == request_id)
    return {"targetId": reply["targetId"], "focusGen": reply["focusGen"], "bindingId": reply["bindingId"]}


async def test_click_that_does_not_move_focus_never_types_into_the_old_field():
    async with takeover() as (_server, _registry, _handoff, ws, pages, _tabs, context):
        page = pages["a"]
        page.cancel_focus = True  # B cancels mousedown: focus stays on A
        binding = await editable_tap(ws, context, 51, x=200)
        await ws.send(json.dumps({"type": "insert", "text": "demo", **binding}))
        await asyncio.sleep(0.2)
        assert page.delivery_focus == [], "text went to the previously focused field"
        await receive(ws, lambda msg: msg.get("type") == "error")


async def test_keyboard_cannot_reclaim_focus_right_after_a_failed_tap():
    async with takeover() as (_server, _registry, _handoff, ws, pages, _tabs, context):
        page = pages["a"]
        page.fail_mouse = "mousePressed"
        await editable_tap(ws, context, 61, x=300)
        await receive(ws, lambda msg: msg.get("type") == "error")  # the tap failed
        # The phone presses Keyboard now (it may not have seen the error yet).
        await ws.send(json.dumps({"type": "bind", "requestId": 62,
            "targetId": context["targetId"], "focusGen": context["focusGen"]}))
        reply = await receive(ws, lambda msg: msg.get("requestId") == 62)
        assert reply.get("type") != "binding", "Keyboard re-authorised a failed focus"


async def test_failed_tab_key_revokes_the_binding_before_the_next_text():
    async with takeover() as (_server, _registry, _handoff, ws, pages, _tabs, context):
        page = pages["a"]
        binding = await editable_tap(ws, context, 71, x=10)
        page.fail_keys = True
        await ws.send(json.dumps({"type": "key", "key": "Tab", **binding}))
        await ws.send(json.dumps({"type": "insert", "text": "for-next-field", **binding}))
        await receive(ws, lambda msg: msg.get("code") == "input_failed")
        await asyncio.sleep(0.1)
        assert page.delivery_focus == [], "text meant for the next field went to the old one"


async def test_another_viewers_success_does_not_clear_lost_text():
    async with takeover() as (server, _registry, handoff, first, pages, _tabs, context):
        page = pages["a"]
        page.fail_insert = True
        a_binding = await editable_tap(first, context, 81, x=10)
        await first.send(json.dumps({"type": "insert", "text": "from-A", **a_binding}))
        await receive(first, lambda msg: msg.get("code") == "input_failed")
        page.fail_insert = False
        async with websockets.connect(f"ws://127.0.0.1:{server.port}/h/{handoff.id}/ws", proxy=None) as second:
            tab = await receive(second, lambda msg: msg.get("type") == "tab")
            b_binding = await editable_tap(second, tab, 82, x=20)
            await second.send(json.dumps({"type": "insert", "text": "from-B", **b_binding}))
            await asyncio.wait_for(page.inserted.wait(), 1)
            await second.send(json.dumps({"type": "handback"}))
            await receive(second, lambda msg: msg.get("code") == "undelivered_input")
            assert handoff.state == "pending"


async def test_keyboard_is_refused_after_a_verified_focus_mismatch():
    async with takeover() as (_server, _registry, _handoff, ws, pages, _tabs, context):
        page = pages["a"]
        page.cancel_focus = True   # the click happens; focus verifiably stays on the old field
        await editable_tap(ws, context, 91, x=200)
        await receive(ws, lambda msg: msg.get("code") == "focus_moved")
        await ws.send(json.dumps({"type": "bind", "requestId": 92,
            "targetId": context["targetId"], "focusGen": context["focusGen"]}))
        reply = await receive(ws, lambda msg: msg.get("requestId") == 92)
        assert reply.get("code") == "focus_failed"
        await ws.send(json.dumps({"type": "insert", "text": "Y", "bindingId": 999,
            "targetId": context["targetId"], "focusGen": context["focusGen"]}))
        await asyncio.sleep(0.1)
        assert page.delivery_focus == [], "typed into the previously focused field"


async def test_keyboard_fallback_is_offered_only_when_focus_is_unknown():
    async with takeover() as (_server, _registry, _handoff, ws, pages, _tabs, context):
        page = pages["a"]
        page.unknown_focus = True   # e.g. the tap landed on a cross-origin frame
        await editable_tap(ws, context, 93, x=200)
        note = await receive(ws, lambda msg: msg.get("code") == "focus_unconfirmed")
        assert "Keyboard" in note["message"]
        await ws.send(json.dumps({"type": "bind", "requestId": 94,
            "targetId": context["targetId"], "focusGen": context["focusGen"]}))
        reply = await receive(ws, lambda msg: msg.get("requestId") == 94)
        assert reply.get("type") == "binding"
        binding = {"targetId": reply["targetId"], "focusGen": reply["focusGen"],
                   "bindingId": reply["bindingId"]}
        await ws.send(json.dumps({"type": "insert", "text": "Z", **binding}))
        await asyncio.wait_for(page.inserted.wait(), 1)
        # The explicit fallback types into whatever the page has focused.
        assert page.delivery_focus == [("Z", page.focused)]


async def test_focus_moved_by_someone_else_after_a_verified_tap_revokes_the_binding():
    async with takeover() as (_server, _registry, _handoff, ws, pages, _tabs, context):
        page = pages["a"]
        binding = await editable_tap(ws, context, 101, x=10)
        await ws.send(json.dumps({"type": "insert", "text": "a", **binding}))
        await asyncio.wait_for(page.inserted.wait(), 1)
        page.inserted.clear()
        page.watch_after_input = False      # some time passes
        page.focused = "desktop-tabbed-field"  # the desktop user presses Tab
        await ws.send(json.dumps({"type": "insert", "text": "X", **binding}))
        await receive(ws, lambda msg: msg.get("code") == "focus_moved")
        assert page.delivery_focus == [("a", "field-at-10.0")]


async def test_focus_moved_by_our_own_tab_is_followed():
    async with takeover() as (_server, _registry, _handoff, ws, pages, _tabs, context):
        page = pages["a"]
        binding = await editable_tap(ws, context, 102, x=10)
        await ws.send(json.dumps({"type": "key", "key": "Tab", **binding}))
        await ws.send(json.dumps({"type": "insert", "text": "next", **binding}))
        await asyncio.wait_for(page.inserted.wait(), 1)
        assert page.delivery_focus == [("next", "next-field")]


async def test_superseded_keyboard_bind_still_gets_an_answer():
    async with takeover() as (server, _registry, handoff, first, pages, _tabs, context):
        page = pages["a"]
        gate = asyncio.Event()
        real = page._focus_watch

        def slow_capture(expr):
            return real(expr)

        page._focus_watch = slow_capture
        send_real = page.send

        async def send(method, params=None, *, timeout=10):
            if method == "Runtime.evaluate" and "w.bound = w.deep()" in (params or {}).get("expression", ""):
                await gate.wait()   # hold the Keyboard bind's capture
            return await send_real(method, params, timeout=timeout)

        page.send = send
        await first.send(json.dumps({"type": "bind", "requestId": 111,
            "targetId": context["targetId"], "focusGen": context["focusGen"]}))
        await asyncio.sleep(0.1)
        async with websockets.connect(f"ws://127.0.0.1:{server.port}/h/{handoff.id}/ws", proxy=None) as second:
            tab = await receive(second, lambda msg: msg.get("type") == "tab")
            await second.send(json.dumps({"type": "tap", "x": 20, "y": 10, "requestId": 112,
                "targetId": tab["targetId"], "focusGen": tab["focusGen"]}))
            await asyncio.sleep(0.1)
            gate.set()
            reply = await receive(first, lambda msg: msg.get("requestId") == 111, timeout=3)
            assert reply.get("type") != "binding"


async def test_capture_failure_still_reports_a_decidable_mismatch():
    async with takeover() as (_server, _registry, _handoff, ws, pages, _tabs, context):
        page = pages["a"]
        page.cancel_focus = True          # the click doesn't take focus
        real = page._focus_watch

        def failing_capture(expr):
            if "w.bound = w.deep()" in expr:
                return False              # isolated-world capture failed once
            return real(expr)

        page._focus_watch = failing_capture
        await editable_tap(ws, context, 131, x=200)
        await receive(ws, lambda msg: msg.get("code") == "focus_moved")
        await ws.send(json.dumps({"type": "bind", "requestId": 132,
            "targetId": context["targetId"], "focusGen": context["focusGen"]}))
        reply = await receive(ws, lambda msg: msg.get("requestId") == 132)
        assert reply.get("code") == "focus_failed", "Keyboard opened after a decidable mismatch"


async def test_slow_focus_watch_cannot_stale_the_membership_that_authorises_the_send():
    """Membership is checked last, so a slow focus watch never drops typing."""
    async with takeover() as (server, _registry, handoff, ws, pages, _tabs, context):
        page = pages["a"]
        live = server.live_views.get(handoff.id)
        binding = await editable_tap(ws, context, 121, x=10)
        send_real = page.send

        async def slow_focus_check(method, params=None, *, timeout=10, guard=None):
            if method == "Runtime.evaluate" and "const a = w.deep()" in (params or {}).get("expression", ""):
                await asyncio.sleep(0.4)   # longer than the 300 ms membership budget
            return await send_real(method, params, timeout=timeout, guard=guard)

        page.send = slow_focus_check
        live._input_member_cache = None
        for ch in "abc":
            await ws.send(json.dumps({"type": "insert", "text": ch, **binding}))
        for _ in range(60):
            if len(page.delivered) == 3:
                break
            await asyncio.sleep(0.05)
        assert page.delivered == ["a", "b", "c"]


async def test_handoff_ending_during_the_focus_watch_sends_no_typed_text():
    async with takeover() as (_server, registry, handoff, ws, pages, _tabs, context):
        page = pages["a"]
        binding = await editable_tap(ws, context, 141, x=10)
        send_real = page.send
        gate = asyncio.Event()

        attempts = []

        async def slow_check(method, params=None, *, timeout=10, **kw):
            if method == "Input.insertText":
                attempts.append(method)   # reaching the channel at all is the failure
            if method == "Runtime.evaluate" and "const a = w.deep()" in (params or {}).get("expression", ""):
                await gate.wait()
            return await send_real(method, params, timeout=timeout, **kw)

        page.send = slow_check
        await ws.send(json.dumps({"type": "insert", "text": "late", **binding}))
        await asyncio.sleep(0.1)
        # The handoff stops being pending while the check is in flight (as seen
        # by the worker), without the teardown that would also stop the worker.
        _server.live_views.get(handoff.id)._still_pending = lambda: False
        gate.set()
        await asyncio.sleep(0.2)
        assert page.delivered == []
        assert attempts == [], "an insert was attempted after the handoff ended"
