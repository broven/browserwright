"""Integration tests for per-session ``--no-human-input``, ``session new --json``,
MCP ``session_new`` ``human_input``, skill positioning, and bounded first-bind pump.
"""
from __future__ import annotations

import json
import os
import stat
import time
from types import SimpleNamespace

import pytest

from browserwright import cli, daemon_lifecycle, session_create, session_registry as reg
from browserwright.daemon_url import DaemonEndpoint
from browserwright.mcp.handlers import handle_session_new
from browserwright.mcp.tools import TOOL_METADATA
from browserwright.repl import playwright_handle as ph


def _fake_up_verdict(url: str = "http://127.0.0.1:19990") -> daemon_lifecycle.DaemonVerdict:
    return daemon_lifecycle.DaemonVerdict(
        state=daemon_lifecycle.UP,
        endpoint=DaemonEndpoint(url=url, explicit=False, source="default"),
        detail="up",
        installed="0.0.0",
        pid=12345,
        version="0.0.0",
    )


def _run_cli(argv: list[str]) -> int:
    try:
        rc = cli.main(argv)
        return 0 if rc is None else int(rc)
    except SystemExit as exc:
        return int(exc.code or 0)


@pytest.fixture
def isolated_ledger(tmp_path, monkeypatch):
    bs_home = tmp_path / "bs_home"
    monkeypatch.setenv("BS_HOME", str(bs_home))
    monkeypatch.setattr(
        daemon_lifecycle, "ensure",
        lambda _reason, **_kw: _fake_up_verdict(),
    )
    return bs_home


def test_session_new_default_is_human_input_true_and_no_human_input_persists(
    isolated_ledger, capsys
):
    rc1 = _run_cli(["session", "new", "--backend=cdp", "--create", "--name=default-s"])
    assert rc1 == 0
    out1 = capsys.readouterr()
    sid1 = out1.out.strip()
    assert "(human_input=off)" not in out1.err
    assert reg.get(sid1)["human_input"] is True

    rc2 = _run_cli([
        "session", "new", "--backend=cdp", "--create",
        "--name=fast-s", "--no-human-input",
    ])
    assert rc2 == 0
    out2 = capsys.readouterr()
    sid2 = out2.out.strip()
    assert "(human_input=off)" in out2.err
    assert reg.get(sid2)["human_input"] is False


def test_session_new_reuse_respects_human_input_mode(isolated_ledger):
    # First allocate a default (human_input=True) session.
    default_s = session_create.new(
        backend="cdp", create=True, name="shared-label")
    assert default_s.human_input is True

    # Requesting --reuse --no-human-input must NOT hand back the default session.
    fast_s = session_create.new(
        backend="cdp", create=True, name="shared-label",
        reuse=True, human_input=False)
    assert fast_s.reused is False
    assert fast_s.id != default_s.id
    assert fast_s.human_input is False

    # A second --reuse --no-human-input reuses the fast session.
    fast_again = session_create.new(
        backend="cdp", create=True, name="shared-label",
        reuse=True, human_input=False)
    assert fast_again.reused is True
    assert fast_again.id == fast_s.id
    assert fast_again.human_input is False

    # And --reuse with default human_input=True still reuses the default one.
    default_again = session_create.new(
        backend="cdp", create=True, name="shared-label",
        reuse=True, human_input=True)
    assert default_again.reused is True
    assert default_again.id == default_s.id


def test_legacy_ledger_row_without_human_input_defaults_to_true(isolated_ledger):
    sid = reg.allocate(backend="extension", owner="attach", name="legacy-row")
    ledger_path = isolated_ledger / "sessions" / "ledger.json"
    data = json.loads(ledger_path.read_text())
    data["sessions"][sid].pop("human_input", None)
    ledger_path.write_text(json.dumps(data))

    rec = reg.get(sid)
    assert "human_input" not in rec
    assert reg.human_input_enabled(rec) is True

    # Reuse with default human_input=True matches the legacy row;
    # reuse with human_input=False allocates a new row.
    reused = session_create.new(
        backend="extension", name="legacy-row", reuse=True, human_input=True)
    assert reused.reused is True
    assert reused.id == sid
    assert reused.human_input is True

    fresh = session_create.new(
        backend="extension", name="legacy-row", reuse=True, human_input=False)
    assert fresh.reused is False
    assert fresh.id != sid


