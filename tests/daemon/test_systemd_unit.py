"""Linux systemd-user integration — the fast-gate half.

These run on every OS: the code under test is pure string building plus a
scriptable ``systemctl`` and ``job_state`` stand-in, exactly the shape of
``test_issue57_restart_verification.py``'s ``harness`` for launchd. The one
test that needs a real ``systemd-analyze`` is skipped off Linux.

The real-service round trip lives in ``test_systemd_real.py`` (marker
``systemd``, opt-in via ``mise run test:systemd``).
"""
from __future__ import annotations

import shutil
import subprocess
import sys

import pytest

from browserwright.daemon import __version__ as INSTALLED
from browserwright.daemon import systemd_unit
from browserwright.daemon.restart_guard import Activity
from browserwright.daemon.systemd_unit import SystemdUnitError


STALE = f"{INSTALLED}-stale"


class _Cfg:
    """Only the sliver of Config that ``restart()`` touches."""

    facade_host = "127.0.0.1"

    def resolved_facade_port(self) -> int:
        return 19990


class _NoSleepClock:
    """monotonic that advances only when someone sleeps — keeps tests instant."""

    def __init__(self) -> None:
        self._t = 0.0

    def monotonic(self) -> float:
        return self._t

    def sleep(self, seconds: float) -> None:
        self._t += seconds


# ---- build_unit ------------------------------------------------------------
#
# Pure content assertions. `resolve_daemon_bin` is pinned so the test never
# depends on what is installed on the host.


def test_build_unit_has_serve_args_path_and_restart_policy(monkeypatch):
    monkeypatch.setattr(
        systemd_unit, "resolve_daemon_bin",
        lambda: "/usr/local/bin/browserwright-daemon")
    text = systemd_unit.build_unit(
        extension_port=29999, facade_host="0.0.0.0", facade_port=29990)

    assert "ExecStart=/usr/local/bin/browserwright-daemon serve " \
           "--extension-port 29999 --facade-port 29990 --facade-host 0.0.0.0" \
           in text
    # The same fixed PATH the LaunchAgent uses: LaunchAgents and systemd user
    # units alike inherit almost nothing, and the daemon spawns Chrome.
    assert "Environment=PATH=/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin" in text
    assert "WorkingDirectory=%h" in text
    assert "Restart=always" in text
    assert "RestartSec=" in text
    assert "After=default.target" in text
    assert "WantedBy=default.target" in text
    stdout = systemd_unit._stdout_path()
    stderr = systemd_unit._stderr_path()
    assert f"StandardOutput=append:{stdout}" in text
    assert f"StandardError=append:{stderr}" in text


def test_build_unit_omits_flags_that_were_not_given(monkeypatch):
    monkeypatch.setattr(systemd_unit, "resolve_daemon_bin",
                        lambda: "/usr/bin/browserwright-daemon")
    text = systemd_unit.build_unit(extension_port=None)
    assert "ExecStart=/usr/bin/browserwright-daemon serve\n" in text
    assert "--extension-port" not in text
    assert "--facade-port" not in text
    assert "--facade-host" not in text


def test_build_unit_quotes_paths_with_spaces(monkeypatch, tmp_path):
    monkeypatch.setattr(systemd_unit, "resolve_daemon_bin",
                        lambda: "/opt/my daemons/browserwright-daemon")
    text = systemd_unit.build_unit(extension_port=None)
    assert 'ExecStart="/opt/my daemons/browserwright-daemon" serve' in text
    # And the quoted path round-trips, which is what `--force` carry-forward
    # and `expected_version` parse.
    unit = tmp_path / systemd_unit.UNIT_NAME
    unit.write_text(text)
    assert systemd_unit.unit_program(unit) == \
        "/opt/my daemons/browserwright-daemon"


def test_build_unit_extra_env_is_appended(monkeypatch):
    monkeypatch.setattr(systemd_unit, "resolve_daemon_bin",
                        lambda: "/usr/bin/browserwright-daemon")
    text = systemd_unit.build_unit(
        extension_port=None,
        extra_env={"BS_HOME": "/tmp/bs home/x", "XDG_RUNTIME_DIR": "/run/x"})
    assert 'Environment="BS_HOME=/tmp/bs home/x"' in text
    assert "Environment=XDG_RUNTIME_DIR=/run/x" in text


def test_unit_serve_args_round_trips(monkeypatch, tmp_path):
    monkeypatch.setattr(systemd_unit, "resolve_daemon_bin",
                        lambda: "/usr/bin/browserwright-daemon")
    unit = tmp_path / systemd_unit.UNIT_NAME
    unit.write_text(systemd_unit.build_unit(
        extension_port=29999, facade_host="100.72.20.32", facade_port=29990))
    assert systemd_unit.unit_serve_args(unit) == {
        "extension_port": 29999,
        "facade_host": "100.72.20.32",
        "facade_port": 29990,
    }


# ---- install / uninstall ---------------------------------------------------


