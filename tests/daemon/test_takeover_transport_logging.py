"""Root DEBUG must never dump takeover prompt text on browser-side transports."""
from __future__ import annotations

import asyncio
import json
import logging

import pytest
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve

from browserwright.daemon.server.relay import RelayServer
from browserwright.daemon.server.upstream import CdpUpstream
from browserwright.version import EXTENSION_PROTOCOL_VERSION, __version__

# Short enough to survive websockets' middle-truncated frame repr, so this
# asserts on the leaked bytes, not a long marker that repr happens to crop.
MARKER = "SECRET153"


def quiet_logger(name):
    logger = logging.getLogger(name)
    logger.setLevel(logging.INFO)
    return logger


@pytest.mark.asyncio
async def test_cdp_websocket_frames_are_not_logged_at_root_debug(caplog):
    received = []

    async def browser(connection):
        async for raw in connection:
            payload = json.loads(raw)
            received.append(payload)
            await connection.send(json.dumps({
                "id": payload["id"], "result": {"promptText": MARKER},
            }))

    async def noop(_text):
        pass

    upstream = CdpUpstream(noop, noop)
    with caplog.at_level(logging.DEBUG):
        async with serve(browser, "127.0.0.1", 0, logger=quiet_logger("test.browser.ws")) as server:
            port = server.sockets[0].getsockname()[1]
            try:
                await upstream.open(f"ws://127.0.0.1:{port}")
                response = await upstream.send_command(
                    "Page.handleJavaScriptDialog", {"accept": True, "promptText": MARKER},
                )
                assert response["result"]["promptText"] == MARKER
            finally:
                await upstream.close()
    assert received[0]["params"]["promptText"] == MARKER
    assert MARKER not in caplog.text


@pytest.mark.asyncio
async def test_extension_relay_frames_are_not_logged_at_root_debug(caplog):
    relay = RelayServer(host="127.0.0.1", port=0)
    attached = asyncio.Event()

    async def observe(message):
        if message.get("type") == "attached":
            attached.set()

    relay.add_event_listener(observe)
    with caplog.at_level(logging.DEBUG):
        port = await relay.start()
        try:
            async with connect(
                f"ws://127.0.0.1:{port}", proxy=None,
                logger=quiet_logger("test.extension.ws"),
            ) as extension:
                await extension.send(json.dumps({
                    "type": "hello", "installId": "test-logging",
                    "version": __version__, "extensionProtocolVersion": EXTENSION_PROTOCOL_VERSION,
                }))
                assert json.loads(await extension.recv())["type"] == "helloAck"
                await extension.send(json.dumps({
                    "type": "attached", "tabId": 42,
                    "targetInfo": {"url": "https://example.test/", "title": "Test"},
                }))
                await asyncio.wait_for(attached.wait(), timeout=2)
                request = asyncio.create_task(relay.send_cdp(
                    42, "Page.handleJavaScriptDialog", {"accept": True, "promptText": MARKER},
                ))
                command = json.loads(await asyncio.wait_for(extension.recv(), timeout=2))
                assert command["params"]["promptText"] == MARKER
                await extension.send(json.dumps({
                    "type": "response", "id": command["id"],
                    "result": {"promptText": MARKER},
                }))
                assert (await request)["promptText"] == MARKER
        finally:
            await relay.stop()
    assert MARKER not in caplog.text
