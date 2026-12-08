"""Unit seams for #157: keywords, resolution, reason/codes, and socket protocol."""
from __future__ import annotations

import asyncio
import json
import os
import re
import stat
import sys

import pytest

from browserwright.daemon import vault_child
from browserwright.daemon.server.vault import (  # noqa: F401 - ValueReceiver seam
    MISSING_MESSAGE, ValueReceiver, VaultClient, VaultError, domain_keywords,
    exit_status, fill_reason, resolve_secretary_bin,
)


@pytest.mark.parametrize(("url", "keyword"), [
    ("https://accounts.google.com/signin", "google"),
    ("https://www.github.com/login", "github"),
    ("https://login.example.localhost:8443/x", "example"),
    ("https://shop.example.co.uk/cart", "example"),
    ("http://127.0.0.1:4321/", "127.0.0.1"),
    ("not a url", ""),
])
def test_domain_keywords(url, keyword):
    assert domain_keywords(url) == keyword


def test_secretary_bin_resolution_order_and_env_fail_closed(tmp_path, monkeypatch):
    local = tmp_path / "home/.local/bin"
    local.mkdir(parents=True)
    fallback = local / "approved-secret"
    fallback.write_text("#!/bin/sh\n")
    fallback.chmod(fallback.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    assert resolve_secretary_bin() == str(fallback)
    on_path = tmp_path / "path-bin"
    on_path.mkdir()
    chosen = on_path / "approved-secret"
    chosen.write_text("#!/bin/sh\n")
    chosen.chmod(chosen.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", str(on_path))
    assert resolve_secretary_bin() == str(chosen)
    assert resolve_secretary_bin(str(chosen)) == str(chosen)
    assert resolve_secretary_bin(str(tmp_path / "missing")) is None


def test_reason_and_exit_mapping():
    assert fill_reason("Example Login", "password", "example.com") == (
        "browserwright handoff: fill Example Login.password into example.com"
    )
    assert exit_status(75, "username")["state"] == "pending-approval"
    assert "choose a time window" in exit_status(75, "username")["message"]
    assert exit_status(0, "username") == {"state": "filled", "message": "Filled username"}
    assert exit_status(23, "username") == {
        "state": "error", "message": "secretary exited with code 23",
        }


def test_child_reads_rendezvous_from_stdin_and_value_from_env(tmp_path):
    import json
    import socket
    import subprocess
    import threading

    value = "child-unit-marker"
    channel = tmp_path / "value.sock"
    got = {}

    def serve():
        server = socket.socket(socket.AF_UNIX)
        server.bind(str(channel))
        server.listen(1)
        conn, _ = server.accept()
        stream = conn.makefile("rb")
        got["token"] = stream.readline()
        got["value"] = stream.read()
        conn.close()
        server.close()

    thread = threading.Thread(target=serve)
    thread.start()
    try:
        env = dict(os.environ, BROWSERWRIGHT_VAULT_VALUE=value)
        # argv shape is constant; the per-fill path/token travel on stdin only.
        proc = subprocess.run(
            [sys.executable, "-I", "-m", "browserwright.daemon.vault_child"],
            input=f"{channel}\tunit-token\n".encode(), env=env,
            capture_output=True, timeout=10,
        )
    finally:
        thread.join(timeout=5)
    assert proc.returncode == 0, proc.stderr
    assert got == {"token": b"unit-token\n", "value": value.encode()}
    assert value.encode() not in proc.stdout + proc.stderr
    del json


async def test_receiver_accepts_one_matching_connection_and_discards_the_rest(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv("BROWSERWRIGHT_VAULT_VALUE", "unit-value")
    async with ValueReceiver() as receiver:
        assert receiver.path is not None and receiver.directory is not None
        assert stat.S_IMODE(receiver.directory.stat().st_mode) == 0o700

        async def send(material: bytes):
            reader, writer = await asyncio.open_unix_connection(receiver.path)
            writer.write(material)
            await writer.drain()
            writer.close()
            assert await reader.read() == b""

        await send(b"wrong\nunit-secret")
        await send(receiver.token.encode() + b"\nunit-secret")
        await send(receiver.token.encode() + b"\nsecond-connection")
        assert bytes(await asyncio.wait_for(receiver.value, 2.0)) == b"unit-secret"
    assert not receiver.directory.exists()


async def test_fill_command_is_constant_except_item_field_and_reason(tmp_path, monkeypatch):
    log = tmp_path / "argv"
    fake = tmp_path / "approved-secret"
    fake.write_text(
        "#!/bin/sh\n"
        f"printf '%s\\n' \"$@\" > {log}\n"
        "read line\n"
        "exit 75\n"
    )
    fake.chmod(0o700)
    client = VaultClient(str(fake))
    client.cwd = tmp_path / "cwd"
    assert (await client.fill("Example Login", "password", "example.com"))[0] == 75
    first = log.read_text().splitlines()
    assert (await client.fill("Example Login", "password", "example.com"))[0] == 75
    assert log.read_text().splitlines() == first
    assert first[first.index("--item") + 1] == "Example Login"
    assert "password=BROWSERWRIGHT_VAULT_VALUE" in first
    assert first[-4:] == [sys.executable, "-I", "-m", "browserwright.daemon.vault_child"]
    assert first[first.index("--reason") + 1] == fill_reason(
        "Example Login", "password", "example.com")
    assert "--socket" not in first and not any("unit" in arg for arg in first)


def test_missing_binary_is_explainable_and_never_attempts_spawn(tmp_path):
    client = VaultClient(str(tmp_path / "nowhere"))
    with pytest.raises(VaultError, match=re.escape(MISSING_MESSAGE)):
        asyncio.run(client.fill("Example Login", "username", "example.com"))


def test_child_never_prints_value_on_failure(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("BROWSERWRIGHT_VAULT_VALUE", "child-private-marker")
    monkeypatch.setattr(sys, "stdin", open(os.devnull))
    assert vault_child.main() == 1
    captured = capsys.readouterr()
    assert "child-private-marker" not in captured.out + captured.err


async def test_receiver_timeout_cleanup_does_not_wait_for_the_peer(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    receiver = ValueReceiver()
    await receiver.__aenter__()
    assert receiver.path is not None and receiver.directory is not None
    reader, writer = await asyncio.open_unix_connection(receiver.path)
    writer.write(receiver.token.encode() + b"\n")  # claims, then stays silent
    await writer.drain()
    started = asyncio.get_running_loop().time()
    await asyncio.wait_for(receiver.__aexit__(None, None, None), 1.0)
    assert asyncio.get_running_loop().time() - started < 1.0
    assert not receiver.directory.exists()
    writer.close()
    del reader


async def test_receiver_cleanup_races_a_connection_at_the_deadline(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    receiver = ValueReceiver()
    await receiver.__aenter__()
    assert receiver.path is not None and receiver.directory is not None
    reader, writer = await asyncio.open_unix_connection(receiver.path)
    started = asyncio.get_running_loop().time()
    await asyncio.wait_for(receiver.__aexit__(None, None, None), 1.0)
    assert asyncio.get_running_loop().time() - started < 1.0
    assert not receiver.directory.exists()
    assert await asyncio.wait_for(reader.read(), 1.0) == b""
    writer.close()


async def test_vault_fill_requires_a_verified_tap_binding():
    from .test_takeover_keyboard_unit import receive, takeover

    async with takeover() as (server, _registry, _handoff, ws, _pages, _tabs, binding):
        stub = _VaultStub()
        server._vault = stub
        await ws.send(json.dumps({"type": "vault-search", "query": "example"}))
        await receive(ws, lambda msg: msg.get("type") == "vault-results")
        # The fixture binding is a Keyboard fallback: no tap verdict, no card.
        await ws.send(json.dumps({"type": "vault-fill", "item": "Example Login",
                                  "field": "username", **binding}))
        status = await receive(ws, lambda msg: msg.get("type") == "vault-status")
        assert status["state"] == "error"
        assert "tap the field" in status["message"]
        assert stub.fills == []


async def test_vault_fill_requires_a_verified_tap_verdict():
    from .test_takeover_binding_unit import tap_binding
    from .test_takeover_keyboard_unit import receive, takeover

    async with takeover() as (server, _registry, _handoff, ws, pages, _tabs, binding):
        stub = _VaultStub()
        server._vault = stub
        pages["a"].cancel_focus = True  # click succeeds, focus verdict is mismatch
        tapped = await tap_binding(ws, binding, 20, editable=True)
        await ws.send(json.dumps({"type": "vault-search", "query": "example"}))
        await receive(ws, lambda msg: msg.get("type") == "vault-results")
        await ws.send(json.dumps({"type": "vault-fill", "item": "Example Login",
                                  "field": "username", **tapped}))
        status = await receive(ws, lambda msg: msg.get("type") == "vault-status")
        assert status["state"] == "error"
        assert "tap the field" in status["message"]
        assert stub.fills == []


async def test_plaintext_confirmation_before_filling_the_password_field():
    from .test_takeover_binding_unit import tap_binding
    from .test_takeover_keyboard_unit import receive, takeover

    async with takeover() as (server, _registry, _handoff, ws, pages, _tabs, binding):
        stub = _VaultStub()
        server._vault = stub
        pages["a"].focused_type = "text"
        tapped = await tap_binding(ws, binding, 21, editable=True)
        await ws.send(json.dumps({"type": "vault-search", "query": "example"}))
        await receive(ws, lambda msg: msg.get("type") == "vault-results")
        fill = {"type": "vault-fill", "item": "Example Login",
                "field": "password", **tapped}
        await ws.send(json.dumps(fill))
        status = await receive(ws, lambda msg: msg.get("type") == "vault-status")
        assert status["state"] == "confirm"
        assert status["message"] == "This field will show the password in plain text. Fill anyway?"
        assert stub.fills == []  # nothing runs before the user confirms
        await ws.send(json.dumps({**fill, "confirmPlaintext": True}))
        await receive(ws, lambda msg: msg.get("type") == "vault-status"
                      and msg.get("state") == "pending-approval")
        assert len(stub.fills) == 1

    async with takeover() as (server, _registry, _handoff, ws, pages, _tabs, binding):
        stub = _VaultStub()
        server._vault = stub
        pages["a"].focused_type = "password"
        tapped = await tap_binding(ws, binding, 22, editable=True)
        await ws.send(json.dumps({"type": "vault-search", "query": "example"}))
        await receive(ws, lambda msg: msg.get("type") == "vault-results")
        await ws.send(json.dumps({"type": "vault-fill", "item": "Example Login",
                                  "field": "password", **tapped}))
        status = await receive(ws, lambda msg: msg.get("type") == "vault-status"
                               and msg.get("state") == "pending-approval")
        assert len(stub.fills) == 1


async def test_failed_vault_insert_marks_the_value_undelivered():
    from .test_takeover_binding_unit import tap_binding
    from .test_takeover_keyboard_unit import receive, takeover


    class StubVault:
        binary = "/fake/approved-secret"

        async def search(self, _query):
            return [{"name": "Example Login", "description": "", "fields": ["username"]}]

        async def fill(self, _item, _field, _domain):
            return 0, bytearray(b"vault-value")

    async with takeover() as (server, _registry, handoff, ws, pages, _tabs, binding):
        binding = await tap_binding(ws, binding, 7, editable=True)
        server._vault = StubVault()
        await ws.send(json.dumps({"type": "vault-search", "query": "example"}))
        await receive(ws, lambda msg: msg.get("type") == "vault-results")
        pages["a"].fail_insert = True
        await ws.send(json.dumps({"type": "vault-fill", "item": "Example Login",
                                  "field": "username", **binding}))
        status = await receive(ws, lambda msg: msg.get("type") == "vault-status" and msg.get("state") == "error")
        assert status["message"] == "Some input didn't reach the page; check the field"
        assert pages["a"].delivered == []
        await ws.send(json.dumps({"type": "handback"}))
        warning = await receive(ws, lambda msg: msg.get("code") == "undelivered_input")
        assert warning["message"] == "Some input didn't reach the page — check it, then hand back again"
        assert handoff.state == "pending"


class _VaultStub:
    binary = "/fake/approved-secret"
    def __init__(self):
        self.fills = []

    async def search(self, _query):
        return [{"name": "Example Login", "description": "",
                 "fields": ["username", "password"]}]

    async def fill(self, item, field, domain):
        self.fills.append((item, field, domain))
        return 75, bytearray()


async def test_vault_fill_waits_for_the_focus_tap_and_creates_no_card_on_failure():
    from .test_takeover_binding_unit import tap_binding
    from .test_takeover_keyboard_unit import receive, takeover

    async with takeover() as (server, _registry, _handoff, ws, pages, _tabs, binding):
        stub = _VaultStub()
        server._vault = stub
        page = pages["a"]
        page.mouse_gate = asyncio.Event()
        tapped = await tap_binding(ws, binding, 11, editable=True)
        await ws.send(json.dumps({"type": "vault-search", "query": "example"}))
        await receive(ws, lambda msg: msg.get("type") == "vault-results")
        await ws.send(json.dumps({"type": "vault-fill", "item": "Example Login",
                                  "field": "username", **tapped}))
        await asyncio.sleep(0.1)
        assert stub.fills == []  # tap is still queued/running: no approval card
        page.mouse_gate.set()
        await receive(ws, lambda msg: msg.get("type") == "vault-status"
                      and msg.get("state") == "pending-approval")
        assert len(stub.fills) == 1

    async with takeover() as (server, _registry, _handoff, ws, pages, _tabs, binding):
        stub = _VaultStub()
        server._vault = stub
        pages["a"].fail_mouse = "mousePressed"
        tapped = await tap_binding(ws, binding, 12, editable=True)
        await ws.send(json.dumps({"type": "vault-search", "query": "example"}))
        await receive(ws, lambda msg: msg.get("type") == "vault-results")
        await ws.send(json.dumps({"type": "vault-fill", "item": "Example Login",
                                  "field": "username", **tapped}))
        status = await receive(ws, lambda msg: msg.get("type") == "vault-status")
        assert status["state"] == "error"
        assert stub.fills == []


async def test_queued_vault_value_never_sends_after_handoff_ends():
    from .test_takeover_binding_unit import tap_binding
    from .test_takeover_keyboard_unit import takeover

    async with takeover() as (server, registry, handoff, ws, pages, _tabs, binding):
        tapped = await tap_binding(ws, binding, 13, editable=True)
        page = pages["a"]
        page.release = asyncio.Event()
        live = server._live_views.get(handoff.id)
        assert live is not None
        owner = live._current_binding.owner
        assert live.enqueue_insert(
            "slow-text", target_id=tapped["targetId"], focus_gen=tapped["focusGen"],
            binding_id=tapped["bindingId"], owner=owner,
        )
        await asyncio.wait_for(page.insert_started.wait(), 1.0)
        queued = asyncio.create_task(live.insert_and_wait(
            "vault-secret", target_id=tapped["targetId"], focus_gen=tapped["focusGen"],
            binding_id=tapped["bindingId"], owner=owner,
        ))
        await asyncio.sleep(0.05)
        registry.decline(handoff.id)
        deadline = asyncio.get_running_loop().time() + 2.0
        while handoff.is_pending and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.01)
        page.release.set()
        assert await asyncio.wait_for(queued, 2.0) == "error"
        assert "vault-secret" not in page.delivered
