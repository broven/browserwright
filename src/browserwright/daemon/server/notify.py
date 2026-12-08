"""Pluggable handoff notifier with a Bark implementation (issue #154).

One push per *newly created* handoff: the registry's ``on_created`` hook fires
once, never on an idempotent re-``start`` of a pending handoff, so there is no
re-push and no escalation (ADR-0018). The push tells the user a session needs
them and links to the takeover page so tapping it opens the page.

Endpoint resolution mirrors the ``notifyuser`` skill exactly:

1. env ``BARK_ENDPOINT`` (stripped) when non-empty;
2. else the contents of ``${XDG_CONFIG_HOME:-~/.config}/notifyuser/endpoint``
   (stripped).

It is resolved **at send time**, so a config written after the daemon started
works without a restart.

Secrecy: the endpoint embeds the Bark device key, so it must never reach a log
line or an exception text that gets logged. Every failure is logged with a
generic message only, and the push body carries the handoff reason + session
name — never a secret.
"""
from __future__ import annotations

import logging
import os
import pathlib
from collections.abc import Awaitable, Callable
from typing import Protocol

import httpx

from ...version import __version__
from .handoff import Handoff

logger = logging.getLogger(__name__)

#: Endpoints currently being posted to, for HTTP-client log redaction. The
#: ``httpx`` logger emits ``HTTP Request: POST <url> ...`` at INFO, and our URL
#: embeds the Bark device key — so those records must be scrubbed too.
_ACTIVE_ENDPOINTS: set[str] = set()


class _RedactBarkEndpointFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:  # noqa: A003
        if not _ACTIVE_ENDPOINTS:
            return True
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 - never break logging on odd args
            return True
        redacted = message
        for endpoint in tuple(_ACTIVE_ENDPOINTS):
            if endpoint and endpoint in redacted:
                redacted = redacted.replace(endpoint, "<bark-endpoint>")
        if redacted != message:
            record.msg = redacted
            record.args = ()
        return True


def _install_http_log_redaction() -> None:
    http_logger = logging.getLogger("httpx")
    if not any(isinstance(f, _RedactBarkEndpointFilter) for f in http_logger.filters):
        http_logger.addFilter(_RedactBarkEndpointFilter())


_install_http_log_redaction()

BARK_GROUP = "browserwright-handoff"
BARK_LEVEL = "active"
DEFAULT_TIMEOUT_S = 10.0

_NO_ENDPOINT_WARNING = (
    "no Bark endpoint configured (set BARK_ENDPOINT or write "
    "~/.config/notifyuser/endpoint); handoff continues without a push"
)


class Notifier(Protocol):
    """Sends user-facing notifications for handoff lifecycle events."""

    async def notify_handoff_created(self, handoff: Handoff, url: str) -> None:
        """Notify that ``handoff`` was just created; ``url`` is the takeover page."""
        ...


def resolve_bark_endpoint(environ: dict[str, str] | None = None) -> str:
    """Resolve the Bark push endpoint (env beats file), or ``""`` if unset."""
    env = os.environ if environ is None else environ
    value = (env.get("BARK_ENDPOINT") or "").strip()
    if value:
        return value
    config_home = env.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    try:
        return (
            pathlib.Path(config_home) / "notifyuser" / "endpoint"
        ).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


class BarkNotifier:
    """Push one Bark notification per created handoff."""

    def __init__(
        self,
        *,
        endpoint_resolver: Callable[[], str] = resolve_bark_endpoint,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._resolve_endpoint = endpoint_resolver
        self._timeout_s = timeout_s
        self._transport = transport

    async def notify_handoff_created(self, handoff: Handoff, url: str) -> None:
        endpoint = self._resolve_endpoint()
        if not endpoint:
            logger.warning(_NO_ENDPOINT_WARNING)
            return

        payload = {
            # Scrubbed: the reason can echo a value filled in an earlier
            # handoff of this session (e.g. a copied page title).
            "title": handoff.scrub_field(handoff.reason),
            "body": f"browserwright session {handoff.session_name} needs you",
            "url": url,
            "group": BARK_GROUP,
            "level": BARK_LEVEL,
        }
        _ACTIVE_ENDPOINTS.add(endpoint)
        try:
            async with httpx.AsyncClient(
                follow_redirects=False,
                trust_env=False,
                timeout=self._timeout_s,
                transport=self._transport,
            ) as client:
                response = await client.post(
                    endpoint,
                    data=payload,
                    headers={"User-Agent": f"browserwright/{__version__}"},
                )
        except Exception:  # noqa: BLE001 - never propagate; never log the URL
            logger.warning("Bark handoff push failed (network error)")
            return
        finally:
            _ACTIVE_ENDPOINTS.discard(endpoint)

        code: object = None
        try:
            body = response.json()
            if isinstance(body, dict):
                code = body.get("code")
        except ValueError:
            code = None
        if code != 200:
            logger.warning(
                "Bark handoff push failed (HTTP %s, code %r)",
                response.status_code, code,
            )


def handoff_created_hook(
    notifier: Notifier,
    url_for: Callable[[Handoff], str | None],
) -> Callable[[Handoff], Awaitable[None]]:
    """Build an async ``on_created`` hook that notifies via ``notifier``.

    The URL is computed at send time (when the daemon's hook runs) because the
    takeover listener publishes its base URL after the registry is built.
    Returns ``None`` from ``url_for`` to skip (e.g. no takeover listener).
    The registry schedules the returned coroutine as a background task, so the
    caller (``handoff.start``) never waits on Bark latency.
    """

    async def hook(handoff: Handoff) -> None:
        url = url_for(handoff)
        if not url:
            return
        await notifier.notify_handoff_created(handoff, url)

    return hook
