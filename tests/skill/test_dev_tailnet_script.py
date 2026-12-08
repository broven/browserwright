"""scripts/dev_takeover_tailnet.py against a fake Tailscale API.

The real API needs Randy's token (a Telegram card), so this drives the phases
the script's cards run, black-box: a subprocess with TS_TOKEN / TS_API_BASE,
asserting what it wrote to the API and what it printed.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "dev_takeover_tailnet.py"
SHELL = SCRIPT.with_name("dev-takeover-tailnet.sh")
SVC = "svc:browserwright-dev"
TOKEN = "tskey-api-fakeTOKEN0123456789"
OUR_GRANT = {"src": ["group:admin"], "dst": [SVC], "ip": ["tcp:443"]}
POLICY = """// tailnet policy
{
\t"groups": {"group:admin": ["randy@example.com"]},
\t"grants": [
\t\t// existing
\t\t{"src": ["group:admin"], "dst": ["tag:server"], "ip": ["*"]},
\t],
}
"""


def _hujson_to_json(text: str):
    text = re.sub(r"^\s*//.*$", "", text, flags=re.M)
    return json.loads(re.sub(r",(\s*[\]}])", r"\1", text))


class FakeTailscale:
    def __init__(self, policy=POLICY, service=None, hosts=None):
        self.policy, self.service, self.hosts = policy, service, hosts or []
        self.writes: list[tuple[str, str]] = []
        self.requests = 0

    def handle(self, h: BaseHTTPRequestHandler, method: str):
        if h.headers["Authorization"] != f"Bearer {TOKEN}":
            return 401, {"message": "unauthorized"}  # e.g. the shell's curl probe
        self.requests += 1
        body = h.rfile.read(int(h.headers.get("Content-Length") or 0))
        path = h.path.removeprefix("/api/v2")
        svc_path = f"/tailnet/-/services/{SVC}"
        if method != "GET":
            self.writes.append((method, path))
        if path == svc_path and method == "GET":
            return (404, {}) if self.service is None else (200, self.service)
        if path == svc_path and method == "PUT":
            self.service = json.loads(body)
            return 200, self.service
        if path == "/tailnet/-/acl" and method == "GET":
            if h.headers["Accept"] == "application/hujson":
                return 200, self.policy, {"ETag": '"e1"'}
            return 200, _hujson_to_json(self.policy)
        if path == "/tailnet/-/acl/validate":
            _hujson_to_json(body.decode())
            return 200, {}
        if path == "/tailnet/-/acl" and method == "POST":
            assert h.headers["If-Match"] == '"e1"'
            self.policy = body.decode()
            return 200, _hujson_to_json(self.policy)
        if path.startswith(f"{svc_path}/device/") and path.endswith("/approved"):
            approved = json.loads(body)["approved"]
            node = path.split("/")[-2]
            for host in self.hosts:
                if host["stableNodeID"] == node:
                    host["approvalLevel"] = "approved:manual" if approved else "not-approved"
            return 200, {"approved": approved, "autoApproved": False}
        if path == f"{svc_path}/devices":
            return 200, {"hosts": self.hosts}
        return 404, {"message": "not found"}


@pytest.fixture
def api():
    holder = {}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_a):
            pass

        def _do(self, method):
            status, payload, *headers = holder["fake"].handle(self, method)
            data = payload if isinstance(payload, str) else json.dumps(payload)
            self.send_response(status)
            for k, v in (headers[0] if headers else {}).items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(data.encode())))
            self.end_headers()
            self.wfile.write(data.encode())

        def do_GET(self):
            self._do("GET")

        def do_PUT(self):
            self._do("PUT")

        def do_POST(self):
            self._do("POST")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    holder["base"] = f"http://127.0.0.1:{server.server_port}/api/v2"

    def use(fake):
        holder["fake"] = fake
        return fake

    try:
        yield holder, use
    finally:
        server.shutdown()


def run(holder, *args, token=TOKEN):
    env = {**os.environ, "TS_TOKEN": token, "TS_API_BASE": holder["base"], "TS_READY_WAIT_S": "0"}
    p = subprocess.run([sys.executable, "-I", str(SCRIPT), *args], env=env,
                       capture_output=True, text=True, timeout=60)
    return p.returncode, p.stdout + p.stderr


def test_define_creates_once_keeps_comments_and_is_idempotent(api):
    holder, use = api
    fake = use(FakeTailscale())
    rc, out = run(holder, "define", SVC)
    assert rc == 0, out
    assert fake.service == {"name": SVC, "ports": ["tcp:443"]}
    assert "// existing" in fake.policy and "// tailnet policy" in fake.policy
    assert OUR_GRANT in _hujson_to_json(fake.policy)["grants"]
    first = list(fake.writes)
    rc, out = run(holder, "define", SVC)
    assert rc == 0 and "unchanged" in out
    assert fake.writes == first  # second run wrote nothing


@pytest.mark.parametrize("policy_change", ["auto_approver", "wider_grant", "other_group"])
def test_define_stops_without_writing_on_any_other_authorisation(api, policy_change):
    holder, use = api
    extra = {
        "auto_approver": '\t"autoApprovers": {"services": {"%s": ["tag:server"]}},\n' % SVC,
        "wider_grant": "",
        "other_group": "",
    }[policy_change]
    grants = {
        "auto_approver": "",
        "wider_grant": '\t\t{"src": ["autogroup:member"], "dst": ["%s"], "ip": ["*"]},\n' % SVC,
        "other_group": '\t\t{"src": ["group:family"], "dst": ["%s"], "ip": ["tcp:443"]},\n' % SVC,
    }[policy_change]
    policy = POLICY.replace('\t"grants": [\n', extra + '\t"grants": [\n' + grants)
    fake = use(FakeTailscale(policy=policy, service={"name": SVC, "ports": ["tcp:443"]}))
    rc, out = run(holder, "define", SVC)
    assert rc == 1 and "stopped:" in out, out
    assert fake.writes == []


def test_define_stops_when_the_existing_service_has_other_ports(api):
    holder, use = api
    fake = use(FakeTailscale(service={"name": SVC, "ports": ["tcp:80"]}))
    rc, out = run(holder, "define", SVC)
    assert rc == 1 and "tcp:80" in out
    assert fake.writes == []


@pytest.mark.parametrize("bad", [TOKEN + "\n", " " + TOKEN, ""])
def test_a_malformed_token_is_never_sent_or_echoed(api, bad):
    holder, use = api
    fake = use(FakeTailscale())
    rc, out = run(holder, "define", SVC, token=bad)
    assert rc == 1 and "not a plain token" in out
    assert fake.requests == 0
    assert TOKEN not in out


def test_approve_reports_success_only_when_ready_and_manual(api):
    holder, use = api
    host = {"stableNodeID": "nNODE1", "approvalLevel": "not-approved", "configured": "pending"}
    fake = use(FakeTailscale(service={"name": SVC, "ports": ["tcp:443"]}, hosts=[host]))
    rc, out = run(holder, "approve", SVC, "nNODE1")
    assert rc == 1 and "not ready" in out, out
    host["configured"] = "ready"
    rc, out = run(holder, "approve", SVC, "nNODE1")
    assert rc == 0 and "approved:manual, configured=ready" in out, out
    rc, out = run(holder, "approve", SVC, "nOTHER")  # this host isn't hosting it
    assert rc == 1
    assert fake.hosts == [host]


def test_revoke_clears_the_approval(api):
    holder, use = api
    host = {"stableNodeID": "nNODE1", "approvalLevel": "approved:manual", "configured": "ready"}
    use(FakeTailscale(service={"name": SVC, "ports": ["tcp:443"]}, hosts=[host]))
    rc, out = run(holder, "revoke", SVC, "nNODE1")
    assert rc == 0 and "revoked" in out
    assert host["approvalLevel"] == "not-approved"


# --- the whole shell flow, with fake tailscale / sudo / approved-secret --------

FAKES = {
    "tailscale": """#!/usr/bin/env bash
