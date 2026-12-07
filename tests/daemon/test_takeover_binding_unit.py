"""Focus bindings are per viewer and per displayed document, never shared."""
from __future__ import annotations

import asyncio
import base64
import json

import pytest
import websockets

from .test_takeover_keyboard_unit import receive, takeover


async def tap_binding(ws, context, request_id, x=10):
    await ws.send(json.dumps({"type": "tap", "x": x, "y": 10,
        "requestId": request_id, "targetId": context["targetId"], "focusGen": context["focusGen"]}))
    reply = await receive(ws, lambda msg: msg.get("type") == "binding" and msg.get("requestId") == request_id)
    return {"targetId": reply["targetId"], "focusGen": reply["focusGen"], "bindingId": reply["bindingId"]}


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
async def test_retype_clears_failure_and_decline_is_not_blocked(ending):
    async with takeover() as (_server, _registry, _handoff, ws, pages, _tabs, binding):
        pages["a"].fail_insert = True
        await ws.send(json.dumps({"type": "insert", "text": "lost", **binding}))
        await receive(ws, lambda msg: msg.get("code") == "input_failed")
        pages["a"].fail_insert = False
        if ending == "retype":
            await ws.send(json.dumps({"type": "insert", "text": "corrected", **binding}))
            await asyncio.wait_for(pages["a"].inserted.wait(), 1)
            assert pages["a"].delivered == ["corrected"]
        action, state = ("decline", "declined") if ending == "decline" else ("handback", "handed_back")
        await ws.send(json.dumps({"type": action}))
        await receive(ws, lambda msg: msg.get("state") == state)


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
        assert page.delivered == ["b", "c"]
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