def test_session_new_json_output_shape_and_credential_safety(
    isolated_ledger, capsys
):
    secret_token = "SUPER_SECRET_TOKEN_98765"
    rc = _run_cli([
        "session", "new",
        "--backend=cdp",
        f"--attach=wss://user:{secret_token}@cloud.example.com/cdp?token={secret_token}",
        "--name=cloud-fast",
        "--no-human-input",
        "--json",
    ])
    assert rc == 0
    captured = capsys.readouterr()
    # Single-line valid JSON on stdout, zero leaked credentials.
    lines = [ln for ln in captured.out.splitlines() if ln.strip()]
    assert len(lines) == 1
    payload = json.loads(lines[0])
    assert payload == {
        "backend": "cdp",
        "cdp_url": f"ws://127.0.0.1:19990/cdp?session={payload['session_id']}",
        "daemon_detail": "up",
        "daemon_up": True,
        "daemon_url": "http://127.0.0.1:19990",
        "human_input": False,
        "name": "cloud-fast",
        "reused": False,
        "session_id": payload["session_id"],
    }
    assert secret_token not in captured.out
    assert secret_token not in captured.err

    ledger_path = isolated_ledger / "sessions" / "ledger.json"
    mode = stat.S_IMODE(os.stat(ledger_path).st_mode)
    assert mode == 0o600


def test_session_new_no_human_input_extension_and_mcp_parity(
    isolated_ledger, capsys
):
    rc = _run_cli([
        "session", "new", "--backend=extension",
        "--name=ext-fast", "--no-human-input", "--json",
    ])
    assert rc == 0
    ext_payload = json.loads(capsys.readouterr().out)
    assert ext_payload["backend"] == "extension"
    assert ext_payload["human_input"] is False
    assert reg.get(ext_payload["session_id"])["human_input"] is False

    # MCP schema exposes optional human_input boolean and outputSchema includes it.
    tool = next(t for t in TOOL_METADATA if t["name"] == "session_new")
    assert tool["inputSchema"]["properties"]["human_input"]["type"] == "boolean"
    assert tool["outputSchema"]["properties"]["human_input"]["type"] == "boolean"

    outcome_default = handle_session_new({
        "backend": "cdp", "create": True, "name": "mcp-default",
    })
    assert outcome_default.is_error is False
    assert outcome_default.structured["human_input"] is True
    assert reg.get(outcome_default.structured["session_id"])["human_input"] is True

    outcome_fast = handle_session_new({
        "backend": "cdp", "create": True, "name": "mcp-fast",
        "human_input": False,
    })
    assert outcome_fast.is_error is False
    assert outcome_fast.structured["human_input"] is False
    assert reg.get(outcome_fast.structured["session_id"])["human_input"] is False


@pytest.mark.parametrize("bad_args", [
    ["--no-human-input=garbage"],
    ["--no-human-input", "garbage"],
    ["--no-human-input=false"],
    ["--no-human-input", "false"],
    ["--json=garbage"],
    ["--json", "false"],
])
def test_session_new_rejects_invalid_values_for_boolean_flags_without_writing_ledger(
    isolated_ledger, capsys, bad_args
):
    rc = _run_cli([
        "session", "new", "--backend=cdp", "--create", "--name=bad-flag",
        *bad_args,
    ])
    assert rc == 1
    captured = capsys.readouterr()
    assert "boolean flag" in captured.err
    assert reg.list_all() == []


def test_print_skill_states_agent_positioning_and_no_human_input(capsys):
    rc = _run_cli(["--print-skill"])
    assert rc == 0
    doc = capsys.readouterr().out
    lower = doc.lower()
    assert "not** a project e2e test framework" in lower or "not a project e2e test framework" in lower
    assert "playwright" in lower
    assert "--no-human-input" in doc


def test_wait_for_target_page_bounds_pump_slice_avoiding_full_budget_stall(monkeypatch):
    """Regression: if a page is already materialized in ``context.pages`` when
    its first readiness probe transiently fails, ``expect_page`` must NOT sleep
    for the entire 10s bind budget waiting for a second page event that will
    never arrive.
    """
    pump_timeouts_ms: list[float] = []
    probe_calls = 0

    class _FakeExpectPage:
        def __init__(self, timeout_ms: float):
            pump_timeouts_ms.append(timeout_ms)

        def __enter__(self):
            return SimpleNamespace(value=None)

        def __exit__(self, *_args):
            return False

    fake_page = SimpleNamespace(url="http://127.0.0.1:9999/")
    fake_context = SimpleNamespace(
        pages=[fake_page],
        expect_page=lambda timeout: _FakeExpectPage(timeout),
    )

    def _flaky_page_for_target(context, sess, target_id, hint_url):
        nonlocal probe_calls
        probe_calls += 1
        # Fails initial check and post-announce check, succeeds after first pump.
        return fake_page if probe_calls >= 3 else None

    monkeypatch.setattr(ph, "page_for_target", _flaky_page_for_target)
    monkeypatch.setattr(ph, "_wait_for_session_announce", lambda _s, timeout: True)

    started = time.monotonic()
    found = ph._wait_for_target_page(
        fake_context, SimpleNamespace(), "T-1", None, timeout=8.0,
    )
    elapsed = time.monotonic() - started

    assert found is fake_page
    assert pump_timeouts_ms, "expected at least one bounded event pump"
    assert all(ms <= ph._PAGE_BIND_PUMP_SLICE_S * 1000 + 1 for ms in pump_timeouts_ms)
    assert elapsed < 1.0
