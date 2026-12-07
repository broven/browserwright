"""pytest configuration for real-Chrome E2E tests.

These tests:
- launch a real Chrome with the patched extension (per-worktree derived port,
  see _e2e_ports.py — issue #44 A)
- spawn a real `browserwright-daemon serve`
- drive everything through the `browserwright` CLI

They are SKIPPED unless explicitly selected, either by path
(`pytest tests/e2e/`) or by marker (`pytest -m real_chrome`).
The patcher unit test (test_patch_extension.py) does NOT carry the marker
so it remains discoverable in the inner loop.
"""
from __future__ import annotations

import hashlib
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

import pytest

# Test-only ports, derived per-worktree from this checkout's path (issue #44 A):
# concurrent e2e runs in sibling worktrees get disjoint blocks instead of
# fighting over fixed literals. Values are a stable sha256 of the worktree root
# mapped into 30000-48999; `run.sh` computes the same numbers by executing
# _e2e_ports.py, so the runner and these fixtures can never disagree.
from ._e2e_ports import e2e_ports

_PORTS = e2e_ports()
TEST_EXT_PORT = _PORTS["ext"]
TEST_CDP_PORT = _PORTS["cdp"]
# Phase C: the Playwright facade is auto-enabled on a fixed default port
# (DEFAULT_FACADE_PORT = 19990) — but every e2e daemon MUST override it: the
# default is the machine-global daemon's facade port (issue #44 B), and the
# extension + cdp session daemons run concurrently, so they also need distinct
# ports from each other. Each daemon binds its own derived port; the L1
# facade-test daemons and the cdp auto-facade daemon get theirs below.
TEST_EXT_FACADE_PORT = _PORTS["facade_ext"]
TEST_CDP_FACADE_PORT = _PORTS["facade_cdp"]
# The remaining facade ports: L1 cdp facade (test_l1_playwright_facade.py), L1
# extension facade (test_l1_playwright_facade_extension.py), and the cdp
# auto-facade daemon (test_l2_heredoc_playwright_page.py, via BD_FACADE_PORT).
TEST_FACADE_L1_PORT = _PORTS["facade_l1"]
TEST_FACADE_L1_EXT_PORT = _PORTS["facade_l1_ext"]
TEST_AUTOFACADE_PORT = _PORTS["facade_autofacade"]
# Single-global-daemon model: BD_NAME / `--name` are gone. Isolation from the
# developer's real daemon is by PORT (ADR-0011): each test daemon binds its own
# endpoint (`--facade-port <derived>`) and its own relay (BD_EXTENSION_PORT),
# and every client is pointed at that endpoint with `BW_DAEMON_URL`. The
# throwaway XDG_RUNTIME_DIR still isolates the pid file, the executor sockets
# and the daemon log. One daemon serves both backends, routing per session by
# the ledger's immutable per-session backend.


def _isolated_runtime_dir() -> str:
    """A fresh short temp dir for XDG_RUNTIME_DIR.

    Holds the daemon's pid file, its published endpoint state and the
    per-session executor sockets. Kept short (/tmp) for the macOS AF_UNIX
    104-byte sun_path budget, which the executor sockets still live under.
    """
    return tempfile.mkdtemp(prefix="bd-e2e-", dir="/tmp")


def endpoint_url(port: int) -> str:
    """The `BW_DAEMON_URL` for a test daemon bound on ``port``."""
    return f"http://127.0.0.1:{port}"


def published_endpoint(runtime_dir: str) -> str | None:
    """The endpoint URL the daemon owning ``runtime_dir`` published, if any.

    ADR-0011: a daemon writes the URL it actually bound next to its pid file.
    Reading it here is what lets `run_skill` keep the harness's original
    contract — the runtime dir identifies the daemon — without every caller
    having to also know which port that daemon chose.
    """
    try:
        data = json.loads(
            (Path(runtime_dir) / "browserwright-daemon.endpoint").read_text())
    except (OSError, ValueError):
        return None
    url = data.get("url") if isinstance(data, dict) else None
    return url if isinstance(url, str) and url else None


def scrubbed_env() -> dict[str, str]:
    """Return os.environ with BD_*/BS_*/BU_*/BW_* vars stripped.

    Prevents the user's shell environment from leaking into test
    subprocesses (e.g. BD_CDP_PORT, BD_BACKEND, and — since ADR-0011 —
    BW_DAEMON_URL, which would silently redirect every client away from the
    test daemon). Callers re-add only the vars they need for isolation.
    """
    return {k: v for k, v in os.environ.items()
            if not k.startswith(("BD_", "BS_", "BU_", "BW_"))}


