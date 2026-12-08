"""Round-2 boundary seams: wire guard, record-backed scrubbing, install config."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from urllib.parse import quote, quote_plus

import httpx
import pytest

from browserwright.daemon.server.handoff import Handoff
from browserwright.daemon.server.relay import RelayServer
from browserwright.daemon.server.upstream import CdpUpstream

from .test_takeover_keyboard_unit import receive, takeover


def _handoff() -> Handoff:
    return Handoff(
        id="h1", session_id="s", session_name="n", reason="r",
        created_at=0.0, expires_at=0.0, timeout_s=1.0,
    )


VALUE = "p@ss/word! +plus"
ENCODINGS = [
    quote(VALUE, safe="!'()*-._~"),  # JavaScript encodeURIComponent
    quote_plus(VALUE),  # application/x-www-form-urlencoded
]


@pytest.mark.parametrize("encoded", ENCODINGS)
def test_handoff_scrubs_raw_and_encoded_values_by_whole_field(encoded):
    h = _handoff()
    h.remember_sensitive_value(VALUE)
    assert h.scrub_field(f"https://example.test/page?q={encoded}") == "https://example.test/•••"
    assert h.scrub_field(f"before {encoded} after") == "•••"
    assert h.scrub_field(VALUE) == "•••"
    assert h.scrub_payload({"title": f"x {encoded}", "url": "https://e.test/ok",
                            "items": [f"y {VALUE}"]}) == {
        "title": "•••", "url": "https://e.test/ok", "items": ["•••"],
    }
    # A handoff without values passes everything through.
    assert _handoff().scrub_field(f"x {VALUE}") == f"x {VALUE}"


def test_extension_transport_guard_runs_at_the_actual_write():
    state = {"value": "pending"}
    writes = []

    class Conn:
        async def send(self, frame):
            writes.append((json.loads(frame)["method"], state["value"]))

    ext = SimpleNamespace(conn=Conn(), pending={}, pending_meta={},
                          hello_received=asyncio.Event())
    relay = object.__new__(RelayServer)
    relay._next_cmd_id = 1
    body = {"type": "command", "method": "Input.insertText", "params": {"text": "x"}}
    body["id"] = 1
    # A pending write is recorded with the state read at send time.
    with pytest.raises(asyncio.TimeoutError):
        asyncio.run(relay._request(
            ext, dict(body), timeout=0.05,
            guard=lambda: state["value"] == "pending",
        ))
    assert writes and all(w == ("Input.insertText", "pending") for w in writes)
    # Once the state flips, the guard rejects before any write.
    state["value"] = "handed_back"
    writes.clear()
    with pytest.raises(RuntimeError, match="guard rejected"):
        asyncio.run(relay._request(
            ext, dict(body), timeout=0.05,
            guard=lambda: state["value"] == "pending",
        ))
    assert writes == []


def test_cdp_transport_guard_runs_before_the_socket_write():
    frames = []
    state = {"value": "pending"}

    class Ws:
        async def send(self, frame):
            frames.append((json.loads(frame)["method"], state["value"]))

    upstream = object.__new__(CdpUpstream)
    upstream._ws = Ws()
    upstream._pending_internal = {}
    upstream._next_internal_id = 1
    state["value"] = "handed_back"
    with pytest.raises(RuntimeError, match="guard rejected"):
        asyncio.run(upstream.send_command(
            "Input.insertText", {"text": "x"},
            guard=lambda: state["value"] == "pending",
        ))
    assert frames == []


async def test_takeover_scrubs_ws_and_http_from_the_handoff_record():
    encoded = ENCODINGS[0]
    async with takeover() as (server, registry, handoff, ws, pages, tabs, _binding):
        handoff.remember_sensitive_value(VALUE)
        handoff.reason = f"reason {encoded}"
        tabs[0]["url"] = f"https://example.test/page?q={encoded}"
        pages["a"].emit("Target.targetInfoChanged", {"targetInfo": {
            "targetId": "a", "url": tabs[0]["url"], "title": f"title {encoded}",
        }})
        tab = await receive(ws, lambda msg: msg.get("type") == "tab"
                            and msg.get("title") == "•••")
        assert tab["url"] == "https://example.test/•••"
        assert tab["title"] == "•••"
        assert VALUE not in json.dumps(tab) and encoded not in json.dumps(tab)

        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{server.port}") as client:
            page = (await client.get(f"/h/{handoff.id}")).text
            index = (await client.get("/")).text
        for body in (page, index):
            assert VALUE not in body and encoded not in body
            assert "•••" in body

        await registry.hand_back(handoff.id, final={
            "url": f"https://example.test/final?q={encoded}",
            "title": f"final {encoded}",
        })
        import websockets
        async with websockets.connect(
            f"ws://127.0.0.1:{server.port}/h/{handoff.id}/ws", proxy=None,
        ) as reconnected:
            state = json.loads(await reconnected.recv())
        assert state["state"] == "handed_back"
        assert state["final"]["url"] == "https://example.test/•••"
        assert state["final"]["title"] == "•••"
        assert VALUE not in json.dumps(state) and encoded not in json.dumps(state)
        ended = None
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{server.port}") as client:
            ended = (await client.get(f"/h/{handoff.id}")).text
        assert VALUE not in ended and encoded not in ended


def test_extension_guard_and_write_happen_in_one_step():
    """No other task may run between the guard and the actual write."""
    state = {"value": "pending"}
    writes = []

    class Conn:
        async def send(self, frame):
            # The write itself (websockets writes text frames synchronously).
            writes.append((json.loads(frame)["method"], state["value"]))

    async def scenario():
        ext = SimpleNamespace(conn=Conn(), pending={}, pending_meta={},
                              hello_received=asyncio.Event())
        relay = object.__new__(RelayServer)
        relay._next_cmd_id = 1
        body = {"type": "command", "method": "Input.insertText", "params": {"text": "x"}}

        def guard():
            ok = state["value"] == "pending"
            # Whatever runs next on the loop ends the handoff.
            asyncio.get_running_loop().call_soon(state.__setitem__, "value", "cancelled")
            return ok

        with pytest.raises(asyncio.TimeoutError):
            await relay._request(ext, body, timeout=0.05, guard=guard)

    asyncio.run(scenario())
    assert writes == [("Input.insertText", "pending")], writes


def test_url_with_the_value_in_userinfo_or_host_is_fully_redacted():
    h = _handoff()
    h.remember_sensitive_value("hunter2secret")
    secret = "hunter2secret"
    assert h.scrub_field("https://user:" + secret + "@example.test/x") == "•••"
    assert h.scrub_field("https://hunter2secret.example.test/x") == "•••"
    assert h.scrub_field("https://example.test/?q=hunter2secret") == "https://example.test/•••"


def test_handback_final_from_the_front_tab_is_scrubbed():
    from browserwright.daemon.server.handoff import HandoffRegistry

    async def front(_sid):
        return {"url": "https://example.test/#hunter2secret", "title": "hi hunter2secret"}

    async def scenario():
        reg = HandoffRegistry(read_front_tab=front)
        h, _c, _g = reg.start("s", "n", "r", timeout_s=60)
        h.remember_sensitive_value("hunter2secret")
        done = await reg.hand_back(h.id)
        await reg.aclose()
        return done.final

    final = asyncio.run(scenario())
    assert "hunter2secret" not in json.dumps(final), final


def test_next_handoff_of_the_session_keeps_scrubbing_earlier_values():
    from browserwright.daemon.server.handoff import HandoffRegistry

    async def scenario():
        reg = HandoffRegistry()
        first, _c, _g = reg.start("s", "n", "r1", timeout_s=60)
        first.remember_sensitive_value("hunter2secret")
        reg.cancel(first.id)
        second, _c, _g = reg.start("s", "n", "r2", timeout_s=60)
        out = second.scrub_field("title hunter2secret")
        other, _c, _g = reg.start("other-session", "n", "r3", timeout_s=60)
        untouched = other.scrub_field("title hunter2secret")
        await reg.aclose()
        return out, untouched

    out, untouched = asyncio.run(scenario())
    assert out == "•••"
    assert untouched == "title hunter2secret"


def test_zero_budget_never_writes():
    writes = []

    class Conn:
        async def send(self, frame):
            writes.append(frame)

    async def scenario():
        ext = SimpleNamespace(conn=Conn(), pending={}, pending_meta={},
                              hello_received=asyncio.Event())
        relay = object.__new__(RelayServer)
        relay._next_cmd_id = 1
        with pytest.raises(asyncio.TimeoutError):
            await relay._request(ext, {"type": "closeTab", "tabId": 1}, timeout=0)

    asyncio.run(scenario())
    assert writes == []


def test_inherited_values_expire_with_the_earlier_record():
    from browserwright.daemon.server.handoff import HandoffRegistry

    async def scenario():
        reg = HandoffRegistry()
        a, _c, _g = reg.start("s", "n", "a", timeout_s=60)
        a.remember_sensitive_value("valueA-zz9")
        reg.cancel(a.id)
        b, _c, _g = reg.start("s", "n", "b", timeout_s=60)
        while_retained = b.scrub_field("x valueA-zz9")
        reg._by_id.pop(a.id)          # A is pruned
        reg.cancel(b.id)
        c, _c, _g = reg.start("s", "n", "c", timeout_s=60)
        after_prune = (b.scrub_field("x valueA-zz9"), c.scrub_field("x valueA-zz9"))
        await reg.aclose()
        return while_retained, after_prune

    while_retained, after_prune = asyncio.run(scenario())
    assert while_retained == "•••"
    # B still owns its snapshot (dies with B, so a still-retained B never
    # re-emits it); C copies only *own* values, so nothing chains from A.
    assert after_prune == ("•••", "x valueA-zz9")


def test_a_value_that_is_a_full_origin_is_fully_redacted():
    h = _handoff()
    h.remember_sensitive_value("https://secret-host.test")
    assert h.scrub_field("https://secret-host.test/landing?x=1") == "•••"


def test_approval_domain_never_names_an_echoed_host():
    from browserwright.daemon.server.takeover import approval_domain

    h = _handoff()
    h.remember_sensitive_value("zz9echo")
    assert approval_domain(h, "https://zz9echo.example.test/login") == "this site"
    assert approval_domain(h, "https://login.example.test/") == "login.example.test"


def test_bark_title_is_scrubbed():
    import httpx

    from browserwright.daemon.server.notify import BarkNotifier

    sent = []

    def handler(request):
        sent.append(request.content.decode())
        return httpx.Response(200, json={"code": 200})

    h = _handoff()
    h.reason = "Sign in again: zz9echo"
    h.remember_sensitive_value("zz9echo")
    notifier = BarkNotifier(endpoint_resolver=lambda: "http://127.0.0.1:9/KEY",
                            transport=httpx.MockTransport(handler))
    asyncio.run(notifier.notify_handoff_created(h, "http://t.example/h/x"))
    assert sent and "zz9echo" not in sent[0]


def test_a_later_pending_handoff_keeps_scrubbing_after_the_source_is_pruned():
    from browserwright.daemon.server.handoff import HandoffRegistry

    async def scenario():
        reg = HandoffRegistry()
        a, _c, _g = reg.start("s", "n", "a", timeout_s=60)
        a.remember_sensitive_value("zz9-keep")
        reg.cancel(a.id)
        b, _c, _g = reg.start("s", "n", "b", timeout_s=60)
        reg._by_id.pop(a.id)            # A pruned while B is still pending
        out = b.scrub_field("x zz9-keep")
        reg.cancel(b.id)
        reg._by_id.pop(b.id)            # B pruned too: nothing chains to C
        c, _c, _g = reg.start("s", "n", "c", timeout_s=60)
        later = c.scrub_field("x zz9-keep")
        await reg.aclose()
        return out, later

    out, later = asyncio.run(scenario())
    assert out == "•••"
    assert later == "x zz9-keep"


@pytest.mark.asyncio
async def test_handoff_wait_never_rewrites_the_state_enum():
    from .test_handoff_arming_barrier import Harness

    harness = Harness()
    try:
        result = await harness.start()
        h = harness.registry._by_id[result["id"]]
        h.remember_sensitive_value("pending")      # a value equal to the enum
        await harness.router.route_from_client(harness.client, json.dumps({
            "id": 2, "method": "BrowserwrightDaemon.handoff.wait",
            "params": {"id": h.id, "timeout_s": 0},
        }))
        reply = harness.replies[-1]["result"]
        assert reply["state"] == "pending"
    finally:
        await harness.close()


@pytest.mark.asyncio
async def test_handoff_list_and_start_scrub_the_reason():
    from .test_handoff_arming_barrier import Harness

    harness = Harness()
    try:
        result = await harness.start()
        h = harness.registry._by_id[result["id"]]
        h.reason = "Sign in again zz9-echo"
        h.remember_sensitive_value("zz9-echo")
        await harness.router.route_from_client(harness.client, json.dumps({
            "id": 3, "method": "BrowserwrightDaemon.handoff.list", "params": {}}))
        assert "zz9-echo" not in json.dumps(harness.replies[-1])
        await harness.router.route_from_client(harness.client, json.dumps({
            "id": 4, "method": "BrowserwrightDaemon.handoff.start",
            "params": {"reason": "anything"}}))   # idempotent: returns the pending one
        assert "zz9-echo" not in json.dumps(harness.replies[-1])
    finally:
        await harness.close()


@pytest.mark.asyncio
async def test_viewer_of_a_later_handoff_gets_scrubbed_echoes_and_the_real_state():
    import websockets

    from browserwright.daemon.server.handoff import Handoff as _H

    async with takeover() as (server, registry, handoff, _ws, pages, tabs, _ctx):
        # An earlier retained handoff of the same session filled two values,
        # one of which equals a protocol enum.
        earlier = _H(id="hEarlier", session_id=handoff.session_id, session_name="n",
                     reason="r", created_at=0.0, expires_at=0.0, timeout_s=1.0,
                     state="cancelled")
        earlier.remember_sensitive_value("pending")
        earlier.remember_sensitive_value("zz9echo")
        registry._by_id[earlier.id] = earlier
        # The page echoes the earlier value into its title.
        tabs[0]["title"] = "Welcome zz9echo"
        pages["a"].emit("Target.targetInfoChanged", {"targetInfo": {
            "targetId": "a", "url": "https://example.test/a", "title": "Welcome zz9echo"}})
        async with websockets.connect(
                f"ws://127.0.0.1:{server.port}/h/{handoff.id}/ws", proxy=None) as viewer:
            seen = []
            try:
                async with asyncio.timeout(1.5):
                    while True:
                        msg = await viewer.recv()
                        if isinstance(msg, str):
                            seen.append(json.loads(msg))
            except TimeoutError:
                pass
        assert "zz9echo" not in json.dumps(seen)
        states = [m["state"] for m in seen if m.get("type") == "state"]
        assert states and all(s == "pending" for s in states), states


def test_nested_page_data_named_like_protocol_fields_is_still_scrubbed():
    h = _handoff()
    h.remember_sensitive_value("email")          # a legitimate input type, filled as a value
    msg = {"type": "editables", "targetId": "t1", "rects": [{"type": "email", "x": 1}]}
    out = h.scrub_payload(msg)
    assert out["type"] == "editables"           # top-level message type kept
    assert out["rects"][0]["type"] == "•••"     # page data scrubbed


def test_client_echoed_ids_are_kept_only_when_id_shaped():
    h = _handoff()
    h.remember_sensitive_value("zz9echo")
    out = h.scrub_payload({"type": "error", "code": "focus_moved",
                           "requestId": {"note": "zz9echo"}, "bindingId": 7})
    assert "zz9echo" not in json.dumps(out)
    assert out["code"] == "focus_moved" and out["bindingId"] == 7


def test_stream_hidden_reason_survives_an_inherited_value_equal_to_it():
    h = _handoff()
    h.remember_sensitive_value("hidden")
    assert h.scrub_payload({"type": "stream", "active": False, "reason": "hidden"}) == {
        "type": "stream", "active": False, "reason": "hidden"}
    # ...but a state message's free-text reason is still scrubbed.
    assert h.scrub_payload({"type": "state", "state": "pending", "reason": "hidden"})["reason"] == "•••"


def test_tab_ids_survive_while_tab_titles_are_scrubbed():
    h = _handoff()
    h.remember_sensitive_value("7")            # a filled value that collides with an id
    h.remember_sensitive_value("zz9echo")
    msg = {"type": "tabs", "tabs": [
        {"targetId": "ext-tab-71", "url": "https://e.test/", "title": "hi zz9echo", "shown": True},
    ]}
    out = h.scrub_payload(msg)
    tab = out["tabs"][0]
    assert tab["targetId"] == "ext-tab-71"     # routable: the switcher echoes it back
    assert tab["title"] == "•••"
    assert tab["shown"] is True
    # Only tabs[].targetId is exempt: the same key elsewhere nested is scrubbed.
    other = h.scrub_payload({"type": "editables", "rects": [{"targetId": "ext-tab-71"}]})
    assert other["rects"][0]["targetId"] == "•••"


@pytest.mark.asyncio
async def test_switching_with_a_colliding_tab_id_still_works_and_titles_stay_masked():
    import websockets

    async with takeover() as (server, _registry, handoff, _ws, pages, tabs, _ctx):
        handoff.remember_sensitive_value("7")
        handoff.remember_sensitive_value("zz9echo")
        tabs.append({"targetId": "tab-71", "url": "https://e.test/b", "title": "B zz9echo"})
        live = server.live_views.get(handoff.id)
        await live.refresh_tabs()
        async with websockets.connect(
                f"ws://127.0.0.1:{server.port}/h/{handoff.id}/ws", proxy=None) as viewer:
            seen = []

            def is_listing(m):
                seen.append(m.get("type"))
                return m.get("type") == "tabs" and any(t["targetId"] == "tab-71" for t in m["tabs"])

            try:
                listing = await receive(viewer, is_listing, timeout=3)
            except TimeoutError:
                raise AssertionError(f"no tabs listing; saw {seen}; live tabs={live._tabs}")
            assert "zz9echo" not in json.dumps(listing)
            received_id = next(t["targetId"] for t in listing["tabs"] if t["url"] == "https://e.test/b")
            assert received_id == "tab-71"
            await live.switch_to_session_tab("a")           # move away first (auto-follow showed it)
            assert live.target_id == "a"
            await viewer.send(json.dumps({"type": "switch", "targetId": received_id}))
            after = []
            try:
                await receive(viewer, lambda m: after.append(m) or (
                    m.get("type") == "tab" and m.get("targetId") == "tab-71"), timeout=3)
            except TimeoutError:
                raise AssertionError(f"no switch; saw {after}") from None
        assert live.target_id == "tab-71"
