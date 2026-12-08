"""Linux systemd-user integration — the daemon as a supervised OS service.

The Linux half of :mod:`browserwright.daemon.launchagent`: the same three verbs
(``install`` / ``uninstall`` / ``restart``) manage a **systemd user unit**
instead of a LaunchAgent, so "zero manual ops after install" holds on Linux too.
macOS behaviour is unchanged — the CLI picks the backend per platform in one
place (:func:`browserwright.daemon.cli._service_module`).

Unit name and directory are module-level so tests can point them at a throwaway
unit (``monkeypatch.setattr(systemd_unit, "UNIT_NAME", ...)``). There is no env
override: production always uses the canonical unit so ``list``/``doctor`` and
the installer agree.

Everything here returns data or raises :class:`SystemdUnitError`; nothing
prints. The platform-neutral pieces (binary resolution, expected version, live
version, stopping an incumbent, the CLI-owned restart, the diagnosis/activity
gates) are shared with ``launchagent.py`` rather than copied.
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

from .launchagent import _restart_cli_owned
from .service_common import (
    ENV_PATH as _ENV_PATH,
    LOG_DIR,
    daemon_log_tail as _daemon_log_tail,
    live_daemon_version as _live_daemon_version,
    resolve_daemon_bin,
    resolve_secretary_bin,
    restart_endpoint,
    restart_failure_message as _shared_restart_failure_message,
    session_states_text as _session_states_text,
    version_from_program,
)


#: The single global daemon's systemd user unit. Monkeypatch for tests.
UNIT_NAME = "browserwright-daemon.service"


class SystemdUnitError(Exception):
    """A systemd operation failed. ``exit_code`` is what the CLI returns."""

    def __init__(self, message: str, exit_code: int) -> None:
        super().__init__(message)
        self.exit_code = exit_code


def require_linux(verb: str) -> None:
    """Raise unless we're on Linux. ``verb`` names the offending subcommand."""
    if sys.platform.startswith("linux"):
        return
    raise SystemdUnitError(
        f"`{verb}` is Linux-only (systemd user unit); on macOS it is a "
        "LaunchAgent", 1)


def unit_dir() -> Path:
    """``${XDG_CONFIG_HOME:-~/.config}/systemd/user`` — where systemd looks."""
    base = os.environ.get("XDG_CONFIG_HOME")
    root = Path(base) if base else Path.home() / ".config"
    return root / "systemd" / "user"


def unit_path() -> Path:
    return unit_dir() / UNIT_NAME


def is_installed() -> bool:
    return unit_path().exists()


def _stdout_path() -> str:
    return os.path.join(os.path.expanduser(LOG_DIR),
                        "browserwright-daemon.stdout.log")


def _stderr_path() -> str:
    return os.path.join(os.path.expanduser(LOG_DIR),
                        "browserwright-daemon.stderr.log")


def _quote(value: str) -> str:
    """Quote one ExecStart/Environment token for systemd.

    systemd splits on whitespace with double-quote support, and treats ``%``
    (specifier) and ``$`` (variable expansion) specially everywhere — quoting
    does not disable those, so they are doubled first. Only tokens that need it
    are quoted, which keeps the common absolute-path case readable.
    """
    escaped = value.replace("%", "%%").replace("$", "$$")
    if escaped == "" or any(ch in escaped for ch in ' \t"\'\\'):
        escaped = '"' + escaped.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return escaped


def _split_quoted(raw: str) -> list[str]:
    """Inverse of :func:`_quote`: systemd's ExecStart tokenisation."""
    args: list[str] = []
    cur: list[str] = []
    in_quotes = False
    i = 0
    while i < len(raw):
        ch = raw[i]
        if ch == "\\" and i + 1 < len(raw):
            cur.append(raw[i + 1])
            i += 2
            continue
        if ch == '"':
            in_quotes = not in_quotes
            i += 1
            continue
        if ch.isspace() and not in_quotes:
            if cur:
                args.append("".join(cur))
                cur = []
            i += 1
            continue
        cur.append(ch)
        i += 1
    if cur:
        args.append("".join(cur))
    return [a.replace("%%", "%").replace("$$", "$") for a in args]


