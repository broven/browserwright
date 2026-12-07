"""Unit tests for `cdp --attach` per-session tab ownership (ADR-0017 / #150).

Covers:
  - owned-target bookkeeping on `CdpUpstream` (`owns_browser=False`):
    open_tab, note_owned_target (/cdp passthrough), transitive popups via
    `openerId` (events + enumeration), `Target.targetDestroyed` eviction;
  - scoping of `list_tabs`, `get_targets`, `target_belongs_to_session`, and
    `current_page` (never adopts an unowned tab; opens a fresh one);
  - `end_session` closing only owned targets within deadline while leaving
    unowned targets and the browser untouched;
  - daemon-restart reseed from `ledger.runtime.current_target_id` + transitive
    `openerId` chain;
  - `owns_browser=True` (`cdp --create`) remaining unscoped;
  - facade raw-CDP `Target.createTarget` sniffer (`_make_target_create_sniffer`).
"""
from __future__ import annotations

import asyncio
import json
import time

import pytest

from browserwright.daemon.server.facade import _make_target_create_sniffer
from browserwright.daemon.server.upstream import CdpUpstream


async def _noop(_value: str) -> None:
    return None


@pytest.mark.asyncio
async def test_attach_current_page_never_adopts_unowned_tab():
    """An attach-owned session with an empty owned set opens its own tab even
    when the attached browser already has a user tab."""
    browser_targets = [
        {"targetId": "user-1", "type": "page", "url": "https://user.test/",
         "title": "User", "attached": False},
    ]
    calls: list[tuple[str, dict | None]] = []

    async def cmd(method, params=None, session_id=None, timeout=10.0):
        calls.append((method, params))
        if method == "Target.getTargets":
            return {"result": {"targetInfos": list(browser_targets)}}
        if method == "Target.createTarget":
            tid = "sess-1"
            browser_targets.append({
                "targetId": tid, "type": "page",
                "url": params["url"], "title": "", "attached": False,
            })
            return {"result": {"targetId": tid}}
        if method == "Target.attachToTarget":
            return {"result": {"sessionId": f"sid-{params['targetId']}"}}
        raise AssertionError(method)

    up = CdpUpstream(_noop, _noop, session_id="s1", owns_browser=False)
    up.send_command = cmd

    # Before opening anything, user-1 is neither listed nor authorized.
    assert await up.list_tabs("s1") == []
    assert await up.target_belongs_to_session("s1", "user-1") is False

    page = await up.current_page("s1")
    assert page["targetId"] == "sess-1"
    assert await up.target_belongs_to_session("s1", "sess-1") is True
    assert await up.target_belongs_to_session("s1", "user-1") is False
    listed = await up.list_tabs("s1")
    assert [t["targetId"] for t in listed] == ["sess-1"]


@pytest.mark.asyncio
async def test_attach_tracks_passthrough_popups_and_destruction():
    """Owned set grows via note_owned_target + transitive openerId popups,
    and shrinks on targetDestroyed."""
    browser_targets = [
        {"targetId": "user-1", "type": "page", "url": "https://user.test/",
         "title": "User"},
        {"targetId": "user-popup", "type": "page", "url": "https://user.test/p",
         "title": "UserPopup", "openerId": "user-1"},
        {"targetId": "a-1", "type": "page", "url": "https://a.test/",
         "title": "A1"},
        {"targetId": "a-popup-1", "type": "page", "url": "https://a.test/p1",
         "title": "AP1", "openerId": "a-1"},
        {"targetId": "a-popup-2", "type": "page", "url": "https://a.test/p2",
         "title": "AP2", "openerId": "a-popup-1"},
    ]

    async def cmd(method, params=None, session_id=None, timeout=10.0):
        if method == "Target.getTargets":
            return {"result": {"targetInfos": list(browser_targets)}}
        raise AssertionError(method)

    up = CdpUpstream(_noop, _noop, session_id="sA", owns_browser=False)
    up.send_command = cmd

    # /cdp passthrough notifies a-1; popup events arrive for a-popup-1 and user-popup.
    up.note_owned_target("a-1")
    up._note_target_info_event(browser_targets[1])  # user-popup -> ignored
    up._note_target_info_event(browser_targets[3])  # a-popup-1 -> adopted

    assert await up.target_belongs_to_session("sA", "a-1") is True
    assert await up.target_belongs_to_session("sA", "a-popup-1") is True
    assert await up.target_belongs_to_session("sA", "user-popup") is False

    # Enumeration absorbs transitive popup a-popup-2 even without an event.
    tabs = await up.list_tabs("sA")
    assert [t["targetId"] for t in tabs] == ["a-1", "a-popup-1", "a-popup-2"]

    # Destruction evicts a-popup-1.
    up._forget_target("a-popup-1")
    assert await up.target_belongs_to_session("sA", "a-popup-1") is False
    browser_targets[:] = [t for t in browser_targets if t["targetId"] != "a-popup-1"]
    env = await up.get_targets({}, "sA")
    assert [t["targetId"] for t in env["result"]["targetInfos"]] == ["a-1", "a-popup-2"]


