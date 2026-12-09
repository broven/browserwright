"""Tests for issues #175 (desktop layout/fullscreen), #176 (passkey/WebAuthn), and #177 (Bark settings/doctor/handoff)."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import stat
from types import SimpleNamespace

import httpx
import pytest
import websockets

from browserwright import health
from browserwright.daemon.config import Config
from browserwright.daemon.server.handoff import HandoffRegistry
from browserwright.daemon.server.live_view import HandoffLiveView
from browserwright.daemon.server.notify import (
    BarkNotifier,
    bark_endpoint_status,
    mask_bark_endpoint,
    save_bark_endpoint,
)
from browserwright.daemon.server.takeover import TakeoverServer
from browserwright.primitives.handoff import HandoffResult


def _make_takeover_server(
    registry: HandoffRegistry,
    *,
    notifier: BarkNotifier | None = None,
    front_tab: dict[str, str] | None = None,
) -> TakeoverServer:
    tab = front_tab or {"url": "https://accounts.example.com/login", "title": "Sign in"}

    async def read_front_tab(_sid: str) -> dict[str, str]:
        return dict(tab)

    daemon = SimpleNamespace(
        handoffs=registry,
        read_session_front_tab=read_front_tab,
        notifier=notifier or BarkNotifier(),
    )
    cfg = Config(takeover_host="127.0.0.1", takeover_port=0)
    return TakeoverServer(cfg=cfg, daemon=daemon)


# ---------------------------------------------------------------------------
# Issue #177: Settings UI, Bark persistence, doctor, handoff output
# ---------------------------------------------------------------------------


def test_bark_endpoint_save_mask_and_clear(tmp_path, monkeypatch):
    monkeypatch.delenv("BARK_ENDPOINT", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

    assert bark_endpoint_status()["configured"] is False
    assert bark_endpoint_status()["source"] == "none"

    saved = save_bark_endpoint("https://api.day.app/SuperSecretKey1234")
    assert saved["configured"] is True
    assert saved["source"] == "file"
    assert "SuperSecretKey" not in saved["masked"]
    assert saved["masked"].startswith("https://api.day.app/")
    assert saved["masked"].endswith("1234")

    endpoint_file = tmp_path / "notifyuser" / "endpoint"
    assert endpoint_file.read_text(encoding="utf-8").strip() == "https://api.day.app/SuperSecretKey1234"
    mode = stat.S_IMODE(os.stat(endpoint_file).st_mode)
    assert mode == 0o600

    with pytest.raises(ValueError):
        save_bark_endpoint("ftp://invalid.example/key")
    with pytest.raises(ValueError):
        save_bark_endpoint("https://api.day.app/key with space")

    cleared = save_bark_endpoint("")
    assert cleared["configured"] is False
    assert cleared["source"] == "none"
    assert not endpoint_file.exists()


def test_mask_bark_endpoint_never_leaks_short_key():
    assert mask_bark_endpoint("https://bark.example.com/abc") == "https://bark.example.com/••••"
    assert mask_bark_endpoint("") == ""


@pytest.mark.asyncio
async def test_takeover_settings_page_and_ws_flow(tmp_path, monkeypatch, caplog):
    monkeypatch.delenv("BARK_ENDPOINT", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

    posted: list[dict[str, str]] = []

    def fake_handler(request: httpx.Request) -> httpx.Response:
        posted.append({"url": str(request.url), "body": request.content.decode("utf-8")})
        return httpx.Response(200, json={"code": 200, "message": "success"})

    notifier = BarkNotifier(transport=httpx.MockTransport(fake_handler))
    registry = HandoffRegistry()
    srv = _make_takeover_server(registry, notifier=notifier)
    port = await srv.start()
    try:
        base = f"http://127.0.0.1:{port}"
        h, _, _ = registry.start("s1", "demo", "Sign in", timeout_s=60)

        async with httpx.AsyncClient(trust_env=False) as client:
            r_index = await client.get(f"{base}/")
            assert r_index.status_code == 200
            assert 'href="/settings"' in r_index.text

            r_handoff = await client.get(f"{base}/h/{h.id}")
            assert r_handoff.status_code == 200
            assert f'href="/settings?from=/h/{h.id}"' in r_handoff.text
            assert 'id="fullscreen-btn"' in r_handoff.text
            assert 'id="passkey-banner"' in r_handoff.text

            r_settings = await client.get(f"{base}/settings?from=/h/{h.id}")
            assert r_settings.status_code == 200
            assert "Bark Notifications" in r_settings.text
            assert f'href="/h/{h.id}"' in r_settings.text

            # Malicious `from` param must fall back to `/`
            r_bad_from = await client.get(f"{base}/settings?from=https://evil.example")
            assert r_bad_from.status_code == 200
            assert 'href="https://evil.example"' not in r_bad_from.text
            assert 'href="/"' in r_bad_from.text

            r_js = await client.get(f"{base}/static/settings.js")
            assert r_js.status_code == 200

        # Foreign Origin must be rejected on /settings/ws
        with pytest.raises(websockets.exceptions.InvalidStatus) as exc_info:
            async with websockets.connect(
                f"ws://127.0.0.1:{port}/settings/ws",
                origin="https://evil.example",
                proxy=None,
            ):
                pass
        assert exc_info.value.response.status_code == 403

        secret_url = "https://bark.example.test/TopSecretDeviceKey9999"
        with caplog.at_level(logging.DEBUG):
            async with websockets.connect(
                f"ws://127.0.0.1:{port}/settings/ws",
                origin=f"http://127.0.0.1:{port}",
                proxy=None,
            ) as ws:
                init_msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=3.0))
                assert init_msg["type"] == "settings"
                assert init_msg["bark"]["configured"] is False

                await ws.send(json.dumps({
                    "type": "set_bark_endpoint",
                    "endpoint": secret_url,
                }))
                updated = json.loads(await asyncio.wait_for(ws.recv(), timeout=3.0))
                saved_ack = json.loads(await asyncio.wait_for(ws.recv(), timeout=3.0))
                assert updated["type"] == "settings"
                assert updated["bark"]["configured"] is True
                assert "TopSecretDeviceKey" not in updated["bark"]["masked"]
                assert saved_ack["type"] == "settings_saved"

                await ws.send(json.dumps({"type": "test_bark"}))
                test_res = json.loads(await asyncio.wait_for(ws.recv(), timeout=3.0))
                assert test_res["type"] == "test_bark_result"
                assert test_res["ok"] is True
                assert len(posted) == 1
                assert posted[0]["url"] == secret_url

                await ws.send(json.dumps({"type": "set_bark_endpoint", "endpoint": ""}))
                cleared = json.loads(await asyncio.wait_for(ws.recv(), timeout=3.0))
                _ = json.loads(await asyncio.wait_for(ws.recv(), timeout=3.0))
                assert cleared["bark"]["configured"] is False

        # Secret URL must never appear in any log record
        for rec in caplog.records:
            assert "TopSecretDeviceKey9999" not in rec.getMessage()
    finally:
        await srv.stop()
        registry.close()


def test_doctor_checks_surfaces_bark_status(tmp_path, monkeypatch):
    monkeypatch.delenv("BARK_ENDPOINT", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

    # Minimal stub for daemon_doctor so doctor_checks stays purely local
    monkeypatch.setattr(
        health,
        "daemon_doctor",
        lambda: {
            "schema_version": 4,
            "alive": True,
            "probe_state": "running",
            "pid": 1234,
            "endpoint": "http://127.0.0.1:19990",
            "cdp_surface": "http://127.0.0.1:19990",
            "sessions": [],
            "recommended": "cdp",
            "backends": [{"name": "cdp", "available": True}],
        },
    )
    monkeypatch.setattr(health, "_endpoint_reachability_checks", lambda: [])

    res_unconfigured = health.doctor_checks()
    bark_check = next(c for c in res_unconfigured["checks"] if c["name"] == "bark")
    assert bark_check["status"] == "warn"
    assert "/settings" in bark_check["fix"]

    save_bark_endpoint("https://api.day.app/MyDeviceKey1234")
    res_configured = health.doctor_checks()
    bark_check2 = next(c for c in res_configured["checks"] if c["name"] == "bark")
    assert bark_check2["status"] == "pass"
    assert "MyDeviceKey" not in bark_check2["message"]


def test_handoff_result_repr_notes_unconfigured_bark():
    r_unset = HandoffResult(
        id="h_abc",
        url="https://host:19991/h/h_abc",
        expires_at=1000.0,
        timeout_s=900.0,
        state="pending",
        reason="Sign in",
        bark_configured=False,
    )
    assert "Bark push is not configured" in repr(r_unset)
    assert "/settings" in repr(r_unset)

    r_set = HandoffResult(
        id="h_abc",
        url="https://host:19991/h/h_abc",
        expires_at=1000.0,
        timeout_s=900.0,
        state="pending",
        reason="Sign in",
        bark_configured=True,
    )
    assert "Bark push is not configured" not in repr(r_set)


# ---------------------------------------------------------------------------
# Issue #176: LiveView CDP WebAuthn virtual authenticator fallback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_live_view_enables_and_cleans_up_webauthn_fallback():
    sent: list[tuple[str, dict]] = []

    class FakeChannel:
        target_id = "t1"

        def on_event(self, _cb):
            return lambda: None

        async def send(self, method: str, params: dict, timeout: float = 10.0):
            sent.append((method, params))
            if method == "WebAuthn.addVirtualAuthenticator":
                return {"authenticatorId": "va-1"}
            return {}

        async def close(self):
            pass

    ch = FakeChannel()
    lv = HandoffLiveView(
        handoff_id="h1",
        session_id="s1",
        open_channel=lambda _tid: asyncio.sleep(0, result=ch),
        resolve_front_tab=lambda: asyncio.sleep(0, result={"targetId": "t1", "url": "https://accounts.google.com/v3/signin/challenge/pk", "title": "Sign in"}),
        is_pending=lambda: True,
    )
    await lv._start_screencast_locked(ch)
    methods = [m for m, _ in sent]
    assert "WebAuthn.enable" in methods
    assert "WebAuthn.addVirtualAuthenticator" in methods
    enable_params = next(p for m, p in sent if m == "WebAuthn.enable")
    assert enable_params == {"enableUI": False}

    await lv._stop_screencast_locked(ch)
    methods_after = [m for m, _ in sent]
    assert "WebAuthn.removeVirtualAuthenticator" in methods_after
    assert "WebAuthn.disable" in methods_after
