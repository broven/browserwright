"""#157 seam B + D: phone vault actions through a realistic secretary fake."""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

from .test_takeover_keyboard import (  # noqa: F401 - pytest fixture: kb_site
    _BS_HOME, _cli, _open_session, _read_value, _scan_files_for_marker,
    _start_handoff, _wait_editables_pipeline, _wait_remote_value, kb_site,
)


class _EchoSite:
    """A page that mirrors the filled value into title and URL hash."""

    def __init__(self) -> None:
        self._server = None
        self._thread = None
        self.base_url = ""

    def start(self) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        class _H(BaseHTTPRequestHandler):
            def log_message(self, _fmt: str, *_args) -> None:
                return

            def do_GET(self) -> None:
                body = (
                    "<!doctype html><title>Echo Stage</title>"
                    "<input id='echo-user' autocomplete='username' "
                    "style='display:block;margin:40px;width:320px;height:38px;font-size:18px'>"
                    "<input id='echo-pass' type='password' autocomplete='current-password' "
                    "style='display:block;margin:40px;width:320px;height:38px;font-size:18px'>"
                    "<script>document.getElementById('echo-pass').addEventListener('input', e => {"
                    "document.title = 'Echo ' + e.target.value;"
                    "location.hash = encodeURIComponent(e.target.value);});</script>"
                )
                encoded = body.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _H)
        self.base_url = f"http://127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5)


@pytest.fixture
def echo_site():
    site = _EchoSite()
    site.start()
    try:
        yield site
    finally:
        site.stop()


@pytest.fixture
def fake_secretary(tmp_path):
    """No real vault: wrapper scrubs env, runner retains stdin but no extra fds."""
    marker = "vault-fake-" + uuid.uuid4().hex
    state = tmp_path / "state"
    log = tmp_path / "calls"
    state.write_text("ok")
    runner = tmp_path / "fake.py"
    runner.write_text(f'''import json, os, subprocess, sys, time
from pathlib import Path
state = Path({str(state)!r})
log = Path({str(log)!r})
args = sys.argv[1:]
if args[0] == "list":
    print(json.dumps({{"items": [{{"name": "Example Login", "description": "Example local login", "fields": ["username", "password", "api_key"], "created_at": "2026-01-01"}}, {{"name": "Other Login", "description": "Other service", "fields": ["username"]}}]}}))
    sys.exit(0)
assert args[0] == "exec"
cut = args.index("--")
field, env = args[cut-1].split("=", 1)
if env.startswith(("BW_", "SECRETARY_", "SENV_", "WMILL_", "FNOX_", "MISE_", "APPROVED_SECRET_")):
    sys.exit(2)
with log.open("a") as f:
    f.write(json.dumps({{"argv": args, "cwd": os.getcwd(), "pid": os.getpid()}}) + "\\n")
mode = state.read_text()
while mode == "wait":
    time.sleep(0.05)
    mode = state.read_text()
if mode == "pending":
    sys.exit(75)
if mode == "error":
    print({marker!r}, file=sys.stderr)
    sys.exit(23)
child_env = os.environ.copy()
child_env[env] = {marker!r}
# Like Bun.spawn's default stdio: inherit 0/1/2, close all extra fds.
child = subprocess.Popen(args[cut+1:], env=child_env, close_fds=True)
sys.exit(child.wait())
''')
    binary = tmp_path / "approved-secret"
    binary.write_text(
        '#!/bin/sh\nexec /usr/bin/env -i HOME="$HOME" '
        'XDG_CONFIG_HOME="${XDG_CONFIG_HOME-}" PATH="/usr/bin:/bin" '
        f'{sys.executable} -I {runner} "$@"\n'
    )
    binary.chmod(0o700)
    return {"bin": binary, "state": state, "log": log, "marker": marker}


@pytest.fixture
def daemon_extra_env(fake_secretary, request):
    mode = getattr(request, "param", "explicit")
    if mode == "path":
        return {"BD_SECRETARY_BIN": "", "PATH": str(fake_secretary["bin"].parent) + os.pathsep + os.environ["PATH"]}
    if mode == "missing":
        return {"BD_SECRETARY_BIN": str(fake_secretary["bin"].parent / "missing")}
    return {"BD_SECRETARY_BIN": str(fake_secretary["bin"])}