@pytest.mark.asyncio
async def test_attach_reseed_from_ledger_and_transitive_popups(monkeypatch):
    """After a daemon restart, re-open reseeds from runtime.current_target_id
    when still alive plus transitive openerId descendants — never user tabs."""
    rows = {
        "s1": {"id": "s1", "backend": "cdp", "owner": "attach",
               "runtime": {"current_target_id": "a-1"}},
        "s2": {"id": "s2", "backend": "cdp", "owner": "attach",
               "runtime": {"current_target_id": "dead-tab"}},
    }
    monkeypatch.setattr("browserwright.session_registry.get", rows.get)

    live_targets = [
        {"targetId": "user-1", "type": "page", "url": "https://user.test/"},
        {"targetId": "a-1", "type": "page", "url": "https://a.test/"},
        {"targetId": "a-pop", "type": "page", "url": "https://a.test/pop",
         "openerId": "a-1"},
        {"targetId": "a-pop-child", "type": "page", "url": "https://a.test/pop2",
         "openerId": "a-pop"},
        {"targetId": "a-other-lost", "type": "page", "url": "https://a.test/other"},
    ]

    async def cmd(method, params=None, session_id=None, timeout=10.0):
        assert method == "Target.getTargets"
        return {"result": {"targetInfos": live_targets}}

    up1 = CdpUpstream(_noop, _noop, session_id="s1", owns_browser=False)
    up1.send_command = cmd
    await up1._reseed_owned_targets()

    assert up1._owned_targets == {"a-1", "a-pop", "a-pop-child"}
    assert await up1.target_belongs_to_session("s1", "user-1") is False
    # Other pre-restart tabs not linked by openerId are not re-attributed.
    assert await up1.target_belongs_to_session("s1", "a-other-lost") is False

    # Dead ledger anchor -> stays empty (does not adopt user-1).
    up2 = CdpUpstream(_noop, _noop, session_id="s2", owns_browser=False)
    up2.send_command = cmd
    await up2._reseed_owned_targets()
    assert up2._owned_targets == set()


@pytest.mark.asyncio
async def test_attach_end_session_closes_only_owned_targets_and_honors_deadline():
    """end_session closes only live owned targets (incl. popups), leaves
    unowned targets untouched, and stops cooperatively on deadline."""
    closed_calls: list[str] = []
    live = [
        {"targetId": "user-1", "type": "page", "url": "https://user.test/"},
        {"targetId": "a-1", "type": "page", "url": "https://a.test/"},
        {"targetId": "a-pop", "type": "page", "url": "https://a.test/pop",
         "openerId": "a-1"},
    ]

    async def cmd(method, params=None, session_id=None, timeout=10.0):
        if method == "Target.getTargets":
            return {"result": {"targetInfos": list(live)}}
        if method == "Target.closeTarget":
            closed_calls.append(params["targetId"])
            return {"result": {"success": True}}
        raise AssertionError(method)

    up = CdpUpstream(_noop, _noop, session_id="s1", owns_browser=False)
    up.send_command = cmd
    up.note_owned_target("a-1")

    res = await up.end_session("s1", deadline=time.monotonic() + 10.0)
    assert res["ok"] is True
    assert res["partial"] is False
    assert res["timedOut"] is False
    assert sorted(res["closed"]) == ["a-1", "a-pop"]
    assert sorted(closed_calls) == ["a-1", "a-pop"]
    assert "user-1" not in closed_calls
    assert up._owned_targets == set()

    # Expired deadline reports partial / timedOut without closing unowned tabs.
    up2 = CdpUpstream(_noop, _noop, session_id="s1", owns_browser=False)
    up2.send_command = cmd
    up2.note_owned_target("a-1")
    res_timeout = await up2.end_session("s1", deadline=time.monotonic() - 1.0)
    assert res_timeout["ok"] is False
    assert res_timeout["partial"] is True
    assert res_timeout["timedOut"] is True
    assert res_timeout["failed"] == ["a-1"]


