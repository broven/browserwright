"""Transparent smart waiting for Playwright ``Page.goto``.

Browserwright agents already know Playwright, so navigation should keep the
same surface while avoiding Playwright's SPA-hostile default ``wait_until=load``.
This module patches Page instances in place: callers can keep using
``page.goto(...)`` and still receive the normal Playwright ``Response | None``.
"""
from __future__ import annotations

import time
import types
from datetime import timedelta
from typing import Any

from ..errors import (
    SMART_GOTO_TIMEOUT_S,
    OperationTimeout,
    PageLoadFailed,
    PlaywrightTimeoutError,
)


_PATCHED = "_bw_smart_goto"
_ORIG_GOTO = "_bw_orig_goto"
_CONTEXT_PATCHED = "_bw_smart_new_page"
_ORIG_NEW_PAGE = "_bw_orig_new_page"
_STABLE_WINDOW_MS = 1500
_DEFAULT_TIMEOUT_MS = SMART_GOTO_TIMEOUT_S * 1000
_DOMCONTENTLOADED_TIMEOUT_MS = 10_000
# What the agent set with the public `set_default_timeout()` /
# `set_default_navigation_timeout()`, recorded on the page / context object by
# our wrappers (`_track_default_timeouts`). `None` = not set.
_DEFAULT_TIMEOUT_ATTR = "_bw_default_timeout"
_DEFAULT_NAV_TIMEOUT_ATTR = "_bw_default_navigation_timeout"
_TRACKED = "_bw_tracks_default_timeouts"


def patch_context_pages(context: Any) -> None:
    """Patch existing pages and future ``context.new_page()`` results."""
    _track_default_timeouts(context)
    for page in list(getattr(context, "pages", []) or []):
        patch_page_goto(page)
    if getattr(context, _CONTEXT_PATCHED, False):
        return

    orig_new_page = context.new_page

    def new_page(*args: Any, **kwargs: Any) -> Any:
        from .handoff_guard import check_guard

        check_guard("BrowserContext.new_page")
        page = orig_new_page(*args, **kwargs)
        patch_page_goto(page)
        return page

    try:
        setattr(context, _ORIG_NEW_PAGE, orig_new_page)
        setattr(context, "new_page", new_page)
        setattr(context, _CONTEXT_PATCHED, True)
    except Exception:  # noqa: BLE001 - best effort; returned pages still patch.
        return


def patch_page_goto(page: Any) -> Any:
    """Replace one Playwright Page instance's ``goto`` with smart waiting."""
    if getattr(page, _PATCHED, False):
        return page

    orig_goto = page.goto
    _track_default_timeouts(page)
    try:
        _track_default_timeouts(page.context)
    except Exception:  # noqa: BLE001 - best effort; the page's own still apply
        pass

    def smart_goto(self: Any, url: str, *, timeout: int | float | timedelta | None = None,
                   wait_until: str | None = None, referer: str | None = None) -> Any:
        from .handoff_guard import check_guard

        check_guard("Page.goto")
        if timeout is None:
            timeout = _default_navigation_timeout_ms(self)
        timeout_ms = _normalize_timeout(timeout)
        network = _NetworkMonitor(self)
        deadline = _deadline_for(timeout_ms)
        before_url = _url_of(self)
        try:
            response = orig_goto(url, timeout=timeout_ms,
                                 wait_until="commit", referer=referer)
        except Exception as exc:  # noqa: BLE001 - translate Playwright failures.
            # A timeout on a page still at its pre-goto URL never committed:
            # skip the probe (see `_looks_loaded`).
            if _looks_loaded(
                    self,
                    before_url if isinstance(exc, PlaywrightTimeoutError) else None):
                response = None
            else:
                network.detach()
                raise _navigation_failed(url, "commit", exc) from exc

        _wait_for_domcontentloaded(self, _remaining_timeout_ms(deadline))
        try:
            _smart_wait_settled(self, deadline, network)
        finally:
            network.detach()
        return response

    try:
        setattr(page, _ORIG_GOTO, orig_goto)
        setattr(page, "goto", types.MethodType(smart_goto, page))
        setattr(page, _PATCHED, True)
    except Exception:  # noqa: BLE001
        return page
    return page


def _normalize_timeout(timeout: int | float | timedelta | None) -> int:
    if timeout is None:
        return _DEFAULT_TIMEOUT_MS
    if isinstance(timeout, timedelta):
        return max(0, int(timeout.total_seconds() * 1000))
    try:
        timeout_ms = int(timeout)
    except (TypeError, ValueError):
        return _DEFAULT_TIMEOUT_MS
    return timeout_ms if timeout_ms >= 0 else _DEFAULT_TIMEOUT_MS


