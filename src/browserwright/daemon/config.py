"""Config + env merge.

Source of truth ordering (highest precedence first):
  CLI flag  >  BD_*-prefixed env var  >  BU_*-prefixed env var (compat)  >  toml file  >  defaults

Spec §5.1 environment-variable table lives here. The toml shape is intentionally
flat — pydantic / dynaconf are explicitly rejected (附录 B).

The toml file is *optional*. If it doesn't parse, we report a UserError up-stream
so the CLI can show a clean message instead of a stack trace.

The toml is the file `--config` names, else `$BD_CONFIG`, else the default
:func:`default_config_path` — `$BS_HOME/config.toml` (default
`~/.browserwright/config.toml`). The default exists so a bind setting has a
durable, per-user home that is neither the LaunchAgent plist nor an environment
variable (ADR-0012 amendment, 2026-10-19); "toml" in the precedence line above
means whichever of the three names it. A missing file is an empty config.
"""
from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path


# Path-traversal guard for the `launch-chrome --profile` name — sourced from
# browser-harness _ipc.py:31-33. (No longer used for a daemon instance name;
# BD_NAME was removed — see docs/refactor-single-daemon.md.)
_NAME_RE = re.compile(r"\A[A-Za-z0-9_-]{1,64}\Z")

# Default port for the Playwright-facing CDP facade. Distinct from the
# extension relay (19989) and playwriter's 19988 so all three can coexist on one
# machine. Defined here (not facade.py) so config has no import cycle; facade.py
# re-exports it for backwards compat.
DEFAULT_FACADE_PORT = 19990

# Default bind host for the Playwright-facing CDP facade. Stays loopback so the
# facade is NEVER reachable off-box by accident; override via `--facade-host` /
# `BD_FACADE_HOST` / `facade_host` in config.toml to bind a Tailscale/LAN
# interface (e.g. `0.0.0.0` or a specific tailnet IP) for remote CDP clients.
DEFAULT_FACADE_HOST = "127.0.0.1"

# Default port and bind host for the separate user-takeover listener (ADR-0018).
# Distinct from the extension relay (19989), the endpoint (19990), and
# playwriter (19988). Stays loopback by default; exposing the takeover page
# must never expose the CDP/control/exec endpoint.
DEFAULT_TAKEOVER_PORT = 19991
DEFAULT_TAKEOVER_HOST = "127.0.0.1"

#: The loopback address every local client falls back to (`DEFAULT_DAEMON_URL`
#: in `daemon_url.py` is built from it).
LOOPBACK_HOST = "127.0.0.1"

#: Hosts whose bind ALREADY covers loopback, so no second listener is needed:
#: loopback itself, and the two wildcards.
_LOOPBACK_COVERING_HOSTS = frozenset({
    "", "0.0.0.0", "::", "::0", "*",
})


def needs_loopback_cobind(host: str) -> bool:
    """Whether binding *host* leaves 127.0.0.1 unserved.

    A bind to a **specific** address listens on that address only — binding
    `100.72.20.32` (the documented `--facade-host <tailnet-ip>` remote-access
    setup) means `127.0.0.1:19990` is genuinely not listening, so every local
    client that resolves the loopback default gets ECONNREFUSED while the
    daemon is demonstrably up. The endpoint state file is supposed to bridge
    that, but it is a best-effort channel (an unreadable or differently-rooted
    `XDG_RUNTIME_DIR` silently falls through to the default). Remote access
    must not cost local access, so the facade co-binds loopback whenever this
    returns True.

    Wildcards (`0.0.0.0`, `::`) and loopback itself already serve 127.0.0.1.
    """
    text = (host or "").strip()
    if text.lower() in _LOOPBACK_COVERING_HOSTS:
        return False
    if text.lower() in ("localhost", "localhost."):
        return False
    import ipaddress

    try:
        addr = ipaddress.ip_address(text.strip("[]"))
    except ValueError:
        # A hostname we cannot classify without resolving. Co-binding loopback
        # is harmless (it fails soft) and is the safer default.
        return True
    if addr.is_loopback or addr.is_unspecified:
        return False
    return True