def build_unit(*, extension_port: int | None,
               facade_host: str | None = None,
               facade_port: int | None = None,
               takeover_port: int | None = None,
               takeover_host: str | None = None,
               takeover_public_url: str | None = None,
               secretary_bin: str | None = None,
               extra_env: dict[str, str] | None = None) -> str:
    """Emit the unit content. Pure: no filesystem side effects.

    Same serve arguments and PATH as the plist's ``ProgramArguments`` /
    ``EnvironmentVariables``. ``extra_env`` exists only so the real integration
    test can redirect the daemon's whole state into ``tmp_path``; production
    never passes it.
    """
    bin_path = resolve_daemon_bin()
    args = [bin_path, "serve"]
    if extension_port is not None:
        args += ["--extension-port", str(extension_port)]
    if facade_port is not None:
        args += ["--facade-port", str(facade_port)]
    if facade_host is not None:
        args += ["--facade-host", str(facade_host)]
    if takeover_port is not None:
        args += ["--takeover-port", str(takeover_port)]
    if takeover_host is not None:
        args += ["--takeover-host", str(takeover_host)]
    if takeover_public_url is not None:
        args += ["--takeover-public-url", str(takeover_public_url)]
    if secretary_bin is not None:
        args += ["--secretary-bin", str(secretary_bin)]

    lines = [
        "[Unit]",
        "Description=browserwright daemon",
        # Ordering only (no Wants/Requires): on a desktop the daemon should
        # start after the graphical session imports DISPLAY/WAYLAND into the
        # user manager's environment, so launching Chrome finds them. On a
        # headless host the target is simply inactive and the ordering is a
        # no-op. WantedBy stays default.target so it starts without a session.
        "After=graphical-session.target",
        "",
        "[Service]",
        "ExecStart=" + " ".join(_quote(a) for a in args),
        f"Environment=PATH={_quote(_ENV_PATH)}",
    ]
    for key, value in (extra_env or {}).items():
        lines.append(f"Environment={_quote(f'{key}={value}')}")
    lines += [
        "WorkingDirectory=%h",
        f"StandardOutput=append:{_stdout_path()}",
        f"StandardError=append:{_stderr_path()}",
        # ADR-0013: a daemon replacement keeps resident executors alive — the
        # restart path hands them to the replacement daemon. Executors are
        # setsid'd children in their own process group, so systemd's default
        # `KillMode=control-group` would SIGKILL all of them on stop/restart.
        # `KillMode=process` signals only the main process, matching launchd
        # (which signals the job's process, not its children).
        "KillMode=process",
        # Mirror launchd's KeepAlive exactly: revive after a clean exit
        # (`SuccessfulExit=true`) and after a signal death (`Crashed=true`), but
        # NOT after a plain exit 1. `Restart=always` covers the first two;
        # `RestartPreventExitStatus=1` carves out exit 1, which is exactly
        # `serve`'s "already running (pid N)" self-deferral (listener.py) — the
        # one non-signal non-zero exit launchd deliberately does not revive
        # (issue #39/#57). Crash-loops are still prevented at the `serve` layer
        # (stale-port reclaim, issue #15 2.2).
        "Restart=always",
        "RestartPreventExitStatus=1",
        "RestartSec=5s",
        "",
        "[Install]",
        "WantedBy=default.target",
        "",
    ]
    return "\n".join(lines)


def systemctl(*args: str) -> tuple[int, str, str]:
    """Run ``systemctl --user <args>``; return ``(rc, stdout, stderr)``.

    A missing binary or a hung call comes back as ``(-1, "", <reason>)`` rather
    than an exception — every caller treats "systemctl didn't work" as an
    ordinary failure branch.
    """
    import subprocess

    try:
        proc = subprocess.run(["systemctl", "--user", *args],
                              capture_output=True, text=True, timeout=20)
        return proc.returncode, proc.stdout, proc.stderr
    except (OSError, subprocess.SubprocessError) as e:
        return -1, "", str(e)