def _track_default_timeouts(obj: Any) -> None:
    """Wrap a page's or context's public ``set_default_timeout()`` /
    ``set_default_navigation_timeout()`` so smart goto knows what the agent set.

    ADR-0014: an operation timeout is the agent's own value when it set one.
    Smart goto always passes an explicit ``timeout`` to Playwright (its 60s
    default differs from Playwright's 30s), which would otherwise shadow those
    defaults. Playwright keeps them in private state, so — like ``goto`` itself
    — the public setters are wrapped and the values remembered here.
    """
    if obj is None or getattr(obj, _TRACKED, False):
        return

    def wrap(method_name: str, attr: str) -> None:
        orig = getattr(obj, method_name)

        def setter(timeout: float | None) -> None:
            from .handoff_guard import check_guard

            check_guard(f"{type(obj).__name__}.{method_name}")
            orig(timeout)
            setattr(obj, attr, timeout)

        setattr(obj, method_name, setter)

    try:
        wrap("set_default_timeout", _DEFAULT_TIMEOUT_ATTR)
        wrap("set_default_navigation_timeout", _DEFAULT_NAV_TIMEOUT_ATTR)
        setattr(obj, _TRACKED, True)
    except Exception:  # noqa: BLE001 - best effort; the smart default applies
        return


def _default_navigation_timeout_ms(page: Any) -> float | None:
    """The navigation timeout the agent set, or ``None`` (the smart default,
    60s, then applies).

    Same precedence as Playwright's own: the page's navigation default, then
    the page's default, then the context's navigation default, then the
    context's default — a page setting always overrides the context's.
    """
    try:
        context = page.context
    except Exception:  # noqa: BLE001
        context = None
    for obj in (page, context):
        if obj is None:
            continue
        for attr in (_DEFAULT_NAV_TIMEOUT_ATTR, _DEFAULT_TIMEOUT_ATTR):
            value = getattr(obj, attr, None)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return value
    return None


def _deadline_for(timeout_ms: int) -> float | None:
    if timeout_ms == 0:
        return None
    return time.monotonic() + (timeout_ms / 1000.0)


def _remaining_timeout_ms(deadline: float | None) -> int:
    if deadline is None:
        return _DOMCONTENTLOADED_TIMEOUT_MS
    return max(1, int((deadline - time.monotonic()) * 1000))


def _wait_for_domcontentloaded(page: Any, remaining_timeout_ms: int) -> None:
    try:
        page.wait_for_load_state(
            "domcontentloaded",
            timeout=_bounded_timeout(remaining_timeout_ms, _DOMCONTENTLOADED_TIMEOUT_MS),
        )
    except Exception:
        pass


def _url_of(page: Any) -> str | None:
    try:
        return page.url
    except Exception:  # noqa: BLE001
        return None


def _looks_loaded(page: Any, before_url: str | None = None) -> bool:
    """Detect successful navigations masked by commit watcher races.

    Some redirects/client transitions can leave Playwright's commit wait in an
    error state even after the document is usable. Treat any probe failure as
    not loaded so true failures still follow the existing failure path.

    ``before_url`` is passed for a timeout only. A page that timed out still on
    the URL it had before the ``goto`` never committed the navigation, so there
    is nothing to detect — and probing it is not free: the navigation is still
    pending, and the ``evaluate`` below waits for it (on the extension backend,
    until the slow page finally commits). That turned a 2s ``goto`` timeout
    into a 12s one (#121).
    """
    try:
        url = page.url
        if not url or url == "about:blank":
            return False
        if before_url is not None and url == before_url:
            return False
        from .isolated_world import isolated_evaluate
        ready_state = isolated_evaluate(page, "() => document.readyState")
        return ready_state != "loading"
    except Exception:
        return False


def _smart_wait_settled(page: Any, deadline: float | None, network: "_NetworkMonitor") -> None:
    from .isolated_world import isolated_evaluate
    try:
        isolated_evaluate(page, _INSTALL_MONITOR_JS)
    except Exception:
        return

    while deadline is None or time.monotonic() < deadline:
        remaining_ms = None if deadline is None else max(1, int((deadline - time.monotonic()) * 1000))
        poll_ms = 250 if remaining_ms is None else min(250, remaining_ms)
        try:
            settled = isolated_evaluate(page, _SETTLED_JS, _STABLE_WINDOW_MS)
        except Exception:
            return
        if settled or network.is_idle(_STABLE_WINDOW_MS):
            return
        try:
            page.wait_for_timeout(poll_ms)
        except Exception:
            return