def check_name(name: str) -> str:
    """Path-traversal guard for filesystem-bound names (e.g. `--profile`)."""
    if not _NAME_RE.match(name or ""):
        from .errors import UserError

        raise UserError(
            f"invalid name {name!r}: must match [A-Za-z0-9_-]{{1,64}}"
        )
    return name


#: Schemes a `--attach` URL may use. `ws`/`wss` are the endpoint itself and are
#: passed to Chrome verbatim; `http`/`https` are a discovery URL we GET
#: `/json/version` from.
_ATTACH_SCHEMES = ("ws", "wss", "http", "https")

_ATTACH_USAGE = (
    "--attach takes either a port (--attach=9222) or a CDP URL "
    "(--attach=ws://host:9222/devtools/browser/<id>, or "
    "--attach=https://cloud.example/?token=... for a hosted browser)"
)


#: The two backend names #38 retired, and what to write instead. Lives in
#: Layer 1 so both `daemon/cli.py` and Layer 2's `session_create` can use it
#: without Layer 1 having to import Layer 2.
_RETIRED_BACKENDS = {
    "env": (
        "backend 'env' is gone — it is now `cdp` with a per-session endpoint: "
        "`session new --backend=cdp --attach=<ws-or-http-url>` (what BD_CDP_WS "
        "/ BD_CDP_URL used to set process-wide, and those variables are no "
        "longer read). One daemon can now hold many such sessions at once, so "
        "the N-isolated-daemons setup is unnecessary."
    ),
    "rdp": (
        "backend 'rdp' is now 'cdp'. `--remote-debugging-port` was only ever "
        "one way to reach a browser that speaks CDP; the flag name made a poor "
        "label for the family, since a cloud or anti-detect browser hands you a "
        "URL and never a port. Use `--backend=cdp --create` or "
        "`--backend=cdp --attach=<port|url>`."
    ),
}


def retired_backend_message(backend: object) -> str | None:
    """Migration text for a retired backend name, or None if it isn't one."""
    return _RETIRED_BACKENDS.get(backend) if isinstance(backend, str) else None


def check_cdp_attach(value: object) -> tuple[int | None, str | None]:
    """Validate an `--attach` target; return `(port, endpoint)`, one of them set.

    Runs at session-create time, which is the only moment a human supplies this
    value — and the ledger is durable, so a bad value written there is a
    permanently stuck row. The daemon deliberately does *not* re-validate: its
    job on a malformed record is to fail closed onto the default port, not to
    produce a friendly message.

    Deliberately **not** rejected: userinfo, query strings, non-loopback hosts,
    odd ports. Those are exactly the shapes cloud and anti-detect browsers hand
    out, and refusing them would defeat the point of accepting a URL at all.
    """
    from .errors import UserError

    # MUST precede the int check: `bool` is a subclass of `int`, and a bare
    # `--attach` with no value parses to True — which used to sail through
    # `int(attach)` and pin the session to port 1.
    if isinstance(value, bool):
        raise UserError(f"--attach needs a value. {_ATTACH_USAGE}")
    if isinstance(value, int):
        return _check_port(value), None
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            return _check_port(int(text)), None
        from urllib.parse import urlsplit
        try:
            parts = urlsplit(text)
            scheme, host = parts.scheme.lower(), parts.hostname
        except ValueError:
            scheme, host = "", None
        if scheme not in _ATTACH_SCHEMES or not host:
            hint = ""
            if ":" in text and "//" not in text:
                hint = f" For a bare host:port, write http://{text} instead."
            raise UserError(f"invalid --attach target {value!r}. {_ATTACH_USAGE}.{hint}")
        return None, text
    raise UserError(f"invalid --attach target {value!r}. {_ATTACH_USAGE}")


def _check_port(port: int) -> int:
    if not 1 <= port <= 65535:
        from .errors import UserError

        raise UserError(f"--attach port {port} is out of range (1-65535)")
    return port