def pytest_collection_modifyitems(config, items):
    """Auto-mark every test in tests/e2e/ (except _patch_extension test) as
    `real_chrome`, and skip them unless the user asked for them.

    Selection rule:
        - User passed `-m real_chrome` (or any expression that matches)  -> run
        - User passed an explicit path under tests/e2e/ matching the test -> run
        - Else -> skip with a clear reason.
    """
    rootdir = config.rootpath
    # 1. Tag everything in tests/e2e/ (except the patcher unit test) with
    #    `real_chrome`.
    for item in items:
        try:
            rel = item.path.relative_to(rootdir)
        except ValueError:
            continue
        parts = rel.parts
        if (len(parts) >= 3 and parts[0] == "tests"
                and parts[1] == "daemon" and parts[2] == "e2e"):
            # Unit tests that need no browser stay discoverable in the inner
            # loop (the fast gate runs `pytest tests/daemon`).
            if item.path.name in ("test_patch_extension.py",
                                  "test_e2e_ports_unit.py"):
                continue
            item.add_marker(pytest.mark.real_chrome)

    # 2. If the user did NOT explicitly opt-in, skip real_chrome tests.
    if _opted_in_to_real_chrome(config):
        return
    skip = pytest.mark.skip(
        reason="real_chrome E2E -- opt in with `pytest tests/daemon/e2e/` "
               "or `pytest -m real_chrome`"
    )
    for item in items:
        if "real_chrome" in item.keywords:
            item.add_marker(skip)


def _opted_in_to_real_chrome(config) -> bool:
    # Marker expression mentions real_chrome.
    mark_expr = config.getoption("-m", default="") or ""
    if "real_chrome" in mark_expr:
        return True
    # Any positional arg points under tests/daemon/e2e/.
    for arg in config.args:
        if "tests/daemon/e2e" in arg.replace("\\", "/"):
            return True
    return False


# ---------------------------------------------------------------------------
#   Fixtures
# ---------------------------------------------------------------------------


@dataclass
class DaemonHandle:
    proc: subprocess.Popen
    ext_port: int
    runtime_dir: str   # XDG_RUNTIME_DIR the daemon's fixed socket lives under
    log_path: Path


def _port_free(port: int) -> bool:
    with closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


@pytest.fixture(scope="session")
def e2e_artifacts_dir() -> Path:
    d = Path(__file__).parent / "_artifacts"
    d.mkdir(parents=True, exist_ok=True)
    return d


# ---- daemon log harvesting -------------------------------------------------
#
# The daemon does NOT log to its stdout/stderr unless stderr is a TTY (see
# `_wire_logging` in daemon/server/listener.py) — it routes its logger to
# `$TMPDIR/browserwright-daemon.log` instead. These fixtures pipe the daemon's
# stderr to a file (never a TTY) and point TMPDIR at a throwaway dir they
# `rmtree` at teardown, so every daemon log line was written and then deleted:
# `_artifacts/daemon.log` has always been 0 bytes despite the README promising
# it. That is a harness bug — the test deleting its own evidence — so it is
# fixed here rather than by rerouting production logging.
#
# Two harvests, because they answer different questions:
#   - per failing test, from the *live* file, so a failure carries the log as it
#     stood at that moment;
#   - at session teardown, appended to the artifact file, so the full run is
#     kept after the throwaway TMPDIR is gone.

#: label -> the daemon's own log file, for daemons that are currently running.
#: Populated by the daemon fixtures so the failure hook can snapshot without
#: depending on (and thereby starting) a daemon for tests that need none.
_LIVE_DAEMON_LOGS: dict[str, Path] = {}


def _daemon_log_file(runtime_dir: str) -> Path:
    """Where `_wire_logging()` puts the daemon's log when TMPDIR=runtime_dir.

    The basename is read back off production's own `_ipc.log_path()` rather
    than hardcoded, so a rename there surfaces here instead of silently
    reinstating the empty-artifact bug.
    """
    from browserwright.daemon import _ipc

    return Path(runtime_dir) / _ipc.log_path().name


def _harvest_daemon_log(runtime_dir: str, dest: Path, label: str) -> None:
    """Append the daemon's own log to `dest` before the runtime dir is removed."""
    src = _daemon_log_file(runtime_dir)
    try:
        text = src.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return
    try:
        with open(dest, "a", encoding="utf-8") as fh:
            fh.write(
                f"\n===== {label}: {src} "
                f"(harvested at session teardown) =====\n"
            )
            fh.write(text)
    except OSError:
        pass