def _calls(fake):
    log = fake["log"]
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def _wait_results(phone):
    phone.page.get_by_role("heading", name="Example Login", exact=True).wait_for()
    return phone.vault_results()


@pytest.mark.parametrize("daemon_extra_env", ["explicit", "path"], indirect=True)
@pytest.mark.parametrize("e2e_cdp_daemon", ["debug"], indirect=True)
def test_vault_catalog_and_fill_never_send_or_persist_value(
    e2e_cdp_daemon, kb_site, takeover_phone, fake_secretary, e2e_artifacts_dir,
):
    sid = _open_session(e2e_cdp_daemon, kb_site, "vault-fill")
    try:
        h = _start_handoff(sid, e2e_cdp_daemon, "Vault fill test")
        phone = takeover_phone(h["url"])
        try:
            _wait_editables_pipeline(phone, sid, e2e_cdp_daemon)
            phone.tap_editable(type="password")
            phone.wait_for_proxy(lambda s: s.get("bindingId", 0) > 0)
            phone.open_vault()
            assert phone.vault_query() == "127.0.0.1"
            phone.vault_query("eXaMpLe")
            assert _wait_results(phone) == [{
                "name": "Example Login", "description": "Example local login",
                "fields": ["username", "password", "api_key"],
            }]
            assert "Approvals aren't tied to this site" in phone.page.locator("#vault-panel").inner_text()
            assert "127.0.0.1" in phone.page.locator("#vault-domain").inner_text()
            phone.screenshot(e2e_artifacts_dir / "takeover-vault-results-phone.png")
            phone.vault_fill("Example Login", "password")
            assert phone.vault_status("filled")["message"] == "Filled password"
            _wait_remote_value(sid, e2e_cdp_daemon, "#pass-field", fake_secretary["marker"])
            calls = _calls(fake_secretary)
            assert len(calls) == 1
            assert calls[0]["cwd"] == str(_BS_HOME.resolve())
            args = calls[0]["argv"]
            assert args[args.index("--reason") + 1] == (
                "browserwright handoff: fill Example Login.password into "
                + phone.current_tab()["url"].split("/")[2]
            )
            assert args[-4:] == [sys.executable, "-I", "-m", "browserwright.daemon.vault_child"]
            assert "password=BROWSERWRIGHT_VAULT_VALUE" in args
            assert not any(fake_secretary["marker"] in frame for frame in phone.text_frames())
            logs = list(Path(e2e_cdp_daemon).glob("*.log")) + [e2e_artifacts_dir / "daemon-cdp.log"]
            text = "\n".join(p.read_text(errors="replace") for p in logs if p.is_file())
            assert "e2e root DEBUG enabled" in text and "recv type=vault-fill" in text
            marker_bytes = fake_secretary["marker"].encode("utf-8")
            # Positive control: the scan really finds a leaked marker, so the
            # absence assertions below cannot pass vacuously.
            control_dir = fake_secretary["bin"].parent / "privacy-positive-control"
            control_dir.mkdir()
            control = control_dir / "leaked-value"
            control.write_bytes(marker_bytes)
            assert _scan_files_for_marker(control_dir, marker_bytes) == [str(control)]
            assert fake_secretary["marker"] not in text
            assert not _scan_files_for_marker(Path(e2e_cdp_daemon), marker_bytes)
            assert not _scan_files_for_marker(_BS_HOME, marker_bytes)
            phone.page.locator("#vault-close").tap()
            phone.hand_back()
            phone.wait_for_ws_closed()
        finally:
            phone.close()
    finally:
        _cli(["session", "end", sid], e2e_cdp_daemon)
    assert not _scan_files_for_marker(_BS_HOME, fake_secretary["marker"].encode())


def _prepare_fill(phone, sid, runtime):
    _wait_editables_pipeline(phone, sid, runtime)
    phone.tap_editable(type="password")
    binding = phone.wait_for_proxy(lambda s: s.get("bindingId", 0) > 0)
    phone.open_vault()
    phone.vault_query("example")
    _wait_results(phone)
    return binding