@dataclass
class CdpConfig:
    """Where the raw-CDP browser for one session is.

    Exactly one of the two is in play:

    - `port` — a browser on this machine, discovered via
      `http://127.0.0.1:<port>/json/version`. Either one we launched
      (`--create`) or a local one we were pointed at (`--attach=9222`).
    - `endpoint` — a `ws(s)://` or `http(s)://` URL someone handed us
      (`--attach=<url>`): a cloud browser, an anti-detect profile, anything we
      did not start. Takes precedence when set.

    `endpoint` is **per-session only** — it is set by `Daemon._cdp_cfg_for`
    from that session's ledger record and never by `load()`. There is no env
    var and no toml key for it, deliberately: one process-global endpoint is
    exactly what stopped N sessions from driving N browsers (#38).
    """
    port: int = 9222
    endpoint: str | None = None
    #: The proxy that reaches `endpoint`, or None for direct. Per-session only,
    #: like `endpoint`: resolved by the CLI from the environment of whoever
    #: opened the session (#136). The daemon never reads its own proxy env.
    proxy: str | None = None


@dataclass
class ExtensionConfig:
    """v0.5.3 REVIEW.md F-5 / Task #24: relay endpoint config.

    Two ways to override the default `ws://127.0.0.1:19989`:
      - `relay_url`: full URL — most expressive, can change host too
      - `port`: int — common case ("19989 is occupied, use 29989")

    Precedence (highest first):
      CLI `--extension-port N`  >  `BD_EXTENSION_PORT` env  >  toml `port`
        >  toml `relay_url` (parsed for port)  >  `DEFAULT_RELAY_PORT` (19989)

    `host` follows the same source: explicit `port` knobs preserve the
    existing host (or 127.0.0.1 default), `relay_url` carries both.
    """
    relay_url: str | None = None
    port: int | None = None

    def resolved_host_port(self) -> tuple[str, int]:
        """Single source of truth for "what host:port should the relay
        ws server bind to" — consumers (ExtensionBackend ctor for probing,
        listener.run_serve for binding) call this so they don't each
        re-implement the precedence rules.

        Returns `(host, port)`. `port` is non-None — we fall back to
        `DEFAULT_RELAY_PORT` from server/relay.py if nothing else is set.
        """
        # Local import dodges the circular hazard between config and server.
        from .server.relay import DEFAULT_RELAY_PORT
        host = "127.0.0.1"
        port = DEFAULT_RELAY_PORT
        if self.relay_url:
            from urllib.parse import urlparse
            parsed = urlparse(self.relay_url)
            if parsed.hostname:
                host = parsed.hostname
            if parsed.port:
                port = parsed.port
        if self.port is not None:
            port = self.port
        return host, port


@dataclass
class BackendsConfig:
    cdp: CdpConfig = field(default_factory=CdpConfig)
    extension: ExtensionConfig = field(default_factory=ExtensionConfig)