@pytest.fixture
def fake_systemctl(monkeypatch, tmp_path):
    """Point the module at a throwaway unit path and record systemctl calls."""
    unit = tmp_path / systemd_unit.UNIT_NAME
    calls: list[tuple] = []
    rc_state = {"rc": 0, "err": ""}

    monkeypatch.setattr(systemd_unit, "unit_path", lambda: unit)
    monkeypatch.setattr(systemd_unit, "require_linux", lambda verb: None)
    monkeypatch.setattr(systemd_unit, "resolve_daemon_bin",
                        lambda: "/usr/bin/browserwright-daemon")
    monkeypatch.setattr(systemd_unit.os.path, "expanduser",
                        lambda p: str(tmp_path / "home" / p.removeprefix("~/")))

    def fake(*args):
        calls.append(args)
        return rc_state["rc"], "", rc_state["err"]

    monkeypatch.setattr(systemd_unit, "systemctl", fake)
    return {"unit": unit, "calls": calls, "rc": rc_state}


def test_install_refuses_an_existing_unit_without_force(fake_systemctl):
    fake_systemctl["unit"].write_text("present")
    with pytest.raises(SystemdUnitError) as e:
        systemd_unit.install(extension_port=None)
    assert "already exists" in str(e.value)
    assert e.value.exit_code == 1
    assert fake_systemctl["calls"] == []


def test_install_writes_reloads_and_enables(fake_systemctl):
    report = systemd_unit.install(extension_port=29999)
    assert report["ok"] is True
    assert report["service"] == "systemd"
    assert report["unit"] == str(fake_systemctl["unit"])
    assert fake_systemctl["unit"].exists()
    assert fake_systemctl["calls"] == [
        ("daemon-reload",),
        ("enable", "--now", systemd_unit.UNIT_NAME),
    ]


def test_install_force_carries_forward_serve_args(fake_systemctl):
    """ADR-0012 rule 3, systemd shape: a regeneration with no flags keeps the
    installed unit's bind config; explicit flags override; an empty
    ``--facade-host`` is the way back to loopback."""
    unit = fake_systemctl["unit"]
    systemd_unit.install(extension_port=None, facade_host="100.72.20.32",
                         facade_port=29990)
    assert "--facade-host 100.72.20.32" in unit.read_text()

    again = systemd_unit.install(extension_port=None, force=True)
    assert again["facade_host"] == "100.72.20.32"
    assert again["facade_port"] == 29990
    assert "--facade-host 100.72.20.32" in unit.read_text()

    override = systemd_unit.install(extension_port=None,
                                    facade_host="127.0.0.1", force=True)
    assert override["facade_host"] == "127.0.0.1"
    assert "--facade-host 100.72.20.32" not in unit.read_text()

    reset = systemd_unit.install(extension_port=None, facade_host="", force=True)
    assert reset["facade_host"] is None
    assert "--facade-host" not in unit.read_text()


def test_install_rolls_back_the_unit_when_enable_fails(fake_systemctl):
    fake_systemctl["rc"]["rc"] = 9
    fake_systemctl["rc"]["err"] = "enable failed"
    with pytest.raises(SystemdUnitError) as e:
        systemd_unit.install(extension_port=None)
    assert e.value.exit_code == 3
    assert "enable failed" in str(e.value)
    assert not fake_systemctl["unit"].exists()


def test_uninstall_disables_removes_and_reloads(fake_systemctl):
    fake_systemctl["unit"].write_text("present")
    report = systemd_unit.uninstall()
    assert report["ok"] is True
    assert report["removed"] == str(fake_systemctl["unit"])
    assert not fake_systemctl["unit"].exists()
    assert fake_systemctl["calls"] == [
        ("disable", "--now", systemd_unit.UNIT_NAME),
        ("daemon-reload",),
    ]


def test_uninstall_is_idempotent(fake_systemctl):
    report = systemd_unit.uninstall()
    assert report["ok"] is False
    assert "no systemd unit installed" in report["reason"]
    assert fake_systemctl["calls"] == []


# ---- restart verification --------------------------------------------------


@pytest.fixture
def harness(monkeypatch, tmp_path):
    """Wire ``restart()`` up to scriptable systemd + daemon stand-ins.

    ``job_pids`` is consumed one entry per ``job_state()`` call after the
    bounce, so a test can say "pid never changes" or "pid changes on the third
    poll" — the same shape as the launchd harness.
    """
    unit = tmp_path / systemd_unit.UNIT_NAME
    unit.write_text("[Service]\nExecStart=/bin/true serve\n")
    monkeypatch.setattr(systemd_unit, "unit_path", lambda: unit)
    monkeypatch.setattr(systemd_unit, "require_linux", lambda verb: None)
    monkeypatch.setattr(systemd_unit, "time", _NoSleepClock())

    state = {
        "calls": [],
        "job_pids": [222],
        "live_version": INSTALLED,
        "activity": Activity(blocked=False, determinate=True, reasons=[]),
    }

    def fake_systemctl(*args):
        state["calls"].append(args)
        return 0, "", ""

    def fake_job_state():
        if not state["calls"]:
            return {"loaded": True, "pid": 111, "state": "active"}
        pids = state["job_pids"]
        pid = pids.pop(0) if len(pids) > 1 else pids[0]
        return {"loaded": True, "pid": pid,
                "state": "active" if pid is not None else "inactive"}

    monkeypatch.setattr(systemd_unit, "systemctl", fake_systemctl)
    monkeypatch.setattr(systemd_unit, "job_state", fake_job_state)
    monkeypatch.setattr(systemd_unit, "_live_daemon_version",
                        lambda cfg: state["live_version"])
    monkeypatch.setattr("browserwright.daemon.restart_guard.probe",
                        lambda cfg, **kw: state["activity"])
    return state