def _execstart_args(path: Path) -> list[str] | None:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    for line in text.splitlines():
        if line.startswith("ExecStart="):
            return _split_quoted(line[len("ExecStart="):].strip())
    return None


def unit_program(path: Path) -> str | None:
    """``ExecStart``'s first token from an installed unit, or None."""
    args = _execstart_args(path)
    return args[0] if args else None


def unit_serve_args(path: Path) -> dict:
    """The ``--extension-port`` / ``--facade-*`` / ``--takeover-*`` values
    an installed unit passes to ``serve`` (ADR-0012 rule 3).

    ``install --force`` with no flags must carry these forward, or the tailnet
    bind / takeover config that remote use depends on silently disappears. An
    unreadable unit yields ``{}``.
    """
    args = _execstart_args(path)
    if not args:
        return {}
    out: dict = {}
    names = {"--extension-port": "extension_port",
             "--facade-port": "facade_port",
             "--facade-host": "facade_host",
             "--takeover-port": "takeover_port",
             "--takeover-host": "takeover_host",
             "--takeover-public-url": "takeover_public_url",
             "--secretary-bin": "secretary_bin"}
    int_keys = frozenset({"extension_port", "facade_port", "takeover_port"})
    for i, arg in enumerate(args):
        key = names.get(arg)
        if key and i + 1 < len(args):
            raw = args[i + 1]
            out[key] = int(raw) if key in int_keys and raw.isdigit() else raw
    return out


def expected_version(path: Path, fallback: str) -> str:
    """The version the *unit's own* binary reports (see launchagent)."""
    return version_from_program(unit_program(path), fallback)


def install(*, extension_port: int | None,
            facade_host: str | None = None,
            facade_port: int | None = None,
            takeover_port: int | None = None,
            takeover_host: str | None = None,
            takeover_public_url: str | None = None,
            secretary_bin: str | None = None,
            force: bool = False,
            extra_env: dict[str, str] | None = None) -> dict:
    """Write the unit and ``systemctl --user enable --now`` it."""
    require_linux("install")
    path = unit_path()
    if path.exists() and not force:
        raise SystemdUnitError(
            f"{path} already exists. Use --force to replace.", 1)
    carried: dict = {}
    # `--facade-host ""` (and `--takeover-host ""` / `--takeover-public-url ""`)
    # are the explicit way back to defaults, exactly as in the plist path.
    reset_host = facade_host is not None and str(facade_host).strip() == ""
    if reset_host:
        facade_host = None
    reset_takeover_host = takeover_host is not None and str(takeover_host).strip() == ""
    if reset_takeover_host:
        takeover_host = None
    reset_takeover_pub = (
        takeover_public_url is not None and str(takeover_public_url).strip() == ""
    )
    if reset_takeover_pub:
        takeover_public_url = None
    reset_secretary_bin = secretary_bin is not None and str(secretary_bin).strip() == ""
    if reset_secretary_bin:
        secretary_bin = None
    if path.exists():
        previous = unit_serve_args(path)
        if extension_port is None and "extension_port" in previous:
            extension_port = previous["extension_port"]
            carried["extension_port"] = extension_port
        if facade_host is None and not reset_host and "facade_host" in previous:
            facade_host = previous["facade_host"]
            carried["facade_host"] = facade_host
        if facade_port is None and "facade_port" in previous:
            facade_port = previous["facade_port"]
            carried["facade_port"] = facade_port
        if takeover_port is None and "takeover_port" in previous:
            takeover_port = previous["takeover_port"]
            carried["takeover_port"] = takeover_port
        if takeover_host is None and not reset_takeover_host and "takeover_host" in previous:
            takeover_host = previous["takeover_host"]
            carried["takeover_host"] = takeover_host
        if takeover_public_url is None and not reset_takeover_pub and "takeover_public_url" in previous:
            takeover_public_url = previous["takeover_public_url"]
            carried["takeover_public_url"] = takeover_public_url
        if secretary_bin is None and not reset_secretary_bin and "secretary_bin" in previous:
            secretary_bin = previous["secretary_bin"]
            carried["secretary_bin"] = secretary_bin
    if secretary_bin is None and not reset_secretary_bin:
        secretary_bin = resolve_secretary_bin()

    path.parent.mkdir(parents=True, exist_ok=True)
    os.makedirs(os.path.expanduser(LOG_DIR), exist_ok=True)
    content = build_unit(extension_port=extension_port,
                         facade_host=facade_host,
                         facade_port=facade_port,
                         takeover_port=takeover_port,
                         takeover_host=takeover_host,
                         takeover_public_url=takeover_public_url,
                         secretary_bin=secretary_bin,
                         extra_env=extra_env)
    # --force over an existing unit: stop it first so the new ExecStart is what
    # runs (enable alone leaves an already-active unit on its old argv).
    if path.exists():
        systemctl("stop", UNIT_NAME)
    path.write_text(content, encoding="utf-8")
    systemctl("daemon-reload")
    rc, _, err = systemctl("enable", "--now", UNIT_NAME)
    if rc != 0:
        # Roll back so a re-run isn't blocked by "already exists".
        path.unlink(missing_ok=True)
        systemctl("daemon-reload")
        raise SystemdUnitError(
            f"systemctl --user enable --now failed: {err.strip()}", 3)
    payload = {
        "ok": True,
        "service": "systemd",
        "unit": str(path),
        "extension_port": extension_port,
        "facade_host": facade_host,
        "facade_port": facade_port,
        "takeover_port": takeover_port,
        "takeover_host": takeover_host,
        "takeover_public_url": takeover_public_url,
        "secretary_bin": secretary_bin,
    }
    if carried:
        payload["carried_from_previous_unit"] = carried
    return payload