@dataclass
class Config:
    """Resolved daemon config — flat, immutable after build."""

    backend: str | None = None             # explicit --backend / BD_BACKEND
    timeout: float = 5.0                   # per-backend resolve timeout, seconds
    chrome_binary: str | None = None       # BD_CHROME_BINARY — launch-chrome
    idle_close_after: float | None = None  # seconds; None = never (default)
    session_idle_prune: float | None = 24 * 3600  # ledger prune threshold
    # Playwright-facing CDP facade. `serve` binds an additional TCP ws+HTTP
    # endpoint that a real Playwright client can `connect_over_cdp` to.
    #
    # Phase C semantics (auto-enable): the facade is now ON by default — the
    # skill layer's heredoc `page`/`context` depend on it. Tri-state:
    #   - None (unset)  -> auto-enable on DEFAULT_FACADE_PORT (the new default).
    #   - 0             -> explicitly DISABLED.
    #   - >0            -> explicit override port (CLI/env/toml).
    # Use `resolved_facade_port()` to collapse this to "bind / don't bind".
    facade_port: int | None = None
    # Bind host for the Playwright facade. Defaults to loopback (never exposed by
    # accident); set to a Tailscale/LAN IP or `0.0.0.0` to reach it off-box.
    # Precedence mirrors facade_port: CLI `--facade-host` > `BD_FACADE_HOST` env
    # > toml `facade_host` > DEFAULT_FACADE_HOST.
    facade_host: str = DEFAULT_FACADE_HOST
    # Separate HTTP+WS takeover listener for user handoffs (ADR-0018).
    # Precedence mirrors facade_port/facade_host:
    #   CLI `--takeover-*` > `BD_TAKEOVER_*` env > toml `takeover_*` > default.
    # Port 0 means ephemeral (the OS-bound port goes into generated links).
    takeover_port: int | None = None
    takeover_host: str = DEFAULT_TAKEOVER_HOST
    takeover_public_url: str | None = None
    secretary_bin: str | None = None
    # ADR-0011: the URL downstreams use to REACH a daemon (the read side of the
    # same endpoint `facade_host`/`facade_port` binds). Resolved by
    # `browserwright.daemon_url`; carried here so daemon-side code can read the
    # decision without re-deriving it. `daemon_url_explicit` is the load-bearing
    # half — an explicitly configured URL disables every auto-start/restart.
    daemon_url: str = ""
    daemon_url_explicit: bool = False
    backends: BackendsConfig = field(default_factory=BackendsConfig)

    def resolved_facade_port(self) -> int:
        """The TCP port the single endpoint binds.

        ADR-0011 made this the daemon's ONLY client-facing door, so there is no
        longer a "disabled" value: ``0`` now means *bind an ephemeral port* (the
        OS picks; the daemon publishes the result to its endpoint state file),
        which is what per-test daemon isolation runs on now that isolation is
        port-based rather than socket-path-based.
          - ``facade_port is None``  -> ``DEFAULT_FACADE_PORT``.
          - ``facade_port == 0``     -> 0, i.e. ephemeral.
          - ``facade_port > 0``      -> that port.
        """
        if self.facade_port is None:
            return DEFAULT_FACADE_PORT
        return self.facade_port

    def resolved_takeover_port(self) -> int:
        """The TCP port the takeover listener binds (0 = ephemeral)."""
        if self.takeover_port is None:
            return DEFAULT_TAKEOVER_PORT
        return self.takeover_port


#: Filename of the default config, inside the browserwright home.
DEFAULT_CONFIG_FILENAME = "config.toml"


def default_config_path() -> Path:
    """The config file read when neither `--config` nor `$BD_CONFIG` names one.

    ``$BS_HOME/config.toml`` — beside ``global.md``, ``sessions/`` and
    ``site-skills/``, and resolved through
    :func:`browserwright.memory.global_mem.home_dir` so this file lands in the
    same home as everything else the product persists.

    It exists because a bind setting had nowhere durable to live otherwise:
    `facade_host` (the tailnet address a remote consumer dials, with loopback
    co-bound) could only be made durable by installing a LaunchAgent, and
    `upgrade-global` scrubs `BD_CONFIG`/`BD_FACADE_HOST` before it touches the
    global install (ADR-0012 rule 2), so an env var cannot be the home either.
    Reading the path from ``$BS_HOME`` is also what keeps the test suite off a
    developer's real config (``tests/conftest.py`` redirects `BS_HOME`).

    ``daemon_url`` is deliberately NOT one of the keys this file can set for a
    client: endpoint resolution keeps its own sources (`daemon_url._from_toml`
    still requires a *named* file), so an auto-discovered file can never
    silently re-point every client at another daemon.
    """
    from ..memory.global_mem import home_dir

    return home_dir() / DEFAULT_CONFIG_FILENAME


def _read_toml(path: Path) -> dict:
    from .errors import UserError

    try:
        return tomllib.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except (tomllib.TOMLDecodeError, OSError) as e:
        raise UserError(f"failed to parse config {path}: {e}") from e


