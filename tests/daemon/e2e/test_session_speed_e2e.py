"""Real-Chrome black-box E2E tests for:
  1. Default human input preservation + per-session ``--no-human-input``
     isolation on a shared daemon (CLI + MCP) + multi-page speed benchmark
  2. Multi-daemon concurrent safety with shared ``XDG_CACHE_HOME`` (Issue #162):
     live daemon Chromes are spared, crashed daemon orphan Chromes are reaped
  3. Cold-start first-bind reliability without external retries + clean teardown

Run with:
    bash tests/daemon/e2e/run.sh tests/daemon/e2e/test_session_speed_e2e.py -v
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

pytestmark = pytest.mark.real_chrome


_BENCH_HTML = """<!doctype html>
<meta charset="utf-8">
<title>Speed Benchmark Admin</title>
<style>
  body { font: 15px sans-serif; margin: 24px; }
  label { display: block; margin: 8px 0; }
  input { width: 360px; padding: 4px; }
  button { margin: 6px 6px 6px 0; padding: 6px 12px; }
  table { border-collapse: collapse; margin-top: 12px; }
  td, th { border: 1px solid #ccc; padding: 6px 10px; }
</style>
<h1>Local Admin Panel</h1>
<form id="login-form">
  <label>Password <input id="pw" name="password" type="password"></label>
  <button id="login-btn" type="submit">Sign In</button>
</form>
<div id="login-status"></div>

<section id="secrets" hidden>
  <h2>Secrets</h2>
  <label>Secret 1 <input id="s1" name="s1"></label>
  <label>Secret 2 <input id="s2" name="s2"></label>
  <label>Secret 3 <input id="s3" name="s3"></label>
  <label>Secret 4 <input id="s4" name="s4"></label>
  <button id="save-secrets" type="button">Save Secrets</button>
  <div id="secrets-status"></div>

  <h2>Boxes</h2>
  <button id="refresh-boxes" type="button">Refresh</button>
  <button id="sort-boxes" type="button">Sort</button>
  <button id="filter-boxes" type="button">Filter</button>
  <table id="boxes-table"><tbody>
    <tr data-id="b1"><td>box-1</td><td><button class="act" data-box="b1">Ping</button></td></tr>
    <tr data-id="b2"><td>box-2</td><td><button class="act" data-box="b2">Ping</button></td></tr>
    <tr data-id="b3"><td>box-3</td><td><button class="act" data-box="b3">Ping</button></td></tr>
  </tbody></table>
  <div id="action-log"></div>
</section>

<script>
window.__metrics = { pointermoves: 0, keydowns: 0, clicks: 0 };
document.addEventListener('pointermove', () => { window.__metrics.pointermoves += 1; }, true);
document.addEventListener('keydown', () => { window.__metrics.keydowns += 1; }, true);
document.addEventListener('click', () => { window.__metrics.clicks += 1; }, true);

document.getElementById('login-form').addEventListener('submit', e => {
  e.preventDefault();
  if (document.getElementById('pw').value === 'admin-pass-2026-secure') {
    document.getElementById('login-status').textContent = 'LOGGED_IN';
    document.getElementById('secrets').hidden = false;
  } else {
    document.getElementById('login-status').textContent = 'BAD_PASSWORD';
  }
});

document.getElementById('save-secrets').addEventListener('click', () => {
  const vals = ['s1','s2','s3','s4'].map(id => document.getElementById(id).value);
  document.getElementById('secrets-status').textContent =
    'SAVED:' + vals.map(v => v.slice(-4)).join(',');
});

let actionCount = 0;
function logAct(msg) {
  actionCount += 1;
  document.getElementById('action-log').textContent = msg + '#' + actionCount;
}
document.getElementById('refresh-boxes').addEventListener('click', () => logAct('refreshed'));
document.getElementById('sort-boxes').addEventListener('click', () => logAct('sorted'));
document.getElementById('filter-boxes').addEventListener('click', () => logAct('filtered'));
for (const btn of document.querySelectorAll('button.act')) {
  btn.addEventListener('click', () => logAct('ping-' + btn.dataset.box));
}
</script>
"""


def _free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
    finally:
        s.close()


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def _run_bw_cli(
    args: list[str],
    env: dict[str, str],
    *,
    stdin_text: str | None = None,
    timeout: float = 120.0,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "browserwright", *args],
        input=stdin_text,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def run_skill(
    code: str,
    env: dict[str, str],
    *,
    session_id: str,
    timeout: float = 60.0,
) -> subprocess.CompletedProcess[str]:
    return _run_bw_cli(
        ["-s", session_id, "--timeout", str(int(timeout)), "--code-stdin"],
        env,
        stdin_text=code,
        timeout=timeout + 20.0,
    )


def _start_isolated_daemon(
    root: Path,
    *,
    shared_cache: Path,
    name: str,
) -> tuple[subprocess.Popen, dict[str, str], Path]:
    """Launch an isolated daemon with its own BS_HOME/runtime/ports and a
    caller-supplied ``XDG_CACHE_HOME`` (for testing shared-cache concurrency).
    """
    runtime_dir = root / f"{name}-runtime"
    bs_home = root / f"{name}-bs-home"
    config_dir = root / f"{name}-config"
    for d in (runtime_dir, bs_home, config_dir, shared_cache):
        d.mkdir(parents=True, exist_ok=True)

    facade_port = _free_port()
    ext_port = _free_port()
    takeover_port = _free_port()
    env = os.environ.copy()
    env["XDG_RUNTIME_DIR"] = str(runtime_dir)
    env["XDG_CACHE_HOME"] = str(shared_cache)
    env["XDG_CONFIG_HOME"] = str(config_dir)
    env["TMPDIR"] = str(runtime_dir)
    env["BS_HOME"] = str(bs_home)
    env["BW_DAEMON_URL"] = f"http://127.0.0.1:{facade_port}"
    env["BD_CHROME_EXTRA_ARGS"] = "--headless=new --no-sandbox"
    env.pop("BARK_ENDPOINT", None)

    log_path = root / f"{name}-daemon.log"
    log_fh = open(log_path, "wb")  # noqa: SIM115
    proc = subprocess.Popen(
        [
            sys.executable, "-m", "browserwright.daemon.cli",
            "serve",
            "--backend", "cdp",
            "--facade-port", str(facade_port),
            "--extension-port", str(ext_port),
            "--takeover-port", str(takeover_port),
        ],
        env=env,
        stdout=log_fh,
        stderr=subprocess.STDOUT,
    )
    log_fh.close()

    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline:
        assert proc.poll() is None, f"daemon {name} exited early:\n{log_path.read_text()}"
        try:
            import urllib.request
            with urllib.request.urlopen(f"http://127.0.0.1:{facade_port}/__ping__", timeout=1.0) as r:
                if r.status == 200:
                    return proc, env, log_path
        except Exception:
            pass
        time.sleep(0.05)
    proc.terminate()
    raise AssertionError(f"daemon {name} failed to start:\n{log_path.read_text()}")


@pytest.fixture
def bench_site():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = _BENCH_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _workflow_script(url: str, shot_path: Path) -> str:
    return textwrap.dedent(f"""\
        import json, time
        t0 = time.monotonic()
        page.goto({url!r})
        page.fill('#pw', 'admin-pass-2026-secure')
        page.click('#login-btn')
        assert page.locator('#login-status').inner_text() == 'LOGGED_IN'
        page.fill('#s1', 'demo-config-value-alpha-0001-0002-0003-1623')
        page.fill('#s2', 'demo-config-value-bravo-0004-0005-0006-7788')
        page.fill('#s3', 'demo-config-value-charlie-0007-0008-0009-1100')
        page.fill('#s4', 'https://magpie-cn.example.com/v1/gateway')
        page.click('#save-secrets')
        saved = page.locator('#secrets-status').inner_text()
        assert saved == 'SAVED:1623,7788,1100,eway', repr(saved)
        page.click('#refresh-boxes')
        page.click('#sort-boxes')
        page.click('#filter-boxes')
        page.click('button.act[data-box="b1"]')
        page.click('button.act[data-box="b2"]')
        page.click('button.act[data-box="b3"]')
        assert page.locator('#action-log').inner_text() == 'ping-b3#6'
        page.screenshot(path={str(shot_path)!r}, full_page=True)
        metrics = page.evaluate('() => window.__metrics')
        elapsed = time.monotonic() - t0
        print(json.dumps({{"elapsed_s": round(elapsed, 3), "metrics": metrics}}))
    """)


@pytest.fixture
def short_tmp():
    """Short `/tmp/bw-spd-*` root so Chrome's SingletonSocket and executor
    unix sockets stay well under the POSIX 104-byte AF_UNIX sun_path budget.
    """
    d = Path(tempfile.mkdtemp(prefix="bw-spd-", dir="/tmp"))
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_per_session_no_human_input_isolation_and_benchmark(
    short_tmp, bench_site, e2e_artifacts_dir
):
    shared_cache = short_tmp / "c"
    daemon_proc, env, _log = _start_isolated_daemon(
        short_tmp, shared_cache=shared_cache, name="b")
    sids: list[str] = []
    try:
        # Create default (human_input=True) and fast (--no-human-input) sessions
        # on the SAME running daemon with NO daemon restart.
        p_def = _run_bw_cli([
            "session", "new", "--backend=cdp", "--create",
            "--name=bench-default", "--json",
        ], env)
        assert p_def.returncode == 0, p_def.stderr
        def_info = json.loads(p_def.stdout)
        sid_default = def_info["session_id"]
        sids.append(sid_default)
        assert def_info["human_input"] is True

        p_fast = _run_bw_cli([
            "session", "new", "--backend=cdp", "--create",
            "--name=bench-fast", "--no-human-input", "--json",
        ], env)
        assert p_fast.returncode == 0, p_fast.stderr
        fast_info = json.loads(p_fast.stdout)
        sid_fast = fast_info["session_id"]
        sids.append(sid_fast)
        assert fast_info["human_input"] is False

        # Run the identical multi-step form + 4 long secrets + 8 clicks +
        # full-page screenshot workflow on both sessions.
        shot_fast = short_tmp / "fast.png"
        t_fast_wall0 = time.monotonic()
        r_fast = run_skill(
            _workflow_script(bench_site, shot_fast),
            env, session_id=sid_fast, timeout=60,
        )
        fast_wall = time.monotonic() - t_fast_wall0
        assert r_fast.returncode == 0, (r_fast.stdout, r_fast.stderr)
        fast_data = json.loads(r_fast.stdout.strip().splitlines()[-1])
        assert shot_fast.is_file() and shot_fast.stat().st_size > 1000

        shot_def = short_tmp / "default.png"
        t_def_wall0 = time.monotonic()
        r_def = run_skill(
            _workflow_script(bench_site, shot_def),
            env, session_id=sid_default, timeout=180,
        )
        def_wall = time.monotonic() - t_def_wall0
        assert r_def.returncode == 0, (r_def.stdout, r_def.stderr)
        def_data = json.loads(r_def.stdout.strip().splitlines()[-1])
        assert shot_def.is_file() and shot_def.stat().st_size > 1000

        # Sibling isolation + behavioral proof:
        # - default session fires dense human pointermove samples + per-char keydowns
        # - --no-human-input session runs native Playwright input (no approach burst,
        #   no per-char typing loop) and is dramatically faster.
        assert def_data["metrics"]["pointermoves"] >= 200, def_data
        assert def_data["metrics"]["keydowns"] >= 100, def_data
        assert fast_data["metrics"]["pointermoves"] <= 20, fast_data
        assert fast_data["metrics"]["keydowns"] <= 10, fast_data
        speedup = def_data["elapsed_s"] / max(fast_data["elapsed_s"], 0.01)
        assert speedup >= 8.0, (
            f"expected >=8x speedup from --no-human-input, got {speedup:.1f}x "
            f"(default={def_data['elapsed_s']}s vs fast={fast_data['elapsed_s']}s)"
        )

        # Explicit human=True override inside a --no-human-input session still works.
        r_override = run_skill(
            textwrap.dedent("""\
                import json
                page.evaluate('() => { window.__metrics = {pointermoves: 0, keydowns: 0, clicks: 0}; }')
                page.click('#refresh-boxes', human=True)
                print(json.dumps(page.evaluate('() => window.__metrics')))
            """),
            env, session_id=sid_fast, timeout=30,
        )
        assert r_override.returncode == 0, r_override.stderr
        override_metrics = json.loads(r_override.stdout.strip().splitlines()[-1])
        assert override_metrics["pointermoves"] >= 20, override_metrics

        # MCP session_new(human_input=False) end-to-end parity over stdio.
        mcp_req = "\n".join([
            json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}},
            }),
            json.dumps({
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "session_new", "arguments": {
                    "backend": "cdp", "create": True,
                    "name": "mcp-fast-e2e", "human_input": False,
                }},
            }),
        ]) + "\n"
        mcp_proc = subprocess.run(
            [sys.executable, "-m", "browserwright", "mcp"],
            input=mcp_req, env=env, capture_output=True, text=True, timeout=30,
        )
        assert mcp_proc.returncode == 0, mcp_proc.stderr
        mcp_lines = [json.loads(ln) for ln in mcp_proc.stdout.splitlines() if ln.strip()]
        call_res = next(m for m in mcp_lines if m.get("id") == 2)["result"]
        mcp_payload = call_res["structuredContent"]
        assert mcp_payload["human_input"] is False
        sid_mcp = mcp_payload["session_id"]
        sids.append(sid_mcp)
        r_mcp = run_skill(
            textwrap.dedent(f"""\
                import json
                page.goto({bench_site!r})
                page.fill('#pw', 'admin-pass-2026-secure')
                page.click('#login-btn')
                print(json.dumps(page.evaluate('() => window.__metrics')))
            """),
            env, session_id=sid_mcp, timeout=60,
        )
        assert r_mcp.returncode == 0, r_mcp.stderr
        mcp_metrics = json.loads(r_mcp.stdout.strip().splitlines()[-1])
        assert mcp_metrics["pointermoves"] <= 10, mcp_metrics

        # Record unforgeable benchmark evidence artifact.
        artifact = e2e_artifacts_dir / "session-speed-benchmark.json"
        artifact.write_text(json.dumps({
            "default_in_page_s": def_data["elapsed_s"],
            "default_wall_s": round(def_wall, 3),
            "default_metrics": def_data["metrics"],
            "no_human_input_in_page_s": fast_data["elapsed_s"],
            "no_human_input_wall_s": round(fast_wall, 3),
            "no_human_input_metrics": fast_data["metrics"],
            "in_page_speedup_x": round(speedup, 2),
        }, indent=2) + "\n")
    finally:
        for sid in sids:
            _run_bw_cli(["session", "end", sid], env, timeout=30)
        daemon_proc.terminate()
        daemon_proc.wait(timeout=10)


def test_concurrent_daemons_shared_cache_no_cross_kill_and_orphan_reap(
    short_tmp, bench_site
):
    """Issue #162 real-Chrome E2E: two daemons sharing ``XDG_CACHE_HOME``
    never SIGTERM each other's live Chrome (even when both allocate session 1),
    while a crashed (SIGKILL) daemon's orphan Chrome IS reaped by the next
    daemon startup.
    """
    shared_cache = short_tmp / "sc"
    daemon_a, env_a, _ = _start_isolated_daemon(
        short_tmp, shared_cache=shared_cache, name="da")
    daemon_b = None
    daemon_c = None
    env_b = None
    sid_b = None
    chrome_a_pid = None
    chrome_b_pid = None
    try:
        p_a = _run_bw_cli([
            "session", "new", "--backend=cdp", "--create",
            "--name=concurrent-a", "--no-human-input", "--json",
        ], env_a)
        assert p_a.returncode == 0, p_a.stderr
        sid_a = json.loads(p_a.stdout)["session_id"]

        r_a1 = run_skill(
            f"page.goto({bench_site!r}); print(page.title())",
            env_a, session_id=sid_a, timeout=60,
        )
        assert r_a1.returncode == 0, r_a1.stderr
        assert "Speed Benchmark Admin" in r_a1.stdout

        # Discover daemon A's Chrome PID from its profile SingletonLock.
        profiles_dir = shared_cache / "browserwright-daemon" / "profiles"
        a_profiles = sorted(profiles_dir.glob("bs-s*"))
        assert len(a_profiles) == 1
        chrome_a_pid = int(os.readlink(a_profiles[0] / "SingletonLock").rsplit("-", 1)[-1])
        assert _pid_alive(chrome_a_pid)

        # Start daemon B sharing the exact same XDG_CACHE_HOME. Its startup
        # orphan sweep must spare daemon A's live Chrome, and daemon B's own
        # session "1" must pick a non-colliding profile dir.
        daemon_b, env_b, _ = _start_isolated_daemon(
            short_tmp, shared_cache=shared_cache, name="db")
        assert _pid_alive(chrome_a_pid), "daemon B orphan sweep killed daemon A's live Chrome"

        p_b = _run_bw_cli([
            "session", "new", "--backend=cdp", "--create",
            "--name=concurrent-b", "--no-human-input", "--json",
        ], env_b)
        assert p_b.returncode == 0, p_b.stderr
        sid_b = json.loads(p_b.stdout)["session_id"]
        assert sid_b == sid_a  # both isolated BS_HOMEs allocate session "1"

        r_b1 = run_skill(
            f"page.goto({bench_site!r}); print('B:' + page.title())",
            env_b, session_id=sid_b, timeout=60,
        )
        assert r_b1.returncode == 0, r_b1.stderr
        assert "B:Speed Benchmark Admin" in r_b1.stdout

        b_profiles = [p for p in profiles_dir.glob("bs-s*") if p != a_profiles[0]]
        assert len(b_profiles) == 1
        chrome_b_pid = int(os.readlink(b_profiles[0] / "SingletonLock").rsplit("-", 1)[-1])
        assert _pid_alive(chrome_b_pid)

        # Daemon A's session must still be completely healthy after B started and launched.
        r_a2 = run_skill(
            "page.click('#login-btn'); print(page.locator('#login-status').inner_text())",
            env_a, session_id=sid_a, timeout=30,
        )
        assert r_a2.returncode == 0, r_a2.stderr
        assert "BAD_PASSWORD" in r_a2.stdout

        # Now SIGKILL daemon A to simulate an abrupt crash leaving orphan Chrome A.
        daemon_a.kill()
        daemon_a.wait(timeout=5)
        time.sleep(0.1)
        assert _pid_alive(chrome_a_pid), "expected daemon A's Chrome to survive as an orphan"

        # Starting daemon C against the same shared cache must reap orphan Chrome A
        # while STILL sparing live daemon B's Chrome.
        daemon_c, _env_c, log_c = _start_isolated_daemon(
            short_tmp, shared_cache=shared_cache, name="dc")

        reap_deadline = time.monotonic() + 5.0
        while time.monotonic() < reap_deadline and _pid_alive(chrome_a_pid):
            time.sleep(0.05)
        assert not _pid_alive(chrome_a_pid), (
            f"daemon C did not reap crashed daemon A's orphan Chrome:\n{log_c.read_text()}"
        )
        leftover = list(a_profiles[0].iterdir()) if a_profiles[0].exists() else []
        assert not a_profiles[0].exists(), (
            f"daemon C did not remove crashed daemon A's profile dir (leftover={leftover}):\n"
            f"{log_c.read_text()}"
        )
        assert _pid_alive(chrome_b_pid), "daemon C wrongly killed live daemon B's Chrome"

        r_b2 = run_skill(
            "page.click('#login-btn'); print('B2:' + page.locator('#login-status').inner_text())",
            env_b, session_id=sid_b, timeout=30,
        )
        assert r_b2.returncode == 0, r_b2.stderr
        assert "B2:BAD_PASSWORD" in r_b2.stdout
    finally:
        if env_b is not None and sid_b is not None:
            _run_bw_cli(["session", "end", sid_b], env_b, timeout=30)
        for proc in (daemon_c, daemon_b, daemon_a):
            if proc is not None and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
        for pid in (chrome_a_pid, chrome_b_pid):
            if pid is not None and _pid_alive(pid):
                try:
                    os.kill(pid, signal.SIGTERM)
                except OSError:
                    pass


def test_cold_start_first_bind_reliability_and_teardown(
    short_tmp, bench_site, e2e_artifacts_dir
):
    """Three consecutive cold ``cdp --create --no-human-input`` runs with zero
    external retry loops: no ``PageBindTimeout``, clean teardown every time.
    """
    shared_cache = short_tmp / "cc"
    daemon_proc, env, _ = _start_isolated_daemon(
        short_tmp, shared_cache=shared_cache, name="c")
    timings: list[dict[str, float]] = []
    try:
        for i in range(3):
            t0 = time.monotonic()
            p_new = _run_bw_cli([
                "session", "new", "--backend=cdp", "--create",
                f"--name=cold-{i}", "--no-human-input", "--json",
            ], env, timeout=30)
            assert p_new.returncode == 0, p_new.stderr
            sid = json.loads(p_new.stdout)["session_id"]

            r_exec = run_skill(
                f"page.goto({bench_site!r}); assert 'Speed Benchmark Admin' in page.title(); print('OK-{i}')",
                env, session_id=sid, timeout=60,
            )
            t_exec = time.monotonic() - t0
            assert r_exec.returncode == 0, (r_exec.stdout, r_exec.stderr)
            assert f"OK-{i}" in r_exec.stdout

            t_end0 = time.monotonic()
            p_end = _run_bw_cli(["session", "end", sid], env, timeout=30)
            t_end = time.monotonic() - t_end0
            assert p_end.returncode == 0, p_end.stderr

            timings.append({
                "round": i + 1,
                "cold_start_and_first_exec_s": round(t_exec, 3),
                "session_end_s": round(t_end, 3),
            })

        # Confirm ledger is empty after all teardowns.
        p_list = _run_bw_cli(["session", "list", "--json"], env, timeout=10)
        assert p_list.returncode == 0
        assert json.loads(p_list.stdout) == []

        (e2e_artifacts_dir / "cold-start-timings.json").write_text(
            json.dumps(timings, indent=2) + "\n"
        )
    finally:
        daemon_proc.terminate()
        daemon_proc.wait(timeout=10)
