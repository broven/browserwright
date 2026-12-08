"""Fast unit tests for #154: Bark handoff notifier + endpoint resolution."""
from __future__ import annotations

import asyncio
import logging
import urllib.parse
from types import SimpleNamespace

import httpx
import pytest

from browserwright.daemon.server.handoff import HandoffRegistry
from browserwright.daemon.server.notify import (
    BARK_GROUP,
    BARK_LEVEL,
    BarkNotifier,
    handoff_created_hook,
    resolve_bark_endpoint,
)

FAKE_ENDPOINT = "http://127.0.0.1:9/DEVICEKEY_SECRET"


def _form(request: httpx.Request) -> dict[str, str]:
    parsed = urllib.parse.parse_qs(request.content.decode("utf-8"), keep_blank_values=True)
    return {k: v[-1] for k, v in parsed.items()}


# ---- endpoint resolution order --------------------------------------------


def _write_endpoint(config_home, text: str) -> None:
    path = config_home / "notifyuser" / "endpoint"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_env_beats_file_and_is_stripped(tmp_path):
    _write_endpoint(tmp_path, "http://file.example/KEY\n")
    env = {
        "BARK_ENDPOINT": "  http://env.example/KEY \n",
        "XDG_CONFIG_HOME": str(tmp_path),
    }
    assert resolve_bark_endpoint(env) == "http://env.example/KEY"


def test_xdg_config_home_is_honoured_and_file_stripped(tmp_path):
    _write_endpoint(tmp_path, "\n http://xdg.example/KEY \n")
    env = {"XDG_CONFIG_HOME": str(tmp_path)}
    assert resolve_bark_endpoint(env) == "http://xdg.example/KEY"


def test_empty_or_whitespace_env_falls_through_to_file(tmp_path):
    _write_endpoint(tmp_path, "http://file.example/KEY\n")
    for blank in ("", "   \n\t "):
        env = {"BARK_ENDPOINT": blank, "XDG_CONFIG_HOME": str(tmp_path)}
        assert resolve_bark_endpoint(env) == "http://file.example/KEY"


def test_no_endpoint_anywhere_returns_empty(tmp_path):
    assert resolve_bark_endpoint({"XDG_CONFIG_HOME": str(tmp_path)}) == ""


# ---- no endpoint: warn and carry on, handoff.start still succeeds ----------


@pytest.mark.asyncio
async def test_no_endpoint_warns_and_handoff_start_still_returns(caplog):
    reg = HandoffRegistry()
    notifier = BarkNotifier(endpoint_resolver=lambda: "")
    reg.on_created(handoff_created_hook(notifier, lambda h: f"http://t.example/h/{h.id}"))

    with caplog.at_level(logging.WARNING, logger="browserwright.daemon.server.notify"):
        h, created, _gen = reg.start("s1", "login-session", "Sign in to Example", timeout_s=60)
        assert created is True
        # handoff.start contract is intact: id + takeover URL are returned.
        assert h.id
        assert f"http://t.example/h/{h.id}"
        await asyncio.sleep(0.05)

    assert any("no Bark endpoint configured" in r.message for r in caplog.records)
    reg.close()


_HANDOFF = SimpleNamespace(reason="Sign in to Example", session_name="login-session",
                           scrub_field=lambda text: text)  # no filled values


# ---- failure paths never log the endpoint ---------------------------------


@pytest.mark.asyncio
async def test_non_200_logs_warning_without_endpoint(caplog):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"code": 500})

    notifier = BarkNotifier(
        endpoint_resolver=lambda: FAKE_ENDPOINT,
        transport=httpx.MockTransport(handler),
    )

    with caplog.at_level(logging.DEBUG):
        await notifier.notify_handoff_created(_HANDOFF, "http://t.example/h/x")

    assert "DEVICEKEY_SECRET" not in caplog.text
    assert any("Bark handoff push failed" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_network_error_logs_warning_without_endpoint(caplog):
    def handler(request: httpx.Request) -> httpx.Response:
        # httpx errors embed the URL; the notifier must not log the exception.
        raise httpx.ConnectError(f"cannot connect to {request.url}")

    notifier = BarkNotifier(
        endpoint_resolver=lambda: FAKE_ENDPOINT,
        transport=httpx.MockTransport(handler),
    )

    with caplog.at_level(logging.DEBUG):
        await notifier.notify_handoff_created(_HANDOFF, "http://t.example/h/x")

    assert "DEVICEKEY_SECRET" not in caplog.text
    assert any("network error" in r.message for r in caplog.records)


# ---- exactly one push per created handoff (no re-push while pending) ------


@pytest.mark.asyncio
async def test_one_push_per_created_handoff():
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"code": 200})

    notifier = BarkNotifier(
        endpoint_resolver=lambda: FAKE_ENDPOINT,
        transport=httpx.MockTransport(handler),
    )
    reg = HandoffRegistry()
    reg.on_created(handoff_created_hook(
        notifier, lambda h: f"http://t.example/h/{h.id}"))

    h1, created1, _ = reg.start("s1", "login-session", "Sign in to Example", timeout_s=60)
    assert created1 is True
    await asyncio.sleep(0.05)
    assert len(requests) == 1

    # Idempotent re-start while pending: same handoff, no second push.
    h2, created2, _ = reg.start("s1", "login-session", "Different reason", timeout_s=120)
    assert created2 is False and h2.id == h1.id
    await asyncio.sleep(0.05)
    assert len(requests) == 1

    # A genuinely new handoff after the first one ended produces one more.
    reg.cancel(h1.id)
    reg.start("s1", "login-session", "Solve the captcha", timeout_s=60)
    await asyncio.sleep(0.05)
    assert len(requests) == 2

    first = requests[0]
    form = _form(first)
    assert first.method == "POST"
    assert str(first.url) == FAKE_ENDPOINT
    assert form["title"] == "Sign in to Example"
    assert "browserwright session login-session needs you" in form["body"]
    assert form["url"] == f"http://t.example/h/{h1.id}"
    assert form["group"] == BARK_GROUP
    assert form["level"] == BARK_LEVEL
    assert first.headers["User-Agent"].startswith("browserwright/")
    reg.close()
