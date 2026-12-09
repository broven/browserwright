"""Separate HTTP+WebSocket takeover listener for user handoffs (ADR-0018).

This is a **second, separate** ``websockets.asyncio.server.serve`` listener —
NOT the daemon's CDP/control/exec endpoint (default port 19991 vs 19990).
Exposing the takeover page (e.g. via Tailscale Serve) must never expose CDP,
``/control``, or ``/exec``.

Wire format contract (recorded in ADR-0018):
  - HTTP is GET-only (``websockets`` limitation):
      * ``GET /``             — pending handoffs list (mobile-friendly HTML)
      * ``GET /h/<id>``       — per-handoff page (Hand back / Decline, or ended)
      * ``GET /api/handoffs`` — JSON of pending handoffs
      * ``GET /static/<name>``— packaged JS/CSS assets
  - WebSocket ``GET /h/<id>/ws``:
      * text frames: JSON control messages (``{"type": ...}``)
      * binary frames: live screencast frames (#159)
      * phone keyboard actions (#155): ``insert`` (committed text),
        ``key`` (Backspace/Enter/Tab only); typed text never enters a log
        record — the ws handler logs the message type only
      * future vault actions (#157) also travel as ws JSON messages (no POST)
  - Security (ADR-0011): no app-layer auth; the network boundary is the gate,
    paired with an **allowed-host set** checked against ``Host`` on every
    request (anti-DNS-rebinding) and ``Origin`` host[:port] (ignoring scheme
    for TLS-terminating proxies such as Tailscale Serve) on every ws upgrade
    (anti-CSRF). Never compares ``Origin`` directly against ``Host``.
  - Logging: uses its own logger clamped to >= INFO so websockets' DEBUG frame
    payload logging can never dump typed text or secrets in later slices.
    Control messages log ``type`` only, never bodies.
"""
from __future__ import annotations

import asyncio
import contextlib
import html
import http
import json
import logging
import math
import re
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import idna
import websockets
from websockets.asyncio.server import ServerConnection, serve

from ..config import (
    DEFAULT_TAKEOVER_HOST,
    LOOPBACK_HOST,
    Config,
    needs_loopback_cobind,
)
from .handoff import Handoff, HandoffRegistry
from .live_view import (
    KEY_WHITELIST,
    HandoffLiveView,
    LiveViewManager,
    LiveViewViewer,
    stale_input_payload,
)
from .notify import BarkNotifier, bark_endpoint_status, save_bark_endpoint

from .vault import (
    MISSING_MESSAGE,
    PASSWORD_FIELD,
    PLAINTEXT_CONFIRM_MESSAGE,
    VaultClient,
    VaultError,
    domain_keywords,
    exit_status,
)

logger = logging.getLogger(__name__)

#: Dedicated logger for websockets' own server machinery, clamped >= INFO so
#: DEBUG frame dumps never record message payloads (typed text / secrets).
_WS_LOGGER = logging.getLogger("browserwright.daemon.server.takeover.ws")
if _WS_LOGGER.level == logging.NOTSET or _WS_LOGGER.level < logging.INFO:
    _WS_LOGGER.setLevel(logging.INFO)

_STATIC_DIR = Path(__file__).resolve().parent.parent / "takeover_static"

#: Watcher arming retries after a failed attempt (front tab not yet
#: resolvable, upstream reconnecting): backoff 0.5 s → 4 s, for as long as the
#: handoff is pending (at most its 60 min timeout).
_ARMING_RETRY_FIRST_S = 0.5
_ARMING_RETRY_MAX_S = 4.0
_STATIC_ASSETS: dict[str, str] = {
    "takeover.css": "text/css; charset=utf-8",
    "takeover_geom.js": "application/javascript; charset=utf-8",
    "takeover.js": "application/javascript; charset=utf-8",
    "settings.js": "application/javascript; charset=utf-8",
}

_SAFE_BACK_PATH_RE = re.compile(r"^/h/[A-Za-z0-9_-]+$")


def _safe_back_href(raw_path: str) -> str:
    """Extract a safe relative ``from`` path for the Settings back link."""
    if "?" not in raw_path:
        return "/"
    query = raw_path.split("?", 1)[1]
    vals = parse_qs(query).get("from")
    if not vals:
        return "/"
    candidate = vals[0].strip()
    if _SAFE_BACK_PATH_RE.match(candidate):
        return candidate
    return "/"

_SCHEME_AT_START_RE = re.compile(r"^([a-zA-Z][a-zA-Z0-9+.\-]*):")
_HOST_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$")
_IPV4_RE = re.compile(r"^(?:\d{1,3}\.){3}\d{1,3}$")


def _idna_host(host: str) -> str:
    """ASCII (punycode) form of a host, accepting IDN labels."""
    if host.startswith("[") and host.endswith("]"):
        return host.lower()
    try:
        return idna.encode(host, uts46=True, transitional=False).decode("ascii").lower()
    except idna.IDNAError as exc:
        raise ValueError("Invalid domain") from exc


def _valid_host(host: str) -> bool:
    if host == "localhost":
        return True
    if host.startswith("[") and host.endswith("]"):
        return bool(re.fullmatch(r"\[[0-9a-fA-F:.]+\]", host)) and ":" in host
    if _IPV4_RE.match(host):
        return all(0 <= int(part) <= 255 for part in host.split("."))
    labels = host.split(".")
    if len(labels) < 2:
        return False
    return all(_HOST_LABEL_RE.match(label) for label in labels)


def _split_bare_authority(text: str) -> tuple[str, str, str]:
    """Split ``host[:port][/path…]`` into (host, port, rest); IDN-encodes host."""
    match = re.match(r"^([^/?#]*)(.*)$", text, re.DOTALL)
    if match is None:
        raise ValueError("Invalid domain or URL")
    authority, rest = match.group(1), match.group(2)
    if not authority:
        raise ValueError("URL must include a hostname")
    port = ""
    if authority.startswith("["):
        end = authority.find("]")
        if end < 0:
            raise ValueError("Malformed IPv6 host")
        host = authority[: end + 1]
        tail = authority[end + 1:]
        if tail:
            if not tail.startswith(":"):
                raise ValueError("Malformed host")
            port = tail[1:]
    elif authority.count(":") > 1:
        raise ValueError("IPv6 hosts must be bracketed")
    elif ":" in authority:
        host, port = authority.rsplit(":", 1)
    else:
        host = authority
    if port:
        if not port.isdigit() or not (1 <= int(port) <= 65535):
            raise ValueError("URL has an invalid port")
    host_ascii = _idna_host(host)
    if not _valid_host(host_ascii):
        raise ValueError("Invalid domain or URL")
    return host_ascii, port, rest


def normalize_navigation_url(raw: str) -> str:
    """Validate and normalize an address-bar URL for ``Page.navigate``.

    Accepts ``http://`` / ``https://`` URLs and bare domains
    (``example.com`` -> ``https://example.com``, IDNs included via punycode).
    Rejects all non-HTTP(S) schemes (``javascript:``, ``file:``, ``chrome:``,
    ``data:``, ``about:``, ``blob:``, ``ftp:``, etc.), protocol-relative URLs,
    empty inputs, and URLs with embedded whitespace or control characters.
    The scheme is only recognised at the start of the string, so a path or
    query that contains ``://`` never turns a bare domain into a rejection.
    """
    if not isinstance(raw, str):
        raise ValueError("URL must be a string")
    text = raw.strip()
    if not text:
        raise ValueError("URL must not be empty")
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text):
        raise ValueError("URL must not contain whitespace or control characters")
    if text.startswith("//"):
        raise ValueError("Only http:// and https:// URLs are allowed")

    scheme_match = _SCHEME_AT_START_RE.match(text)
    if scheme_match is not None:
        scheme = scheme_match.group(1).lower()
        remainder = text[len(scheme_match.group(1)) + 1:]
        if scheme in ("http", "https") and remainder.startswith("//"):
            candidate = f"{scheme}://{remainder[2:]}"
        elif remainder[:1].isdigit() and _looks_like_bare_host(
            text[: len(scheme_match.group(1))]
        ):
            # ``localhost:3000`` / ``example.com:8443`` look like a scheme to
            # the URL grammar; they are a bare host:port here.
            host_ascii, port, rest = _split_bare_authority(text)
            port_suffix = f":{port}" if port else ""
            candidate = f"https://{host_ascii}{port_suffix}{rest}"
        else:
            raise ValueError("Only http:// and https:// URLs are allowed")
    else:
        host_ascii, port, rest = _split_bare_authority(text)
        port_suffix = f":{port}" if port else ""
        candidate = f"https://{host_ascii}{port_suffix}{rest}"

    try:
        parts = urlsplit(candidate)
    except ValueError as exc:
        raise ValueError("Malformed URL") from exc
    if parts.scheme.lower() not in ("http", "https"):
        raise ValueError("Only http:// and https:// URLs are allowed")
    hostname = parts.hostname
    if not hostname:
        raise ValueError("URL must include a hostname")
    try:
        port = parts.port
    except ValueError as exc:
        raise ValueError("URL has an invalid port") from exc
    if port is not None and not (1 <= port <= 65535):
        raise ValueError("URL port out of range")
    return candidate


