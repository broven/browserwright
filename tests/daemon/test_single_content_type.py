"""Every daemon HTTP response carries exactly one Content-Type.

websockets' ``conn.respond()`` already sets ``Content-Type: text/plain``, and
``Headers.__setitem__`` APPENDS rather than replaces. Writing
``resp.headers["Content-Type"] = "text/css"`` therefore shipped two headers.
Chrome takes the last one; Safari/WebKit takes ``text/plain`` and drops the
stylesheet, so the handoff page rendered unstyled on iPhone.
"""
from __future__ import annotations

from types import SimpleNamespace

import httpx

from browserwright.daemon.config import Config
from browserwright.daemon.server.facade import PlaywrightFacade
from browserwright.daemon.server.relay import RelayServer

from .test_takeover_keyboard_unit import takeover


async def _content_types(base: str, path: str) -> list[str]:
    async with httpx.AsyncClient(base_url=base, trust_env=False) as client:
        resp = await client.get(path)
    assert resp.status_code == 200, (path, resp.status_code)
    return resp.headers.get_list("content-type")


async def test_takeover_responses_have_a_single_content_type():
    async with takeover() as (server, _registry, handoff, *_rest):
        base = f"http://127.0.0.1:{server.port}"
        expected = {
            "/static/takeover.css": "text/css; charset=utf-8",
            "/static/takeover.js": "application/javascript; charset=utf-8",
            f"/h/{handoff.id}": "text/html; charset=utf-8",
            "/": "text/html; charset=utf-8",
            "/api/handoffs": "application/json; charset=utf-8",
        }
        for path, ctype in expected.items():
            assert await _content_types(base, path) == [ctype], path


async def test_facade_responses_have_a_single_content_type():
    facade = PlaywrightFacade(cfg=Config(backend="cdp"), port=0)
    await facade.start()
    facade._daemon = SimpleNamespace(recovery=SimpleNamespace(all=lambda: {}))
    try:
        base = f"http://127.0.0.1:{facade.port}"
        for path in ("/__ping__", "/__status__", "/json/version"):
            assert await _content_types(base, path) == ["application/json"], path
    finally:
        await facade.stop()


async def test_relay_status_has_a_single_content_type():
    relay = RelayServer(port=0)
    await relay.start()
    try:
        base = f"http://127.0.0.1:{relay.port}"
        assert await _content_types(base, "/__status__") == ["application/json"]
    finally:
        await relay.stop()