def _bounded_timeout(total_ms: int, cap_ms: int) -> int:
    if total_ms == 0:
        return cap_ms
    return max(1, min(int(total_ms), cap_ms))


# Navigation failure buckets. These are the `reason` field of PageLoadFailed —
# an agent reads it to decide what to do next, so every bucket must point at a
# DIFFERENT next action. Two buckets that share a fix are a bug: this table
# used to collapse everything non-timeout into "network", which told users to
# check their connection while the real failure was in the CDP/relay layer.
#
# The concrete accident this replaced: the extension used to cap every
# `chrome.debugger.sendCommand` at a fixed 9000ms and reported the breach as
# "... timed out after 9000ms ...". That string contains "timed out" but NOT
# "timeout", so it missed the timeout check and fell into a branch identical
# to `network`: a whole crawl's worth of "the navigate budget expired on a
# slow page" was reported to the operator as "check your network".
#
# Since ADR-0014 that budget no longer exists: the extension's bound is
# derived from the caller's remaining call deadline. Its breach is therefore
# the caller's own deadline running out, and lands in the ordinary `timeout`
# bucket — see `_TIMEOUT_NEEDLES`.
#
# The `timeout` bucket is not a PageLoadFailed at all: it is raised as
# `OperationTimeout` (ADR-0014, exit 8), the same error every other Playwright
# call raises when it runs out of its own `timeout=`. Its fix keeps #123's rule:
# never suggest a fresh tab, check whether the navigation landed first.
_REASON_TIMEOUT = "timeout"
_REASON_NETWORK = "network"
_REASON_NAV_INTERRUPTED = "navigation-interrupted"
_REASON_TARGET_CLOSED = "target-closed"
_REASON_FRAME_DETACHED = "frame-detached"
_REASON_CDP = "cdp-transport"
_REASON_UNKNOWN = "unknown"

_DETAIL_MAX = 300

# The extension's chrome.debugger timeout (code -32001). Its bound is the
# caller's remaining call deadline (ADR-0014), so it is a timeout like any
# other. Checked before `_CLASSIFIERS`, whose `cdp-transport` bucket would
# otherwise claim it on the bare "chrome.debugger" needle.
_TIMEOUT_NEEDLES = (
    "chrome.debugger.sendcommand timed out", "-32001",
    "chrome.debugger.attach timed out", "chrome.debugger.detach timed out",
)

# Ordered most-specific-first; the first entry whose needle appears in the
# lowercased message wins. Transport buckets deliberately sit ABOVE the generic
# timeout bucket: a relay transport fault that happens to mention a timeout is
# NOT the site failing to respond, and saying so sends the operator to the
# wrong layer.
_CLASSIFIERS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    (
        # net::ERR_ABORTED is NOT a network condition: Chrome emits it when a
        # navigation is cancelled — superseded by another goto, turned into a
        # download, or killed by the page itself. Bucketing it as "network"
        # sends the user to check their connection for a race they own.
        _REASON_NAV_INTERRUPTED,
        "navigation was cancelled or superseded (download, redirect, or a "
        "competing goto on the same page); ensure only one navigation runs per "
        "page at a time, then retry page.goto(url)",
        ("net::err_aborted", "interrupted by another navigation",
         "navigation was cancel"),
    ),
    (
        _REASON_NETWORK,
        "check the URL and network; use http_get(url) to verify the site is "
        "reachable",
        ("net::", "ssl", "name_not_resolved", "err_internet_disconnected"),
    ),
    (
        _REASON_TARGET_CLOSED,
        "the tab/context backing this session went away mid-navigation; "
        "re-acquire the page (page() / `session reset <id>`) before retrying, "
        "and check whether the tab was closed by hand or by another session",
        ("target closed", "target page, context or browser has been closed",
         "browser has been closed", "page has been closed", "page was closed",
         "session closed", "has been closed"),
    ),
    (
        _REASON_FRAME_DETACHED,
        "the frame was detached mid-navigation (usually a same-page rewrite or "
        "an iframe teardown); retry page.goto(url) on a freshly acquired frame",
        ("frame was detached", "frame has been detached", "detached frame",
         "execution context was destroyed"),
    ),
    (
        _REASON_CDP,
        "the CDP path between the daemon, the extension relay and Chrome "
        "failed — a transport fault, NOT the site. Check `browserwright "
        "doctor` and the daemon log; if it repeats, recycle the session",
        ("relay send failed", "extension relay", "extension reconnected",
         "protocol error", "websocket", "ws closed", "no close frame",
         "connection closed", "chrome.debugger", "debugger is not attached"),
    ),
)