def uninstall() -> dict:
    """``systemctl --user disable --now`` and remove the unit. Idempotent."""
    require_linux("uninstall")
    path = unit_path()
    if not path.exists():
        return {"ok": False, "reason": "no systemd unit installed"}
    rc, _, err = systemctl("disable", "--now", UNIT_NAME)
    # Even when disable fails (e.g. it wasn't loaded) we still remove the unit:
    # the user asked for it gone, and leaving it would start again next login.
    path.unlink()
    systemctl("daemon-reload")
    payload = {"ok": True, "removed": str(path)}
    if rc != 0 and err.strip():
        payload["disable_warning"] = err.strip()
    return payload


def job_state() -> dict:
    """``{"loaded": bool, "pid": int | None, "state": str | None}`` for our unit.

    ``MainPID`` is ``0`` when nothing is running — the distinction the restart
    verification depends on.
    """
    rc, out, _err = systemctl(
        "show", "-p", "MainPID", "-p", "ActiveState", UNIT_NAME)
    if rc != 0:
        return {"loaded": False, "pid": None, "state": None}
    pid: int | None = None
    state: str | None = None
    for line in out.splitlines():
        key, _, value = line.partition("=")
        value = value.strip()
        if key == "MainPID":
            try:
                raw = int(value)
            except ValueError:
                pid = None
            else:
                pid = raw if raw > 0 else None
        elif key == "ActiveState":
            state = value or None
    return {"loaded": True, "pid": pid, "state": state}