@pytest.fixture(scope="session")
def e2e_daemon(e2e_artifacts_dir, tmp_path_factory):
    """Spawn `browserwright-daemon serve --extension-port N`
    for the duration of the session, isolated from the developer's real daemon
    via a throwaway XDG_RUNTIME_DIR (distinct fixed socket) + the test relay
    port. No `--name` (single global daemon). Yields a DaemonHandle.
    """
    if not _port_free(TEST_EXT_PORT):
        pytest.fail(
            f"port {TEST_EXT_PORT} already in use; another test daemon? "
            f"Use `lsof -i :{TEST_EXT_PORT}` to find it. (A holder from a "
            "different worktree means the per-worktree port hash collided — "
            "see _e2e_ports.py.)"
        )

    log_path = e2e_artifacts_dir / "daemon.log"
    log_fh = open(log_path, "wb")  # noqa: SIM115 — closed in teardown

    runtime_dir = _isolated_runtime_dir()
    env = os.environ.copy()
    # Isolation: a unique XDG_RUNTIME_DIR for the pid file, executor sockets
    # and log; the derived endpoint/relay ports below are what actually keep
    # this daemon clear of the developer's real one.
    env["XDG_RUNTIME_DIR"] = runtime_dir
    env["XDG_CACHE_HOME"] = str(Path(runtime_dir) / "cache")
    # Never the user's ~/.config: it holds the real Bark endpoint
    # (notifyuser/endpoint), so every test handoff would push to
    # the user's phone. A notifier test sets BARK_ENDPOINT itself.
    env["XDG_CONFIG_HOME"] = str(Path(runtime_dir) / "config")
    env.pop("BARK_ENDPOINT", None)
    # ADR-0011: pin every client in this subtree to THIS daemon's endpoint.
    env["BW_DAEMON_URL"] = endpoint_url(TEST_EXT_FACADE_PORT)
    env["TMPDIR"] = runtime_dir
    # Keep the daemon's session ledger aligned with helpers.run_skill(), which
    # seeds extension sessions under this isolated test home.
    env["BS_HOME"] = str(Path(__file__).resolve().parent / "_bs_home" / "extension")
    # Relay-port override keeps the test relay on this worktree's derived port
    # (away from the production 19989 and the global daemon).
    env["BD_EXTENSION_PORT"] = str(TEST_EXT_PORT)
    # Neutralise any externally-set BD_CONFIG so the test daemon doesn't
    # inherit the user's toml (which may set relay_url, ports, etc.).
    # Empty string means "no config file" — the daemon falls through to
    # defaults, which are then overridden by our explicit CLI flags above.
    env["BD_CONFIG"] = ""

    proc = subprocess.Popen(
        [
            sys.executable, "-m", "browserwright.daemon.cli",
            "serve",
            "--backend", "extension",
            "--extension-port", str(TEST_EXT_PORT),
            "--facade-port", str(TEST_EXT_FACADE_PORT),
            "--takeover-port", "0",
            "-v",
        ],
        stdout=log_fh,
        stderr=subprocess.STDOUT,
        env=env,
    )

    # Wait until /__status__ responds.
    deadline = time.monotonic() + 10.0
    last_err: Exception | None = None

    def _fail(msg: str):
        log_fh.flush()
        # Leak guard: teardown only runs after ``yield``; reap a live-but-
        # hung daemon before failing setup (mirrors e2e_rdp_daemon).
        try:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2)
        except Exception:
            pass
        pytest.fail(msg)

    while time.monotonic() < deadline:
        if proc.poll() is not None:
            _fail(
                f"daemon exited early with code {proc.returncode}; "
                f"see {log_path}"
            )
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{TEST_EXT_PORT}/__status__", timeout=0.5
            ) as resp:
                if resp.status == 200:
                    break
        except (urllib.error.URLError, OSError) as e:
            last_err = e
            time.sleep(0.2)
    else:
        _fail(
            f"daemon /__status__ never came up within 10s; last err={last_err}; "
            f"see {log_path}"
        )

    _LIVE_DAEMON_LOGS["daemon"] = _daemon_log_file(runtime_dir)

    yield DaemonHandle(proc=proc, ext_port=TEST_EXT_PORT,
                       runtime_dir=runtime_dir, log_path=log_path)

    # Teardown.
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=2)
    log_fh.close()
    _LIVE_DAEMON_LOGS.pop("daemon", None)
    # Keep the log before the throwaway TMPDIR that holds it is removed.
    _harvest_daemon_log(runtime_dir, log_path, "extension daemon")
    shutil.rmtree(runtime_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
#   Chrome + extension fixtures
# ---------------------------------------------------------------------------

import asyncio
import platform
import shutil
import signal
import tempfile
import uuid

from browserwright.daemon import launch_chrome as _lc_mod
from browserwright.daemon.config import load as _load_config

EXT_SOURCE_DIR = Path(__file__).resolve().parents[3] / "chrome-extension"

# Chrome stable (Google-branded) blocks --load-extension. We need Chrome for
# Testing (CfT), which is Chromium-based and allows it. CfT is installed via:
#   npx @puppeteer/browsers install chrome@stable --path <dest>
# The fixture discovers CfT at standard locations or skips with a message.
_CFT_SEARCH_DIRS = [
    Path("/tmp/chrome-for-testing"),
    Path.home() / ".cache" / "puppeteer",
    Path.home() / ".cache" / "chrome-for-testing",
]


def _find_cft_binary() -> Path | None:
    """Discover Chrome for Testing binary. Returns None if not found."""
    system = platform.system()
    if system == "Darwin":
        patterns = [
            "chrome/*/chrome-*/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing",
        ]
    elif system == "Linux":
        patterns = ["chrome/*/chrome-*/chrome"]
    else:
        return None  # Windows: TODO

    for base in _CFT_SEARCH_DIRS:
        if not base.is_dir():
            continue
        for pat in patterns:
            matches = sorted(base.glob(pat))
            if matches:
                return matches[-1]  # newest version
    return None


@pytest.fixture(scope="session")
def patched_ext_dir():
    from daemon.e2e._patch_extension import patch_extension_dir
    d = patch_extension_dir(EXT_SOURCE_DIR, relay_port=TEST_EXT_PORT)
    yield d
    shutil.rmtree(d, ignore_errors=True)


def _extension_id_from_path(ext_dir: Path) -> str:
    digest = hashlib.sha256(str(ext_dir.resolve()).encode("utf-8")).hexdigest()[:32]
    return "".join(chr(ord("a") + int(ch, 16)) for ch in digest)


# NOTE: Chrome 138+ gates chrome.userScripts behind a per-extension
# "Allow user scripts" toggle whose state lives in the MAC-signed
# `Secure Preferences` file. Writing a plain `Preferences` entry does NOT
# enable it (Chrome ignores/rebuilds it). The toggle must be flipped through
# the chrome://extensions UI so Chrome writes a valid HMAC itself — see
# `_enable_user_scripts_toggle` in test_userscripts_e2e.py.


@dataclass
class ChromeHandle:
    ws_url: str
    profile_path: Path
    pid: int
    port: int


def _kill_chrome(pid: int):
    try:
        os.kill(pid, signal.SIGTERM)
        for _ in range(25):  # up to 5s
            time.sleep(0.2)
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
        else:
            os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def e2e_headless() -> bool:
    """Opt-in headless mode for the e2e Chrome (`BW_E2E_HEADLESS=1`).

    Default OFF. Headful is the honest default: these tests exist to pin what a
    real user's browser does, and a couple of them assert properties (tab
    visibility, unthrottled rAF) whose meaning changes under headless. The flag
    exists because a headful run repeatedly steals the active window, which
    makes the suite hostile to run on the machine you are working on.

    Tests whose semantics headless would quietly change must skip themselves —
    see `requires_headful` — because a test that passes vacuously is worse than
    one that fails.
    """
    return os.environ.get("BW_E2E_HEADLESS", "") == "1"


def requires_headful(reason: str) -> None:
    """Skip the calling test when the suite is running headless."""
    if e2e_headless():
        pytest.skip(f"needs a headful Chrome ({reason}); unset BW_E2E_HEADLESS")


#: Default size for the e2e Chrome window (`--window-size=W,H`). Smaller than
#: Chrome's own default so a headful run is less of an ambush on the machine
#: you are working on — 26 of these windows open per suite run.
#:
#: This is the *viewport* too: the facade reaches these pages over
#: `connect_over_cdp`, which leaves `viewport=None`, so the page viewport is
#: whatever the OS window is. Shrinking it changes what the tests see, not just
#: what you see — 900,700 lands a 900x557 viewport (Chrome's default here was
#: 1200x704).
#:
#: Measured 2026-08-11, extension backend, headful macOS: the one size-coupled
#: assertion is `test_screenshot_is_non_trivial`'s >5KB PNG, and it holds with
#: room to spare at every size Chrome will honour — 30KB at Chrome's default,
#: 25KB at 900x700, 20KB at 640x480, 18KB at the floor. macOS clamps the window
#: to ~500px wide, so `--window-size=320,240` really yields a 500x232 viewport;
#: you cannot get small enough to starve that assertion.
E2E_WINDOW_SIZE = "900,700"


def e2e_window_size() -> str:
    """Window size for the e2e Chrome; `BW_E2E_WINDOW_SIZE=W,H` overrides.

    Set it to the empty string to pass no `--window-size` at all (Chrome's own
    default) — the escape hatch for a test that needs a full-size viewport.
    """
    return os.environ.get("BW_E2E_WINDOW_SIZE", E2E_WINDOW_SIZE)


def _launch_cft_with_extension(
    cft_binary: Path, ext_dir: Path, *, cdp_port: int = 0,
) -> ChromeHandle:
    """Launch Chrome for Testing with --load-extension, wait for CDP ready."""
    profile_dir = Path(tempfile.mkdtemp(prefix="bd-e2e-chrome-"))
    args = [
        str(cft_binary),
        *(["--headless=new"] if e2e_headless() else []),
        *([f"--window-size={e2e_window_size()}"] if e2e_window_size() else []),
        f"--user-data-dir={profile_dir}",
        f"--remote-debugging-port={cdp_port}",
        "--no-first-run",
        "--no-default-browser-check",
        "--remote-allow-origins=*",
        "--no-proxy-server",
        "--enable-features=UserScriptUserExtensionToggle",
        # Disable OS keychain integration — same pair `launch_chrome.py` passes,
        # and for the same reason: without them macOS pops a modal asking for
        # the login keychain password ("…Chromium Safe Storage…") on every
        # fresh-profile start, i.e. once per e2e Chrome. The throwaway
        # user-data-dir has nothing encrypted in it, so the basic/mock store is
        # functionally equivalent.
        "--password-store=basic",
        "--use-mock-keychain",
        f"--load-extension={ext_dir}",
        "about:blank",
    ]
    # stderr goes to a file, never DEVNULL: a Chrome that dies at startup is
    # undiagnosable without its message, and every extension test would error
    # identically at fixture setup (CI 2026-08: 25 errors, one cause, zero
    # evidence). The file lives inside the profile dir, which failure paths
    # rmtree, so read the tail BEFORE that cleanup.
    stderr_path = profile_dir / "_cft_stderr.log"
    stderr_fh = open(stderr_path, "w")
    proc = subprocess.Popen(
        args,
        stdout=subprocess.DEVNULL,
        stderr=stderr_fh,
        start_new_session=True,
    )

    def _stderr_tail() -> str:
        stderr_fh.flush()
        try:
            return stderr_path.read_text(
                encoding="utf-8", errors="replace")[-2000:]
        except OSError:
            return ""

    # Wait for DevToolsActivePort. On ANY failure path, kill Chrome and
    # remove the profile dir so we don't leak processes or tmpdir space.
    try:
        active_file = profile_dir / "DevToolsActivePort"
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            try:
                lines = active_file.read_text().splitlines()
                if len(lines) >= 2 and lines[0].strip() and lines[1].strip():
                    port = int(lines[0].strip())
                    ws_path = lines[1].strip()
                    ws_url = f"ws://127.0.0.1:{port}{ws_path}"
                    stderr_fh.close()
                    return ChromeHandle(
                        ws_url=ws_url,
                        profile_path=profile_dir,
                        pid=proc.pid,
                        port=port,
                    )
            except (FileNotFoundError, OSError, ValueError):
                pass
            if proc.poll() is not None:
                raise RuntimeError(
                    f"Chrome for Testing exited with code {proc.returncode}; "
                    f"stderr tail:\n{_stderr_tail()}"
                )
            time.sleep(0.2)

        raise RuntimeError(
            f"Chrome for Testing did not write DevToolsActivePort within 15s; "
            f"profile={profile_dir}; stderr tail:\n{_stderr_tail()}"
        )
    except BaseException:
        stderr_fh.close()
        _kill_chrome(proc.pid)
        shutil.rmtree(profile_dir, ignore_errors=True)
        raise


@pytest.fixture(scope="session")
def cft_binary():
    """Discover Chrome for Testing binary, skip if not found."""
    binary = _find_cft_binary()
    if binary is None:
        pytest.skip(
            "Chrome for Testing not found. Install via: "
            "npx @puppeteer/browsers install chrome@stable "
            "--path /tmp/chrome-for-testing"
        )
    return binary


@pytest.fixture
def e2e_chrome(cft_binary, patched_ext_dir):
    """Launch Chrome for Testing with the patched extension loaded.

    Function-scoped: every test gets a clean Chrome. Uses Chrome for Testing
    because Google Chrome stable blocks --load-extension (Chrome 148+).
    """
    handle = _launch_cft_with_extension(cft_binary, patched_ext_dir)
    yield handle
    _kill_chrome(handle.pid)
    shutil.rmtree(handle.profile_path, ignore_errors=True)


@pytest.fixture
def extension_only_chrome(cft_binary, patched_ext_dir, request):
    """Chrome with extension automation and no remote debugging port.

    Headful by default; input telemetry can request headless isolation from
    unrelated desktop cursor movement through indirect parametrization.
    """
    from ._real_browser import kill_chrome, launch_cft_with_extension

    handle = launch_cft_with_extension(cft_binary, patched_ext_dir,
                                       remote_debugging=False,
                                       headless=getattr(request, "param", None) == "headless")
    try:
        yield handle
    finally:
        kill_chrome(handle.pid)
        shutil.rmtree(handle.profile_path, ignore_errors=True)


# ---------------------------------------------------------------------------
#   Artifact dump on failure
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _e2e_dump_artifacts_on_failure(request, e2e_artifacts_dir):
    """When a `real_chrome` test fails, write env + the live daemon log into
    `_artifacts/<nodeid>/`.

    The daemon log is copied from the *running* daemon's log file rather than
    from the fixture's stdout capture, which stays empty (see the harvesting
    note above). Copying at the moment of failure also scopes the log to the
    failing test instead of handing you the whole session.
    """
    yield
    # GH#79: `rep_call` alone misses the suite's most common failure. A fixture
    # timeout ("extension never connected within Ns") is a **setup** error, so
    # the tests that most need their daemon log used to dump nothing at all.
    reps = [getattr(request.node, f"rep_{when}", None)
            for when in ("setup", "call")]
    if any(rep is not None and rep.failed for rep in reps):
        outdir = e2e_artifacts_dir / request.node.name
        outdir.mkdir(parents=True, exist_ok=True)
        env_lines = [f"{k}={v}" for k, v in sorted(os.environ.items())
                     if k.startswith(("BD_", "BS_", "BU_"))]
        (outdir / "env.txt").write_text("\n".join(env_lines), encoding="utf-8")
        for label, src in _LIVE_DAEMON_LOGS.items():
            try:
                text = src.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            (outdir / f"{label}.log").write_text(text, encoding="utf-8")


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    rep = outcome.get_result()
    setattr(item, f"rep_{rep.when}", rep)


#: Seconds `ext_ready` waits for a fresh Chrome's service worker to reach the
#: relay. `BW_E2E_EXT_READY_TIMEOUT` overrides it.
#:
#: Measured (GH#79, 2026-09-01, isolated harness, fresh profile per launch,
#: idle machine) *after* the cold-start storage fix: 3.9 / 5.2 / 6.4 / 6.5 /
#: 6.6 / 7.2 s. On a machine also running other work the same code produced
#: outliers of 17.9, 26.5 and 37.7 s, and the CDP forensics for those show the
#: time going into the browser — the service-worker realm starts 3-8 s after
#: launch and its loopback websocket then takes a further 8-19 s to open, with
#: `hello` following within ~0.4 s of that. None of that is ours to shorten.
#:
#: So the old 25 s was simply below the browser's own cold-start distribution:
#: it did not bound a browserwright defect, it truncated Chrome. The budget
#: costs nothing on the happy path (the poll returns on first success); it is
#: only paid when something is actually broken, and the failure message now
#: says which thing.
EXT_READY_TIMEOUT_S = 60.0


def ext_ready_timeout() -> float:
    return float(os.environ.get("BW_E2E_EXT_READY_TIMEOUT", EXT_READY_TIMEOUT_S))


@pytest.fixture
def ext_ready(e2e_daemon, e2e_chrome, patched_ext_dir):
    """Block until the extension SW has connected to the daemon's relay.

    Polls `/__status__` and asserts `extensions >= 1` within
    `ext_ready_timeout()`. On timeout, fails the test with what the browser
    itself said about its service worker (see `_sw_diagnosis`) and the daemon
    log location.
    """
    budget = ext_ready_timeout()
    deadline = time.monotonic() + budget
    last_status: dict | None = None
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{e2e_daemon.ext_port}/__status__", timeout=0.5
            ) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            last_status = body
            if int(body.get("extensions", 0)) >= 1:
                return body
        except (urllib.error.URLError, OSError, json.JSONDecodeError):
            pass
        time.sleep(0.2)
    pytest.fail(
        f"extension never connected within {budget:.0f}s; "
        f"last status={last_status}; "
        f"{_sw_diagnosis(e2e_chrome, patched_ext_dir)}; "
        f"daemon log: {e2e_daemon.log_path}"
    )