def _detail_for(exc: BaseException) -> str:
    """Original exception type + first message line, bounded.

    Playwright appends a multi-line call log to most errors; the first line is
    the part that identifies the failure. Everything below it is noise, but the
    type name never is — a bare message loses the difference between a
    TimeoutError and a transport error that happens to mention a timeout.
    """
    lines = str(exc).strip().splitlines()
    head = lines[0].strip() if lines else ""
    if len(head) > _DETAIL_MAX:
        head = head[: _DETAIL_MAX - 1] + "\u2026"
    return f"{type(exc).__name__}: {head}" if head else type(exc).__name__


def _classify(exc: BaseException) -> tuple[str, str]:
    """Map a navigation exception to (reason, fix)."""
    lower = str(exc).lower()
    timeout = (
        _REASON_TIMEOUT,
        "the navigation ran out of its timeout before the page committed; it "
        "may still land, so check page.url / snapshot() before retrying "
        "page.goto(url) (do not open a new tab). If the site is just slow, "
        "raise this goto's timeout= (default 60s; it can never outlast the "
        "call deadline `--timeout`), and verify the site with http_get(url)",
    )
    if any(needle in lower for needle in _TIMEOUT_NEEDLES):
        return timeout
    for reason, fix, needles in _CLASSIFIERS:
        if any(needle in lower for needle in needles):
            return reason, fix
    if ("timeout" in lower or "timed out" in lower
            or isinstance(exc, PlaywrightTimeoutError)
            or type(exc).__name__ == "TimeoutError"):
        return timeout
    return (
        _REASON_UNKNOWN,
        "unrecognised navigation failure — do NOT assume it is the network; "
        "read the exception detail in this message, then retry page.goto(url) "
        "once and check the daemon log if it repeats",
    )


def _navigation_failed(
    url: str, phase: str, exc: BaseException,
) -> PageLoadFailed | OperationTimeout:
    reason, fix = _classify(exc)
    detail = _detail_for(exc)
    if reason == _REASON_TIMEOUT:
        # `phase` ("commit") says how far the navigation got.
        return OperationTimeout(
            f"page.goto timed out at {phase or 'commit'}: {url}: {detail}",
            url=url, detail=detail, fix=fix)
    return PageLoadFailed(url, reason, fix=fix, detail=detail)


class _NetworkMonitor:
    def __init__(self, page: Any) -> None:
        self.page = page
        self.inflight = 0
        self.last_activity = time.monotonic()

        def on_request(*_args: Any) -> None:
            self.inflight += 1
            self.last_activity = time.monotonic()

        def on_done(*_args: Any) -> None:
            self.inflight = max(0, self.inflight - 1)
            self.last_activity = time.monotonic()

        self._handlers = {
            "request": on_request,
            "requestfinished": on_done,
            "requestfailed": on_done,
        }
        for event, handler in self._handlers.items():
            try:
                page.on(event, handler)
            except Exception:
                pass

    def is_idle(self, stable_window_ms: int) -> bool:
        quiet_s = stable_window_ms / 1000.0
        return self.inflight == 0 and (time.monotonic() - self.last_activity) >= quiet_s

    def detach(self) -> None:
        for event, handler in self._handlers.items():
            try:
                self.page.off(event, handler)
            except Exception:
                pass


_INSTALL_MONITOR_JS = """
() => {
  const w = window;
  const now = Date.now();
  if (!w.__bwSmartGoto) {
    const state = { lastMutation: now };
    try {
      const observer = new MutationObserver(() => { state.lastMutation = Date.now(); });
      observer.observe(document.documentElement || document, {
        childList: true,
        subtree: true,
        attributes: true,
        characterData: true,
      });
      state.observer = observer;
    } catch (e) {}
    w.__bwSmartGoto = state;
  }
  return true;
}
"""


_SETTLED_JS = """
(stableWindowMs) => {
  const state = window.__bwSmartGoto || {};
  const now = Date.now();
  const lastMutation = state.lastMutation || now;
  return document.readyState === "complete" &&
    (now - lastMutation) >= stableWindowMs;
}
"""