def test_restart_succeeds_only_on_new_pid_and_matching_version(harness):
    harness["job_pids"] = [222]
    report = systemd_unit.restart(_Cfg(), timeout=2.0)

    assert report["ok"] is True
    assert report["owner"] == "systemd"
    assert report["pid_before"] == 111
    assert report["pid_after"] == 222
    assert report["daemon_version"] == INSTALLED
    assert harness["calls"] == [("restart", systemd_unit.UNIT_NAME)]


def test_restart_fails_when_the_pid_never_changes(harness):
    harness["job_pids"] = [111]
    with pytest.raises(SystemdUnitError) as e:
        systemd_unit.restart(_Cfg(), timeout=1.0)
    assert "unchanged" in str(e.value)
    assert e.value.exit_code == 3


def test_restart_fails_when_nothing_is_running(harness):
    harness["job_pids"] = [None]
    with pytest.raises(SystemdUnitError) as e:
        systemd_unit.restart(_Cfg(), timeout=1.0)
    msg = str(e.value)
    assert "no running process" in msg
    assert e.value.exit_code == 3


def test_restart_fails_when_the_live_daemon_reports_the_old_version(harness):
    harness["job_pids"] = [222]
    harness["live_version"] = STALE
    with pytest.raises(SystemdUnitError) as e:
        systemd_unit.restart(_Cfg(), timeout=1.0)
    msg = str(e.value)
    assert STALE in msg and INSTALLED in msg
    assert "#44 B" in msg
    assert e.value.exit_code == 3


def test_restart_fails_when_nothing_answers_status(harness):
    harness["job_pids"] = [222]
    harness["live_version"] = None
    with pytest.raises(SystemdUnitError) as e:
        systemd_unit.restart(_Cfg(), timeout=1.0)
    assert "nothing answered" in str(e.value)


def test_restart_refuses_while_someone_is_working(harness):
    harness["activity"] = Activity(
        blocked=True, determinate=True, reasons=["executor(s) running: 7"])
    with pytest.raises(SystemdUnitError) as e:
        systemd_unit.restart(_Cfg(), timeout=1.0)
    assert "refusing to restart" in str(e.value)
    assert e.value.exit_code == 4
    assert harness["calls"] == []


def test_force_overrides_the_gate_and_reports_what_it_broke(harness):
    harness["activity"] = Activity(
        blocked=True, determinate=True, reasons=["executor(s) running: 7"])
    harness["job_pids"] = [222]
    report = systemd_unit.restart(_Cfg(), force=True, timeout=2.0)
    assert report["ok"] is True
    assert report["forced"] is True
    assert report["interrupted"] == ["executor(s) running: 7"]


def test_restart_without_a_unit_falls_back_to_the_cli_owned_path(
        harness, monkeypatch, tmp_path):
    """No unit is a supported owner (ADR-0012 rule 7): Linux keeps the same
    CLI-owned restart the launchd module uses."""
    monkeypatch.setattr(systemd_unit, "unit_path",
                        lambda: tmp_path / "absent.service")
    called = {}

    def fake_cli_owned(cfg, *, want, force, timeout, activity):
        called.update(want=want, force=force)
        return {"ok": True, "owner": "cli"}

    monkeypatch.setattr(systemd_unit, "_restart_cli_owned", fake_cli_owned)
    report = systemd_unit.restart(_Cfg(), force=True, timeout=2.0)
    assert report["owner"] == "cli"
    assert called["want"] == INSTALLED
    assert harness["calls"] == []


# ---- real syntax check -----------------------------------------------------


@pytest.mark.skipif(
    sys.platform != "linux" or shutil.which("systemd-analyze") is None,
    reason="systemd-analyze is Linux-only")
def test_generated_unit_passes_systemd_analyze(monkeypatch, tmp_path):
    """The unit we emit is valid as far as systemd's own parser is concerned."""
    monkeypatch.setattr(systemd_unit, "resolve_daemon_bin", lambda: "/bin/true")
    text = systemd_unit.build_unit(extension_port=29999, facade_port=29990)
    unit = tmp_path / systemd_unit.UNIT_NAME
    unit.write_text(text)

    proc = subprocess.run(
        ["systemd-analyze", "verify", "--user", str(unit)],
        capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, (
        f"systemd-analyze rejected the generated unit:\n{proc.stderr}\n{text}")