def load(
    cli_backend: str | None = None,
    cli_timeout: float | None = None,
    cli_port: int | None = None,
    cli_chrome_binary: str | None = None,
    cli_config_path: str | None = None,
    cli_extension_port: int | None = None,
    cli_facade_port: int | None = None,
    cli_facade_host: str | None = None,
    cli_takeover_port: int | None = None,
    cli_takeover_host: str | None = None,
    cli_takeover_public_url: str | None = None,
    cli_secretary_bin: str | None = None,
    env: dict[str, str] | None = None,
) -> Config:
    """Build a Config from CLI flags + env + optional toml file.

    `env` defaults to os.environ — injecting a dict lets unit tests pin state.
    """
    e = os.environ if env is None else env

    # 1) Optional toml: a named file wins, else the default one. `$BS_HOME` is
    # read from the process environment (`home_dir()`), not from `e` — the same
    # way every other consumer of the browserwright home resolves it.
    cfg_path = cli_config_path or e.get("BD_CONFIG") or str(default_config_path())
    toml: dict = {}
    if cfg_path:
        toml = _read_toml(Path(cfg_path).expanduser())

    # 2) Build a Config piece by piece, with each level overriding the prior
    cfg = Config()

    # toml level
    if "timeout" in toml and isinstance(toml["timeout"], (int, float)):
        cfg.timeout = float(toml["timeout"])
    # v0.5.2 Task #14: `default_backend` from config.toml. The README has
    # advertised this key since v0.1 but the parser silently ignored it —
    # users wrote it expecting it to lock the backend and got the auto
    # fallback chain instead. Precedence (highest first):
    #   CLI --backend  >  BD_BACKEND env  >  toml `default_backend`
    # Backend-name validity is checked at resolve-time (we don't import
    # backends.names at module scope — circular), so an invalid name like
    # `"garbage"` is stored as-is and surfaces at `browserwright-daemon url` as
    # UserError("unknown backend ...").
    # v0.5.3 F-9 #14: type is validated though — `default_backend = 42`
    # (integer) silently dropped before, now raises so the user can fix it.
    if "default_backend" in toml:
        v = toml["default_backend"]
        if not isinstance(v, str):
            from .errors import UserError
            raise UserError(
                f"config.toml `default_backend` must be a string, got "
                f"{type(v).__name__}: {v!r}")
        cfg.backend = v
    backends = toml.get("backends", {}) if isinstance(toml.get("backends"), dict) else {}
    cdp = backends.get("cdp", {}) if isinstance(backends.get("cdp"), dict) else {}
    if "port" in cdp and isinstance(cdp["port"], int):
        cfg.backends.cdp.port = cdp["port"]
    # extension.relay_url substitutes for DEFAULT_RELAY_PORT when set.
    ext = backends.get("extension", {}) if isinstance(backends.get("extension"), dict) else {}
    if isinstance(ext.get("relay_url"), str):
        cfg.backends.extension.relay_url = ext["relay_url"]
    if isinstance(ext.get("port"), int):
        cfg.backends.extension.port = ext["port"]
    if "idle_close_after" in toml and isinstance(toml["idle_close_after"], (int, float)):
        cfg.idle_close_after = float(toml["idle_close_after"])
    if "session_idle_prune" in toml and isinstance(toml["session_idle_prune"], (int, float)):
        v = float(toml["session_idle_prune"])
        cfg.session_idle_prune = v if v > 0 else None
    # Playwright facade port (phase A1). toml key `facade_port`.
    if "facade_port" in toml and isinstance(toml["facade_port"], int):
        cfg.facade_port = toml["facade_port"]
    # Playwright facade bind host. toml key `facade_host`.
    if "facade_host" in toml and isinstance(toml["facade_host"], str):
        cfg.facade_host = toml["facade_host"]
    # Takeover listener config (ADR-0018).
    if "takeover_port" in toml and isinstance(toml["takeover_port"], int) and not isinstance(toml["takeover_port"], bool):
        cfg.takeover_port = toml["takeover_port"]
    if "takeover_host" in toml and isinstance(toml["takeover_host"], str):
        cfg.takeover_host = toml["takeover_host"]
    if "takeover_public_url" in toml and isinstance(toml["takeover_public_url"], str):
        pub = toml["takeover_public_url"].strip().rstrip("/")
        cfg.takeover_public_url = pub or None
    if "secretary_bin" in toml and isinstance(toml["secretary_bin"], str):
        cfg.secretary_bin = toml["secretary_bin"].strip() or None

    # env level — BD_* wins over BU_*
    if "BD_TIMEOUT" in e:
        try:
            cfg.timeout = float(e["BD_TIMEOUT"])
        except ValueError:
            from .errors import UserError

            raise UserError(f"BD_TIMEOUT must be a number, got {e['BD_TIMEOUT']!r}")
    if "BD_BACKEND" in e:
        cfg.backend = e["BD_BACKEND"]
    if "BD_IDLE_CLOSE_AFTER" in e:
        try:
            v = float(e["BD_IDLE_CLOSE_AFTER"])
            cfg.idle_close_after = v if v > 0 else None
        except ValueError:
            from .errors import UserError
            raise UserError(
                f"BD_IDLE_CLOSE_AFTER must be a number, got {e['BD_IDLE_CLOSE_AFTER']!r}")
    if "BD_SESSION_IDLE_PRUNE" in e:
        try:
            v = float(e["BD_SESSION_IDLE_PRUNE"])
            cfg.session_idle_prune = v if v > 0 else None
        except ValueError:
            from .errors import UserError
            raise UserError(
                f"BD_SESSION_IDLE_PRUNE must be a number, got "
                f"{e['BD_SESSION_IDLE_PRUNE']!r}")
    # BD_CDP_WS / BD_CDP_URL / BU_* are gone (#38). A CDP endpoint is now a
    # per-session value carried in the ledger and reaching the resolver as
    # `backends.cdp.endpoint`; `load()` must never populate it. One
    # process-global endpoint is precisely what forced the "run N isolated
    # daemons to drive N profiles" workaround this replaced.
    if "BD_CHROME_BINARY" in e:
        cfg.chrome_binary = e["BD_CHROME_BINARY"]
    # `BD_CDP_PORT` env override for the cdp backend's port (v0.4.1).
    #
    # Originally (spec §8.2 first cut) we deliberately omitted this env var:
    # the cdp port was config-file or `--port` only, to keep the env namespace
    # small. But the ai-e2e harness convention is "set env, run agent" — and
    # without `BD_CDP_PORT`, callers reach for `BD_BACKEND=cdp` + (nothing),
    # which silently falls through to the hard-coded 9222 default, which on
    # any developer machine **is the user's daily Chrome** (Chrome 144+ auto-
    # enables CDP without a cmdline flag). Connecting to that = Allow popup.
    #
    # Adding the env var makes "lock to my isolated Chrome's port" expressible
    # without a config file. Precedence: CLI `--port` > BD_CDP_PORT > toml >
    # 9222 default (preserves the spec §5.1 ordering rule).
    if "BD_CDP_PORT" in e:
        try:
            cfg.backends.cdp.port = int(e["BD_CDP_PORT"])
        except ValueError:
            from .errors import UserError
            raise UserError(
                f"BD_CDP_PORT must be an integer, got {e['BD_CDP_PORT']!r}")
    elif "BD_PORT" in e:
        # v0.5.3 REVIEW.md F-4c: the v0.4 popup-storm incident's root cause
        # was a typo: `BD_PORT=9444` (intuitive name) didn't bind to anything
        # and the cdp backend defaulted to 9222 = user's daily Chrome. We
        # added `BD_CDP_PORT` but never defended the typo. Now we alias +
        # warn: if user typed BD_PORT and not BD_CDP_PORT, accept the value
        # and print a deprecation hint to stderr so they migrate.
        try:
            cfg.backends.cdp.port = int(e["BD_PORT"])
        except ValueError:
            from .errors import UserError
            raise UserError(
                f"BD_PORT (alias for BD_CDP_PORT) must be an integer, got "
                f"{e['BD_PORT']!r}")
        # Stderr (NOT stdout — `browserwright-daemon url`'s stdout is the URL).
        # In tests we sometimes silently want to set the env without warning
        # noise; gate on `BD_PORT_QUIET=1` for that.
        if e.get("BD_PORT_QUIET", "") not in ("1", "true", "True"):
            import sys
            print(
                f"warning: BD_PORT is a deprecated alias for BD_CDP_PORT — "
                f"please update your env / script. (BD_PORT={e['BD_PORT']!r} "
                f"applied to cdp.port.)",
                file=sys.stderr,
            )
    # v0.5.3 Task #24: extension relay port via env. Symmetric to BD_CDP_PORT
    # — useful when the default 19989 is occupied by a stale daemon process
    # and the user can't write a config.toml on the fly. (playwriter sits on
    # 19988, so default conflict with it is no longer a concern.)
    if "BD_EXTENSION_PORT" in e:
        try:
            cfg.backends.extension.port = int(e["BD_EXTENSION_PORT"])
        except ValueError:
            from .errors import UserError
            raise UserError(
                f"BD_EXTENSION_PORT must be an integer, got "
                f"{e['BD_EXTENSION_PORT']!r}")
    # Playwright facade port via env (phase A1). Symmetric to BD_EXTENSION_PORT
    # — set BD_FACADE_PORT=19990 (or any free port) to enable the facade.
    if "BD_FACADE_PORT" in e:
        try:
            cfg.facade_port = int(e["BD_FACADE_PORT"])
        except ValueError:
            from .errors import UserError
            raise UserError(
                f"BD_FACADE_PORT must be an integer, got {e['BD_FACADE_PORT']!r}")
    # Playwright facade bind host via env. Symmetric to BD_FACADE_PORT — set
    # BD_FACADE_HOST=<tailnet-ip>/0.0.0.0 to reach the facade off-box.
    if "BD_FACADE_HOST" in e:
        cfg.facade_host = e["BD_FACADE_HOST"]
    if "BD_TAKEOVER_PORT" in e:
        try:
            cfg.takeover_port = int(e["BD_TAKEOVER_PORT"])
        except ValueError:
            from .errors import UserError
            raise UserError(
                f"BD_TAKEOVER_PORT must be an integer, got {e['BD_TAKEOVER_PORT']!r}")
    if "BD_TAKEOVER_HOST" in e:
        cfg.takeover_host = e["BD_TAKEOVER_HOST"]
    if "BD_TAKEOVER_PUBLIC_URL" in e:
        pub = e["BD_TAKEOVER_PUBLIC_URL"].strip().rstrip("/")
        cfg.takeover_public_url = pub or None

    if "BD_SECRETARY_BIN" in e:
        cfg.secretary_bin = e["BD_SECRETARY_BIN"] or None

    # CLI level — last word
    if cli_backend is not None:
        cfg.backend = cli_backend
    if cli_timeout is not None:
        cfg.timeout = cli_timeout
    if cli_port is not None:
        cfg.backends.cdp.port = cli_port
    if cli_chrome_binary is not None:
        cfg.chrome_binary = cli_chrome_binary
    if cli_extension_port is not None:
        # v0.5.3 Task #24: CLI tops env / toml for the extension relay port.
        cfg.backends.extension.port = cli_extension_port
    if cli_facade_port is not None:
        # Phase A1: CLI `--facade-port` tops env / toml.
        cfg.facade_port = cli_facade_port
    if cli_facade_host is not None:
        # CLI `--facade-host` tops env / toml.
        cfg.facade_host = cli_facade_host
    if cli_takeover_port is not None:
        cfg.takeover_port = cli_takeover_port
    if cli_takeover_host is not None:
        cfg.takeover_host = cli_takeover_host
    if cli_takeover_public_url is not None:
        pub = cli_takeover_public_url.strip().rstrip("/")
        cfg.takeover_public_url = pub or None
    if cli_secretary_bin is not None:
        cfg.secretary_bin = cli_secretary_bin or None

    # ADR-0011 endpoint URL. Precedence (CLI `--daemon-url` > `BW_DAEMON_URL` >
    # toml `daemon_url` > the running daemon's state file > default) lives in
    # one module so the daemon and every client can never disagree about where
    # the endpoint is.
    from ..daemon_url import daemon_endpoint
    _ep = daemon_endpoint(env=e)
    cfg.daemon_url = _ep.url
    cfg.daemon_url_explicit = _ep.explicit

    return cfg