@pytest.mark.asyncio
async def test_attach_end_session_handles_slow_close_timeout():
    async def slow_cmd(method, params=None, session_id=None, timeout=10.0):
        if method == "Target.getTargets":
            return {"result": {"targetInfos": [
                {"targetId": "a-1", "type": "page", "url": "https://a.test/"},
            ]}}
        if method == "Target.closeTarget":
            raise asyncio.TimeoutError
        raise AssertionError(method)

    up = CdpUpstream(_noop, _noop, session_id="s1", owns_browser=False)
    up.send_command = slow_cmd
    up.note_owned_target("a-1")

    res = await up.end_session("s1", deadline=time.monotonic() + 5.0)
    assert res["ok"] is False
    assert res["partial"] is True
    assert res["timedOut"] is True
    assert res["failed"] == ["a-1"]
    assert res["unknown"] == ["a-1"]


@pytest.mark.asyncio
async def test_create_owned_cdp_remains_unscoped():
    """cdp --create (`owns_browser=True`) owns the entire browser as before."""
    live = [
        {"targetId": "t-1", "type": "page", "url": "https://one.test/"},
    ]

    async def cmd(method, params=None, session_id=None, timeout=10.0):
        if method == "Target.getTargets":
            return {"result": {"targetInfos": live}}
        raise AssertionError(method)

    up = CdpUpstream(_noop, _noop, session_id="s1", owns_browser=True)
    up.send_command = cmd

    assert await up.target_belongs_to_session("s1", "t-1") is True
    assert [t["targetId"] for t in await up.list_tabs("s1")] == ["t-1"]
    env = await up.get_targets({}, "s1")
    assert env == {"result": {"targetInfos": live}}


def test_facade_target_create_sniffer_tracks_requests_and_skips_hot_path(
    monkeypatch,
):
    """Sniffer reports Target.createTarget responses and skips json.loads on
    non-matching frames."""
    seen: list[str] = []
    sniff_c2u, sniff_u2c = _make_target_create_sniffer(seen.append)

    real_loads = json.loads
    loads_calls = 0

    def counting_loads(raw):
        nonlocal loads_calls
        loads_calls += 1
        return real_loads(raw)

    monkeypatch.setattr("browserwright.daemon.server.facade.json.loads",
                        counting_loads)

    # Unrelated frames do NOT trigger json.loads.
    sniff_c2u('{"id":1,"method":"Page.navigate","params":{"url":"https://x"}}')
    sniff_u2c('{"id":1,"result":{"frameId":"F1"}}')
    sniff_u2c('{"method":"Network.responseReceived","params":{}}')
    assert loads_calls == 0

    # Target.createTarget request + response (including interleaved event + bytes).
    sniff_c2u('{"id":42,"method":"Target.createTarget","params":{"url":"about:blank"}}')
    assert loads_calls == 1
    sniff_u2c('{"method":"Target.targetCreated","params":{"targetInfo":{"targetId":"X"}}}')
    assert loads_calls == 1  # skipped because no '"id"'
    sniff_u2c('{"id":42,"result":{"targetId":"T-NEW-1"}}')
    assert seen == ["T-NEW-1"]
    assert loads_calls == 2

    # Once pending empties, subsequent responses are skipped without parsing.
    sniff_u2c('{"id":99,"result":{"data":"huge-screenshot"}}')
    assert loads_calls == 2

    # Error response clears pending cleanly without reporting a target.
    sniff_c2u(b'{"id":43,"method":"Target.createTarget","params":{"url":"bad"}}')
    sniff_u2c(b'{"id":43,"error":{"code":-32000,"message":"failed"}}')
    assert seen == ["T-NEW-1"]
    # Pending is now empty again -> next response skips json.loads.
    before = loads_calls
    sniff_u2c('{"id":100,"result":{}}')
    assert loads_calls == before


def test_facade_target_create_sniffer_caps_and_expires_pending_ids(monkeypatch):
    """Unanswered Target.createTarget requests are capped by max_pending and
    expired after ttl_s so memory and hot-path parsing stay bounded."""
    seen: list[str] = []
    now = [100.0]
    sniff_c2u, sniff_u2c = _make_target_create_sniffer(
        seen.append, max_pending=2, ttl_s=10.0, clock=lambda: now[0],
    )

    # Exceed max_pending=2: id=1 is evicted, ids 2 and 3 remain.
    for rid in (1, 2, 3):
        sniff_c2u(json.dumps({"id": rid, "method": "Target.createTarget", "params": {}}))
    sniff_u2c(json.dumps({"id": 1, "result": {"targetId": "T1"}}))
    sniff_u2c(json.dumps({"id": 2, "result": {"targetId": "T2"}}))
    assert seen == ["T2"]

    # Advance past ttl_s=10.0: id=3 expires before json.loads runs on u->c.
    now[0] += 11.0
    real_loads = json.loads
    loads_calls = 0

    def counting_loads(raw):
        nonlocal loads_calls
        loads_calls += 1
        return real_loads(raw)

    monkeypatch.setattr("browserwright.daemon.server.facade.json.loads",
                        counting_loads)
    sniff_u2c(json.dumps({"id": 3, "result": {"targetId": "T3"}}))
    assert seen == ["T2"]
    assert loads_calls == 0