def test_vault_manual_retry_is_one_exec_per_tap(
    e2e_cdp_daemon, kb_site, takeover_phone, fake_secretary, e2e_artifacts_dir,
):
    sid = _open_session(e2e_cdp_daemon, kb_site, "vault-retry")
    try:
        h = _start_handoff(sid, e2e_cdp_daemon, "Vault approval retry test")
        phone = takeover_phone(h["url"])
        try:
            _prepare_fill(phone, sid, e2e_cdp_daemon)
            fake_secretary["state"].write_text("pending")
            phone.vault_fill("Example Login", "password")
            assert phone.vault_status("pending-approval")["message"] == (
                "Approve the latest card in Telegram and choose a time window (not 'once'), then tap Retry."
            )
            assert phone.page.locator("#vault-retry").is_visible()
            phone.screenshot(e2e_artifacts_dir / "takeover-vault-pending-approval-phone.png")
            time.sleep(1)
            assert len(_calls(fake_secretary)) == 1
            fake_secretary["state"].write_text("ok")
            phone.vault_retry()
            phone.vault_status("filled")
            _wait_remote_value(sid, e2e_cdp_daemon, "#pass-field", fake_secretary["marker"])
            calls = _calls(fake_secretary)
            assert len(calls) == 2
            assert calls[0]["argv"] == calls[1]["argv"]
            assert all(c["cwd"] == str(_BS_HOME.resolve()) for c in calls)
        finally:
            phone.close()
    finally:
        _cli(["session", "end", sid], e2e_cdp_daemon)


@pytest.mark.parametrize("daemon_extra_env", ["missing"], indirect=True)
def test_missing_secretary_leaves_keyboard_and_taps_working(
    e2e_cdp_daemon, kb_site, takeover_phone, fake_secretary,
):
    sid = _open_session(e2e_cdp_daemon, kb_site, "vault-missing")
    try:
        h = _start_handoff(sid, e2e_cdp_daemon, "Missing vault test")
        phone = takeover_phone(h["url"])
        try:
            _wait_editables_pipeline(phone, sid, e2e_cdp_daemon)
            phone.open_vault()
            assert phone.vault_status("error")["message"] == (
                "secretary (approved-secret) isn't installed or configured on this machine"
            )
            phone.page.locator("#vault-close").tap()
            phone.tap_editable(autocomplete="username")
            phone.type_text("keyboard-still-works")
            _wait_remote_value(sid, e2e_cdp_daemon, "#text-field", "keyboard-still-works")
            assert _calls(fake_secretary) == []
        finally:
            phone.close()
    finally:
        _cli(["session", "end", sid], e2e_cdp_daemon)


def _wait_exec(fake):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        calls = _calls(fake)
        if calls:
            return calls[-1]
        time.sleep(0.1)
    raise AssertionError("fake exec did not start")


def test_vault_binding_cannot_be_borrowed_or_survive_another_viewer_tap(
    e2e_cdp_daemon, kb_site, takeover_phone, fake_secretary,
):
    sid = _open_session(e2e_cdp_daemon, kb_site, "vault-binding")
    try:
        h = _start_handoff(sid, e2e_cdp_daemon, "Vault focus binding test")
        phone = takeover_phone(h["url"])
        other = takeover_phone(h["url"])
        try:
            binding = _prepare_fill(phone, sid, e2e_cdp_daemon)
            _wait_editables_pipeline(other, sid, e2e_cdp_daemon)
            other.capture_input_wire()
            other.keyboard_button()
            other.send_input_message({"type": "vault-fill", "item": "Example Login", "field": "username",
                                      "targetId": binding["targetId"], "focusGen": binding["focusGen"],
                                      "bindingId": binding["bindingId"]})
            other.vault_status("error")
            assert _calls(fake_secretary) == []
            phone.vault_fill("Example Login", "password")
            assert phone.vault_status("error")["message"] == "Focus moved; tap the field again"
            assert _calls(fake_secretary) == []
            phone.page.locator("#vault-close").tap()
            _prepare_fill(phone, sid, e2e_cdp_daemon)
            fake_secretary["state"].write_text("wait")
            phone.vault_fill("Example Login", "password")
            _wait_exec(fake_secretary)
            other.tap_editable(autocomplete="username")
            other.wait_for_proxy(lambda s: s.get("bindingId", 0) > binding["bindingId"])
            fake_secretary["state"].write_text("ok")
            assert phone.vault_status("error")["message"] == (
                "Focus moved while waiting; tap the field and fill again"
            )
            assert _read_value(sid, e2e_cdp_daemon, "#pass-field") == ""
            assert _read_value(sid, e2e_cdp_daemon, "#text-field") == ""
            assert len(_calls(fake_secretary)) == 1
        finally:
            phone.close()
            other.close()
    finally:
        _cli(["session", "end", sid], e2e_cdp_daemon)