def restart(cfg, *, force: bool = False, timeout: float = 5.0) -> dict:
    """Replace the running daemon with the unit's, and *prove* it.

    The contract is the LaunchAgent restart's (issue #57): after the bounce, a
    different ``MainPID`` answers and ``/__status__`` reports the version the
    unit's own binary reports. With no unit installed Linux falls back to the
    same CLI-owned path the launchd module uses (ADR-0012 rule 7).

    Unlike launchd, ``systemctl --user restart`` stops the incumbent
    synchronously before starting the replacement, so there is no live
    incumbent for a new ``serve`` to defer to on the normal path. (If one is
    ever seen, ``RestartPreventExitStatus=1`` means its exit-1 self-deferral is
    not relaunched every 5 s — see :func:`build_unit`.) That is why this does
    not call :func:`_stop_incumbent`; it still hands the incumbent's executors
    to the replacement first, exactly like the launchd path (ADR-0013).
    """
    require_linux("restart")
    path = unit_path()
    systemd_owned = path.exists()

    from . import restart_guard
    from .. import __version__
    want = expected_version(path, __version__) if systemd_owned else __version__

    # ADR-0013 rule 5: restart is gated on DIAGNOSIS, not on session count.
    if not force:
        from .. import daemon_lifecycle

        verdict = daemon_lifecycle.diagnose(
            confirm=True, endpoint=restart_endpoint(cfg),
            expected_version=want)
        if verdict.healthy:
            states = _session_states_text(cfg)
            raise SystemdUnitError(
                f"refusing to restart: {verdict.detail}. A healthy daemon "
                "is not what is wrong.\n"
                f"{states}"
                "For a broken session run `browserwright recover --session "
                "<id>`; `browserwright doctor` names the broken layer.", 4)
    activity = restart_guard.probe(cfg)
    if activity.blocked and not force:
        detail = "\n".join(f"  - {r}" for r in activity.reasons)
        raise SystemdUnitError(
            "refusing to restart: the daemon needs replacement but is in use; "
            "interrupting a mid-call session is not automatic.\n"
            f"{detail}\n"
            "Wait for the calls to finish (`browserwright-daemon activity`), "
            "then run the command again. A forced interruption is a human "
            "decision, not a recovery instruction.", 4)

    if not systemd_owned:
        return _restart_cli_owned(cfg, want=want, force=force,
                                  timeout=timeout, activity=activity)

    before = job_state()
    from . import _ipc
    _ipc.log_lifecycle(
        "restart", pid_before=before.get("pid"), forced=bool(force),
        initiator=_ipc.describe_initiator("restart"))
    incumbent_pid = before.get("pid")
    if isinstance(incumbent_pid, int):
        _ipc.request_executor_handoff(incumbent_pid)

    rc, _, err = systemctl("restart", UNIT_NAME)
    if rc != 0:
        raise SystemdUnitError(
            f"systemctl --user restart failed: {err.strip()}", 3)

    deadline = time.monotonic() + max(timeout, 1.0)
    last: dict = {}
    live_version: str | None = None
    while time.monotonic() < deadline:
        last = job_state()
        pid = last.get("pid")
        if pid is not None and pid != before.get("pid"):
            live_version = _live_daemon_version(cfg)
            if live_version == want:
                return {
                    "ok": True,
                    "restarted": str(path),
                    "owner": "systemd",
                    "pid_before": before.get("pid"),
                    "pid_after": pid,
                    "daemon_version": live_version,
                    "stopped_incumbent": None,
                    "forced": bool(force),
                    "interrupted": list(activity.reasons) if force else [],
                }
        time.sleep(0.2)

    raise SystemdUnitError(_restart_failure_message(
        before=before, after=last, live_version=live_version,
        expected=want, timeout=timeout), 3)


def _restart_failure_message(*, before: dict, after: dict,
                             live_version: str | None,
                             expected: str, timeout: float) -> str:
    """Name the specific way the SYSTEMD restart failed; shared text in common."""
    return _shared_restart_failure_message(
        before=before, after=after, live_version=live_version,
        expected=expected, timeout=timeout,
        not_loaded=("restart failed: the systemd user unit is not loaded after "
                    "`systemctl --user restart`. Re-run "
                    "`browserwright-daemon install --force`."),
        no_pid_template=("restart failed: the unit is loaded but has no "
                         "running process (state={state!r}). The daemon exited "
                         "on startup;{hint}"),
        log_tail=_daemon_log_tail,
    )


# Re-exported for callers that want the daemon binary without importing the
# launchd module by name.
__all__ = [
    "UNIT_NAME", "SystemdUnitError", "require_linux", "unit_dir", "unit_path",
    "is_installed", "build_unit", "systemctl", "unit_program",
    "unit_serve_args", "expected_version", "install", "uninstall", "job_state",
    "restart", "resolve_daemon_bin",
]