#: What `_sw_diagnosis` asks the service worker about its own relay socket.
#: `installId` is the tell: it is assigned inside `getInstallId()`, so a null
#: id on an OPEN socket means `ws.onopen` is still parked on its first
#: `chrome.storage.local` call — the GH#79 cold-start hang.
_SW_RELAY_STATE_JS = """
(() => {
  try {
    return {
      hasWs: !!ws,
      readyState: ws ? ws.readyState : -1,
      installId: typeof installId === 'string' ? installId : null,
      reconnectIdx: typeof reconnectIdx === 'number' ? reconnectIdx : null,
      lastPongTs: typeof lastPongTs === 'number' ? lastPongTs : null,
    };
  } catch (e) { return {evalError: String(e)}; }
})()
"""


def _sw_diagnosis(chrome, patched_ext_dir) -> str:
    """Ask the browser why the extension has not appeared.

    GH#79: "extension never connected" is several different failures wearing
    one message, and none of them leaves a trace on the daemon side — the
    daemon's evidence for all of them is identical silence. This asks Chrome
    instead, and names which one it is:

    * no `service_worker` target — the worker never started at all;
    * a worker whose socket is not OPEN — it started but could not dial;
    * a worker whose socket **is** OPEN with a null `installId` — the measured
      cold-start defect: `onopen` parked on a `chrome.storage.local` call that
      never settles, so `hello` was never sent and the daemon cannot see a
      connection that is, at the TCP level, perfectly alive.

    Best-effort throughout: a diagnosis that throws must not replace the real
    failure.
    """
    try:
        from browserwright.cdp import CDPSession

        ext_id = _extension_id_from_path(patched_ext_dir)
        cdp = CDPSession(chrome.ws_url)
        try:
            cdp.send("Target.setDiscoverTargets", discover=True)
            targets = cdp.send("Target.getTargets").get("targetInfos", [])
            prefix = f"chrome-extension://{ext_id}/"
            workers = [t for t in targets if t.get("type") == "service_worker"
                       and t.get("url", "").startswith(prefix)]
            if not workers:
                return (
                    "Chrome has NO service_worker target for the extension: "
                    "the worker never started (extension load / SW "
                    "registration), so no dial was ever attempted")
            session = cdp.attach(workers[0]["targetId"])
            state = cdp.send(
                "Runtime.evaluate", session=session, returnByValue=True,
                awaitPromise=True, expression=_SW_RELAY_STATE_JS,
            ).get("result", {}).get("value")
        finally:
            cdp.close()
    except Exception as e:  # noqa: BLE001 - diagnosis only
        return f"service-worker diagnosis unavailable ({e!r})"
    if not isinstance(state, dict):
        return f"the service worker exists but would not report its state: {state!r}"
    if state.get("readyState") != 1:
        return (
            f"the service worker is running but its relay socket is not OPEN "
            f"({state!r}): it could not reach the daemon")
    if not state.get("installId"):
        return (
            f"the service worker's relay socket IS OPEN but it never sent "
            f"`hello` ({state!r}): `onopen` is parked on chrome.storage — the "
            "GH#79 cold-start hang")
    return (
        f"the service worker looks connected from its own side ({state!r}) — "
        "the hello did not reach the daemon")


