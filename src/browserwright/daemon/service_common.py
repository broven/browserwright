"""Pieces shared by both daemon service backends.

The daemon runs as a macOS LaunchAgent (:mod:`launchagent`) or a Linux systemd
user unit (:mod:`systemd_unit`). Everything here is platform-neutral and lives
in one place so the two modules cannot drift: the fixed PATH, the log
directory, binary resolution, the "which version should a healthy daemon
report" probe, the endpoint a restart diagnoses, the log tail, the per-session
recovery text, and the shared restart-failure message branches.

The launchd-specific plumbing (plist rendering, ``launchctl``, job state,
``KeepAlive``) stays in ``launchagent.py``; the unit-file plumbing stays in
``systemd_unit.py``. Each module re-exports these names under its existing
private aliases so call sites and tests are unchanged.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Callable

#: Where both services send the daemon's stdout/stderr. Not XDG-derived — the
#: LaunchAgent has always used this literal path, and Linux parity keeps it.
LOG_DIR = "~/.cache/browserwright-daemon/logs"

#: PATH handed to the daemon. LaunchAgents and systemd user units alike inherit
#: almost nothing, and the daemon spawns Chrome, so both Homebrew layouts
#: (Intel + Apple Silicon) are on it. Constant — never interpolated from user
#: input, so never escaped.
ENV_PATH = "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin"


def resolve_daemon_bin() -> str:
    """Absolute path to the ``browserwright-daemon`` console script.

    Both service managers need it fully qualified — they don't inherit the
    user's shell PATH, so a bare name would never resolve.
    """
    import shutil

    from .errors import UserError

    path = shutil.which("browserwright-daemon")
    if path:
        return path
    candidate = Path(sys.prefix) / "bin" / "browserwright-daemon"
    if candidate.exists():
        return str(candidate)
    raise UserError(
        "browserwright-daemon binary not found on PATH; "
        "install it via pip/uv before running `browserwright-daemon install`"
    )


def resolve_secretary_bin(explicit: str | None = None) -> str | None:
    """Absolute path to secretary's ``approved-secret`` for vault fills.

    An explicit value is a strict request (no fallback when it is missing).
    With no value: ``PATH`` first, then ``~/.local/bin`` — the service PATH
    does not include the latter, so both the daemon and ``install`` use this
    one resolver.
    """
    import shutil

    if explicit:
        candidate = shutil.which(os.path.expanduser(explicit))
        return str(Path(candidate).absolute()) if candidate else None
    candidate = shutil.which("approved-secret")
    if candidate:
        return str(Path(candidate).absolute())
    fallback = Path.home() / ".local/bin/approved-secret"
    return str(fallback.absolute()) if fallback.is_file() and os.access(fallback, os.X_OK) else None


def version_from_program(program: str | None, fallback: str) -> str:
    """The version ``program version`` prints, or ``fallback`` when it can't.

    The plist/unit names a daemon binary, and *that* binary — not whoever runs
    the restart — defines the version a healthy daemon must report (issue #57).
    """
    if not program:
        return fallback
    import subprocess

    try:
        proc = subprocess.run([program, "version"], capture_output=True,
                              text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return fallback
    if proc.returncode != 0:
        return fallback
    # `browserwright-daemon version` prints "browserwright-daemon X.Y.Z".
    parts = proc.stdout.strip().split()
    return parts[-1] if parts else fallback


def live_daemon_version(cfg) -> str | None:
    """The version the *running* daemon reports, or None if nothing answers.

    Deliberately the relay's `/__status__` and not the binary on disk: the whole
    of issue #57 is the gap between those two answers.
    """
    from .relay_status import fetch_json

    host, port = cfg.backends.extension.resolved_host_port()
    payload = fetch_json(host, port, timeout=1.0)
    if not payload:
        return None
    version = payload.get("daemon_version")
    return str(version) if version else None


def restart_endpoint(cfg):
    """The endpoint `restart` diagnoses: THIS command's configured port.

    Wildcards and specific remote binds are reached locally through the
    co-bound loopback listener; a configured loopback/hostname is used
    verbatim. The port must come from this command's ``cfg``, never a stale
    global endpoint state file belonging to another dev instance (ADR-0012
    rule 6).
    """
    from ..daemon_url import DaemonEndpoint
    from .config import LOOPBACK_HOST, needs_loopback_cobind

    host = str(getattr(cfg, "facade_host", LOOPBACK_HOST) or LOOPBACK_HOST)
    probe_host = LOOPBACK_HOST if (
        needs_loopback_cobind(host) or host in ("0.0.0.0", "::", "::0", "*")) else host
    port = int(cfg.resolved_facade_port())
    return DaemonEndpoint(url=f"http://{probe_host}:{port}",
                          explicit=True, source="restart_config")


def daemon_log_tail(lines: int = 12) -> str:
    """Last lines of the daemon's own (CLI-owned) log file."""
    from . import _ipc

    return _ipc.log_tail(lines)


def session_states_text(cfg) -> str:
    """Per-session recovery states from the running daemon, one line each,
    for the restart refusal. Empty when the daemon cannot be asked."""
    from . import restart_guard

    snap = restart_guard._fetch_snapshot(cfg, timeout=2.0)  # noqa: SLF001
    rows = (snap or {}).get("sessions") or []
    lines = []
    for row in rows:
        rec = row.get("recovery") or {}
        if rec:
            lines.append(f"  - session {row.get('session_id')}: {rec.get('state')}"
                         + (f" ({rec.get('reason')})" if rec.get("reason") else ""))
    return ("Session states:\n" + "\n".join(lines) + "\n") if lines else ""


def restart_failure_message(*, before: dict, after: dict,
                            live_version: str | None, expected: str,
                            timeout: float, not_loaded: str,
                            no_pid_template: str,
                            log_tail: Callable[[], str]) -> str:
    """Name the specific way a restart failed, not just "it failed".

    Each branch below was a real observed outcome in issue #57, and they call
    for different fixes — collapsing them into one message is how the original
    bug stayed invisible for a whole release.

    The two service-specific branches (job not loaded, loaded with no process)
    are passed in by the caller, because their wording names the service
    manager. Everything else is identical.
    """
    pid_after = after.get("pid")
    if not after.get("loaded"):
        return not_loaded
    if pid_after is None:
        tail = log_tail()
        hint = f"\nLast daemon log lines:\n{tail}" if tail else ""
        return no_pid_template.format(state=after.get("state"), hint=hint)
    if pid_after == before.get("pid"):
        tail = log_tail()
        hint = f"\nLast daemon log lines:\n{tail}" if tail else ""
        return (f"restart failed: pid {pid_after} is unchanged after "
                f"{timeout:g}s — nothing was replaced.{hint}")
    if live_version is None:
        return (f"restart failed: a new process started (pid {pid_after}) but "
                f"nothing answered `/__status__` within {timeout:g}s.")
    return (f"restart failed: a new process started (pid {pid_after}) but the "
            f"daemon answering `/__status__` reports {live_version}, not "
            f"{expected}. Either it is still loading old code, or the relay "
            f"port is held by a daemon that is not ours (issue #44 B) — this "
            f"command will not signal that one.")


def log_dir_path() -> str:
    """Expanded :data:`LOG_DIR`, the directory both services append logs to."""
    return os.path.expanduser(LOG_DIR)
