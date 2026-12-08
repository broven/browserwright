"""Fast unit tests for #152 (slice 2a): handoff registry, config, guard, takeover."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest


# ---- 1. HandoffRegistry state machine --------------------------------------


@pytest.mark.asyncio
async def test_registry_start_is_idempotent_and_fires_hook_once():
    from browserwright.daemon.server.handoff import HandoffRegistry

    created_events: list[str] = []
    reg = HandoffRegistry()
    reg.on_created(lambda h: created_events.append(h.id))

    h1, created1, gen1 = reg.start("s1", "login", "Sign in to Example", timeout_s=60)
    assert created1 is True
    assert h1.state == "pending"
    assert h1.session_id == "s1"
    assert h1.session_name == "login"
    assert h1.reason == "Sign in to Example"
    assert gen1 == 1
    assert created_events == [h1.id]

    # Calling start again while pending returns the existing handoff unchanged.
    h2, created2, gen2 = reg.start("s1", "login", "Different reason", timeout_s=120)
    assert created2 is False
    assert h2.id == h1.id
    assert h2.reason == "Sign in to Example"
    assert h2.expires_at == h1.expires_at
    assert gen2 == gen1
    assert created_events == [h1.id]  # hook fired exactly once

    reg.close()


@pytest.mark.asyncio
async def test_registry_timeout_bounds():
    from browserwright.daemon.server.handoff import HandoffRegistry

    reg = HandoffRegistry()
    with pytest.raises(ValueError):
        reg.start("s1", "login", "bad", timeout_s=0)
    with pytest.raises(ValueError):
        reg.start("s1", "login", "bad", timeout_s=3601)
    with pytest.raises(ValueError):
        reg.start("s1", "login", "", timeout_s=60)
    reg.close()


@pytest.mark.asyncio
async def test_registry_expiry_timer_wakes_waiter():
    from browserwright.daemon.server.handoff import HandoffRegistry

    reg = HandoffRegistry()
    h, _, gen1 = reg.start("s1", "login", "Solve 2FA", timeout_s=1)
    assert reg.stamp_for_session("s1") == {"id": h.id, "gen": gen1}

    waited = await reg.wait(h.id, timeout_s=5.0)
    assert waited is not None
    assert waited.state == "expired"
    assert waited.ended_at is not None
    stamp = reg.stamp_for_session("s1")
    assert stamp["id"] is None
    assert stamp["gen"] > gen1
    reg.close()


@pytest.mark.asyncio
async def test_registry_handback_reads_front_tab_and_wakes_waiter():
    from browserwright.daemon.server.handoff import HandoffRegistry

    async def fake_front_tab(session_id: str) -> dict[str, str]:
        assert session_id == "s1"
        return {"url": "https://example.com/dashboard", "title": "Dashboard"}

    reg = HandoffRegistry(read_front_tab=fake_front_tab)
    h, _, gen1 = reg.start("s1", "login", "Sign in", timeout_s=60)

    waiter = asyncio.create_task(reg.wait(h.id, timeout_s=5.0))
    await asyncio.sleep(0.05)
    assert not waiter.done()

    done = await reg.hand_back(h.id)
    assert done is not None
    assert done.state == "handed_back"
    assert done.final == {"url": "https://example.com/dashboard", "title": "Dashboard"}

    waited = await waiter
    assert waited is not None
    assert waited.state == "handed_back"
    assert waited.final == {"url": "https://example.com/dashboard", "title": "Dashboard"}
    assert reg.stamp_for_session("s1")["id"] is None
    assert reg.stamp_for_session("s1")["gen"] > gen1
    reg.close()


@pytest.mark.asyncio
async def test_registry_decline_cancel_and_session_end_cancel():
    from browserwright.daemon.server.handoff import HandoffRegistry

    reg = HandoffRegistry()

    # Decline
    h1, _, _ = reg.start("s1", "a", "reason1", timeout_s=60)
    d1 = reg.decline(h1.id)
    assert d1 is not None and d1.state == "declined"
    # Cancel on already-ended handoff is a no-op returning its state
    c1 = reg.cancel(h1.id)
    assert c1 is not None and c1.state == "declined"

    # Explicit cancel
    h2, _, _ = reg.start("s2", "b", "reason2", timeout_s=60)
    c2 = reg.cancel(h2.id)
    assert c2 is not None and c2.state == "cancelled"

    # Session end cancels pending handoff
    h3, _, _ = reg.start("s3", "c", "reason3", timeout_s=60)
    ended = reg.cancel_for_session("s3")
    assert ended is not None and ended.id == h3.id and ended.state == "cancelled"
    assert reg.pending_for_session("s3") is None

    # Unknown id
    assert await reg.wait("nope", timeout_s=0.1) is None
    assert reg.cancel("nope") is None
    reg.close()


@pytest.mark.asyncio
async def test_registry_prune_drops_old_ended_keeps_recent():
    from browserwright.daemon.server.handoff import HandoffRegistry

    reg = HandoffRegistry(ended_retention_s=60.0)
    h1, _, _ = reg.start("s1", "a", "r1", timeout_s=60)
    reg.cancel(h1.id)
    assert reg.get(h1.id) is not None

    # Still within retention
    assert reg.prune(now=(h1.ended_at or 0.0) + 30.0) == 0
    assert reg.get(h1.id) is not None

    # Past retention
    assert reg.prune(now=(h1.ended_at or 0.0) + 61.0) == 1
    assert reg.get(h1.id) is None
    reg.close()


# ---- 2. Config parsing & precedence for takeover keys ----------------------


def test_takeover_config_defaults_and_precedence(tmp_path):
    from browserwright.daemon.config import (
        DEFAULT_TAKEOVER_HOST,
        DEFAULT_TAKEOVER_PORT,
        load,
    )

    assert DEFAULT_TAKEOVER_PORT == 19991
    assert DEFAULT_TAKEOVER_HOST == "127.0.0.1"

    # Defaults
    cfg_default = load(cli_config_path=str(tmp_path / "missing.toml"), env={})
    assert cfg_default.resolved_takeover_port() == 19991
    assert cfg_default.takeover_host == "127.0.0.1"
    assert cfg_default.takeover_public_url is None

    # TOML level
    toml_file = tmp_path / "config.toml"
    toml_file.write_text(
        'takeover_port = 20001\n'
        'takeover_host = "100.64.0.1"\n'
        'takeover_public_url = "https://bw.tail.ts.net/"\n',
        encoding="utf-8",
    )
    cfg_toml = load(cli_config_path=str(toml_file), env={})
    assert cfg_toml.resolved_takeover_port() == 20001
    assert cfg_toml.takeover_host == "100.64.0.1"
    assert cfg_toml.takeover_public_url == "https://bw.tail.ts.net"

    # Env overrides TOML
    cfg_env = load(
        cli_config_path=str(toml_file),
        env={
            "BD_TAKEOVER_PORT": "20002",
            "BD_TAKEOVER_HOST": "127.0.0.1",
            "BD_TAKEOVER_PUBLIC_URL": "https://env.tail.ts.net/",
        },
    )
    assert cfg_env.resolved_takeover_port() == 20002
    assert cfg_env.takeover_host == "127.0.0.1"
    assert cfg_env.takeover_public_url == "https://env.tail.ts.net"

    # CLI overrides env and TOML; port 0 is preserved as ephemeral
    cfg_cli = load(
        cli_config_path=str(toml_file),
        cli_takeover_port=0,
        cli_takeover_host="::1",
        cli_takeover_public_url="https://cli.tail.ts.net/",
        env={
            "BD_TAKEOVER_PORT": "20002",
            "BD_TAKEOVER_HOST": "127.0.0.1",
            "BD_TAKEOVER_PUBLIC_URL": "https://env.tail.ts.net",
        },
    )
    assert cfg_cli.resolved_takeover_port() == 0
    assert cfg_cli.takeover_host == "::1"
    assert cfg_cli.takeover_public_url == "https://cli.tail.ts.net"

    # secretary_bin: env > toml; CLI wins.
    toml_file.write_text('secretary_bin = "/toml/approved-secret"\n', encoding="utf-8")
    assert load(cli_config_path=str(toml_file), env={}).secretary_bin == "/toml/approved-secret"
    cfg_secret_env = load(
        cli_config_path=str(toml_file),
        env={"BD_SECRETARY_BIN": "/env/approved-secret"},
    )
    assert cfg_secret_env.secretary_bin == "/env/approved-secret"
    cfg_secret_cli = load(
        cli_config_path=str(toml_file),
        cli_secretary_bin="/cli/approved-secret",
        env={"BD_SECRETARY_BIN": "/env/approved-secret"},
    )
    assert cfg_secret_cli.secretary_bin == "/cli/approved-secret"


def test_launchagent_carries_takeover_flags(tmp_path, monkeypatch):
    from browserwright.daemon import launchagent

    monkeypatch.setattr(launchagent, "resolve_daemon_bin", lambda: "/usr/local/bin/browserwright-daemon")
    plist = launchagent.build_plist(
        extension_port=19989,
        facade_host="100.64.0.2",
        facade_port=19990,
        takeover_port=19991,
        takeover_host="100.64.0.2",
        takeover_public_url="https://bw.tail.ts.net",
        secretary_bin="/home/me/.local/bin/approved-secret",
    )
    p = tmp_path / "test.plist"
    p.write_text(plist, encoding="utf-8")
    parsed = launchagent.plist_serve_args(p)
    assert parsed["takeover_port"] == 19991
    assert parsed["takeover_host"] == "100.64.0.2"
    assert parsed["takeover_public_url"] == "https://bw.tail.ts.net"
    assert parsed["secretary_bin"] == "/home/me/.local/bin/approved-secret"


def test_systemd_unit_carries_takeover_flags(tmp_path, monkeypatch):
    from browserwright.daemon import systemd_unit

    monkeypatch.setattr(systemd_unit, "resolve_daemon_bin", lambda: "/usr/local/bin/browserwright-daemon")
    monkeypatch.setattr(systemd_unit, "require_linux", lambda _verb: None)
    monkeypatch.setattr(systemd_unit, "unit_dir", lambda: tmp_path)
    monkeypatch.setattr(systemd_unit, "LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setattr(systemd_unit, "systemctl", lambda *_args: (0, "", ""))

    unit_text = systemd_unit.build_unit(
        extension_port=19989,
        facade_host="100.64.0.2",
        facade_port=19990,
        takeover_port=19991,
        takeover_host="100.64.0.2",
        takeover_public_url="https://bw.tail.ts.net",
        secretary_bin="/home/me/.local/bin/approved-secret",
    )
    unit_file = tmp_path / "sample.service"
    unit_file.write_text(unit_text, encoding="utf-8")
    parsed = systemd_unit.unit_serve_args(unit_file)
    assert parsed["takeover_port"] == 19991
    assert parsed["takeover_host"] == "100.64.0.2"
    assert parsed["takeover_public_url"] == "https://bw.tail.ts.net"
    assert parsed["secretary_bin"] == "/home/me/.local/bin/approved-secret"

    # Initial install with takeover flags
    first = systemd_unit.install(
        extension_port=19989,
        facade_port=19990,
        takeover_port=20111,
        takeover_host="100.64.0.9",
        takeover_public_url="https://bw-dev.tail.ts.net",
        secretary_bin="/home/me/.local/bin/approved-secret",
    )
    assert first["takeover_port"] == 20111
    assert first["takeover_host"] == "100.64.0.9"
    assert first["takeover_public_url"] == "https://bw-dev.tail.ts.net"
    assert first["secretary_bin"] == "/home/me/.local/bin/approved-secret"

    # Re-install with --force and no takeover flags carries them forward
    second = systemd_unit.install(extension_port=None, force=True)
    assert second["takeover_port"] == 20111
    assert second["takeover_host"] == "100.64.0.9"
    assert second["takeover_public_url"] == "https://bw-dev.tail.ts.net"
    assert second["secretary_bin"] == "/home/me/.local/bin/approved-secret"
    assert second["carried_from_previous_unit"]["takeover_port"] == 20111
    assert second["carried_from_previous_unit"]["takeover_host"] == "100.64.0.9"
    assert second["carried_from_previous_unit"]["takeover_public_url"] == "https://bw-dev.tail.ts.net"
    assert second["carried_from_previous_unit"]["secretary_bin"] == "/home/me/.local/bin/approved-secret"

    # Empty string resets takeover_host / takeover_public_url
    third = systemd_unit.install(
        extension_port=None,
        takeover_host="",
        takeover_public_url="",
        secretary_bin="",
        force=True,
    )
    assert third["takeover_host"] is None
    assert third["takeover_public_url"] is None
    assert third["secretary_bin"] is None
    assert third["takeover_port"] == 20111


def test_install_discovers_secretary_bin_when_no_flag_is_given(tmp_path, monkeypatch):
    from browserwright.daemon import systemd_unit

    monkeypatch.setattr(systemd_unit, "resolve_daemon_bin", lambda: "/usr/local/bin/browserwright-daemon")
    monkeypatch.setattr(systemd_unit, "require_linux", lambda _verb: None)
    monkeypatch.setattr(systemd_unit, "unit_dir", lambda: tmp_path)
    monkeypatch.setattr(systemd_unit, "LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setattr(systemd_unit, "systemctl", lambda *_args: (0, "", ""))
    monkeypatch.setattr(systemd_unit, "resolve_secretary_bin",
                        lambda explicit=None: "/found/bin/approved-secret")

    first = systemd_unit.install(extension_port=None)
    assert first["secretary_bin"] == "/found/bin/approved-secret"
    assert "--secretary-bin /found/bin/approved-secret" in systemd_unit.unit_path().read_text()

    # Discovery is silent when nothing is installed.
    monkeypatch.setattr(systemd_unit, "resolve_secretary_bin", lambda explicit=None: None)
    cleared = systemd_unit.install(extension_port=None, secretary_bin="", force=True)
    assert cleared["secretary_bin"] is None
    discovered = systemd_unit.install(extension_port=None, force=True)
    assert discovered["secretary_bin"] is None


# ---- 3. Errors & skill doc -------------------------------------------------
def test_handoff_active_error_and_authwall_captcha_fixes():
    from browserwright.errors import AuthWall, Captcha, HandoffActive, serialize

    err = HandoffActive(handoff_id="abc123", action="Page.click")
    assert err.exit_code == 9
    assert err.handoff_id == "abc123"
    assert "abc123" in err.fix
    assert "browserwright handoff wait abc123" in err.fix
    assert "snapshot()" in err.fix
    data = serialize(err)
    assert data["type"] == "HandoffActive"
    assert data["handoff_id"] == "abc123"

    aw = AuthWall(url="https://example.com/login")
    assert "handoff(" in aw.fix
    cap = Captcha(kind="turnstile", url="https://example.com")
    assert "handoff(" in cap.fix


def test_print_skill_lists_handoff():
    import browserwright
    from browserwright import skill_doc

    assert "handoff" in browserwright.EXPORTS
    assert "HandoffActive" in browserwright.EXPORTS
    rendered = skill_doc.render()
    assert "handoff(" in rendered
    assert "browserwright handoff wait" in rendered


# ---- 4. Guard allowlist completeness & enforcement -------------------------


def test_playwright_sync_api_guard_table_covers_every_public_attr():
    """Every public attribute of every SyncBase subclass in playwright.sync_api
    must be explicitly classified as allowed or blocked (no silent omissions)."""
    from playwright._impl._sync_base import SyncBase

    from browserwright.repl.handoff_guard import (
        ALLOWED_PLAYWRIGHT_ATTRS,
        BLOCKED_PLAYWRIGHT_ATTRS,
        iter_sync_base_subclasses,
    )

    overlap = ALLOWED_PLAYWRIGHT_ATTRS & BLOCKED_PLAYWRIGHT_ATTRS
    assert not overlap, f"attributes in both allowed and blocked tables: {sorted(overlap)}"

    unclassified: list[tuple[str, str]] = []
    for cls in iter_sync_base_subclasses(SyncBase):
        for attr in cls.__dict__:
            if attr.startswith("_"):
                continue
            key = (cls.__name__, attr)
            if key not in ALLOWED_PLAYWRIGHT_ATTRS and key not in BLOCKED_PLAYWRIGHT_ATTRS:
                unclassified.append(key)

    assert not unclassified, (
        "New or unclassified Playwright SyncBase public attributes found — "
        "classify each explicitly in repl/handoff_guard.py: "
        f"{sorted(unclassified)}"
    )


def test_exports_guard_table_covers_every_export():
    """Every name in browserwright.EXPORTS must be explicitly classified."""
    import browserwright
    from browserwright.repl.handoff_guard import EXPORTS_HANDOFF_POLICY

    missing = [name for name in browserwright.EXPORTS if name not in EXPORTS_HANDOFF_POLICY]
    assert not missing, f"Unclassified EXPORTS entries: {missing}"
    for name, policy in EXPORTS_HANDOFF_POLICY.items():
        assert policy in {"read", "blocked", "error_type"}, f"bad policy {policy!r} for {name}"
    assert EXPORTS_HANDOFF_POLICY["switch_tab"] == "blocked"
    assert EXPORTS_HANDOFF_POLICY["tabs"] == "read"
    assert EXPORTS_HANDOFF_POLICY["handoff"] == "read"


def test_guard_sticky_gen_and_enforcement_and_suspension():
    from playwright.sync_api import BrowserContext, CDPSession, Keyboard, Locator, Page

    from browserwright.errors import HandoffActive
    from browserwright.repl import handoff_guard as hg

    hg.install_handoff_guard()
    hg.reset_guard_for_tests()
    try:
        # Initially unguarded (gen 0, id None)
        hg.apply_stamp(None, 0)
        assert not hg.is_guarded()

        # Activate handoff at gen 1
        hg.apply_stamp("h-1", 1)
        assert hg.is_guarded()
        assert hg.current_handoff_id() == "h-1"

        # Older gen (0) is IGNORED (sticky!)
        hg.apply_stamp(None, 0)
        assert hg.is_guarded()
        assert hg.current_handoff_id() == "h-1"

        # Same gen (1) is IGNORED
        hg.apply_stamp(None, 1)
        assert hg.is_guarded()

        # Blocked methods on real Playwright classes raise HandoffActive BEFORE any CDP traffic
        dummy_page = object.__new__(Page)
        dummy_loc = object.__new__(Locator)
        dummy_kb = object.__new__(Keyboard)
        dummy_ctx = object.__new__(BrowserContext)
        dummy_cdp = object.__new__(CDPSession)

        for call in (
            lambda: dummy_page.click("#btn"),
            lambda: dummy_page.goto("https://example.com"),
            lambda: dummy_page.evaluate("1+1"),
            lambda: dummy_loc.click(),
            lambda: dummy_kb.type("secret"),
            lambda: dummy_ctx.new_cdp_session(dummy_page),
            lambda: dummy_cdp.send("Page.reload"),
        ):
            with pytest.raises(HandoffActive) as exc_info:
                call()
            assert exc_info.value.handoff_id == "h-1"

        # Control connection CDPSession.send is also blocked
        from browserwright.cdp import CDPSession as ControlCDP

        dummy_ctrl = object.__new__(ControlCDP)
        with pytest.raises(HandoffActive):
            dummy_ctrl.send("Runtime.evaluate", expression="1+1")

        # Suspension context variable lets views run while guarded
        with hg.suspend_handoff_guard():
            assert not hg.is_guarded()
            hg.check_guard("test")  # does not raise
        assert hg.is_guarded()

        # Newer gen (2) clears the guard
        hg.apply_stamp(None, 2)
        assert not hg.is_guarded()
    finally:
        hg.reset_guard_for_tests()


# ---- 5. TakeoverServer HTTP/WS security & endpoints ------------------------


@pytest.mark.asyncio
async def test_takeover_server_routes_host_and_origin_gates():
    import httpx
    import websockets

    from browserwright.daemon.config import Config
    from browserwright.daemon.server.handoff import HandoffRegistry
    from browserwright.daemon.server.takeover import TakeoverServer

    async def fake_front_tab(_sid: str) -> dict[str, str]:
        return {"url": "https://accounts.example.com/login", "title": "Example Sign In"}

    registry = HandoffRegistry(read_front_tab=fake_front_tab)
    fake_daemon = SimpleNamespace(
        handoffs=registry,
        read_session_front_tab=fake_front_tab,
    )
    cfg = Config(takeover_port=0, takeover_host="127.0.0.1")
    srv = TakeoverServer(cfg=cfg, daemon=fake_daemon)
    port = await srv.start()
    try:
        base = f"http://127.0.0.1:{port}"
        assert srv.public_base_url == base

        async with httpx.AsyncClient(trust_env=False) as client:
            # Never serves CDP/control/exec
            for forbidden_path in ("/cdp", "/control", "/exec"):
                r = await client.get(f"{base}{forbidden_path}")
                assert r.status_code == 404

            # DNS-rebinding Host rejected
            r_rebind = await client.get(
                f"{base}/", headers={"Host": f"evil.example:{port}"}
            )
            assert r_rebind.status_code in (403, 421)

            # Empty list initially
            r_api = await client.get(f"{base}/api/handoffs")
            assert r_api.status_code == 200
            assert r_api.json()["handoffs"] == []

            # Unknown id → 404
            r_unknown = await client.get(f"{base}/h/does-not-exist")
            assert r_unknown.status_code == 404

            # Start a handoff
            h, _, _ = registry.start("s1", "demo-session", "Sign in to Example", timeout_s=60)

            r_root = await client.get(f"{base}/")
            assert r_root.status_code == 200
            assert "Sign in to Example" in r_root.text
            assert "demo-session" in r_root.text
            assert f"/h/{h.id}" in r_root.text

            r_page = await client.get(f"{base}/h/{h.id}")
            assert r_page.status_code == 200
            assert "Sign in to Example" in r_page.text
            assert "accounts.example.com" in r_page.text
            assert "Hand back" in r_page.text
            assert "Decline" in r_page.text

            # Static assets served
            r_css = await client.get(f"{base}/static/takeover.css")
            assert r_css.status_code == 200
            r_js = await client.get(f"{base}/static/takeover.js")
            assert r_js.status_code == 200

            # Foreign Origin rejected on WS upgrade
            with pytest.raises(websockets.exceptions.InvalidStatus) as exc_info:
                async with websockets.connect(
                    f"ws://127.0.0.1:{port}/h/{h.id}/ws",
                    origin="https://evil.example",
                    proxy=None,
                ):
                    pass
            assert exc_info.value.response.status_code == 403

            # Same-origin WS (even https scheme → Tailscale TLS termination) allowed
            async with websockets.connect(
                f"ws://127.0.0.1:{port}/h/{h.id}/ws",
                origin=f"https://127.0.0.1:{port}",
                proxy=None,
            ) as ws:
                first = json.loads(await asyncio.wait_for(ws.recv(), timeout=3.0))
                assert first["type"] == "state"
                assert first["state"] == "pending"
                await ws.send(json.dumps({"type": "handback"}))
                ended_msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=3.0))
                assert ended_msg["type"] == "state"
                assert ended_msg["state"] == "handed_back"
                # Server closes socket when handoff ends
                with pytest.raises(websockets.exceptions.ConnectionClosed):
                    await asyncio.wait_for(ws.recv(), timeout=3.0)

            # Ended page returns 200, says ended, no buttons
            r_ended = await client.get(f"{base}/h/{h.id}")
            assert r_ended.status_code == 200
            assert "ended" in r_ended.text.lower()
            assert "data-action=\"handback\"" not in r_ended.text

            # Root drops ended handoff
            r_root2 = await client.get(f"{base}/")
            assert h.id not in r_root2.text
    finally:
        await srv.stop()
        registry.close()


def test_handoff_result_repr_created_vs_existing():
    from browserwright.primitives.handoff import HandoffResult

    fresh = HandoffResult(
        id="hid-1",
        url="http://127.0.0.1:19991/h/hid-1",
        expires_at=1700000900.0,
        timeout_s=900,
        state="pending",
        reason="Sign in to Example",
        created=True,
        requested_reason="Sign in to Example",
    )
    r_fresh = repr(fresh)
    assert "browserwright handoff wait hid-1" in r_fresh
    assert "75" in r_fresh
    assert "already pending" not in r_fresh.lower()

    dup_diff = HandoffResult(
        id="hid-1",
        url="http://127.0.0.1:19991/h/hid-1",
        expires_at=1700000900.0,
        timeout_s=900,
        state="pending",
        reason="Sign in to Example",
        created=False,
        requested_reason="Solve captcha",
    )
    r_dup = repr(dup_diff)
    assert "already pending" in r_dup.lower()
    assert "Sign in to Example" in r_dup
    assert "Solve captcha" in r_dup


@pytest.mark.asyncio
async def test_takeover_public_url_host_origin_and_ws_logger_level():
    import logging

    from browserwright.daemon.config import Config
    from browserwright.daemon.server.handoff import HandoffRegistry
    from browserwright.daemon.server.takeover import _WS_LOGGER, TakeoverServer

    assert _WS_LOGGER.level >= logging.INFO

    registry = HandoffRegistry()
    fake_daemon = SimpleNamespace(handoffs=registry)
    cfg = Config(
        takeover_port=0,
        takeover_host="127.0.0.1",
        takeover_public_url="https://bw-dev.tail.ts.net",
    )
    srv = TakeoverServer(cfg=cfg, daemon=fake_daemon)
    await srv.start()
    try:
        assert srv.public_base_url == "https://bw-dev.tail.ts.net"
        assert srv._host_allowed("bw-dev.tail.ts.net")
        assert srv._host_allowed(f"127.0.0.1:{srv.port}")
        assert not srv._host_allowed("evil.example")
        assert not srv._host_allowed(f"evil.example:{srv.port}")
        assert srv._origin_allowed("https://bw-dev.tail.ts.net")
        assert srv._origin_allowed("http://bw-dev.tail.ts.net")
        assert srv._origin_allowed("https://bw-dev.tail.ts.net:443")
        assert not srv._origin_allowed("https://evil.example")
    finally:
        await srv.stop()
        registry.close()


@pytest.mark.asyncio
async def test_handoff_start_verb_surfaces_takeover_bind_error():
    from browserwright.daemon.server.handoff import HandoffRegistry
    from browserwright.daemon.server.proxy import Router
    from browserwright.daemon.server.state import DaemonState, UpstreamPhase

    state = DaemonState(backend_name="cdp")
    state.upstream_phase = UpstreamPhase.CONNECTED
    router = Router(state)
    router.daemon = SimpleNamespace(
        handoffs=HandoffRegistry(),
        takeover_base_url=None,
        takeover_bind_error="takeover listener failed to bind 127.0.0.1:19991: EADDRINUSE",
        takeover_configured_port=19991,
    )
    replies: list[dict] = []

    async def send_to_client(text: str) -> None:
        replies.append(json.loads(text))

    client = state.allocate_client("agent", session_id="s1", session_name="demo")
    router.register_client(client.client_id, send_to_client)

    await router.route_from_client(
        client,
        json.dumps({
            "id": 1,
            "method": "BrowserwrightDaemon.handoff.start",
            "params": {"reason": "Sign in"},
        }),
    )
    assert replies
    err = replies[-1]["error"]
    assert err["code"] == -32603
    assert "19991" in err["message"]
    assert "--takeover-port" in err["message"]


# ---- 6. Reproducer tests for blocker #1 & hook task tracking #2 ------------


def test_reconcile_reconnects_instead_of_crashing_when_facade_dies_during_drain(monkeypatch):
    """Reproducer for TabRebindFailed('AttributeError: NoneType has no attribute new_page'):
    when `_on_facade_dead` fires during `_live_page_is_dead()`'s `drain_page_events`,
    `self._context` becomes None; `_reconcile_page_binding` must reconnect via
    `_ensure_cold_started()` instead of calling `rebind_dead_page(None, sess)`."""
    from browserwright._executor.process import _Worker
    from browserwright.repl import playwright_handle as ph

    worker = _Worker("s1", executor_id="e1")
    fake_browser = object()
    fake_context = object()
    fake_page = SimpleNamespace(is_closed=lambda: False)
    worker._connected = True
    worker._browser = fake_browser
    worker._context = fake_context
    worker._page = fake_page
    worker._page_target_id = "t1"

    reconnected: list[str] = []

    def fake_drain(_ctx, **_kw):
        # Simulate Playwright dispatching browser 'disconnected' mid-pump
        worker._on_facade_dead(fake_browser)

    def fake_ensure_cold_started():
        reconnected.append("reconnected")
        worker._connected = True
        worker._browser = object()
        worker._context = object()
        worker._page = SimpleNamespace(is_closed=lambda: False)

    monkeypatch.setattr(ph, "drain_page_events", fake_drain)
    monkeypatch.setattr(worker, "_ensure_cold_started", fake_ensure_cold_started)
    monkeypatch.setattr(
        "browserwright.session.current_session",
        lambda: SimpleNamespace(current_target_id="t1", session_record={"id": "s1"}),
    )

    # Before the fix, this raises TabRebindFailed("AttributeError: 'NoneType' object has no attribute 'new_page'")
    worker._reconcile_page_binding()
    assert reconnected == ["reconnected"]
    assert worker._connected is True
    assert worker._context is not None


def test_handoff_active_never_treated_as_tab_gone():
    from browserwright._executor.process import _is_target_closed_family
    from browserwright.errors import HandoffActive
    from browserwright.repl.playwright_handle import page_is_dead

    # Even if action/message mentions 'page closed' or 'target closed'
    exc = HandoffActive(handoff_id="h1", action="page closed / target closed")
    assert _is_target_closed_family(exc) is False

    class _GuardedPage:
        def is_closed(self):
            raise HandoffActive(handoff_id="h1", action="Page.is_closed")

    assert page_is_dead(_GuardedPage()) is False


@pytest.mark.asyncio
async def test_registry_async_hook_tasks_tracked_logged_and_cancelled_on_aclose(caplog):
    import logging

    from browserwright.daemon.server.handoff import HandoffRegistry

    reg = HandoffRegistry()
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def slow_hook(_h):
        started.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    async def failing_hook(_h):
        raise RuntimeError("SUPER_SECRET_BODY_DO_NOT_LOG")

    reg.on_created(slow_hook)
    reg.on_created(failing_hook)

    with caplog.at_level(logging.WARNING, logger="browserwright.daemon.server.handoff"):
        reg.start("s1", "demo", "Sign in", timeout_s=60)
        await asyncio.wait_for(started.wait(), timeout=2.0)
        # Allow failing_hook to finish and hit its done-callback
        await asyncio.sleep(0.05)
        # Slow hook task must still be strongly referenced in _hook_tasks
        assert len(reg._hook_tasks) == 1
        # Failing hook logged at WARNING with type only (no secret body)
        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert any("RuntimeError" in m for m in warnings), warnings
        assert all("SUPER_SECRET_BODY_DO_NOT_LOG" not in m for m in warnings), warnings

        await reg.aclose(timeout=2.0)
        assert cancelled.is_set()
        assert len(reg._hook_tasks) == 0


def test_reconcile_facade_drop_reconnect_failure_preserves_state_and_recovers(monkeypatch):
    """When `_on_facade_dead` fires during `_reconcile_page_binding`'s drain and
    the real `_ensure_cold_started()` reconnect raises `FacadeUnavailable`,
    `_execute` must return a retryable `FacadeUnavailable` (never an internal
    error / reset() advice), keep `worker._state` intact, and succeed once the
    facade comes back on the next call (ADR-0013)."""
    from browserwright._executor.process import _Worker
    from browserwright._executor.protocol import ExecuteRequest
    from browserwright.daemon import _ipc
    from browserwright.repl import playwright_handle as ph

    worker = _Worker("s1", executor_id="e1")
    worker._state["k"] = "v"

    # Initial live state (as if already cold-started)
    old_browser = SimpleNamespace(is_connected=lambda: True, on=lambda *_a: None)
    old_context = object()
    old_page = SimpleNamespace(is_closed=lambda: False)
    worker._connected = True
    worker._pw_cm = object()
    worker._pw = object()
    worker._browser = old_browser
    worker._context = old_context
    worker._page = old_page
    worker._page_target_id = "t1"
    worker._facade_daemon_pid = 100

    # First call: _ensure_cold_started's drain passes; _reconcile_page_binding's
    # drain delivers _on_facade_dead; real _ensure_cold_started() runs and
    # connect_over_cdp raises FacadeUnavailable.
    # Second call: facade is back -> connect_over_cdp succeeds and state['k'] survives.
    drain_calls = {"n": 0}
    facade_up = {"ok": False}
    new_browser = SimpleNamespace(is_connected=lambda: True, on=lambda *_a: None)
    new_context = object()
    new_page = SimpleNamespace(is_closed=lambda: False)

    def fake_drain(_ctx, **_kw):
        drain_calls["n"] += 1
        # 1st drain is inside _ensure_cold_started; 2nd is inside _reconcile_page_binding
        if drain_calls["n"] == 2:
            worker._on_facade_dead(old_browser)

    def fake_connect_over_cdp(_pw, **_kw):
        if not facade_up["ok"]:
            raise ph.FacadeUnavailable("daemon restarting")
        return new_browser

    monkeypatch.setattr(ph, "drain_page_events", fake_drain)
    monkeypatch.setattr(ph, "connect_over_cdp", fake_connect_over_cdp)
    monkeypatch.setattr(ph, "context_for_browser", lambda _b: new_context)
    monkeypatch.setattr(ph, "bind_current_page", lambda _c, _s: new_page)
    monkeypatch.setattr(
        _ipc, "ping_status_sync",
        lambda *_a, **_kw: SimpleNamespace(pid=100),
    )
    monkeypatch.setattr(
        "browserwright.session_ctx.resolve_session",
        lambda sid: {"id": sid, "backend": "cdp", "owner": "create", "name": "demo", "workspace": {}},
    )
    monkeypatch.setattr(
        "browserwright.session_registry.get",
        lambda sid: {"id": sid, "runtime": {"current_target_id": "t1"}},
    )

    # Call 1: facade drops during reconcile and reconnect fails with FacadeUnavailable
    resp1 = worker._execute(ExecuteRequest(code="state['k']"))
    assert resp1.error is not None
    assert resp1.error["type"] == "FacadeUnavailable"
    assert resp1.exit_code == ph.FacadeUnavailable.exit_code
    assert resp1.terminal_reason is None
    assert "reset()" not in (resp1.error.get("fix") or "")
    assert worker._state == {"k": "v"}
    assert worker._connected is False

    # Call 2: facade is back -> worker reconnects cleanly and state survives!
    facade_up["ok"] = True
    resp2 = worker._execute(ExecuteRequest(code="state['k']"))
    assert resp2.error is None, resp2
    assert resp2.exit_code == 0
    assert resp2.return_value == "'v'"
    assert worker._state == {"k": "v"}
    assert worker._connected is True