def cdp_headless() -> bool:
    """Whether the cdp-backend Chromes run headless. Default **ON**.

    Opposite default from `e2e_headless()` (the extension Chrome), and the
    asymmetry is the point:

    - The extension Chrome stays headful because tests in this suite assert
      things only a real foreground window has (tab visibility, focus,
      unthrottled rAF — `test_l2_background_render.py`).
    - Nothing on the cdp side asserts any of that. The cdp tests cover executor
      lifecycle, state persistence, page binding, tab reuse and timeout
      reclamation, all of which are headless-clean. Their windows were pure
      collateral damage: a full run popped ~18 cdp Chrome windows, each one
      stealing the active window of whoever was working on the machine.

    Escape hatch for debugging an cdp test visually: `BW_E2E_CDP_HEADFUL=1`.
    """
    return os.environ.get("BW_E2E_CDP_HEADFUL", "") != "1"


@pytest.fixture(scope="session", autouse=True)
def _cdp_chrome_headless_env():
    """Put `--headless=new` on every cdp Chrome launched during this session.

    Two different launchers need it and only one is reachable from test code:

    1. `e2e_chrome_cdp` calls `launch_chrome()` in-process (could take
       `extra_args=`), and
    2. the **daemon** calls `launch_chrome()` itself for every create-owned cdp
       session (`server/listener.py::_launch_cdp_chrome`). That one runs in a
       subprocess we only hand an environment to — no argument we pass here can
       reach it.

    So both go through the env hook (`launch_chrome.CHROME_EXTRA_ARGS_ENV`),
    set on *this* process so every daemon spawned from `os.environ.copy()`
    inherits it. Autouse + session-scoped so it is in place before any fixture
    or in-test daemon spawn.

    Deliberately does NOT touch the extension Chrome: that one is launched by
    `_launch_cft_with_extension`, which never calls `launch_chrome()`.
    """
    key = _lc_mod.CHROME_EXTRA_ARGS_ENV
    previous = os.environ.get(key)
    if cdp_headless():
        extra = "--headless=new"
        os.environ[key] = f"{previous} {extra}" if previous else extra
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = previous