@pytest.mark.asyncio
async def test_cold_end_session_closes_temp_connection_on_cancel_and_error(
    monkeypatch,
):
    """Cold attach end_session opens a temporary upstream connection to close
    owned tabs; cancelling or failing during Target.getTargets must still
    close that temporary connection without leaking websocket/tasks."""
    from types import SimpleNamespace

    rows = {
        "s1": {"id": "s1", "backend": "cdp", "owner": "attach",
               "runtime": {"current_target_id": "a-1"}},
    }
    monkeypatch.setattr("browserwright.session_registry.get", rows.get)

    # Variant A: open() succeeds, Target.getTargets hangs and caller cancels.
    closed_reasons: list[str] = []
    entered_get_targets = asyncio.Event()

    up = CdpUpstream(
        _noop, _noop, cfg=SimpleNamespace(), session_id="s1", owns_browser=False,
    )

    async def fake_open(ws_url=None, *, timeout=None):
        up._ws = object()  # type: ignore[assignment]
        up._owned_targets.add("a-1")

    async def fake_close(*, code=1000, reason=""):
        closed_reasons.append(reason)
        up._ws = None

    async def hanging_cmd(method, params=None, session_id=None, timeout=10.0):
        if method == "Target.getTargets":
            entered_get_targets.set()
            await asyncio.Future()
        raise AssertionError(method)

    up.open = fake_open  # type: ignore[method-assign]
    up.close = fake_close  # type: ignore[method-assign]
    up.send_command = hanging_cmd  # type: ignore[method-assign]

    task = asyncio.create_task(up.end_session("s1"))
    await entered_get_targets.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert closed_reasons == ["end_session"]
    assert up._ws is None

    # Variant B: open() succeeds, Target.getTargets raises ConnectionError.
    closed_reasons_b: list[str] = []
    up_b = CdpUpstream(
        _noop, _noop, cfg=SimpleNamespace(), session_id="s1", owns_browser=False,
    )

    async def fake_open_b(ws_url=None, *, timeout=None):
        up_b._ws = object()  # type: ignore[assignment]
        up_b._owned_targets.add("a-1")

    async def fake_close_b(*, code=1000, reason=""):
        closed_reasons_b.append(reason)
        up_b._ws = None

    async def failing_cmd(method, params=None, session_id=None, timeout=10.0):
        if method == "Target.getTargets":
            raise ConnectionError("ws dropped mid-enumeration")
        raise AssertionError(method)

    up_b.open = fake_open_b  # type: ignore[method-assign]
    up_b.close = fake_close_b  # type: ignore[method-assign]
    up_b.send_command = failing_cmd  # type: ignore[method-assign]

    res = await up_b.end_session("s1")
    assert res["ok"] is False
    assert res["partial"] is True
    assert res["failed"] == ["a-1"]
    assert closed_reasons_b == ["end_session"]
    assert up_b._ws is None

    # Variant C: open() partially sets _ws then gets cancelled mid-reseed
    # (before open() returns) -> temporary connection is still closed.
    closed_reasons_c: list[str] = []
    entered_reseed = asyncio.Event()
    up_c = CdpUpstream(
        _noop, _noop, cfg=SimpleNamespace(), session_id="s1", owns_browser=False,
    )

    async def partial_open(ws_url=None, *, timeout=None):
        up_c._ws = object()  # type: ignore[assignment]
        entered_reseed.set()
        await asyncio.Future()

    async def fake_close_c(*, code=1000, reason=""):
        closed_reasons_c.append(reason)
        up_c._ws = None

    up_c.open = partial_open  # type: ignore[method-assign]
    up_c.close = fake_close_c  # type: ignore[method-assign]

    task_c = asyncio.create_task(up_c.end_session("s1"))
    await entered_reseed.wait()
    task_c.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task_c
    assert closed_reasons_c == ["end_session"]
    assert up_c._ws is None

