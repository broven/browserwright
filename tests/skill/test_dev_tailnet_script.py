"""scripts/dev-takeover-tailnet.sh, black-box.

The script only proves the local target and runs `tailscale serve`; the grant
and the host approval are Randy's, by hand (see the script header). This runs
the real script with fake `tailscale` / `sudo` on PATH against a real
takeover listener (and against look-alikes it must refuse), and asserts what
it served.
"""
from __future__ import annotations

import asyncio
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

from browserwright.daemon.config import Config
from browserwright.daemon.server.handoff import HandoffRegistry
from browserwright.daemon.server.takeover import TakeoverServer

SHELL = Path(__file__).resolve().parents[2] / "scripts" / "dev-takeover-tailnet.sh"
SVC = "svc:browserwright-dev"
PUBLIC_HOST = "browserwright-dev.tail.example.ts.net"
PUBLIC = f"https://{PUBLIC_HOST}"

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
    # The script must never reach for a credential; a regression must not
    # reach the host's real secretary either.
    "approved-secret": """#!/usr/bin/env bash
echo "approved-secret $*" >> "$FAKE_LOG"
exit 97
""",
}


async def run_script(tmp_path: Path, port, *args: str, shell: Path | None = None):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name, body in FAKES.items():
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    log = tmp_path / "calls.log"
    log.write_text("")
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "FAKE_LOG": str(log),
           "BROWSERWRIGHT_DEV_TAKEOVER_PORT": str(port)}
    p = await asyncio.create_subprocess_exec(
        "bash", str(shell or SHELL), *args, env=env,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    out, _ = await p.communicate()
    calls = [c for c in log.read_text().splitlines() if not c.startswith("tailscale status")]
    return p.returncode, out.decode(), calls


def with_listener(public_url, tmp_path, *args):
    """Run the script while a real takeover listener serves on a free port."""
    async def main():
        registry = HandoffRegistry()
        server = TakeoverServer(cfg=Config(takeover_port=0, takeover_public_url=public_url),
                                daemon=SimpleNamespace(handoffs=registry))
        await server.start()
        try:
            return await run_script(tmp_path, server.port, *args)
        finally:
            await server.stop()
            await registry.aclose()

    return asyncio.run(main())


def with_lookalike(pages: dict, tmp_path):
    """Run the script against a plain HTTP server answering per Host header."""
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_a):
            pass

        def do_GET(self):
            host = self.headers["Host"].split(":")[0]
            status, body = pages.get(host, pages["*"])
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body.encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        return asyncio.run(run_script(tmp_path, server.server_port, "--publish"))
    finally:
        server.shutdown()


INDEX = "<title>Browserwright Handoffs</title>"


def test_without_publish_it_only_checks_and_prints_the_manual_steps(tmp_path):
    rc, out, calls = with_listener(PUBLIC, tmp_path)
    assert rc == 0, out
    assert calls == []
    assert '{"src": ["group:admin"], "dst": ["svc:browserwright-dev"], "ip": ["tcp:443"]}' in out
    assert "serving goes live at once" in out and "--publish" in out


def test_publish_serves_exactly_the_checked_listener(tmp_path):
    async def main():
        registry = HandoffRegistry()
        server = TakeoverServer(cfg=Config(takeover_port=0, takeover_public_url=PUBLIC),
                                daemon=SimpleNamespace(handoffs=registry))
        await server.start()
        try:
            return server.port, await run_script(tmp_path, server.port, "--publish")
        finally:
            await server.stop()
            await registry.aclose()

    port, (rc, out, calls) = asyncio.run(main())
    assert rc == 0, out
    assert calls == [f"tailscale serve --bg --service={SVC} --https=443 http://127.0.0.1:{port}"]
    assert "approve this host" in out


def test_refuses_a_listener_without_the_public_host(tmp_path):
    rc, out, calls = with_listener(None, tmp_path, "--publish")
    assert rc == 2 and f"BD_TAKEOVER_PUBLIC_URL={PUBLIC}" in out, out
    assert calls == []


