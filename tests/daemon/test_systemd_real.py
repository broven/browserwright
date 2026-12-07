"""Linux systemd-user integration — the real thing.

Unlike ``test_systemd_unit.py`` this writes a throwaway unit into the user's
real ``~/.config/systemd/user`` (systemd --user does not read an alternate
directory), enables it, restarts it and removes it again. It is opt-in:

    mise run test:systemd          # = pytest -m systemd tests/daemon/test_systemd_real.py

Safety mirrors ``test_issue57_launchctl_semantics.py``: the unit name is
``bw-test-<random>.service`` — never ``browserwright-daemon.service`` — every
port is an ephemeral free port, the daemon's whole state (ledger, runtime dir,
cache, tmp) is redirected into ``tmp_path`` via ``Environment=`` lines, and the
fixture always ``disable --now`` + removes the unit in its teardown.
"""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
import uuid

import pytest

from browserwright.daemon import __version__ as INSTALLED
from browserwright.daemon import systemd_unit
from browserwright.daemon.config import load

pytestmark = [
    pytest.mark.systemd,
    pytest.mark.skipif(sys.platform != "linux",
                       reason="systemd user units are Linux-only"),
]


def _systemd_user_running() -> bool:
    # `systemd_unit.systemctl` and this probe both talk to the real user
    # manager, so use the real runtime dir even though the suite redirects
    # XDG_RUNTIME_DIR for the test process (see the `isolated` fixture).
    env = dict(os.environ)
    env["XDG_RUNTIME_DIR"] = f"/run/user/{os.getuid()}"
    try:
        proc = subprocess.run(
            ["systemctl", "--user", "is-system-running"],
            capture_output=True, text=True, timeout=15, env=env)
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def _free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]
    finally:
        sock.close()


def _wait(predicate, timeout: float):
    """Poll ``predicate`` until it returns a truthy value, or None on timeout."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.25)
    return None


@pytest.fixture(autouse=True)
def _explicit_selection(request):
    """Never run as a side effect of ``pytest tests/daemon``."""
    mark_expr = request.config.getoption("-m") or ""
    if "systemd" not in mark_expr:
        pytest.skip("systemd integration -- opt in with `mise run test:systemd`")


@pytest.fixture
def isolated(monkeypatch, tmp_path):
    if not _systemd_user_running():
        pytest.skip("user systemd is not running")

    name = f"bw-test-{uuid.uuid4().hex[:12]}.service"
    monkeypatch.setattr(systemd_unit, "UNIT_NAME", name)

    extra_env = {
        "BS_HOME": str(tmp_path / "bs-home"),
        "XDG_RUNTIME_DIR": str(tmp_path / "runtime"),
        "XDG_CACHE_HOME": str(tmp_path / "cache"),
        "TMPDIR": str(tmp_path / "tmp"),
        "BD_TAKEOVER_PORT": "0",
    }
    for key, value in extra_env.items():
        monkeypatch.setenv(key, value)
    # `LOG_DIR` is a literal `~/.cache/browserwright-daemon/logs` (not
    # XDG-derived), and the suite refuses writes to the global install. Point
    # both the unit's log paths and the failure-report tail at tmp.
    logs = str(tmp_path / "logs")
    monkeypatch.setattr(systemd_unit, "LOG_DIR", logs)
    from browserwright.daemon import launchagent
    monkeypatch.setattr(launchagent, "LOG_DIR", logs)

    # The test process's XDG_RUNTIME_DIR stays redirected by the suite's global
    # isolation fixture (so `_rpc`/probes cannot reach the developer's daemon),
    # but `systemctl --user` must reach the real user manager. Give only the
    # systemctl wrapper the real runtime dir.
    real_runtime = f"/run/user/{os.getuid()}"

    def systemctl(*args):
        env = dict(os.environ)
        env["XDG_RUNTIME_DIR"] = real_runtime
        try:
            proc = subprocess.run(
                ["systemctl", "--user", *args],
                capture_output=True, text=True, timeout=30, env=env)
        except (OSError, subprocess.SubprocessError) as exc:
            return -1, "", str(exc)
        return proc.returncode, proc.stdout, proc.stderr

    monkeypatch.setattr(systemd_unit, "systemctl", systemctl)

    extension_port = _free_port()
    facade_port = _free_port()
    cfg = load(
        cli_extension_port=extension_port,
        cli_facade_port=facade_port,
        cli_facade_host="127.0.0.1",
        cli_config_path=str(tmp_path / "config.toml"),
    )

    unit = systemd_unit.unit_path()
    assert unit.name == name
    try:
        yield {
            "cfg": cfg,
            "unit": unit,
            "extension_port": extension_port,
            "facade_port": facade_port,
            "extra_env": extra_env,
        }
    finally:
        systemctl("disable", "--now", name)
        unit.unlink(missing_ok=True)
        systemctl("daemon-reload")


def test_install_restart_uninstall_roundtrip(isolated):
    unit = isolated["unit"]
    cfg = isolated["cfg"]

    report = systemd_unit.install(
        extension_port=isolated["extension_port"],
        facade_port=isolated["facade_port"],
        facade_host="127.0.0.1",
        extra_env=isolated["extra_env"],
    )
    assert report["ok"] is True
    assert unit.exists()
    assert "ExecStart=" in unit.read_text()

    # ADR-0013: stop/restart must signal only the main process, not the whole
    # control group (which would SIGKILL setsid'd resident executors).
    rc, out, err = systemd_unit.systemctl(
        "show", "-p", "KillMode", systemd_unit.UNIT_NAME)
    assert rc == 0, err
    assert "KillMode=process" in out

    state = _wait(
        lambda: (lambda s: s if s.get("pid") else None)(
            systemd_unit.job_state()),
        timeout=30)
    assert state is not None, "the unit never got a MainPID"
    pid_before = state["pid"]

    version = _wait(lambda: systemd_unit._live_daemon_version(cfg), timeout=30)
    assert version == INSTALLED, f"daemon reported version {version!r}"

    report = systemd_unit.restart(cfg, force=True, timeout=40)
    assert report["ok"] is True
    assert report["owner"] == "systemd"
    assert report["pid_after"] != pid_before
    assert report["daemon_version"] == INSTALLED

    removed = systemd_unit.uninstall()
    assert removed["ok"] is True
    assert not unit.exists()
    assert _wait(lambda: systemd_unit.job_state()["pid"] is None, timeout=30), \
        "the daemon process outlived uninstall"