@pytest.mark.parametrize("ending", ["handback", "cancel"])
def _remote_echo(sid: str, runtime: str) -> dict[str, str]:
    code = (
        "import json\n"
        "print('ECHO:' + json.dumps({'title': page.title(), 'url': page.url}))\n"
    )
    proc = _cli(["-s", sid, "--code-stdin"], runtime, stdin=code)
    assert proc.returncode == 0, proc.stderr
    for line in reversed(proc.stdout.splitlines()):
        if line.startswith("ECHO:"):
            return json.loads(line[5:])
    raise AssertionError(f"no ECHO line:\n{proc.stdout}")


def test_tab_during_pending_approval_discards_the_value(
    e2e_cdp_daemon, kb_site, takeover_phone, fake_secretary,
):
    sid = _open_session(e2e_cdp_daemon, kb_site, "vault-tab")
    try:
        h = _start_handoff(sid, e2e_cdp_daemon, "Vault tab focus test")
        phone = takeover_phone(h["url"])
        try:
            phone.capture_input_wire()
            binding = _prepare_fill(phone, sid, e2e_cdp_daemon)
            fake_secretary["state"].write_text("wait")
            phone.vault_fill("Example Login", "password")
            _wait_exec(fake_secretary)
            # The remote page moves focus without a new tap: same document,
            # same binding, different field.
            phone.send_input_message({
                "type": "key", "key": "Tab",
                "targetId": binding["targetId"], "focusGen": binding["focusGen"],
                "bindingId": binding["bindingId"],
            })
            time.sleep(0.5)
            fake_secretary["state"].write_text("ok")
            assert phone.vault_status("error")["message"] == (
                "Focus moved while waiting; tap the field and fill again"
            )
            assert _read_value(sid, e2e_cdp_daemon, "#pass-field") == ""
            assert _read_value(sid, e2e_cdp_daemon, "#otp-field") == ""
        finally:
            phone.close()
    finally:
        _cli(["session", "end", sid], e2e_cdp_daemon)


def test_vault_password_fill_into_a_text_field_needs_plaintext_confirmation(
    e2e_cdp_daemon, kb_site, takeover_phone, fake_secretary,
):
    sid = _open_session(e2e_cdp_daemon, kb_site, "vault-confirm-text")
    try:
        h = _start_handoff(sid, e2e_cdp_daemon, "Vault plaintext confirmation test")
        phone = takeover_phone(h["url"])
        try:
            _wait_editables_pipeline(phone, sid, e2e_cdp_daemon)
            # Focus the username text field, then ask for the password field.
            phone.tap_editable(autocomplete="username")
            phone.wait_for_proxy(lambda s: s.get("bindingId", 0) > 0)
            phone.open_vault()
            phone.vault_query("example")
            _wait_results(phone)
            phone.vault_fill("Example Login", "password")
            assert phone.vault_status("confirm")["message"] == (
                "This field will show the password in plain text. Fill anyway?"
            )
            assert _calls(fake_secretary) == []  # nothing runs before confirmation
            phone.vault_confirm()
            phone.vault_status("filled")
            _wait_remote_value(sid, e2e_cdp_daemon, "#text-field", fake_secretary["marker"])
            assert _read_value(sid, e2e_cdp_daemon, "#pass-field") == ""
            assert len(_calls(fake_secretary)) == 1
        finally:
            phone.close()
    finally:
        _cli(["session", "end", sid], e2e_cdp_daemon)