def test_refuses_a_server_that_shows_another_app_on_the_public_host(tmp_path):
    rc, out, calls = with_lookalike({
        "127.0.0.1": (200, INDEX),                         # looks right on loopback...
        PUBLIC_HOST: (200, "<title>Other app</title>"),    # ...but the phone would get this
        "*": (403, "no"),
    }, tmp_path)
    assert rc == 2 and "doesn't answer as a browserwright takeover listener" in out, out
    assert calls == []


def test_refuses_a_server_that_answers_any_host(tmp_path):
    rc, out, calls = with_lookalike({"*": (200, INDEX)}, tmp_path)
    assert rc == 2, out
    assert calls == []


def test_refuses_the_global_takeover_port_in_any_spelling(tmp_path):
    for port, why in (("19991", "machine-global"), ("019991", "without leading zeros"),
                      ("19991 ", "without leading zeros"), ("70000", "1-65535")):
        rc, out, calls = asyncio.run(run_script(tmp_path, port, "--publish"))
        assert rc == 2 and why in out, (port, out)
        assert calls == [], (port, calls)


def test_unknown_arguments_never_serve(tmp_path):
    for args, want_rc in ((("--help",), 0), (("--rmove",), 2), (("--remove", "x"), 2),
                          (("--publish", "--remove"), 2)):
        rc, out, calls = with_listener(PUBLIC, tmp_path, *args)
        assert rc == want_rc and "Usage:" in out, (args, out)
        assert calls == [], (args, calls)


def test_remove_only_clears_this_hosts_serve(tmp_path):
    rc, out, calls = asyncio.run(run_script(tmp_path, 21992, "--remove"))
    assert rc == 0, out
    assert calls == [f"tailscale serve clear {SVC}"]
    assert "revoke this host" in out


def test_the_printed_publish_command_serves_the_port_that_was_checked(tmp_path):
    """Copy the check's "Then run" line into a fresh shell without the port variable."""
    import shutil
    spaced = tmp_path / "dir with space" / "dev-takeover-tailnet.sh"
    spaced.parent.mkdir()
    shutil.copy(SHELL, spaced)

    async def main():
        registry = HandoffRegistry()
        server = TakeoverServer(cfg=Config(takeover_port=0, takeover_public_url=PUBLIC),
                                daemon=SimpleNamespace(handoffs=registry))
        await server.start()
        try:
            rc, out, _calls = await run_script(tmp_path, server.port, shell=spaced)
            assert rc == 0, out
            lines = out.splitlines()
            command = lines[lines.index("Then run (this pins the port just checked):") + 1].strip()
            log = tmp_path / "calls.log"
            log.write_text("")
            env = {k: v for k, v in os.environ.items() if k != "BROWSERWRIGHT_DEV_TAKEOVER_PORT"}
            env.update(PATH=f"{tmp_path / 'bin'}:{os.environ['PATH']}", FAKE_LOG=str(log))
            p = await asyncio.create_subprocess_shell(
                command, env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            out2, _ = await p.communicate()
            calls = [c for c in log.read_text().splitlines() if not c.startswith("tailscale status")]
            return server.port, p.returncode, out2.decode(), calls
        finally:
            await server.stop()
            await registry.aclose()

    port, rc, out, calls = asyncio.run(main())
    assert port != 21992
    assert rc == 0, out
    assert calls == [f"tailscale serve --bg --service={SVC} --https=443 http://127.0.0.1:{port}"]


def test_every_start_the_daemon_hint_first_warns_about_a_leftover_serve(tmp_path):
    async def nothing_listening():
        import socket
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        return await run_script(tmp_path, port)

    for rc, out, calls in (asyncio.run(nothing_listening()), with_listener(None, tmp_path)):
        assert rc == 2 and calls == [], out
        warn = out.index("Before you start or restart the dev daemon")
        assert "--remove" in out[warn:] and warn < out.index("start the dev daemon", warn + 10), out