echo "tailscale $*" >> "$FAKE_LOG"
if [ "$1" = status ]; then
  echo '{"Self": {"ID": "nNODE1", "Tags": ["tag:server"]}, "MagicDNSSuffix": "tail.example.ts.net."}'
fi
""",
    "sudo": """#!/usr/bin/env bash
exec "$@"
""",
    "approved-secret": """#!/usr/bin/env bash
while [ "$1" != "--" ]; do shift; done; shift
echo "card: $*" >> "$FAKE_LOG"
TS_TOKEN="$FAKE_TOKEN" exec "$@"
""",
}


def run_shell(holder, tmp_path, listener_port, *args, host=None):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name, body in FAKES.items():
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    log = tmp_path / "calls.log"
    log.write_text("")
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "FAKE_LOG": str(log),
           "FAKE_TOKEN": TOKEN, "TS_API_BASE": holder["base"], "TS_READY_WAIT_S": "0",
           "BROWSERWRIGHT_DEV_TAKEOVER_PORT": str(listener_port)}

    async def go():
        p = await asyncio.create_subprocess_exec(
            "bash", str(SHELL), *args, env=env,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        out, _ = await p.communicate()
        return p.returncode, out.decode()

    return go, log


def with_listener(public_url, body):
    """Run ``body(port)`` while a real takeover listener serves on a free port."""
    from types import SimpleNamespace

    from browserwright.daemon.config import Config
    from browserwright.daemon.server.handoff import HandoffRegistry
    from browserwright.daemon.server.takeover import TakeoverServer

    async def main():
        registry = HandoffRegistry()
        server = TakeoverServer(cfg=Config(takeover_port=0, takeover_public_url=public_url),
                                daemon=SimpleNamespace(handoffs=registry))
        await server.start()
        try:
            return await body(server.port)
        finally:
            await server.stop()
            await registry.aclose()

    return asyncio.run(main())


PUBLIC = "https://browserwright-dev.tail.example.ts.net"


def test_shell_publishes_only_after_define_and_reports_done_only_when_ready(api, tmp_path):
    holder, use = api
    host = {"stableNodeID": "nNODE1", "approvalLevel": "not-approved", "configured": "ready"}
    fake = use(FakeTailscale(hosts=[host]))

    async def body(port):
        go, log = run_shell(holder, tmp_path, port)
        rc, out = await go()
        return rc, out, log.read_text().splitlines()

    rc, out, calls = with_listener(PUBLIC, body)
    assert rc == 0, out
    calls = [c for c in calls if not c.startswith("tailscale status")]
    assert [c.split(" http://")[0] for c in calls] == [
        f"card: python3 -I {SCRIPT} define {SVC}",
        f"tailscale serve --bg --service={SVC} --https=443",
        f"card: python3 -I {SCRIPT} approve {SVC} nNODE1",
    ], calls
    assert OUR_GRANT in _hujson_to_json(fake.policy)["grants"]
    assert "Done." in out and "browserwright-dev.tail.example.ts.net" in out


def test_shell_never_reports_done_when_the_host_is_not_ready(api, tmp_path):
    holder, use = api
    use(FakeTailscale(hosts=[{"stableNodeID": "nNODE1", "approvalLevel": "not-approved",
                              "configured": "pending"}]))

    async def body(port):
        go, _log = run_shell(holder, tmp_path, port)
        return await go()

    rc, out = with_listener(PUBLIC, body)
    assert rc != 0 and "Done." not in out and "not ready" in out, out


def test_shell_refuses_a_listener_without_the_public_host_before_any_card(api, tmp_path):
    holder, use = api
    fake = use(FakeTailscale())

    async def body(port):
        go, log = run_shell(holder, tmp_path, port)
        rc, out = await go()
        return rc, out, log.read_text()

    rc, out, calls = with_listener(None, body)
    assert rc == 2 and "BD_TAKEOVER_PUBLIC_URL=" + PUBLIC in out, out
    assert "card:" not in calls and "serve" not in calls and fake.requests == 0


def test_shell_refuses_something_that_is_not_a_takeover_listener(api, tmp_path):
    holder, use = api
    fake = use(FakeTailscale())
    port = int(holder["base"].split(":")[2].split("/")[0])  # the fake API: answers any Host

    async def body():
        go, log = run_shell(holder, tmp_path, port)
        rc, out = await go()
        return rc, out, log.read_text()

    rc, out, calls = asyncio.run(body())
    assert rc == 2 and "takeover listener" in out, out
    assert "card:" not in calls and fake.requests == 0


def test_shell_refuses_the_global_takeover_port(api, tmp_path):
    holder, use = api
    use(FakeTailscale())
    go, log = run_shell(holder, tmp_path, 19991)
    rc, out = asyncio.run(go())
    assert rc == 2 and "machine-global" in out
    assert "card:" not in log.read_text()


def test_shell_remove_closes_the_serve_then_revokes_this_host(api, tmp_path):
    holder, use = api
    host = {"stableNodeID": "nNODE1", "approvalLevel": "approved:manual", "configured": "ready"}
    use(FakeTailscale(service={"name": SVC, "ports": ["tcp:443"]}, hosts=[host]))
    go, log = run_shell(holder, tmp_path, 21992, "--remove")
    rc, out = asyncio.run(go())
    assert rc == 0, out
    calls = [c for c in log.read_text().splitlines() if not c.startswith("tailscale status")]
    assert calls == [f"tailscale serve clear {SVC}",
                     f"card: python3 -I {SCRIPT} revoke {SVC} nNODE1"], calls
    assert host["approvalLevel"] == "not-approved"