def _looks_like_bare_host(candidate: str) -> bool:
    """Whether the text before a ``:`` can be a bare host (not a scheme name)."""
    lowered = candidate.lower()
    if lowered in ("localhost",):
        return True
    if re.fullmatch(r"(?:\d{1,3}\.){3}\d{1,3}", candidate):
        return True
    return "." in candidate and ":" not in candidate

WsMessageHandler = Callable[[Handoff, dict[str, Any], ServerConnection], Awaitable[None]]


def _format_host_port(host: str, port: int) -> str:
    h = host.strip().lower()
    if ":" in h and not h.startswith("["):
        return f"[{h}]:{port}"
    return f"{h}:{port}"


def _authority_from_url(url: str) -> tuple[str | None, str | None]:
    """Return ``(scheme, host[:port])`` from an HTTP(S)/WS(S) URL, lowercase."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return None, None
    scheme = (parts.scheme or "").lower()
    hostname = (parts.hostname or "").lower()
    if not hostname:
        return None, None
    host_fmt = f"[{hostname}]" if ":" in hostname else hostname
    try:
        port = parts.port
    except ValueError:
        return None, None
    if port is not None:
        return scheme, f"{host_fmt}:{port}"
    return scheme, host_fmt


def approval_domain(h: Handoff, url: str) -> str:
    """The domain named in a vault approval reason (secretary argv, Telegram).

    Never a host the page built from an earlier filled value.
    """
    domain = _domain_from_url(url)
    return "this site" if h.scrub_field(domain) != domain else domain


def _domain_from_url(url: str) -> str:
    if not url:
        return "(no active page)"
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    if parts.hostname:
        if parts.port:
            return f"{parts.hostname}:{parts.port}"
        return parts.hostname
    return url


def _format_age(seconds: float) -> str:
    s = max(0, int(seconds))
    if s < 60:
        return f"{s}s ago"
    m, rem = divmod(s, 60)
    if m < 60:
        return f"{m}m {rem:02d}s ago"
    h, m = divmod(m, 60)
    return f"{h}h {m:02d}m ago"


def _format_remaining(seconds: float) -> str:
    s = max(0, int(seconds))
    m, rem = divmod(s, 60)
    return f"{m}m {rem:02d}s" if m else f"{rem}s"


class TakeoverServer:
    """HTTP+WebSocket server for the user takeover UI."""

    def __init__(self, *, cfg: Config, daemon: Any) -> None:
        self._cfg = cfg
        self._daemon = daemon
        self._registry: HandoffRegistry = daemon.handoffs
        self._host: str = cfg.takeover_host or DEFAULT_TAKEOVER_HOST
        self._port: int = cfg.resolved_takeover_port()
        self._public_url_override: str | None = cfg.takeover_public_url
        self._server: Any = None
        self._loopback_server: Any = None
        self._allowed_hosts: frozenset[str] = frozenset()
        self._sockets: dict[str, set[ServerConnection]] = {}
        self._ws_handlers: dict[str, WsMessageHandler] = {}
        self._vault = VaultClient(cfg.secretary_bin)
        self._vault_tasks: dict[str, set[asyncio.Task]] = {}
        self._vault_fills: dict[str, asyncio.Task] = {}
        self._vault_items: dict[str, dict[str, list[str]]] = {}

        open_ch = getattr(daemon, "open_session_page_channel", None)
        resolve_tab = getattr(daemon, "resolve_session_front_tab", None)
        list_tabs = self._build_list_tabs_fn(daemon)
        self._live_views: LiveViewManager | None = (
            LiveViewManager(
                open_channel=open_ch,
                resolve_front_tab=resolve_tab,
                list_tabs=list_tabs,
                is_pending=lambda hid: (
                    (h := self._registry.get(hid)) is not None and h.is_pending
                ),
                scrub_json=self._scrub_json,
            )
            if callable(open_ch) and callable(resolve_tab)
            else None
        )

        # Register built-in control actions; every action inherits the central
        # pending gate and type-only logging in `_handle_ws`.
        self.register_ws_handler("handback", self._on_ws_handback)
        self.register_ws_handler("decline", self._on_ws_decline)
        self.register_ws_handler("tap", self._on_ws_tap)
        self.register_ws_handler("bind", self._on_ws_bind)
        self.register_ws_handler("insert", self._on_ws_insert)
        self.register_ws_handler("key", self._on_ws_key)
        self.register_ws_handler("switch", self._on_ws_switch)
        self.register_ws_handler("navigate", self._on_ws_navigate)
        self.register_ws_handler("dialog-answer", self._on_ws_dialog_answer)
        self.register_ws_handler("vault-search", self._on_ws_vault_search)
        self.register_ws_handler("vault-fill", self._on_ws_vault_fill)
        self._registry.set_start_barrier(self._on_handoff_created)
        self._registry.on_state_change(self._on_handoff_state_change)

    async def _on_handoff_created(self, h: Handoff) -> None:
        """Arm the handoff's dialog watchers; keep retrying while it is pending.

        The first attempt is what `handoff.start` waits for (bounded). A
        transient failure (front tab not resolvable yet, upstream reconnecting)
        must not leave the handoff unwatched until the first viewer arrives,
        so later attempts continue in this same retained task.
        """
        if self._live_views is None:
            return
        delay = _ARMING_RETRY_FIRST_S
        attempt = 0
        while h.is_pending:
            attempt += 1
            try:
                await self._live_views.start(h.id, h.session_id)
            except Exception as exc:  # noqa: BLE001 - never leak message payloads
                # Loud for the first attempts only; a long outage retries
                # every few seconds and must not flood the log.
                logger.log(
                    logging.WARNING if attempt <= 3 else logging.DEBUG,
                    "takeover: watcher startup failed (%s), attempt %d",
                    type(exc).__name__, attempt,
                )
            else:
                # `start()` returning is not enough: a concurrently failing
                # first viewer can retire the very instance it armed. Only an
                # instance the manager still holds counts as watching.
                if h.id in self._live_views.watching_handoff_ids():
                    break
            await asyncio.sleep(delay)
            delay = min(delay * 2, _ARMING_RETRY_MAX_S)
        if not h.is_pending:
            await self._live_views.stop(h.id)

    @staticmethod
    def _build_list_tabs_fn(daemon: Any):
        direct = getattr(daemon, "list_session_tabs", None)
        if callable(direct):
            return direct
        ctx_for = getattr(daemon, "context_for_required", None)
        if not callable(ctx_for):
            return None

        async def _list_tabs(session_id: str) -> list[dict[str, Any]]:
            ctx = ctx_for(session_id)
            if not ctx.upstream.is_open:
                await ctx.holder.ensure_open()
            return await ctx.upstream.list_tabs(session_id)

        return _list_tabs

    @property
    def live_views(self) -> LiveViewManager | None:
        return self._live_views

    def register_ws_handler(self, msg_type: str, handler: WsMessageHandler) -> None:
        """Extension point for takeover WebSocket JSON actions."""
        self._ws_handlers[msg_type] = handler

    @property
    def port(self) -> int:
        return self._port

    @property
    def public_base_url(self) -> str:
        if self._public_url_override:
            return self._public_url_override.rstrip("/")
        host = self._host.strip()
        if host in ("", "0.0.0.0", "::", "::0", "*"):
            host = LOOPBACK_HOST
        host_fmt = f"[{host}]" if ":" in host and not host.startswith("[") else host
        return f"http://{host_fmt}:{self._port}"

    @property
    def allowed_hosts(self) -> frozenset[str]:
        return self._allowed_hosts

    def _build_allowed_hosts(self) -> frozenset[str]:
        """Allowed ``Host`` / ``Origin`` authorities (scheme-agnostic).

        Includes loopback names with the bound port, the bound host with the
        bound port, and the authority of ``takeover_public_url``.
        """
        allowed: set[str] = {
            f"127.0.0.1:{self._port}",
            f"localhost:{self._port}",
            f"[::1]:{self._port}",
        }
        if self._port in (80, 443):
            allowed.update({"127.0.0.1", "localhost", "[::1]"})
        host = (self._host or "").strip().lower()
        if host and host not in ("0.0.0.0", "::", "::0", "*"):
            allowed.add(_format_host_port(host, self._port))
            if self._port in (80, 443):
                allowed.add(f"[{host}]" if ":" in host and not host.startswith("[") else host)
        if self._public_url_override:
            scheme, auth = _authority_from_url(self._public_url_override)
            if auth:
                allowed.add(auth)
                # If the configured public URL omits the default port, also allow
                # the explicit default port (and vice versa) so browsers/proxies
                # that normalize `:443` / `:80` match cleanly.
                parts = urlsplit(self._public_url_override)
                hn = (parts.hostname or "").lower()
                hfmt = f"[{hn}]" if ":" in hn else hn
                if parts.port is None:
                    if scheme == "https":
                        allowed.add(f"{hfmt}:443")
                    elif scheme == "http":
                        allowed.add(f"{hfmt}:80")
                elif (scheme == "https" and parts.port == 443) or (
                    scheme == "http" and parts.port == 80
                ):
                    allowed.add(hfmt)
        return frozenset(allowed)

    def _host_allowed(self, host_header: str | None) -> bool:
        if not host_header:
            return False
        norm = host_header.strip().lower()
        return norm in self._allowed_hosts

    def _origin_allowed(self, origin_header: str | None) -> bool:
        """When ``Origin`` is present, its host[:port] must be in allowed_hosts.

        Scheme is intentionally ignored because TLS-terminating proxies
        (e.g. Tailscale Serve) serve https:// to the browser while proxying
        http:// to this listener.
        """
        if not origin_header:
            return True
        scheme, auth = _authority_from_url(origin_header.strip())
        if not auth or scheme not in ("http", "https"):
            return False
        if auth in self._allowed_hosts:
            return True
        # Canonicalize explicit default ports (:80 for http, :443 for https)
        if scheme == "https" and auth.endswith(":443"):
            return auth[:-4] in self._allowed_hosts
        if scheme == "http" and auth.endswith(":80"):
            return auth[:-3] in self._allowed_hosts
        return False

    # ---- lifecycle ---------------------------------------------------------

    async def _serve_on(self, host: str, port: int) -> Any:
        # Keep the websockets server logger >= INFO to prevent frame body dumps.
        if _WS_LOGGER.level == logging.NOTSET or _WS_LOGGER.level < logging.INFO:
            _WS_LOGGER.setLevel(logging.INFO)
        return await serve(
            self._handle_ws,
            host,
            port,
            process_request=self._process_request,
            compression=None,
            ping_interval=20,
            ping_timeout=20,
            max_size=16 * 1024 * 1024,
            logger=_WS_LOGGER,
        )

    async def start(self) -> int:
        self._server = await self._serve_on(self._host, self._port)
        for sock in self._server.sockets:
            sa = sock.getsockname()
            if isinstance(sa, tuple) and len(sa) >= 2:
                self._port = sa[1]
                break
        self._allowed_hosts = self._build_allowed_hosts()
        logger.info("takeover listener listening on http://%s:%d (public=%s)",
                    self._host, self._port, self.public_base_url)
        if needs_loopback_cobind(self._host):
            try:
                self._loopback_server = await self._serve_on(
                    LOOPBACK_HOST, self._port
                )
                logger.info(
                    "takeover listener also listening on http://%s:%d "
                    "(loopback co-bind)", LOOPBACK_HOST, self._port
                )
            except OSError as e:
                self._loopback_server = None
                logger.warning(
                    "takeover listener could not co-bind %s:%d (%s)",
                    LOOPBACK_HOST, self._port, e,
                )
        return self._port

    async def stop(self) -> None:
        for hid in list(self._vault_tasks):
            await self._cancel_vault(hid)
        if self._live_views is not None:
            await self._live_views.stop_all()
        for hid, conns in list(self._sockets.items()):
            for conn in list(conns):
                with contextlib.suppress(Exception):
                    await conn.close(code=1001, reason="daemon shutting down")
            conns.clear()
        self._sockets.clear()
        for srv in (self._server, self._loopback_server):
            if srv is None:
                continue
            srv.close()
            with contextlib.suppress(Exception):
                await srv.wait_closed()
        self._server = None
        self._loopback_server = None

    # ---- HTTP routing ------------------------------------------------------

    async def _process_request(self, conn: ServerConnection, request) -> Any:
        try:
            host_hdr = request.headers.get("Host") or request.headers.get("host")
        except (AttributeError, KeyError):
            host_hdr = None
        if not self._host_allowed(host_hdr):
            logger.warning("takeover: refusing request with disallowed Host %r", host_hdr)
            return conn.respond(
                http.HTTPStatus.FORBIDDEN,
                "disallowed Host header (anti-DNS-rebinding)\n",
            )

        raw_path = request.path or "/"
        path = raw_path.split("?", 1)[0]

        if path == "/":
            return self._respond_html(conn, http.HTTPStatus.OK, self._render_index())

        if path == "/settings":
            back_href = _safe_back_href(raw_path)
            return self._respond_html(
                conn,
                http.HTTPStatus.OK,
                self._render_settings_page(back_href=back_href),
            )

        if path == "/settings/ws":
            try:
                origin_hdr = (
                    request.headers.get("Origin")
                    or request.headers.get("origin")
                )
            except (AttributeError, KeyError):
                origin_hdr = None
            if not self._origin_allowed(origin_hdr):
                logger.warning(
                    "takeover: refusing settings ws upgrade with disallowed Origin %r",
                    origin_hdr,
                )
                return conn.respond(
                    http.HTTPStatus.FORBIDDEN,
                    "disallowed Origin header (anti-CSRF)\n",
                )
            return None  # allow upgrade -> _handle_ws -> _handle_settings_ws

        if path == "/api/handoffs":
            base = self.public_base_url
            active_ids = (
                self._live_views.active_handoff_ids()
                if self._live_views is not None
                else []
            )
            payload = {
                "handoffs": [
                    h.scrub_payload(h.to_dict(base_url=base))
                    for h in self._registry.list_pending()
                ],
                "active_screencasts": len(active_ids),
                "active_screencast_ids": active_ids,
                "watching_handoff_ids": (
                    self._live_views.watching_handoff_ids() if self._live_views is not None else []
                ),
            }
            return self._respond_json(conn, http.HTTPStatus.OK, payload)

        if path.startswith("/static/"):
            name = path[len("/static/"):]
            ctype = _STATIC_ASSETS.get(name)
            if ctype is None:
                return conn.respond(http.HTTPStatus.NOT_FOUND, "not found\n")
            asset_path = _STATIC_DIR / name
            try:
                body = asset_path.read_text(encoding="utf-8")
            except OSError:
                return conn.respond(http.HTTPStatus.NOT_FOUND, "not found\n")
            resp = conn.respond(http.HTTPStatus.OK, body)
            resp.headers.pop("Content-Type", None)  # drop respond()'s text/plain: []= appends
            resp.headers["Content-Type"] = ctype
            resp.headers["Cache-Control"] = "no-store"
            return resp

        if path.startswith("/h/"):
            rest = path[len("/h/"):]
            if rest.endswith("/ws"):
                hid = rest[:-3].strip("/")
                if not hid or "/" in hid:
                    return conn.respond(http.HTTPStatus.NOT_FOUND, "not found\n")
                try:
                    origin_hdr = (
                        request.headers.get("Origin")
                        or request.headers.get("origin")
                    )
                except (AttributeError, KeyError):
                    origin_hdr = None
                if not self._origin_allowed(origin_hdr):
                    logger.warning(
                        "takeover: refusing ws upgrade with disallowed Origin %r",
                        origin_hdr,
                    )
                    return conn.respond(
                        http.HTTPStatus.FORBIDDEN,
                        "disallowed Origin header (anti-CSRF)\n",
                    )
                return None  # allow upgrade -> _handle_ws

            hid = rest.strip("/")
            if not hid or "/" in hid:
                return conn.respond(http.HTTPStatus.NOT_FOUND, "not found\n")
            return await self._serve_handoff_page(conn, hid)

        return conn.respond(http.HTTPStatus.NOT_FOUND, "not found\n")

    def _respond_html(self, conn: ServerConnection, status: http.HTTPStatus, body: str):
        resp = conn.respond(status, body)
        resp.headers.pop("Content-Type", None)  # drop respond()'s text/plain: []= appends
        resp.headers["Content-Type"] = "text/html; charset=utf-8"
        resp.headers["Cache-Control"] = "no-store"
        return resp

    def _respond_json(self, conn: ServerConnection, status: http.HTTPStatus, payload: Any):
        resp = conn.respond(status, json.dumps(payload))
        resp.headers.pop("Content-Type", None)  # drop respond()'s text/plain: []= appends
        resp.headers["Content-Type"] = "application/json; charset=utf-8"
        resp.headers["Cache-Control"] = "no-store"
        return resp

    async def _current_tab_info(self, session_id: str) -> dict[str, str]:
        reader = getattr(self._daemon, "read_session_front_tab", None)
        if not callable(reader):
            return {"url": "", "title": ""}
        try:
            info = await asyncio.wait_for(reader(session_id), timeout=2.0)
            if isinstance(info, dict):
                return {
                    "url": str(info.get("url") or ""),
                    "title": str(info.get("title") or ""),
                }
        except Exception:  # noqa: BLE001 - never block page render
            pass
        return {"url": "", "title": ""}

    async def _serve_handoff_page(self, conn: ServerConnection, hid: str):
        h = self._registry.get(hid)
        if h is None:
            body = self._render_unknown_page(hid)
            return self._respond_html(conn, http.HTTPStatus.NOT_FOUND, body)
        if not h.is_pending:
            body = self._render_ended_page(h)
            return self._respond_html(conn, http.HTTPStatus.OK, body)
        tab = await self._current_tab_info(h.session_id)
        tab_url = h.scrub_field(tab.get("url", ""))
        domain = h.scrub_field(_domain_from_url(tab_url))
        body = self._render_pending_page(h, domain=domain, url=tab_url)
        return self._respond_html(conn, http.HTTPStatus.OK, body)

    def _render_index(self) -> str:
        pending = self._registry.list_pending()
        items_html: list[str] = []
        for h in pending:
            href = f"/h/{html.escape(h.id, quote=True)}"
            reason = html.escape(h.scrub_field(h.reason))
            sname = html.escape(h.scrub_field(h.session_name))
            age = html.escape(_format_age(h.age_s()))
            left = html.escape(_format_remaining(h.remaining_s()))
            items_html.append(
                f'<li class="handoff-item"><a href="{href}"><div class="card">'
                f'<div class="reason">{reason}</div>'
                f'<div class="meta"><span>Session: {sname}</span>'
                f'<span>{age}</span><span>{left} left</span></div>'
                f'</div></a></li>'
            )
        if items_html:
            content = '<ul class="handoff-list">' + "".join(items_html) + "</ul>"
        else:
            content = '<div class="card empty">No pending handoffs.</div>'
        return (
            "<!doctype html>\n"
            '<html lang="en"><head><meta charset="utf-8">\n'
            '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
            '<meta http-equiv="refresh" content="3">\n'
            "<title>Browserwright Handoffs</title>\n"
            '<link rel="stylesheet" href="/static/takeover.css">\n'
            "</head><body><div class=\"container\">\n"
            "<header><h1>Pending Handoffs</h1>"
            '<div class="header-right">'
            f'<span class="badge">{len(pending)}</span>'
            '<a class="settings-link" href="/settings" aria-label="Settings" title="Settings">Settings</a>'
            "</div></header>\n"
            f"{content}\n"
            "</div></body></html>\n"
        )

    def _render_settings_page(self, *, back_href: str = "/") -> str:
        status = bark_endpoint_status()
        back_q = html.escape(back_href, quote=True)
        back_label = "&larr; Back to handoff" if back_href.startswith("/h/") else "&larr; All handoffs"
        configured = bool(status["configured"])
        badge_cls = "badge ok" if configured else "badge pending"
        badge_text = "configured" if configured else "not configured"
        masked = html.escape(status["masked"] or "")
        file_path = html.escape(status["file_path"])
        env_hidden = "" if status["source"] == "env" else " hidden"
        masked_hidden = "" if masked else " hidden"
        return (
            "<!doctype html>\n"
            '<html lang="en"><head><meta charset="utf-8">\n'
            '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
            "<title>Browserwright Settings</title>\n"
            '<link rel="stylesheet" href="/static/takeover.css">\n'
            "</head><body><div class=\"container\" id=\"settings-app\">\n"
            f'<header><a class="back-link" href="{back_q}">{back_label}</a>'
            '<div class="header-right">'
            '<span class="badge">settings</span>'
            '</div></header>\n'
            '<div class="card">\n'
            '<div class="settings-section-head">\n'
            '<h1>Bark Notifications</h1>\n'
            f'<span id="bark-status-badge" class="{badge_cls}">{badge_text}</span>\n'
            '</div>\n'
            '<p class="settings-desc">'
            'Send a push notification to your phone whenever a new handoff starts. '
            f'Saved to <code>{file_path}</code> (mode 0600).'
            '</p>\n'
            f'<div id="bark-current" class="settings-current"{masked_hidden}>'
            'Active endpoint: <code id="bark-masked">'
            f'{masked}</code>'
            '</div>\n'
            f'<div id="bark-env-note" class="settings-env-note"{env_hidden}>'
            '<code>BARK_ENDPOINT</code> is set in the daemon environment and currently '
            'takes precedence over the saved file.'
            '</div>\n'
            '<form id="bark-form" class="settings-form" novalidate>\n'
            '<label for="bark-endpoint-input" class="settings-label">Bark push URL</label>\n'
            '<input id="bark-endpoint-input" class="address-input" type="url" '
            'inputmode="url" autocomplete="off" autocorrect="off" autocapitalize="off" '
            'spellcheck="false" placeholder="https://api.day.app/YOUR_DEVICE_KEY">\n'
            '<div class="settings-actions">\n'
            '<button type="submit" id="bark-save-btn" class="btn-primary">Save</button>\n'
            '<button type="button" id="bark-test-btn" class="btn-secondary">Send test push</button>\n'
            '<button type="button" id="bark-clear-btn" class="btn-secondary">Clear</button>\n'
            '</div>\n'
            '</form>\n'
            '<div id="settings-status" class="status-note" role="status"></div>\n'
            "</div></div>\n"
            '<script src="/static/settings.js" defer></script>\n'
            "</body></html>\n"
        )

    def _render_pending_page(self, h: Handoff, *, domain: str, url: str = "") -> str:
        hid_q = html.escape(h.id, quote=True)
        reason = html.escape(h.scrub_field(h.reason))
        sname = html.escape(h.scrub_field(h.session_name))
        dom = html.escape(h.scrub_field(domain))
        full_url = html.escape(h.scrub_field(url))
        full_url_q = html.escape(h.scrub_field(url), quote=True)
        left = html.escape(_format_remaining(h.remaining_s()))
        return (
            "<!doctype html>\n"
            '<html lang="en"><head><meta charset="utf-8">\n'
            '<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no">\n'
            f"<title>Handoff — {dom}</title>\n"
            '<link rel="stylesheet" href="/static/takeover.css">\n'
            "</head><body><div class=\"container handoff-container\" id=\"handoff-app\" "
            f'data-handoff-id="{hid_q}" data-state="pending" '
            f'data-expires-at="{h.expires_at:.3f}">\n'
            '<header><a class="back-link" href="/">&larr; All handoffs</a>'
            '<div class="header-right">'
            f'<span id="time-left" class="time-pill">{left} left</span>'
            '<span id="state-badge" class="badge pending">pending</span>'
            f'<a class="settings-link" href="/settings?from=/h/{hid_q}" aria-label="Settings" title="Settings">Settings</a>'
            '</div></header>\n'
            '<div class="card">\n'
            '<div class="domain-bar">\n'
            f'<div id="current-domain" class="domain-banner">{dom}</div>\n'
            f'<div id="current-url" class="full-url">{full_url}</div>\n'
            '</div>\n'
            f'<p class="reason">{reason}</p>\n'
            f'<div class="meta"><span>Session: {sname}</span></div>\n'
            '<form id="address-form" class="address-bar" novalidate>\n'
            f'<input id="address-input" class="address-input" type="text" inputmode="url" '
            'autocomplete="off" autocorrect="off" autocapitalize="off" spellcheck="false" '
            f'placeholder="Enter URL or domain" value="{full_url_q}">\n'
            '<button type="submit" id="address-go" class="btn-go">Go</button>\n'
            '</form>\n'
            '<div id="tab-bar" class="tab-bar" role="tablist" aria-label="Session tabs" hidden></div>\n'
            '<div id="passkey-banner" class="passkey-banner" role="status" hidden>\n'
            '<span class="passkey-banner-text">'
            'Passkey prompts are not visible in remote view (automatic fallback is active). '
            'If this page stays on passkey verification, click <strong>Try another way</strong> '
            'to sign in with a password or 2FA.'
            '</span>\n'
            '<button type="button" id="passkey-banner-dismiss" class="passkey-banner-dismiss" aria-label="Dismiss">&times;</button>\n'
            '</div>\n'
            '<div id="live-stage" class="live-stage">\n'
            '<div id="live-viewport" class="live-viewport">\n'
            '<img id="live-frame" class="live-frame" draggable="false" alt="Live browser view" hidden>\n'
            '</div>\n'
            '<div class="stage-controls">\n'
            '<button type="button" id="zoom-reset" class="zoom-reset" hidden>1&times; Reset</button>\n'
            '<button type="button" id="fullscreen-btn" class="stage-tool-btn" aria-label="Toggle fullscreen" aria-pressed="false" title="Toggle fullscreen">Fullscreen</button>\n'
            '</div>\n'
            '<button type="button" id="keyboard-btn" class="keyboard-btn" aria-label="Show keyboard">Keyboard</button>\n'
            '<div id="no-frames-hint" class="no-frames-hint" hidden>'
            'No picture from the browser. If this is your own Chrome, unlock the Mac / bring Chrome to the front.'
            '</div>\n'
            '<div id="stage-loading" class="stage-loading">Connecting to browser&hellip;</div>\n'
            '</div>\n'
            '<div id="proxy-focus-ring" class="proxy-focus-ring" aria-hidden="true" hidden></div>\n'
            '<input id="proxy-input" class="proxy-input" type="text" autocomplete="off" '
            'autocorrect="off" autocapitalize="off" spellcheck="false" '
            'aria-hidden="true" tabindex="-1">\n'
            '<div class="handoff-footer-actions">\n'
            '<div id="action-buttons" class="actions">'
            '<button type="button" data-action="handback">Hand back</button>'
            '<button type="button" data-action="decline">Decline</button>'
            "</div>\n"
            '<button type="button" id="vault-btn" class="btn-secondary">Vault</button>\n'
            '</div>\n'
            '<div id="status-note" class="status-note"></div>\n'
            "</div></div>\n"
            '<div id="js-dialog-backdrop" class="dialog-backdrop" hidden>\n'
            '<div id="js-dialog" class="dialog-modal" role="dialog" aria-modal="true" aria-labelledby="js-dialog-title">\n'
            '<div class="dialog-header">'
            '<span id="js-dialog-type" class="badge pending">alert</span>'
            '<span id="js-dialog-domain" class="dialog-domain"></span>'
            '</div>\n'
            '<h2 id="js-dialog-title" class="dialog-title">Page message</h2>\n'
            '<p id="js-dialog-message" class="dialog-message"></p>\n'
            '<input id="js-dialog-input" class="dialog-input" type="text" hidden>\n'
            '<div class="dialog-actions">\n'
            '<button type="button" id="js-dialog-cancel" class="btn-secondary" hidden>Cancel</button>\n'
            '<button type="button" id="js-dialog-ok" class="btn-primary">OK</button>\n'
            '</div>\n'
            '</div></div>\n'
            '<div id="vault-backdrop" class="dialog-backdrop" hidden>\n'
            '<section id="vault-panel" class="dialog-modal vault-panel" role="dialog" '
            'aria-modal="true" aria-labelledby="vault-title">\n'
            '<div class="vault-header"><h2 id="vault-title">Vault</h2>'
            '<button type="button" id="vault-close" class="btn-secondary">Close</button></div>\n'
            '<div id="vault-domain" class="domain-banner"></div>\n'
            '<p class="vault-note">Approvals aren\'t tied to this site: an approved item can be '
            'filled on any site during its approval window.</p>\n'
            '<form id="vault-form" class="address-bar">'
            '<input id="vault-query" class="address-input" type="search" autocomplete="off" '
            'aria-label="Search vault" placeholder="Search names and descriptions">'
            '<button id="vault-search" type="submit" class="btn-go">Search</button></form>\n'
            '<div id="vault-status" class="status-note" role="status" data-state=""></div>\n'
            '<button id="vault-retry" type="button" class="btn-primary" hidden>Retry</button>\n'
            '<button id="vault-confirm" type="button" class="btn-primary" hidden>Fill anyway</button>\n'
            '<div id="vault-results"></div>\n'
            '</section></div>\n'
            '<script src="/static/takeover_geom.js" defer></script>\n'
            '<script src="/static/takeover.js" defer></script>\n'
            "</body></html>\n"
        )

    def _render_ended_page(self, h: Handoff) -> str:
        reason = html.escape(h.scrub_field(h.reason))
        sname = html.escape(h.scrub_field(h.session_name))
        state = html.escape(h.state)
        final_html = ""
        if h.final:
            f_url = html.escape(h.scrub_field(h.final.get("url") or ""))
            f_title = html.escape(h.scrub_field(h.final.get("title") or ""))
            if f_url or f_title:
                final_html = (
                    f'<div class="status-note">Final page: {f_title} '
                    f'({f_url})</div>'
                )
        return (
            "<!doctype html>\n"
            '<html lang="en"><head><meta charset="utf-8">\n'
            '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
            "<title>Handoff Ended</title>\n"
            '<link rel="stylesheet" href="/static/takeover.css">\n'
            "</head><body><div class=\"container\">\n"
            '<header><a class="back-link" href="/">&larr; All handoffs</a>'
            '<div class="header-right">'
            f'<span class="badge ended">{state}</span>'
            '<a class="settings-link" href="/settings" aria-label="Settings" title="Settings">Settings</a>'
            '</div></header>\n'
            '<div class="card">\n'
            f'<p class="reason">This handoff has ended ({state}).</p>\n'
            f'<div class="meta"><span>Session: {sname}</span>'
            f'<span>Reason: {reason}</span></div>\n'
            f"{final_html}\n"
            "</div></div></body></html>\n"
        )

    def _render_unknown_page(self, hid: str) -> str:
        return (
            "<!doctype html>\n"
            '<html lang="en"><head><meta charset="utf-8">\n'
            '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
            "<title>Handoff Not Found</title>\n"
            '<link rel="stylesheet" href="/static/takeover.css">\n'
            "</head><body><div class=\"container\">\n"
            '<header><a class="back-link" href="/">&larr; All handoffs</a>'
            '<div class="header-right">'
            '<span class="badge ended">not found</span>'
            '<a class="settings-link" href="/settings" aria-label="Settings" title="Settings">Settings</a>'
            '</div></header>\n'
            '<div class="card">\n'
            "<p class=\"reason\">This handoff has ended or does not exist.</p>\n"
            "</div></div></body></html>\n"
        )

    # ---- WebSocket control channel -----------------------------------------

    def _scrub_json(self, handoff_id: str, raw: str) -> str:
        """Scrub one live-view text message on its way to a viewer."""
        h = self._registry.get(handoff_id)
        # Includes values inherited from earlier handoffs of the session.
        if h is None or not h.has_sensitive():
            return raw
        try:
            payload = json.loads(raw)
        except ValueError:
            return raw
        return self._scrub_dumps(h, payload)

    def _scrub_dumps(self, h: Handoff | None, payload: Any) -> str:
        """Serialize one outgoing takeover payload, scrubbed from the record."""
        return json.dumps(payload if h is None else h.scrub_payload(payload))

    def _state_message(self, h: Handoff, *, tab: dict[str, str] | None = None) -> dict[str, Any]:
        url = (tab or {}).get("url") or ((h.final or {}).get("url") if h.final else "") or ""
        title = (tab or {}).get("title") or ((h.final or {}).get("title") if h.final else "") or ""
        return {
            "type": "state",
            "id": h.id,
            "state": h.state,
            "reason": h.reason,
            "session_name": h.session_name,
            "domain": _domain_from_url(url),
            "url": url,
            "title": title,
            "expires_at": h.expires_at,
            "remaining_s": round(h.remaining_s(), 2),
            "final": h.final,
        }

    async def _handle_settings_ws(self, conn: ServerConnection) -> None:
        """WebSocket control channel for ``/settings`` (Bark push config).

        Logs message types only — never logs endpoint URLs or request bodies.
        """
        try:
            await conn.send(json.dumps({
                "type": "settings",
                "bark": bark_endpoint_status(),
            }))
        except websockets.exceptions.ConnectionClosed:
            return

        try:
            async for raw in conn:
                if isinstance(raw, bytes):
                    await conn.send(json.dumps({
                        "type": "error",
                        "code": "unsupported_binary",
                        "message": "binary frames are not supported",
                    }))
                    continue
                try:
                    msg = json.loads(raw)
                except ValueError:
                    await conn.send(json.dumps({
                        "type": "error",
                        "code": "invalid_json",
                        "message": "expected JSON object",
                    }))
                    continue
                if not isinstance(msg, dict) or not isinstance(msg.get("type"), str):
                    await conn.send(json.dumps({
                        "type": "error",
                        "code": "invalid_message",
                        "message": "message must be a JSON object with string type",
                    }))
                    continue

                msg_type = msg["type"]
                # Log type only; never log body (may carry Bark device key).
                logger.debug("takeover settings ws: recv type=%s", msg_type)

                if msg_type == "get_settings":
                    await conn.send(json.dumps({
                        "type": "settings",
                        "bark": bark_endpoint_status(),
                    }))
                elif msg_type == "set_bark_endpoint":
                    raw_endpoint = msg.get("endpoint")
                    if not isinstance(raw_endpoint, str):
                        await conn.send(json.dumps({
                            "type": "error",
                            "code": "invalid_endpoint",
                            "message": "Bark endpoint must be a string",
                        }))
                        continue
                    try:
                        status = save_bark_endpoint(raw_endpoint)
                    except ValueError as exc:
                        await conn.send(json.dumps({
                            "type": "error",
                            "code": "invalid_endpoint",
                            "message": str(exc),
                        }))
                        continue
                    except OSError:
                        logger.warning("takeover settings: failed to persist Bark endpoint")
                        await conn.send(json.dumps({
                            "type": "error",
                            "code": "save_failed",
                            "message": "Failed to save Bark endpoint file.",
                        }))
                        continue
                    cleared = not raw_endpoint.strip()
                    await conn.send(json.dumps({
                        "type": "settings",
                        "bark": status,
                    }))
                    await conn.send(json.dumps({
                        "type": "settings_saved",
                        "message": (
                            "Bark endpoint cleared."
                            if cleared
                            else "Bark endpoint saved."
                        ),
                    }))
                elif msg_type == "test_bark":
                    notifier = getattr(self._daemon, "notifier", None)
                    if notifier is None or not hasattr(notifier, "send_test_push"):
                        notifier = BarkNotifier()
                    ok, message = await notifier.send_test_push()
                    await conn.send(json.dumps({
                        "type": "test_bark_result",
                        "ok": ok,
                        "message": message,
                    }))
                else:
                    await conn.send(json.dumps({
                        "type": "error",
                        "code": "unknown_type",
                        "message": f"unknown message type: {msg_type}",
                    }))
        except websockets.exceptions.ConnectionClosed:
            pass

    async def _handle_ws(self, conn: ServerConnection) -> None:
        path = (conn.request.path or "/").split("?", 1)[0]
        if path == "/settings/ws":
            await self._handle_settings_ws(conn)
            return
        # /h/<id>/ws
        hid = path[len("/h/"):-len("/ws")].strip("/")
        h = self._registry.get(hid)
        if h is None:
            with contextlib.suppress(Exception):
                await conn.send(self._scrub_dumps(h, {
                    "type": "error",
                    "code": "unknown_handoff",
                    "message": "unknown handoff",
                }))
                await conn.close(code=4004, reason="unknown handoff")
            return

        tab = await self._current_tab_info(h.session_id) if h.is_pending else None
        try:
            await conn.send(self._scrub_dumps(h, self._state_message(h, tab=tab)))
        except websockets.exceptions.ConnectionClosed:
            return

        if not h.is_pending:
            with contextlib.suppress(Exception):
                await conn.close(code=1000, reason=f"handoff {h.state}")
            return

        conns = self._sockets.setdefault(hid, set())
        conns.add(conn)
        viewer: LiveViewViewer | None = None
        live_task: asyncio.Task[LiveViewViewer] | None = None
        if self._live_views is not None:
            async def _attach_live_view() -> LiveViewViewer:
                return await self._live_views.add_viewer(hid, h.session_id, conn)

            live_task = asyncio.create_task(_attach_live_view())
            # Allow the screencast attach task to run concurrently with
            # incoming ws messages (e.g. an immediate handback/decline) while
            # logging any startup failure cleanly without dropping control ws.
            def _on_live_done(t: asyncio.Task[LiveViewViewer]) -> None:
                if t.cancelled():
                    return
                exc = t.exception()
                if exc is not None:
                    logger.warning(
                        "takeover ws(%s): live view failed to start: %r", hid, exc,
                    )

            live_task.add_done_callback(_on_live_done)
        try:
            async for raw in conn:
                if isinstance(raw, bytes):
                    # Binary frames are server->client live screencast frames;
                    # never log raw payload bytes.
                    logger.debug("takeover ws(%s): ignoring unexpected client binary frame", hid)
                    await conn.send(self._scrub_dumps(h, {
                        "type": "error",
                        "code": "unsupported_binary",
                        "message": "binary frames are reserved",
                    }))
                    continue
                try:
                    msg = json.loads(raw)
                except ValueError:
                    await conn.send(self._scrub_dumps(h, {
                        "type": "error",
                        "code": "invalid_json",
                        "message": "expected JSON object",
                    }))
                    continue
                if not isinstance(msg, dict) or not isinstance(msg.get("type"), str):
                    await conn.send(self._scrub_dumps(h, {
                        "type": "error",
                        "code": "invalid_message",
                        "message": "message must be a JSON object with string type",
                    }))
                    continue

                msg_type = msg["type"]
                # Log message TYPE only, never message body (secrets/typed text).
                logger.debug("takeover ws(%s): recv type=%s", hid, msg_type)

                # Central pending gate: every client action is rejected unless
                # this handoff is still pending. All future slices (taps, keys,
                # vault) inherit this single check.
                if not h.is_pending:
                    await conn.send(self._scrub_dumps(h, {
                        "type": "error",
                        "code": "handoff_ended",
                        "state": h.state,
                        "message": f"handoff already {h.state}",
                    }))
                    await conn.close(code=1000, reason=f"handoff {h.state}")
                    break

                handler = self._ws_handlers.get(msg_type)
                if handler is None:
                    await conn.send(self._scrub_dumps(h, {
                        "type": "error",
                        "code": "unknown_type",
                        "message": f"unknown message type: {msg_type}",
                    }))
                    continue

                await handler(h, msg, conn)
        except websockets.exceptions.ConnectionClosed:
            pass
        finally:
            if live_task is not None:
                if not live_task.done():
                    live_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    viewer = await live_task
            if viewer is not None and self._live_views is not None:
                with contextlib.suppress(Exception):
                    await self._live_views.remove_viewer(hid, viewer)
            conns.discard(conn)
            if not conns:
                self._sockets.pop(hid, None)

    async def _on_ws_handback(
        self, h: Handoff, _msg: dict[str, Any], conn: ServerConnection
    ) -> None:
        await self._finish_from_page(h, conn, decline=False)

    async def _on_ws_decline(
        self, h: Handoff, _msg: dict[str, Any], conn: ServerConnection
    ) -> None:
        await self._finish_from_page(h, conn, decline=True)

    async def _finish_from_page(
        self, h: Handoff, conn: ServerConnection, *, decline: bool,
    ) -> None:
        lv = self._live_views.get(h.id) if self._live_views is not None else None

        async def finish() -> None:
            if decline:
                self._registry.decline(h.id)
            else:
                # Snapshot the shown tab AFTER draining, not the ledger's old
                # anchor; this preserves popup hand-back semantics (F5).
                final = None
                if lv is not None and lv.target_id:
                    final = {
                        "url": h.scrub_field(lv.tab_url),
                        "title": h.scrub_field(lv.tab_title),
                    }
                await self._registry.hand_back(h.id, final=final)

        if lv is None:
            await finish()
            return
        async with lv.finishing_inputs() as drained:
            if not drained:
                await self._input_busy(h, conn)
                return
            if not decline and not lv.confirm_undelivered_handback():
                await conn.send(self._scrub_dumps(h, {
                    "type": "error", "code": "undelivered_input",
                    "message": "Some input didn't reach the page — check it, then hand back again",
                }))
                return
            # Keep admission frozen through the registry's final URL/title read.
            await finish()

    async def _input_busy(self, h: Handoff, conn: ServerConnection) -> None:
        await conn.send(self._scrub_dumps(h, {
            "type": "error", "code": "input_busy",
            "message": "Still sending input; try again",
        }))

    async def _bound_input_view(
        self, h: Handoff, msg: dict[str, Any], conn: ServerConnection, *,
        require_binding: bool = False, record_rejection: bool = True,
    ) -> HandoffLiveView | None:
        lv = self._live_views.get(h.id) if self._live_views is not None else None
        if lv is None:
            await conn.send(self._scrub_dumps(h, {
                "type": "error", "code": "live_view_unavailable",
                "message": "live view is not active",
            }))
            return None
        target_id, focus_gen = msg.get("targetId"), msg.get("focusGen")
        if (
            not lv.matches_input_focus(target_id, focus_gen)
            or (require_binding and not lv.matches_binding(conn, msg.get("bindingId"), target_id, focus_gen))
        ):
            if require_binding and record_rejection:
                lv.record_rejected_input(conn, msg.get("bindingId"))
            await conn.send(self._scrub_dumps(h, stale_input_payload(
                target_id, focus_gen, msg.get("bindingId"), msg.get("requestId"),
            )))
            return None
        return lv

    async def _on_ws_bind(
        self, h: Handoff, msg: dict[str, Any], conn: ServerConnection,
    ) -> None:
        lv = await self._bound_input_view(h, msg, conn)
        if lv is None:
            return
        if lv.keyboard_needs_a_tap:
            # The last focus tap failed: "type into whatever is focused" would
            # mean the previously focused field. Ask for a tap instead.
            await conn.send(self._scrub_dumps(h, {
                "type": "error", "code": "focus_failed", "requestId": msg.get("requestId"),
                "message": "Couldn't focus that field; tap it again",
            }))
            return
        if not lv.request_binding(conn, msg["targetId"], msg["focusGen"], msg.get("requestId")):
            await self._input_busy(h, conn)

    async def _on_ws_tap(
        self, h: Handoff, msg: dict[str, Any], conn: ServerConnection
    ) -> None:
        x = msg.get("x")
        y = msg.get("y")
        target_id = msg.get("targetId")
        if (
            isinstance(x, bool)
            or isinstance(y, bool)
            or not isinstance(x, (int, float))
            or not isinstance(y, (int, float))
            or not math.isfinite(x)
            or not math.isfinite(y)
            or not isinstance(target_id, str)
            or not target_id
        ):
            await conn.send(self._scrub_dumps(h, {
                "type": "error",
                "code": "invalid_tap",
                "message": "tap requires finite x, y, and non-empty targetId",
            }))
            return
        lv = await self._bound_input_view(h, msg, conn)
        if lv is None:
            return
        # `editable` = the phone hit-tested an editable rect: the daemon then
        # proves the click really focused it before any text is accepted.
        if not lv.dispatch_tap(float(x), float(y), target_id, msg["focusGen"],
                               owner=conn, request_id=msg.get("requestId"),
                               verify_focus=msg.get("editable") is True):
            await self._input_busy(h, conn)

    async def _on_ws_insert(
        self, h: Handoff, msg: dict[str, Any], conn: ServerConnection
    ) -> None:
        """Committed phone text -> ``Input.insertText`` on the shown tab.

        The text never enters a log line: this handler logs nothing, and the
        live-view/relay layers log message types and counts only.
        """
        text = msg.get("text")
        if not isinstance(text, str) or not text:
            await conn.send(self._scrub_dumps(h, {
                "type": "error",
                "code": "invalid_insert",
                "message": "insert requires non-empty text",
            }))
            return
        lv = await self._bound_input_view(h, msg, conn, require_binding=True)
        if lv is None:
            return
        if not lv.enqueue_insert(text, target_id=msg["targetId"], focus_gen=msg["focusGen"],
                                 binding_id=msg["bindingId"], owner=conn):
            await self._input_busy(h, conn)

    def _start_vault_task(self, h: Handoff, coro, *, fill: bool = False) -> None:
        task = asyncio.create_task(coro)
        tasks = self._vault_tasks.setdefault(h.id, set())
        tasks.add(task)
        if fill:
            self._vault_fills[h.id] = task

        def done(t: asyncio.Task) -> None:
            tasks.discard(t)
            if not tasks:
                self._vault_tasks.pop(h.id, None)
            if self._vault_fills.get(h.id) is t:
                self._vault_fills.pop(h.id, None)
            if not t.cancelled():
                t.exception()  # retrieve; never log exception contents

        task.add_done_callback(done)

    async def _cancel_vault(self, hid: str) -> None:
        tasks = list(self._vault_tasks.pop(hid, ()))
        self._vault_fills.pop(hid, None)
        self._vault_items.pop(hid, None)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _vault_status(self, h: Handoff, conn: ServerConnection, state: str, message: str) -> None:
        if h.is_pending:
            with contextlib.suppress(websockets.exceptions.ConnectionClosed):
                await conn.send(self._scrub_dumps(h, {"type": "vault-status", "state": state, "message": message}))

    async def _on_ws_vault_search(self, h: Handoff, msg: dict[str, Any], conn: ServerConnection) -> None:
        query = msg.get("query", "")
        if not isinstance(query, str):
            await self._vault_status(h, conn, "error", "Search requires text")
            return
        lv = self._live_views.get(h.id) if self._live_views is not None else None
        domain = _domain_from_url(lv.tab_url) if lv is not None else ""
        if msg.get("prefill") is True:
            query = domain_keywords(lv.tab_url) if lv is not None else ""

        async def search() -> None:
            try:
                items = await self._vault.search(query)
                if h.is_pending:
                    self._vault_items.setdefault(h.id, {}).update({i["name"]: i["fields"] for i in items})
                    await conn.send(self._scrub_dumps(h, {"type": "vault-results", "items": items,
                                               "domain": domain, "query": query}))
            except VaultError as error:
                await self._vault_status(h, conn, "error", str(error))
            except Exception:  # noqa: BLE001 - stdout/errors may contain values
                await self._vault_status(h, conn, "error", "Vault search failed")

        self._start_vault_task(h, search())

    async def _on_ws_vault_fill(self, h: Handoff, msg: dict[str, Any], conn: ServerConnection) -> None:
        # Reject stale/non-owned bindings before creating ANY approval card.
        # Nothing was accepted, so this must not raise #155's lost-input warning.
        lv = await self._bound_input_view(
            h, msg, conn, require_binding=True, record_rejection=False,
        )
        if lv is None:
            await self._vault_status(h, conn, "error", "Focus moved; tap the field again")
            return
        if self._vault.binary is None:
            await self._vault_status(h, conn, "error", MISSING_MESSAGE)
            return
        if h.id in self._vault_fills:
            await self._vault_status(h, conn, "error", "A vault fill is already waiting")
            return
        item, field = msg.get("item"), msg.get("field")
        if (not isinstance(item, str) or not isinstance(field, str)
                or field not in self._vault_items.get(h.id, {}).get(item, [])):
            await self._vault_status(h, conn, "error", "Choose a field from the vault results")
            return
        binding_id, target_id, focus_gen = msg["bindingId"], msg["targetId"], msg["focusGen"]
        # No approval card while the focus tap is still queued/running, and no
        # card for a tap that failed to focus the field.
        if not await lv.wait_vault_binding(conn, binding_id, target_id, focus_gen):
            await self._vault_status(h, conn, "error", "Focus moved; tap the field again")
            return
        if field == PASSWORD_FIELD and msg.get("confirmPlaintext") is not True:
            # Type only, never the value: only a password input gets a
            # direct fill; anything else needs the explicit plaintext warning.
            focused_type = await lv.focused_field_type(target_id, focus_gen)
            if focused_type != PASSWORD_FIELD:
                await self._vault_status(h, conn, "confirm", PLAINTEXT_CONFIRM_MESSAGE)
                return
        domain = approval_domain(h, lv.tab_url)

        def still_bound() -> bool:
            return h.is_pending and lv.matches_binding(conn, binding_id, target_id, focus_gen)

        async def fill() -> None:
            value = bytearray()
            text = ""
            try:
                if not still_bound():
                    await self._vault_status(h, conn, "error", "Focus moved; tap the field again")
                    return
                await self._vault_status(h, conn, "waiting", "Waiting for your approval in Telegram…")
                code, value = await self._vault.fill(item, field, domain)
                if not still_bound():
                    await self._vault_status(h, conn, "error", "Focus moved while waiting; tap the field and fill again")
                    return
                if code:
                    status = exit_status(code, field)
                    await self._vault_status(h, conn, status["state"], status["message"])
                    return
                if not value:
                    await self._vault_status(h, conn, "error", "secretary returned no value")
                    return
                text = value.decode("utf-8")
                value[:] = b"\0" * len(value)
                # Keep the value on the handoff record (memory only, until the
                # registry prunes it) so EVERY outgoing payload and page can
                # be scrubbed, even after the live view is gone.
                h.remember_sensitive_value(text)
                receipt = asyncio.create_task(lv.insert_and_wait(
                    text, target_id=target_id, focus_gen=focus_gen, binding_id=binding_id, owner=conn,
                ))
                text = ""
                result = await receipt
                if result == "filled":
                    await self._vault_status(h, conn, "filled", f"Filled {field}")
                else:
                    message = ("Focus moved while waiting; tap the field and fill again" if result == "focus-moved"
                               else "Some input didn't reach the page; check the field")
                    await self._vault_status(h, conn, "error", message)
            except VaultError as error:
                await self._vault_status(h, conn, "error", str(error))
            except Exception:  # noqa: BLE001 - no payload or diagnostic text leaks
                await self._vault_status(h, conn, "error", "Vault fill failed")
            finally:
                text = ""
                del text
                value[:] = b"\0" * len(value)

        self._start_vault_task(h, fill(), fill=True)

    async def _on_ws_key(
        self, h: Handoff, msg: dict[str, Any], conn: ServerConnection
    ) -> None:
        key = msg.get("key")
        if not isinstance(key, str) or key not in KEY_WHITELIST:
            await conn.send(self._scrub_dumps(h, {
                "type": "error",
                "code": "invalid_key",
                "message": "key must be one of Backspace, Enter, Tab",
            }))
            return
        shift = msg.get("shift", False)
        if not isinstance(shift, bool):
            await conn.send(self._scrub_dumps(h, {
                "type": "error",
                "code": "invalid_key",
                "message": "shift must be a boolean",
            }))
            return
        lv = await self._bound_input_view(h, msg, conn, require_binding=True)
        if lv is None:
            return
        if not lv.enqueue_key(key, shift, target_id=msg["targetId"], focus_gen=msg["focusGen"],
                              binding_id=msg["bindingId"], owner=conn):
            await self._input_busy(h, conn)

    async def _on_ws_switch(
        self, h: Handoff, msg: dict[str, Any], conn: ServerConnection
    ) -> None:
        target_id = msg.get("targetId")
        if not isinstance(target_id, str) or not target_id:
            await conn.send(self._scrub_dumps(h, {
                "type": "error",
                "code": "invalid_target",
                "message": "switch requires a non-empty targetId",
            }))
            return
        lv = self._live_views.get(h.id) if self._live_views is not None else None
        if lv is None:
            await conn.send(self._scrub_dumps(h, {
                "type": "error",
                "code": "live_view_unavailable",
                "message": "live view is not active",
            }))
            return
        try:
            await lv.switch_to_session_tab(target_id)
        except ValueError as exc:
            await conn.send(self._scrub_dumps(h, {
                "type": "error",
                "code": "invalid_target",
                "message": str(exc),
            }))
        except Exception as exc:  # noqa: BLE001
            logger.debug(
                "takeover ws(%s): switch failed (%s)", h.id, type(exc).__name__,
            )
            await conn.send(self._scrub_dumps(h, {
                "type": "error",
                "code": "switch_failed",
                "message": "could not switch tab",
            }))

    async def _on_ws_navigate(
        self, h: Handoff, msg: dict[str, Any], conn: ServerConnection
    ) -> None:
        raw_url = msg.get("url")
        try:
            url = normalize_navigation_url(raw_url if isinstance(raw_url, str) else "")
        except ValueError as exc:
            await conn.send(self._scrub_dumps(h, {
                "type": "error",
                "code": "invalid_url",
                "message": str(exc),
            }))
            return
        lv = self._live_views.get(h.id) if self._live_views is not None else None
        if lv is None:
            await conn.send(self._scrub_dumps(h, {
                "type": "error",
                "code": "live_view_unavailable",
                "message": "live view is not active",
            }))
            return
        try:
            lv.dispatch_navigate(url)
        except Exception as exc:  # noqa: BLE001
            logger.debug(
                "takeover ws(%s): navigate failed (%s)", h.id, type(exc).__name__,
            )
            await conn.send(self._scrub_dumps(h, {
                "type": "error",
                "code": "navigate_failed",
                "message": "could not navigate tab",
            }))

    async def _on_ws_dialog_answer(
        self, h: Handoff, msg: dict[str, Any], conn: ServerConnection
    ) -> None:
        accept = msg.get("accept")
        target_id = msg.get("targetId")
        dialog_id = msg.get("dialogId")
        if not isinstance(accept, bool):
            await conn.send(self._scrub_dumps(h, {
                "type": "error",
                "code": "invalid_dialog_answer",
                "message": "dialog-answer requires boolean accept",
            }))
            return
        if not isinstance(target_id, str) or not target_id:
            await conn.send(self._scrub_dumps(h, {
                "type": "error",
                "code": "invalid_dialog_answer",
                "message": "dialog-answer requires the dialog's targetId",
            }))
            return
        if not isinstance(dialog_id, str) or not dialog_id:
            await conn.send(self._scrub_dumps(h, {
                "type": "error",
                "code": "invalid_dialog_answer",
                "message": "dialog-answer requires the dialog's dialogId",
            }))
            return
        prompt_text = msg.get("promptText")
        if prompt_text is not None and not isinstance(prompt_text, str):
            await conn.send(self._scrub_dumps(h, {
                "type": "error",
                "code": "invalid_dialog_answer",
                "message": "promptText must be a string",
            }))
            return
        lv = self._live_views.get(h.id) if self._live_views is not None else None
        if lv is None:
            await conn.send(self._scrub_dumps(h, {
                "type": "error",
                "code": "live_view_unavailable",
                "message": "live view is not active",
            }))
            return
        try:
            await lv.answer_dialog(
                target_id=target_id,
                dialog_id=dialog_id,
                accept=accept,
                prompt_text=prompt_text,
            )
        except ValueError as exc:
            await conn.send(self._scrub_dumps(h, {
                "type": "error",
                "code": "stale_dialog",
                "message": str(exc),
            }))
        except Exception as exc:  # noqa: BLE001
            logger.debug(
                "takeover ws(%s): dialog-answer failed (%s)", h.id, type(exc).__name__,
            )
            await conn.send(self._scrub_dumps(h, {
                "type": "error",
                "code": "dialog_answer_failed",
                "message": "could not answer dialog",
            }))

    async def _on_handoff_state_change(self, h: Handoff) -> None:
        """Stop live screencast, broadcast final state, and close all sockets for ``h``."""
        lv = self._live_views.get(h.id) if self._live_views is not None else None
        if lv is not None:
            # Freeze admission and purge not-yet-sent vault values *before*
            # awaiting the fill task; the FIFO must never land one after this.
            lv.freeze_inputs()
            lv.drop_queued_vault_actions()
        await self._cancel_vault(h.id)
        # Build the final state while the live view still holds the exact
        # values it must scrub; stopping the view drops them.
        payload = self._scrub_dumps(h, self._state_message(h))
        if self._live_views is not None:
            with contextlib.suppress(Exception):
                await self._live_views.stop(h.id)
        conns = list(self._sockets.get(h.id, ()))
        if not conns:
            return
        for conn in conns:
            with contextlib.suppress(Exception):
                await conn.send(payload)
            with contextlib.suppress(Exception):
                await conn.close(code=1000, reason=f"handoff {h.state}")