@pytest.fixture
def e2e_chrome_cdp(tmp_path_factory, _cdp_chrome_headless_env):
    """Chrome with --remote-debugging-port for CDP-backend tests.
    No extension — CDP backend doesn't need one. Uses regular Chrome.

    Headless by default (`cdp_headless()`); `BW_E2E_CDP_HEADFUL=1` to watch it.

    FUNCTION-scoped, and it must stay that way. It looks like an obvious
    `scope="session"` win — it already serialises on the fixed `TEST_CDP_PORT`,
    and 15 cdp tests each pay a Chrome launch for it. It was tried (2026-08,
    headless, otherwise-identical tree) and it is NOT safe:

        tests/daemon/e2e/test_l2_heredoc_playwright_page.py
            ::test_cross_heredoc_tab_reuse_cdp
        FAILED — PageBindTimeout: timed out binding Playwright to session
        target '…' after 2s; no replacement page was created

    …on the *first* run, in the *default* collection order — no shuffling
    needed. That test passes on every function-scoped run. `CONTEXT.md` says why
    this is structural rather than a bug to paper over: for an cdp session the
    **workspace IS the browser instance**, so one shared Chrome means one shared
    workspace, and a neighbour's leftover targets are visible to the session
    that binds next. Function scope is the isolation the cdp tests are written
    against.

    The window-count problem it was going to solve is solved by
    `_cdp_chrome_headless_env` instead: these Chromes cost 0 windows now, so
    sharing them would buy nothing but flakiness.
    """
    cfg = _load_config(env={})
    profile_name = f"bd-e2e-cdp-{uuid.uuid4().hex[:8]}"
    out = asyncio.run(_lc_mod.launch_chrome(
        cfg,
        profile=profile_name,
        persistent=False,
        port=TEST_CDP_PORT,
    ))
    handle = ChromeHandle(
        ws_url=out["ws_url"],
        profile_path=Path(out["extras"]["profile_path"]),
        pid=int(out["extras"]["pid"]),
        port=TEST_CDP_PORT,
    )
    yield handle
    _kill_chrome(handle.pid)
    shutil.rmtree(handle.profile_path, ignore_errors=True)


