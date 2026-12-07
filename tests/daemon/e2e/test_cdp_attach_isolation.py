"""Issue #150 (1.0 slice 1): per-session tab ownership on `cdp --attach`.

Two sessions attached to the same external Chrome never adopt the user's
existing tab or each other's tabs. Each opens and owns its own tab (plus
popups opened from its tabs and `context.new_page()` tabs it creates), while
continuing to share Chrome's default browser context (cookies / sign-ins).
Ending one attached session closes only its own tabs and leaves the browser,
the user's tab, and sibling sessions untouched.

Artifact: `cdp-attach-isolation.json` in `e2e_artifacts_dir`.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from .conftest import TEST_CDP_PORT, published_endpoint, scrubbed_env

_BS_HOME = Path(__file__).resolve().parent / "_bs_home" / "cdp"
_PROXY_VARS = (
    "http_proxy", "https_proxy", "all_proxy", "no_proxy",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
)


@pytest.fixture
def local_site():
    """Minimal local HTTP server for user tab, navigation, cookies, and popups."""

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, _fmt: str, *_args) -> None:  # pragma: no cover
            return

        def do_GET(self) -> None:
            path = urllib.parse.urlsplit(self.path).path
            if path == "/user":
                body = "<!doctype html><title>user-tab</title><h1>User Tab</h1>"
            elif path == "/page-x":
                body = (
                    "<!doctype html><title>page-x</title>"
                    "<h1>Page X</h1>"
                    "<button id='open-popup' "
                    "onclick=\"window.open('/popup', '_blank')\">Open Popup</button>"
                )
            elif path == "/page-b":
                body = "<!doctype html><title>page-b</title><h1>Page B</h1>"
            elif path == "/popup":
                body = "<!doctype html><title>popup-from-a</title><h1>Popup</h1>"
            elif path == "/new-page":
                body = "<!doctype html><title>new-page-a</title><h1>New Page A</h1>"
            elif path == "/after-end":
                body = "<!doctype html><title>b-still-alive</title><h1>B Alive</h1>"
            else:
                body = f"<!doctype html><title>other</title><p>{path}</p>"
            encoded = body.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _chrome_http_json(port: int, path: str, *, method: str = "GET"):
    url = f"http://127.0.0.1:{port}{path}"
    req = urllib.request.Request(url, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=10.0) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _chrome_open_user_tab(port: int, url: str) -> dict:
    encoded = urllib.parse.quote(url, safe=":/?&=")
    return _chrome_http_json(port, f"/json/new?{encoded}", method="PUT")


def _chrome_list_pages(port: int) -> list[dict]:
    items = _chrome_http_json(port, "/json/list", method="GET")
    return [t for t in items if isinstance(t, dict) and t.get("type") == "page"]


def _cli(args: list[str], runtime_dir: str, stdin: str | None = None,
         timeout: float = 120.0) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in scrubbed_env().items() if k not in _PROXY_VARS}
    env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env.get("PATH", "")
    env["XDG_RUNTIME_DIR"] = runtime_dir
    env["TMPDIR"] = runtime_dir
    env["BW_DAEMON_URL"] = published_endpoint(runtime_dir) or ""
    env["BS_HOME"] = str(_BS_HOME)
    assert env["BW_DAEMON_URL"], "test cdp daemon did not publish its endpoint"
    binary = Path(sys.executable).with_name("browserwright")
    return subprocess.run(
        [str(binary), *args],
        input=stdin,
        capture_output=True,
        text=True,
        env=env,
        timeout=timeout,
    )


def _run_json(sid: str, runtime_dir: str, code: str) -> dict:
    proc = _cli(["-s", sid, "--code-stdin"], runtime_dir, stdin=code)
    assert proc.returncode == 0, (
        f"session {sid} failed (rc={proc.returncode}):\n"
        f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
    marker = "JSON:"
    for line in reversed(proc.stdout.splitlines()):
        if line.startswith(marker):
            return json.loads(line[len(marker):])
    raise AssertionError(f"no {marker} line in stdout:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")


def test_cdp_attach_per_session_tab_isolation(
    e2e_cdp_daemon, e2e_chrome_cdp, local_site, e2e_artifacts_dir,
):
    """Two --attach sessions on one Chrome own separate tabs, share cookies,
    track popups and context.new_page(), and end cleanly without harming
    sibling sessions or user tabs."""
    port = e2e_chrome_cdp.port
    assert port == TEST_CDP_PORT

    # 1. Open a "user" tab on Chrome BEFORE creating any session.
    user_url = f"{local_site}/user"
    user_tab = _chrome_open_user_tab(port, user_url)
    user_tid = user_tab["id"]

    new_a = _cli(
        ["session", "new", "--backend=cdp", f"--attach={port}", "--name=attach-a"],
        e2e_cdp_daemon,
    )
    assert new_a.returncode == 0, new_a.stderr
    sid_a = new_a.stdout.strip().splitlines()[-1]

    new_b = _cli(
        ["session", "new", "--backend=cdp", f"--attach={port}", "--name=attach-b"],
        e2e_cdp_daemon,
    )
    assert new_b.returncode == 0, new_b.stderr
    sid_b = new_b.stdout.strip().splitlines()[-1]

    ended_a = False
    report: dict[str, object] = {
        "user_target_id": user_tid,
        "sid_a": sid_a,
        "sid_b": sid_b,
    }
    try:
        # Step 1: Each session binds its own fresh tab, distinct from each
        # other and from the pre-existing user tab.
        probe_initial = (
            "import json\n"
            "from browserwright.session import current_session\n"
            "_ = page.url\n"
            "print('JSON:' + json.dumps({"
            "'targetId': current_session().current_target_id, "
            "'url': page.url"
            "}))\n"
        )
        init_a = _run_json(sid_a, e2e_cdp_daemon, probe_initial)
        init_b = _run_json(sid_b, e2e_cdp_daemon, probe_initial)
        report["initial"] = {"a": init_a, "b": init_b}

        tid_a = init_a["targetId"]
        tid_b = init_b["targetId"]
        assert tid_a and tid_b
        assert tid_a != tid_b, f"sessions A and B share a tab: {tid_a}"
        assert tid_a != user_tid, f"session A adopted the user tab: {tid_a}"
        assert tid_b != user_tid, f"session B adopted the user tab: {tid_b}"
        assert init_a["url"] != user_url
        assert init_b["url"] != user_url

        # Step 2 & 3: A navigates to page X and sets a cookie; B's URL is
        # unchanged, and once B visits the same origin it sees A's cookie.
        nav_a = _run_json(
            sid_a,
            e2e_cdp_daemon,
            (
                "import json\n"
                f"page.goto({f'{local_site}/page-x'!r})\n"
                "page.evaluate(\"document.cookie = 'bw_shared=from_a; path=/'\")\n"
                "print('JSON:' + json.dumps({'url': page.url, 'title': page.title()}))\n"
            ),
        )
        check_b_unchanged = _run_json(
            sid_b,
            e2e_cdp_daemon,
            "import json\nprint('JSON:' + json.dumps({'url': page.url}))\n",
        )
        assert nav_a["url"] == f"{local_site}/page-x"
        assert check_b_unchanged["url"] == init_b["url"], (
            f"navigating A changed B's URL: {init_b['url']} -> {check_b_unchanged['url']}"
        )

        nav_b = _run_json(
            sid_b,
            e2e_cdp_daemon,
            (
                "import json\n"
                f"page.goto({f'{local_site}/page-b'!r})\n"
                "cookie = page.evaluate('document.cookie')\n"
                "print('JSON:' + json.dumps({'url': page.url, 'cookie': cookie}))\n"
            ),
        )
        report["cookies"] = {"nav_a": nav_a, "nav_b": nav_b}
        assert "bw_shared=from_a" in nav_b["cookie"], (
            f"shared default context cookie missing in session B: {nav_b!r}"
        )

        # Step 4: A opens a popup via window.open(); it appears in A's tabs()
        # and NOT in B's tabs().
        popup_a = _run_json(
            sid_a,
            e2e_cdp_daemon,
            (
                "import json\n"
                "with page.expect_popup() as popup_info:\n"
                "    page.locator('#open-popup').click()\n"
                "popup = popup_info.value\n"
                "popup.wait_for_load_state('domcontentloaded')\n"
                "print('JSON:' + json.dumps({'popup_url': popup.url, 'tabs': tabs()}))\n"
            ),
        )
        tabs_b_after_popup = _run_json(
            sid_b,
            e2e_cdp_daemon,
            "import json\nprint('JSON:' + json.dumps({'tabs': tabs()}))\n",
        )
        report["after_popup"] = {
            "a": popup_a,
            "b": tabs_b_after_popup,
        }
        a_urls_after_popup = [t["url"] for t in popup_a["tabs"]]
        b_urls_after_popup = [t["url"] for t in tabs_b_after_popup["tabs"]]
        assert f"{local_site}/popup" in a_urls_after_popup, popup_a["tabs"]
        assert f"{local_site}/page-x" in a_urls_after_popup, popup_a["tabs"]
        assert f"{local_site}/popup" not in b_urls_after_popup, tabs_b_after_popup["tabs"]
        assert f"{local_site}/page-x" not in b_urls_after_popup, tabs_b_after_popup["tabs"]
        assert user_url not in a_urls_after_popup, popup_a["tabs"]
        assert user_url not in b_urls_after_popup, tabs_b_after_popup["tabs"]

        # Step 5: A creates a tab with context.new_page(); it appears in A's
        # tabs() and NOT in B's tabs().
        newpage_a = _run_json(
            sid_a,
            e2e_cdp_daemon,
            (
                "import json\n"
                "p2 = context.new_page()\n"
                f"p2.goto({f'{local_site}/new-page'!r})\n"
                "print('JSON:' + json.dumps({'p2_url': p2.url, 'tabs': tabs()}))\n"
            ),
        )
        tabs_b_after_newpage = _run_json(
            sid_b,
            e2e_cdp_daemon,
            "import json\nprint('JSON:' + json.dumps({'tabs': tabs()}))\n",
        )
        report["after_new_page"] = {
            "a": newpage_a,
            "b": tabs_b_after_newpage,
        }
        a_tabs = newpage_a["tabs"]
        b_tabs = tabs_b_after_newpage["tabs"]
        a_urls = [t["url"] for t in a_tabs]
        b_urls = [t["url"] for t in b_tabs]
        assert f"{local_site}/new-page" in a_urls, a_tabs
        assert f"{local_site}/popup" in a_urls, a_tabs
        assert f"{local_site}/page-x" in a_urls, a_tabs
        assert len(a_tabs) == 3, a_tabs
        assert b_urls == [f"{local_site}/page-b"], b_tabs

        a_owned_ids = {t["targetId"] for t in a_tabs}
        assert tid_a in a_owned_ids

        # Step 6: End session A -> A's tabs (initial, popup, new_page) vanish
        # from Chrome's /json/list; B's tab and the user tab stay; Chrome is
        # alive; B still works.
        end_a = _cli(["session", "end", sid_a], e2e_cdp_daemon)
        ended_a = True
        assert end_a.returncode == 0, f"session end A failed:\n{end_a.stdout}\n{end_a.stderr}"

        pages_after = _chrome_list_pages(port)
        remaining_ids = {p["id"] for p in pages_after}
        report["after_end_a"] = {
            "a_owned_ids": sorted(a_owned_ids),
            "remaining_ids": sorted(remaining_ids),
            "remaining_urls": [p.get("url") for p in pages_after],
        }
        for gone_id in a_owned_ids:
            assert gone_id not in remaining_ids, (
                f"session A tab {gone_id} survived session end: {pages_after}"
            )
        assert user_tid in remaining_ids, (
            f"user tab {user_tid} was closed by session end A: {pages_after}"
        )
        assert tid_b in remaining_ids, (
            f"session B tab {tid_b} was closed by session end A: {pages_after}"
        )

        # B is still alive and drivable.
        after_b = _run_json(
            sid_b,
            e2e_cdp_daemon,
            (
                "import json\n"
                f"page.goto({f'{local_site}/after-end'!r})\n"
                "print('JSON:' + json.dumps({'url': page.url, 'title': page.title()}))\n"
            ),
        )
        report["b_after_end_a"] = after_b
        assert after_b["url"] == f"{local_site}/after-end"
        assert after_b["title"] == "b-still-alive"
    finally:
        if not ended_a:
            _cli(["session", "end", sid_a], e2e_cdp_daemon)
        _cli(["session", "end", sid_b], e2e_cdp_daemon)
        (e2e_artifacts_dir / "cdp-attach-isolation.json").write_text(
            json.dumps(report, indent=2) + "\n", encoding="utf-8"
        )