def test_page_metadata_echo_cannot_leak_the_vault_value(
    e2e_cdp_daemon, echo_site, takeover_phone, fake_secretary,
):
    sid = _open_session(e2e_cdp_daemon, echo_site, "vault-echo")
    try:
        h = _start_handoff(sid, e2e_cdp_daemon, "Vault metadata echo test")
        phone = takeover_phone(h["url"])
        try:
            phone.wait_for_frames(1, timeout=25)
            phone.wait_for_editables(
                lambda rs: any(r.get("type") == "password" for r in rs), timeout=20,
            )
            phone.tap_editable(type="password")
            phone.wait_for_proxy(lambda s: s.get("bindingId", 0) > 0)
            phone.open_vault()
            phone.vault_query("example")
            _wait_results(phone)
            phone.vault_fill("Example Login", "password")
            phone.vault_status("filled")
            marker = fake_secretary["marker"]
            _wait_remote_value(sid, e2e_cdp_daemon, "#echo-pass", marker)
            # Prove the page really echoed it into title + URL hash.
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                state = _remote_echo(sid, e2e_cdp_daemon)
                if marker in state["title"] and marker in state["url"]:
                    break
                time.sleep(0.2)
            else:
                raise AssertionError(f"page did not echo the value: {_remote_echo(sid, e2e_cdp_daemon)}")
            phone.page.locator("#vault-close").tap()
            # Reload the echoed URL so a tab update is guaranteed to carry it
            # in metadata (the title echo alone may not be re-broadcast).
            phone.navigate(state["url"])
            # A metadata message went out and was scrubbed before the end.
            # json.dumps() escapes the bullets, so look for the wire form.
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if any("\\u2022" in frame for frame in phone.text_frames()):
                    break
                time.sleep(0.1)
            else:
                raise AssertionError("no scrubbed tab/state frame observed")
            phone.hand_back()
            phone.wait_for_ws_closed()
            frames = phone.text_frames()
            assert any('"state": "handed_back"' in frame for frame in frames)
            leaked = [frame for frame in frames if marker in frame]
            assert not leaked, f"vault value leaked in ws frames: {leaked[:1]}"
        finally:
            phone.close()
    finally:
        _cli(["session", "end", sid], e2e_cdp_daemon)


@pytest.mark.parametrize("ending", ["handback", "cancel"])
def test_ending_handoff_kills_waiting_exec_and_closes_vault_gate(
    e2e_cdp_daemon, kb_site, takeover_phone, fake_secretary, ending,
):
    from websockets.sync.client import connect
    sid = _open_session(e2e_cdp_daemon, kb_site, "vault-end")
    try:
        h = _start_handoff(sid, e2e_cdp_daemon, "Vault end test")
        phone = takeover_phone(h["url"])
        try:
            binding = _prepare_fill(phone, sid, e2e_cdp_daemon)
            fake_secretary["state"].write_text("wait")
            phone.vault_fill("Example Login", "password")
            call = _wait_exec(fake_secretary)
            phone.page.locator("#vault-close").tap()
            if ending == "handback":
                phone.hand_back()
            else:
                assert _cli(["handoff", "cancel", h["id"]], e2e_cdp_daemon).returncode == 0
            phone.wait_for_ws_closed()
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                try:
                    os.kill(call["pid"], 0)
                except ProcessLookupError:
                    break
                time.sleep(0.1)
            else:
                raise AssertionError("owned fake secretary process survived handoff end")
            assert not list(Path(e2e_cdp_daemon).glob("bw-vault-*"))
            with connect(h["url"].replace("http:", "ws:") + "/ws") as ws:
                message = json.loads(ws.recv())
                assert message["state"] != "pending"
                try:
                    ws.send(json.dumps({"type": "vault-fill", "item": "Example Login", "field": "username",
                                        "bindingId": binding["bindingId"], "targetId": binding["targetId"],
                                        "focusGen": binding["focusGen"]}))
                    ws.recv()
                except Exception:
                    pass
            assert len(_calls(fake_secretary)) == 1
            assert _read_value(sid, e2e_cdp_daemon, "#pass-field") == ""
        finally:
            phone.close()
    finally:
        _cli(["session", "end", sid], e2e_cdp_daemon)