@pytest.fixture
def daemon_extra_env() -> dict[str, str]:
    """Extra environment for the per-test cdp daemon.

    The default is empty. A test module can override this fixture to inject
    config needed only for that test's daemon (e.g. ``BARK_ENDPOINT``).
    """
    return {}


@pytest.fixture
def e2e_cdp_daemon(e2e_chrome_cdp, e2e_artifacts_dir, daemon_extra_env, request):
    """Spawn the single daemon with a test CDP port for the cdp scenario.

    Single-global-daemon: no `--name`. Isolated from the developer's daemon (and
    from the extension `e2e_daemon`) via its own throwaway XDG_RUNTIME_DIR →
    distinct fixed socket. The skill drives the browser *through* this Mode B
    daemon (no direct-ws / Mode A); the cdp upstream is resolved lazily on the
    first client frame via `BD_CDP_PORT`. Yields the daemon's XDG_RUNTIME_DIR so
    callers can point `status`/`stop`/clients at the right fixed socket.
    """
    log_path = e2e_artifacts_dir / "daemon-cdp.log"
    log_fh = open(log_path, "wb")  # noqa: SIM115 — closed in teardown

    runtime_dir = _isolated_runtime_dir()
    env = os.environ.copy()
    env["XDG_RUNTIME_DIR"] = runtime_dir
    env["XDG_CACHE_HOME"] = str(Path(runtime_dir) / "cache")
    # Never the user's ~/.config: it holds the real Bark endpoint
    # (notifyuser/endpoint), so every test handoff would push to
    # the user's phone. A notifier test sets BARK_ENDPOINT itself.
    env["XDG_CONFIG_HOME"] = str(Path(runtime_dir) / "config")
    env.pop("BARK_ENDPOINT", None)
    env["TMPDIR"] = runtime_dir
    # ADR-0011: pin every client in this subtree to THIS daemon's endpoint.
    env["BW_DAEMON_URL"] = endpoint_url(TEST_CDP_FACADE_PORT)
    env["BD_CDP_PORT"] = str(TEST_CDP_PORT)
    # Keep daemon-side session routing aligned with helpers.run_skill() for
    # CDP attach/create parity tests.
    env["BS_HOME"] = str(Path(__file__).resolve().parent / "_bs_home" / "cdp")
    # Don't inherit the user's toml (relay_url / ports / default_backend).
    env["BD_CONFIG"] = ""
    # Per-test extras (defaults to {}; e.g. BARK_ENDPOINT for #154).
    env.update(daemon_extra_env)

    # Clear any stale daemon at this fixed socket (leftover from a crash).
    subprocess.run(["browserwright-daemon", "stop"],
                   capture_output=True, env=env)

    # The serve CLI's -v flag doesn't raise the logger level. The keyboard
    # privacy case opts in via an indirect "debug" parameter: wrap the daemon's
    # logging setup, before any WebSocket is created, without a production knob.
    daemon_entry = [sys.executable, "-m", "browserwright.daemon.cli"]
    if getattr(request, "param", None) == "debug":
        daemon_entry = [sys.executable, "-c", (
            "import logging, sys\n"
            "from browserwright.daemon.server import listener\n"
            "from browserwright.daemon.cli import main\n"
            "wire_logging = listener._wire_logging\n"
            "def debug_logging():\n"
            "    wire_logging()\n"
            "    logging.getLogger().setLevel(logging.DEBUG)\n"
            "    logging.getLogger('browserwright.daemon').debug('e2e root DEBUG enabled')\n"
            "listener._wire_logging = debug_logging\n"
            "sys.exit(main(sys.argv[1:]))\n"
        )]
        # Avoid a vacuous marker search: websockets normally truncates commands
        # at 75 characters, which can hide the middle of Input.insertText.text.
        env["WEBSOCKETS_MAX_LOG_SIZE"] = "4096"

    proc = subprocess.Popen(
        [
            *daemon_entry,
            "serve",
            "--backend", "cdp",
            "--facade-port", str(TEST_CDP_FACADE_PORT),
            "--takeover-port", "0",
            "-v",
        ],
        stdout=log_fh,
        stderr=subprocess.STDOUT,
        env=env,
    )

    # Wait until the daemon's socket answers `status` (alive).
    # NOTE: on ANY setup failure below we must reap ``proc`` before raising —
    # the teardown section only runs after ``yield``, so a live-but-hung
    # daemon would otherwise leak for the whole pytest session (and beyond).
    def _fail(msg: str):
        log_fh.flush()
        try:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2)
        except Exception:
            pass
        pytest.fail(msg)

    deadline = time.monotonic() + 10.0
    last = None
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            _fail(
                f"cdp daemon exited early with code {proc.returncode}; "
                f"see {log_path}"
            )
        status = subprocess.run(
            ["browserwright-daemon", "status", "--json"],
            capture_output=True, text=True, env=env,
        )
        if status.returncode == 0 and status.stdout.strip():
            try:
                if json.loads(status.stdout).get("alive") is True:
                    break
            except json.JSONDecodeError:
                pass
        last = status.stdout or status.stderr
        time.sleep(0.2)
    else:
        _fail(
            f"cdp daemon never came up within 10s; last status={last!r}; "
            f"see {log_path}"
        )

    _LIVE_DAEMON_LOGS["daemon-cdp"] = _daemon_log_file(runtime_dir)

    yield runtime_dir

    # Teardown.
    subprocess.run(["browserwright-daemon", "stop"],
                   capture_output=True, env=env)
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=2)
    log_fh.close()
    _LIVE_DAEMON_LOGS.pop("daemon-cdp", None)
    _harvest_daemon_log(runtime_dir, log_path, "cdp daemon")
    shutil.rmtree(runtime_dir, ignore_errors=True)


@pytest.fixture
def takeover_phone(cft_binary):
    """Seam-B fixture: separate mobile-emulated (iPhone 13) CfT browser for
    driving takeover pages without sharing a profile or port with the remote
    session Chrome.

    Call ``phone = takeover_phone(url)`` to open a takeover URL in a fresh
    iPhone 13 context; all contexts and the phone browser are cleaned up on
    fixture teardown.
    """
    from ._takeover_phone import TakeoverPhonePool

    pool = TakeoverPhonePool(executable_path=cft_binary, device="iPhone 13", headless=True)
    try:
        yield pool
    finally:
        pool.close()
