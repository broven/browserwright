"""The resident per-session executor process.

Launched as ``python -m browserwright._executor --session <id>``. On cold start
it binds the session env, connects the facade once (``connect_over_cdp``), binds
the session's current tab, and then serves a per-session unix socket: each
inbound :class:`~browserwright._executor.protocol.ExecuteRequest` is enqueued
and a single dedicated worker thread runs the code FIFO in a namespace where
``page`` / ``context`` are the LIVE held objects and ``state`` is a persistent
dict injected by reference.

Thread model (Fork 3): sync Playwright is thread-affine — the thread that did
``connect_over_cdp`` MUST be the thread that touches the browser objects. So the
WORKER thread owns connect+bind+exec; the MAIN thread runs the accept loop and
hands work over a queue.

Startup ordering (control-plane decoupling): the socket is bound + the discovery
file is written + the accept loop starts IMMEDIATELY — BEFORE any
``connect_over_cdp``. The slow facade cold-start (which can take 10–35s on a
daemon-restart race) happens LAZILY on the worker thread, triggered by the FIRST
execute request, NOT during process startup. This keeps ``ensureExecutor``'s
control-plane RPC fast (it only waits for the socket to be listening, ~sub-second)
so it never trips the daemon websockets keepalive/timeout. The cold-start latency
is absorbed by the client's own blocking data-plane call, which has no keepalive
and a generous client-owned wait.
"""
from __future__ import annotations

import ast
import dataclasses
import io
import json
import os
import queue
import secrets
import socket
import sys
import threading
import time
import traceback
from collections.abc import Iterator
from contextlib import contextmanager, redirect_stdout
from typing import Any

from .._text import spill_text, truncate_hard
from ..errors import (
    BrowserwrightError,
    DeadlineExceeded,
    HandoffActive,
    OperationTimeout,
    TabRebindFailed,
    serialize,
)
from .protocol import (
    MAX_TEXT_CHARS,
    RECOVERY_BOUND,
    RECOVERY_REBOUND,
    RECOVERY_TARGET_GONE,
    TERMINAL_DEADLINE_EXCEEDED,
    TERMINAL_RESET_REQUESTED,
    TERMINAL_TARGET_CLOSED,
    ExecuteRequest,
    ExecuteResponse,
    recv_message,
    send_message,
)

# Cold-start facade-connect retry (Failure #4): a daemon-restart cold-start can
# race the lazily-launched cdp Chrome. ~13 attempts × 0.75s ≈ 10s of backoff
# absorbs the startup window without wedging cold-start forever (the spawn-ready
# timeout in the registry is 35s, comfortably above this).
_COLD_START_CONNECT_ATTEMPTS = 13
_COLD_START_CONNECT_BACKOFF_S = 0.75


_TARGET_CLOSED_MARKERS = (
    "target page, context or browser has been closed",
    "execution context was destroyed",
    "frame detached",
    "target closed",
    "page closed",
)


def _is_target_closed_family(exc: BaseException) -> bool:
    """True for the Playwright errors that mean "the tab binding under this
    page object is gone": TargetClosedError and its siblings (execution
    context destroyed, frame detached). The executor cannot repair the zombie
    page in place -- it must exit so the next command cold-starts and
    re-attaches the session (B, target-closed self-heal)."""
    # Control/guard exceptions are never "tab gone" and must never trigger a
    # dead-tab rebind, regardless of the blocked action name or message text.
    if isinstance(exc, HandoffActive):
        return False
    if type(exc).__name__ == "TargetClosedError":
        return True
    # Issue #86: `page.goto` is wrapped by `repl._smart_goto`, which TRANSLATES
    # the underlying TargetClosedError into `PageLoadFailed(reason=
    # "target-closed")` — a BrowserwrightError. `_execute` catches
    # BrowserwrightError in an EARLIER branch than the raw-exception one this
    # predicate used to guard, so the whole self-heal was unreachable for the
    # single most common way a session meets a dead tab: navigating. Read the
    # classifier's own bucket rather than hoping its rendered message still
    # carries the original marker text (it is bounded to 300 chars).
    if getattr(exc, "reason", None) == "target-closed":
        return True
    msg = str(exc).lower()
    return any(marker in msg for marker in _TARGET_CLOSED_MARKERS)

# `_bw_warn` is callable from a loop, so the warnings LIST needs a bound as much
# as each entry does. The overflow is folded into one final notice rather than
# dropped silently.
MAX_WARNINGS = 100


def _cut_notice(what: str, path: str | None) -> str:
    """The out-of-band line that makes a cut recoverable rather than lossy."""
    if path:
        return (
            f"{what} truncated to {MAX_TEXT_CHARS} chars; the full text is at "
            f"{path}"
        )
    return (
        f"{what} truncated to {MAX_TEXT_CHARS} chars; the full text could not "
        f"be written to disk, so re-run producing less output"
    )


def _cap_text(value: str, *, prefix: str) -> tuple[str, bool, str | None]:
    """Bound one text channel. Returns (value, was_truncated, full_text_path).

    Whole-line aware (``truncate_hard``): the transport must never be the layer
    that severs a `[ref=eN]` a producer took care to keep intact, because the
    severed token is not merely corrupt — `[ref=e2` cut from `[ref=e291]` is a
    VALID ref for a different live element, so acting on it fails silently.

    The bound is about what an agent can READ, so the untruncated value is
    spilled to disk rather than dropped (ADR-0007 §5) and the path is reported
    out-of-band by the caller. ``None`` means the spill itself failed, which
    shortens the result but never fails the call.
    """
    if len(value) <= MAX_TEXT_CHARS:
        return value, False, None
    return truncate_hard(value, MAX_TEXT_CHARS), True, spill_text(
        value, prefix=prefix
    )


def _cap_warnings(warnings: list[str]) -> tuple[list[str], bool]:
    """Bound both the number of warnings and the length of each one.

    Deliberately NOT via ``_cap_text``: warnings are the out-of-band METADATA
    channel, not content, so they are truncated but never spilled. Routing them
    through ``_cap_text`` writes one file per over-long warning — which buries
    the very spill paths these lines exist to carry, and accumulates fast
    because a warning loop produces up to MAX_WARNINGS of them per call.
    """
    capped = [
        truncate_hard(str(w), MAX_TEXT_CHARS) for w in warnings[:MAX_WARNINGS]
    ]
    dropped = len(warnings) - len(capped)
    if dropped > 0:
        capped.append(f"… {dropped} further warning(s) suppressed")
    return capped, dropped > 0


def _cap_task_result_json(raw: str | None) -> tuple[str | None, bool]:
    """Bound the task result JSON WITHOUT ever emitting invalid JSON.

    Truncating a JSON document yields one that fails
    ``ExecuteResponse.from_dict``'s own ``json.loads`` validation, which the
    client reports as a malformed response and answers by REAPING the executor
    — losing the session's persistent ``state`` over an oversized payload, a
    strictly worse outcome than the payload itself. So an over-budget result is
    replaced by a valid marker object carrying the path to the full JSON, which
    a caller that actually wants it can read.
    """
    if raw is None or len(raw) <= MAX_TEXT_CHARS:
        return raw, False
    path = spill_text(raw, prefix="task-result")
    marker: dict[str, Any] = {
        "_browserwright_truncated": True,
        "original_size": len(raw),
        "full_result_path": path,
    }
    marker["reason"] = (
        f"task result exceeded the {MAX_TEXT_CHARS}-char response bound; "
        + (
            f"the full JSON is at {path}"
            if path
            else "the full JSON could not be written to disk"
        )
    )
    return json.dumps(marker), True


@contextmanager
def _request_environment(env: dict[str, str]) -> Iterator[None]:
    """Temporarily overlay request-selected values on ``os.environ``.

    The resident executor must not retain request credentials. Snapshot only
    the selected keys, then restore each key exactly even if user code mutates
    or deletes it, raises, or exits via ``SystemExit``.
    """
    original: dict[str, tuple[bool, str | None]] = {
        name: (name in os.environ, os.environ.get(name)) for name in env
    }
    try:
        os.environ.update(env)
        yield
    finally:
        for name, (was_present, value) in original.items():
            if not was_present:
                os.environ.pop(name, None)
            else:
                # Present environment entries are always strings.
                os.environ[name] = value or ""


class _LivePageHolder:
    """Adapts a live Playwright ``page`` to the ``.page`` attribute the **view**
    factories expect (``snapshot.make_snapshot`` / ``markdown.make_read_markdown``
    were both written against the lazy ``PlaywrightHandle``). We rebind ``.page``
    whenever the worker re-binds the session tab (cold-start / target change /
    future ``reset()``), so every view observes the executor's current live page.

    One holder serves ALL views on purpose: a second holder is a second thing to
    remember to rebind, which is exactly how ``read_markdown`` shipped bound to a
    handle nobody was updating (issue #59)."""

    def __init__(self) -> None:
        self.page: Any = None


class _ResetRequested(BaseException):
    """Private control-flow signal for terminal ``reset()``.

    It inherits directly from ``BaseException`` so user code's common
    ``except Exception`` cannot accidentally swallow the reset request and
    continue issuing browser actions on a transport scheduled for recycle.
    """


class _Worker:
    """Owns the live Playwright objects + persistent ``state``; runs code FIFO.

    All Playwright access happens on THIS thread (thread-affinity). The main
    thread enqueues ``(request, reply_box)`` pairs; the worker connects on
    cold-start, then drains the queue."""

    def __init__(self, session_id: str, executor_id: str | None = None) -> None:
        self._session_id = session_id
        self._executor_id = executor_id
        self._q: "queue.Queue[tuple[ExecuteRequest, queue.Queue[ExecuteResponse]] | None]" = queue.Queue()
        # Whether cold-start (connect_over_cdp + bind) has completed. Cold-start
        # is LAZY: it runs on the worker thread on the FIRST execute request, not
        # at process start (so the control-plane `ensureExecutor` RPC returns the
        # moment the socket is listening, never waiting on the ~10-35s connect).
        self._connected = False

        # Live Playwright objects (held for the worker's lifetime).
        self._pw_cm: Any = None
        self._pw: Any = None
        self._browser: Any = None
        self._context: Any = None
        self._page: Any = None
        # The targetId the live ``page`` is bound to (recorded at bind time).
        # When the session's current target moves (switch_tab-equivalent
        # ``bind_target`` / open / close-of-current), the page must follow.
        self._page_target_id: str | None = None
        # Re-entrancy guard for target-changed rebinds (issue #21).
        self._rebinding_page = False
        # Issue #86: how many dead-tab rebinds this call has already spent.
        # The bound is ONE. A second dead tab inside a single call is not a
        # tab that needs rebinding, it is a browser that cannot hold one, and
        # answering it with another rebind is how a bug turns into a loop.
        self._rebinds_this_call = 0
        # Issue #86: set when a call failed with a target-closed-family error,
        # so the next call re-enters the bind discipline even if Playwright has
        # not yet processed the target's destruction (its `pages` cache is fed
        # by channel events that only drain while a sync call is in flight).
        self._page_maybe_dead = False
        # ADR-0013 rule 1: what this call observed about the tab binding, for
        # the daemon's recovery state machine (``ExecuteResponse
        # .recovery_event``). The executor reports; it never decides the
        # session's recovery state.
        self._call_recovery_event: dict[str, str] | None = None
        # The globals dict of the CURRENTLY executing heredoc, so a mid-call
        # rebind can swap its ``page`` name (issue #21 same-call visibility).
        self._active_globals: dict[str, Any] | None = None
        # The currently-armed facade-death handler (Fork 4).
        self._facade_death_handler: Any = None
        # PID of the daemon whose facade produced the live Browser.  The sync
        # Playwright driver does not dispatch ``disconnected`` while this
        # worker is idle, so this out-of-band identity check detects a daemon
        # replacement before we touch the stale context on the next call.
        self._facade_daemon_pid: int | None = None
        # Persistent per-session state, injected by reference each call (Fork 5).
        self._state: dict[str, Any] = {}
        # One live-page holder shared by every injected view (snapshot /
        # read_markdown). Rebound wherever `self._page` is.
        self._live_page_holder = _LivePageHolder()
        self._snapshot: Any = None
        # Per-call warnings/screenshots the running code can append to via the
        # injected `_bw_warn` / screenshot helpers. Reset at the start of each
        # _execute; collected into the ExecuteResponse.
        self._call_warnings: list[str] = []
        self._call_screenshots: list[dict[str, Any]] = []
        # C1b: what this worker is running RIGHT NOW, and since when. `None`
        # when idle. Read in-process (a SIGUSR1 dump lands next to it) and
        # published to `_ipc.executor_inflight_path` so the daemon's `status`
        # verb can answer "worker is 47s into a task" for a worker that is too
        # busy — or too wedged — to answer an RPC. Monotonic, never wall clock.
        self._inflight: dict[str, Any] | None = None
        self._inflight_lock = threading.Lock()

        # Windowed handoff guard: while a handoff is pending, Playwright's
        # client auto-dismisses a JS dialog when it believes no "dialog"
        # listener exists. Keep no-op handlers armed on the context + every page
        # so the executor's own guarded reads (page.title(), etc.) and event
        # pumping never dismiss the user's dialog. Removed when the guard lifts.
        self._dialog_guard_armed = False
        self._dialog_guard_ctx: Any = None
        self._dialog_guard_handler: Any = None
        self._dialog_page_handler: Any = None
        self._dialog_guard_pages: list[Any] = []
        # Shared-attach guard (#153 F1): one context-level dialog listener for
        # attach-owned cdp sessions, so Playwright's driver never auto-dismisses
        # another session's or the user's dialog in the shared browser.
        self._shared_dialog_handler: Any = None
        self._shared_dialog_ctx: Any = None

        self._thread = threading.Thread(
            target=self._run, name="bw-executor-worker", daemon=True)

    # ---- lifecycle ------------------------------------------------------

    def start(self) -> None:
        self._thread.start()

    def submit(self, req: ExecuteRequest) -> ExecuteResponse:
        """Enqueue a request and block for its response, ENFORCING the per-call
        timeout (Fork 3 + PR3).

        The worker thread is thread-affine to the sync-Playwright driver, so a
        running call cannot be interrupted safely in-process.  The main thread
        instead bounds the wait across queueing, cold-start, and user code.  On
        expiry it returns a terminal response; the serve loop flushes it and
        exits the whole executor process, which lets the OS tear down the
        Playwright transport without touching browser tabs."""
        box: "queue.Queue[ExecuteResponse]" = queue.Queue(maxsize=1)
        budget_s = max(req.timeout_ms, 1) / 1000.0
        deadline = time.monotonic() + budget_s
        self._q.put((req, box))
        try:
            response = box.get(timeout=budget_s)
        except queue.Empty:
            return self._deadline_exceeded(req)
        # ADR-0014, the 7-vs-8 race: a call that FAILED once its deadline had
        # run out failed because of the deadline. Classify by the clock, not by
        # which thread happened to win the hand-off: a Playwright timeout that
        # fires at the deadline (its `timeout=` was >= what was left, so the
        # deadline was the binding cap) and a relay command cut short by the
        # propagated deadline (#120; it lands `INNER_GRACE_S` after it) can
        # reach this box at or after the deadline. They are the call
        # deadline's, never an `OperationTimeout`. A call that finished is
        # left alone: its work is done, there is nothing to blame.
        if response.error is not None and time.monotonic() >= deadline:
            late = self._deadline_exceeded(req)
            return dataclasses.replace(
                response, error=late.error, exit_code=late.exit_code,
                terminal_reason=late.terminal_reason)
        return response

    @staticmethod
    def _deadline_exceeded(req: ExecuteRequest) -> ExecuteResponse:
        """The one place the internal terminal reason becomes the
        caller-facing error (ADR-0014): `terminal_reason` stays the
        daemon/client's signal to reap this exact process, while the agent
        reads `DeadlineExceeded` (exit 7) and its `--timeout` fix."""
        exc = DeadlineExceeded(timeout=req.timeout_ms / 1000.0)
        return ExecuteResponse(
            error=serialize(exc),
            exit_code=exc.exit_code,
            terminal_reason=TERMINAL_DEADLINE_EXCEEDED,
        )

    def shutdown(self) -> None:
        self._q.put(None)

    # ---- worker thread --------------------------------------------------

    def _run(self) -> None:
        """Worker loop. Cold-start is NOT done here — it is deferred to the
        first execute (see :meth:`_execute` → :meth:`_ensure_cold_started`), so
        the process can start serving its socket immediately while the slow
        facade connect happens off the control-plane RPC's critical path.

        Every exception the agent's code can raise is answered inside
        :meth:`_execute`; anything that escapes is an EXECUTOR bug
        (``_build_globals``, the pre-call reconcile, a view factory). It is
        caught here and answered, because letting it kill this thread leaves
        the main thread blocked in ``submit`` until the call deadline and
        reports a ``DeadlineExceeded`` that blames the agent's timeout — which
        is exactly how the 2026-11 Playwright-channel crash burned hours of
        misdirected diagnosis."""
        while True:
            item = self._q.get()
            if item is None:
                break
            req, box = item
            self._begin_inflight(req)
            try:
                try:
                    response = self._execute(req)
                except BaseException as exc:  # noqa: BLE001 - answer, never wedge
                    response = self._internal_error_response(exc)
            finally:
                self._end_inflight()
                # Values are restored out of os.environ by
                # `_request_environment`; also drop the request mapping before
                # this resident thread blocks on its next queue read.  Python
                # cannot promise physical erasure of immutable strings, but it
                # need not retain our explicit references.
                req.env.clear()
            box.put(response)
        self._teardown()

    def _internal_error_response(self, exc: BaseException) -> ExecuteResponse:
        """Answer a call whose failure escaped :meth:`_execute`.

        The executor stays alive: an exception this far out is a browserwright
        bug, not a statement about the call, and a retry re-enters the same
        path (a transient failure can recover, a deterministic one fails fast
        instead of hanging). The real type/message/traceback reach the agent,
        so the next occurrence names its own cause instead of masquerading as
        the caller's timeout."""
        traceback_text = traceback.format_exc()
        try:
            sys.stderr.write(
                f"executor {self._session_id}: internal error while running a "
                f"call: {type(exc).__name__}: {exc}\n{traceback_text}\n")
            sys.stderr.flush()
        except Exception:  # noqa: BLE001 - logging must not replace the error
            pass
        return self._finish(
            io.StringIO(),
            error={
                "type": type(exc).__name__,
                "msg": (f"executor internal error: {type(exc).__name__}: {exc}"),
                "fix": ("this is a browserwright bug, not a problem with the "
                        "call: report it with the traceback; retry once in case "
                        "it was transient, or `reset()` to recycle the executor"),
                "traceback": traceback_text,
            },
            exit_code=3,
        )

    # ---- in-flight introspection (C1b) ----------------------------------

    def _begin_inflight(self, req: ExecuteRequest) -> None:
        """Record + publish the call about to run.

        Deliberately records no code-derived metadata: heredocs routinely carry
        credentials, so a random request id provides correlation without an
        offline oracle for guessed code."""

        if req.task is not None:
            what = f"task:{req.task.site}/{req.task.name or '?'}"
        else:
            what = "code"
        entry = {
            "session": self._session_id,
            "executor_id": self._executor_id,
            "pid": os.getpid(),
            "what": what,
            "request_id": secrets.token_hex(16),
            "timeout_ms": req.timeout_ms,
            "started_at": time.monotonic(),
            "started_wall": time.time(),
            "connected": self._connected,
        }
        with self._inflight_lock:
            self._inflight = entry
        self._publish_inflight(entry)

    def _end_inflight(self) -> None:
        with self._inflight_lock:
            self._inflight = None
        self._publish_inflight(None)

    def _publish_inflight(self, entry: dict[str, Any] | None) -> None:
        from ..daemon import _ipc

        if entry is None:
            _ipc.write_executor_inflight(self._session_id, None)
            return
        # `started_at` is monotonic and meaningless to another process; publish
        # the wall-clock twin instead and let the reader age it.
        published = {k: v for k, v in entry.items() if k != "started_at"}
        _ipc.write_executor_inflight(self._session_id, published)

    def inflight_snapshot(self) -> dict[str, Any] | None:
        """The in-process view: what this worker is running, plus its age."""
        with self._inflight_lock:
            entry = dict(self._inflight) if self._inflight is not None else None
        if entry is None:
            return None
        entry["elapsed_s"] = round(
            max(0.0, time.monotonic() - entry["started_at"]), 3)
        return entry

    def _ensure_cold_started(self) -> None:
        """Lazily connect the facade + bind the session's current tab — ON the
        first execute (worker thread), NOT at process start.

        Idempotent: a no-op once connected (subsequent executes reuse the live
        objects). Raises on a failed connect; the caller (:meth:`_execute`)
        turns that into an actionable error response so the agent sees it. A
        failed cold-start leaves ``_connected`` False, so the NEXT execute retries the connect —
        matching the facade-death cold-restart discipline.

        Reuses the shared connect+bind free functions (single source of truth
        for the FATAL "no Playwright CDP session over the extension facade"
        constraint). Bind the session FIRST so ``current_session()`` /
        ``resolve_current_target()`` resolve the right ledger record."""
        if self._connected:
            try:
                from ..daemon import _ipc

                current_daemon_pid = _ipc.ping_status_sync().pid
            except Exception:  # noqa: BLE001 - the connect path reports details
                current_daemon_pid = None
            if (self._facade_daemon_pid is not None
                    and current_daemon_pid != self._facade_daemon_pid):
                self._on_facade_dead(self._browser)
            # A resident executor is usually parked in ``queue.get`` between
            # calls.  Playwright's sync driver only dispatches the browser
            # ``disconnected`` event while a sync API call pumps its fiber, so
            # a daemon swap can leave this flag stale until the next command.
            # Pump once before trusting it; the armed callback then clears the
            # old objects and this same call reconnects below.  Without this,
            # the first post-swap command tries to bind on the dead context,
            # times out, and the client reaps the adopted executor (losing
            # persistent Python state).
            try:
                from ..repl.playwright_handle import drain_page_events

                if self._context is not None:
                    drain_page_events(self._context)
            except Exception:  # noqa: BLE001 - liveness pump is best-effort
                pass
            if self._connected:
                is_connected = getattr(self._browser, "is_connected", None)
                try:
                    alive = bool(is_connected()) if callable(is_connected) else True
                except HandoffActive:
                    alive = True
                except Exception:  # noqa: BLE001 - a failed probe is disconnected
                    alive = False
                if not alive:
                    self._on_facade_dead()
            if self._connected:
                return
        from .. import session_registry as reg
        from ..session import Session, set_session
        from ..session_ctx import resolve_session

        # Bind the session from the ledger (same as inline.py's entrypoint).
        rec = resolve_session(self._session_id)
        self._session_human_input = reg.human_input_enabled(rec)
        set_session(Session(record=rec))
        # Enter the sync_playwright() driver ONCE — on the FIRST cold-start only.
        # On a retry after a failed connect we REUSE the live driver (just re-run
        # `_connect_and_bind` below), NEVER re-enter the manager: its event loop
        # is thread-bound and cannot be restarted once `__exit__`-ed
        # ("Event loop is closed").
        if self._pw_cm is None:
            self._start_driver()
        # Raises on a still-dead facade; `_connected` stays False so the next
        # execute retries the connect on the SAME live driver (or the process is
        # reaped and a fresh ensure cold-starts a new one). The driver is NOT
        # torn down here — only `_teardown` (process exit) exits the manager.
        self._connect_and_bind()
        self._connected = True

    def _start_driver(self) -> None:
        """Enter ``sync_playwright()`` ONCE (cold-start only).

        Playwright's sync driver runs a thread-bound asyncio event loop that
        CANNOT be restarted in the same thread once stopped — re-entering
        ``sync_playwright()`` on the worker after a prior ``__exit__`` yields
        "Event loop is closed." So the driver is entered exactly once here at
        The manager is ``__exit__``-ed only at :meth:`_teardown` (process exit).
        MUST run on the worker thread (Playwright sync is thread-affine)."""
        from playwright.sync_api import sync_playwright

        self._pw_cm = sync_playwright()
        self._pw = self._pw_cm.__enter__()

    def _connect_and_bind(self) -> None:
        """``connect_over_cdp`` to the facade on the live ``self._pw`` driver,
        bind the session's current tab, rebind ``snapshot``, and arm
        facade-death.

        It does not enter/exit the ``sync_playwright()`` manager — that is
        :meth:`_start_driver` / :meth:`_teardown`'s job.  MUST run on the worker
        thread (Playwright sync is thread-affine)."""
        from ..repl import playwright_handle as ph
        from ..repl.snapshot import make_snapshot
        from ..session import current_session

        # Failure #4 defense-in-depth: a daemon-restart cold-start races the cdp
        # Chrome that `ensureExecutor` is bringing up lazily — the facade can
        # 404/403 for a brief window while Chrome binds its CDP port. Retry a few
        # times over ~10s so the startup race doesn't hard-fail the executor.
        # `ensureExecutor` now also pre-launches Chrome before returning the exec
        # socket, so this is belt-and-suspenders, not the primary fix.
        sess = current_session()
        self._browser = ph.connect_over_cdp(
            self._pw, session_id=ph._session_id_from(sess),
            attempts=_COLD_START_CONNECT_ATTEMPTS,
            backoff_s=_COLD_START_CONNECT_BACKOFF_S)
        self._context = ph.context_for_browser(self._browser)
        # F1: subscribe at connect time BEFORE binding/pumping page events.
        self._install_shared_attach_dialog_handler(sess)
        self._page = ph.bind_current_page(self._context, sess)
        self._page_target_id = sess.current_target_id
        self._live_page_holder.page = self._page
        self._snapshot = make_snapshot(
            self._live_page_holder,
            # Late-bound on purpose: `_call_warnings` is REPLACED each
            # call, so a bound `.append` captured here would append into
            # the previous call's list and the notice would vanish.
            warn=lambda m: self._call_warnings.append(m),
        )
        try:
            from ..daemon import _ipc

            self._facade_daemon_pid = _ipc.ping_status_sync().pid
        except Exception:  # noqa: BLE001 - browser connection itself is live
            self._facade_daemon_pid = None
        self._arm_facade_death()
        # Issue #21: the live page must follow the session's current target
        # (``session_runtime.bind_target`` / ``open_session_tab`` /
        # close-of-current). Register the executor's rebind hook AFTER the
        # cold-start bind so the hook never fires mid-bind.
        from ..session_runtime import set_target_changed_hook
        set_target_changed_hook(self._on_target_changed)
        # If a handoff is already pending (guard armed before/while this cold
        # start runs), arm dialog handlers and flush the subscription messages
        # before returning to the caller.
        from ..repl.handoff_guard import set_guard_change_hook
        set_guard_change_hook(self._on_handoff_guard_change)
        self._sync_dialog_guard()

    # ---- issue #21: live page follows the session's current target ---------

    def _on_target_changed(self, sess) -> None:
        """Target-changed hook (``session_runtime``): re-resolve + rebind the
        live page when the session's current tab moved.

        Fired by ``bind_target`` (switch_tab), ``register_recovered``
        (open_session_tab / recovery), and close-of-current. Runs on the worker
        thread (agent code calls those functions there), so touching the live
        Playwright objects is thread-safe."""
        if not self._connected or self._context is None or self._page is None:
            return
        if self._rebinding_page:
            return
        # Same target already bound — nothing to do (idempotent switch_tab).
        target_id = getattr(sess, "current_target_id", None)
        if target_id == self._page_target_id:
            return
        self._rebinding_page = True
        try:
            self._rebind_page(sess)
        finally:
            self._rebinding_page = False

    def _rebind_page(self, sess=None, *, strict: bool = False) -> None:
        """Rebind ``self._page`` (and the running heredoc's ``page`` name) to
        the session's current target, re-resolving through the same
        reuse/recover/adopt/open discipline the cold-start bind uses.

        ``sess`` is the session whose binding changed (the hook passes the
        one ``bind_target`` / ``open_session_tab`` / ``close_session_tab``
        received); falls back to ``current_session()`` for the pre-execute
        reconcile path.

        ``strict=True`` is the issue #86 dead-tab path: RAISE
        ``TabRebindFailed`` instead of warning and keeping the old page. The
        lenient behaviour is right when the old page is still usable (a
        ``switch_tab`` whose destination could not be resolved); it is exactly
        wrong when the old page IS the corpse being replaced, because "keep the
        old page and warn" is how this failure became permanent."""
        from ..repl import playwright_handle as ph
        from ..repl.handoff_guard import suspend_handoff_guard
        from ..repl.snapshot import make_snapshot

        if sess is None:
            from ..session import current_session
            sess = current_session()
        with suspend_handoff_guard():
            if strict:
                page = ph.rebind_dead_page(self._context, sess)
            else:
                try:
                    page = ph.bind_current_page(self._context, sess)
                except Exception as e:  # noqa: BLE001 - keep the old page + warn
                    self._call_warnings.append(
                        f"page rebind to the session's current tab failed: {e}")
                    return
        self._page = page
        self._page_target_id = sess.current_target_id
        self._live_page_holder.page = page
        self._snapshot = make_snapshot(
            self._live_page_holder,
            # Late-bound on purpose: `_call_warnings` is REPLACED each
            # call, so a bound `.append` captured here would append into
            # the previous call's list and the notice would vanish.
            warn=lambda m: self._call_warnings.append(m),
        )
        # Same-call visibility: swap `page` inside the RUNNING heredoc's
        # globals so statements after switch_tab() see the new page.
        if self._active_globals is not None:
            self._active_globals["page"] = page

    # ---- issue #86: a session whose tab died must rebind, not fail forever --

    def _live_page_is_dead(self) -> bool:
        """Is the held ``page`` a handle to a tab that no longer exists?

        Drains queued channel events first: the executor sits in ``queue.get``
        between calls, so a tab that died while it was idle has not been
        reported to ``page.is_closed()`` yet. Without the drain the probe is
        blind to exactly the case issue #86 is about.
        """
        from ..repl.playwright_handle import drain_page_events, page_is_dead

        if self._context is not None:
            drain_page_events(self._context)
        return page_is_dead(self._page)

    def _rebind_dead_page(self) -> bool:
        """Issue #86: re-enter the bind discipline for a dead tab. ONE attempt.

        The executor holds ``self._page`` for its whole life, so a tab that
        dies under it used to make EVERY later call in that session fail in
        1-4ms with ``TargetClosedError`` — for good. Nothing was wrong with the
        session, the browser, or the URL; the binding was simply never
        revisited.

        Recovery goes through ``bind_current_page`` →
        ``resolve_current_target``, never ``context.new_page()``: only the
        agent path opens the replacement tab INSIDE this session's tab group,
        which is what keeps the ledger and the Playwright view on one tab (see
        ``bind_current_page``'s docstring — an un-grouped tab is ledger drift
        and tab explosion).

        Returns True when a live page is bound, False when this call has
        already spent its one attempt (or a rebind is already in flight).
        Raises ``TabRebindFailed`` (a DIFFERENT error from the dead-tab
        condition, on purpose) when the rebind itself fails — the caller turns
        either outcome into a terminal response, so a browser that genuinely
        cannot hold a tab open never turns into a rebind loop.
        """
        from ..session import current_session

        # Armed BEFORE the attempt and cleared only on success, so a rebind
        # that could not even run (re-entrancy, budget spent) still leaves the
        # next call knowing the binding is suspect.
        self._page_maybe_dead = True
        if self._rebinding_page or self._rebinds_this_call >= 1:
            return False
        self._rebinds_this_call += 1
        self._rebinding_page = True
        try:
            self._rebind_page(current_session(), strict=True)
        finally:
            self._rebinding_page = False
        self._page_maybe_dead = False
        self._report_recovery(
            RECOVERY_REBOUND, "executor re-bound page to a live session tab")
        return True

    def _report_recovery(self, kind: str, detail: str) -> None:
        """Record this call's tab-binding outcome for the daemon. A later
        outcome in the same call supersedes an earlier one."""
        self._call_recovery_event = {"kind": kind, "detail": detail}

    # ---- handoff dialog auto-dismiss guard (ADR-0018, #153) ----------------

    def _on_handoff_guard_change(self, _guarded: bool) -> None:
        self._sync_dialog_guard()

    def _sync_dialog_guard(self) -> None:
        """Keep no-op "dialog" listeners armed exactly while a handoff is pending.

        Playwright's client dismisses a dialog as soon as it believes nobody
        listens (``BrowserContext._on_dialog`` / server ``dialogDidOpen``).
        Guarded reads through the executor must never do that to the human's
        dialog. Both the context and every page carry a handler because
        Playwright's server-side subscription check looks at both.
        """
        from ..repl.handoff_guard import current_handoff_id

        guarded = current_handoff_id() is not None
        ctx = self._context
        if guarded and self._dialog_guard_armed and self._dialog_guard_ctx is not ctx:
            # The context was replaced (reconnect) under an armed guard.
            self._dialog_guard_armed = False
            self._dialog_guard_ctx = None
            self._dialog_guard_handler = None
            self._dialog_page_handler = None
            self._dialog_guard_pages = []
        if guarded and not self._dialog_guard_armed and ctx is not None:
            def _noop_dialog(_dialog: Any) -> None:
                return None

            def _on_new_page(page: Any) -> None:
                self._arm_dialog_handler(page)
                self._flush_playwright_events(ctx)

            self._dialog_guard_armed = True
            self._dialog_guard_ctx = ctx
            self._dialog_guard_handler = _noop_dialog
            self._dialog_page_handler = _on_new_page
            try:
                ctx.on("dialog", _noop_dialog)
                ctx.on("page", _on_new_page)
            except Exception as e:  # noqa: BLE001 - never break a call over this
                self._call_warnings.append(
                    f"could not arm handoff dialog guard: {e}")
                self._dialog_guard_armed = False
                return
            for page in list(getattr(ctx, "pages", []) or []):
                self._arm_dialog_handler(page)
            self._arm_dialog_handler(self._page)
            self._flush_playwright_events(ctx)
            return

        if not guarded and self._dialog_guard_armed:
            self._disarm_dialog_guard()
            self._flush_playwright_events(self._dialog_guard_ctx or ctx)

    def _arm_dialog_handler(self, page: Any) -> None:
        handler = self._dialog_guard_handler
        if page is None or handler is None:
            return
        if page in self._dialog_guard_pages:
            return
        try:
            page.on("dialog", handler)
            self._dialog_guard_pages.append(page)
        except Exception:  # noqa: BLE001 - page may be closing
            pass

    def _disarm_dialog_guard(self) -> None:
        ctx = self._dialog_guard_ctx
        handler = self._dialog_guard_handler
        page_handler = self._dialog_page_handler
        pages = list(self._dialog_guard_pages)
        self._dialog_guard_armed = False
        self._dialog_guard_ctx = None
        self._dialog_guard_handler = None
        self._dialog_page_handler = None
        self._dialog_guard_pages = []
        if handler is not None:
            for page in pages:
                try:
                    page.remove_listener("dialog", handler)
                except Exception:  # noqa: BLE001
                    pass
        if ctx is not None:
            try:
                if page_handler is not None:
                    ctx.remove_listener("page", page_handler)
                if handler is not None:
                    ctx.remove_listener("dialog", handler)
            except Exception:  # noqa: BLE001
                pass

    # ---- shared-attach dialog ownership (#153 F1) --------------------------

    def _install_shared_attach_dialog_handler(self, sess: Any) -> None:
        """Register one context-level dialog listener for attach-owned CDP sessions.

        On ``cdp --attach`` the executor's Playwright driver is connected to a
        browser shared with other sessions and the user, and it sees every page.
        Playwright dismisses a dialog the moment no listener exists at page or
        context level — so an idle executor could answer another session's or
        the user's dialog away. Registering a handler at connect time makes the
        driver leave every dialog alone; ``_handle_shared_attach_dialog`` then
        decides per dialog whether to mirror Playwright's default dismissal.
        """
        rec = getattr(sess, "session_record", None) or {}
        ctx = self._context
        if rec.get("backend") != "cdp" or rec.get("owner") != "attach":
            self._shared_dialog_handler = None
            self._shared_dialog_ctx = None
            return
        if ctx is None:
            return
        if self._shared_dialog_handler is not None and self._shared_dialog_ctx is ctx:
            return
        self._shared_dialog_handler = None
        self._shared_dialog_ctx = ctx

        def _on_shared_dialog(dialog: Any) -> None:
            self._handle_shared_attach_dialog(dialog)

        try:
            ctx.on("dialog", _on_shared_dialog)
        except Exception as e:  # noqa: BLE001 - never break cold-start over this
            self._call_warnings.append(
                f"could not register shared-attach dialog guard: {e}")
            return
        self._shared_dialog_handler = _on_shared_dialog

    def _dialog_page_is_owned(self, page: Any) -> bool:
        """Use the dialog page's exact target id and the daemon's owned set.

        An auxiliary page CDP session asks Target.getTargetInfo (NEVER
        Page.getFrameTree, which can stall with a dialog open). Both the probe
        and detach have a short timeout; any failure/doubt leaves it alone.
        URL matching cannot prove ownership in a shared browser.
        """
        import asyncio

        if page is None or self._context is None:
            return False

        async def probe() -> str | None:
            ch = None
            try:
                ch = await self._context._impl_obj.new_cdp_session(page._impl_obj)
                result = await ch.send("Target.getTargetInfo", {})
                return (result.get("targetInfo") or {}).get("targetId")
            finally:
                if ch is not None:
                    try:
                        await asyncio.wait_for(ch.detach(), timeout=0.5)
                    except Exception:  # noqa: BLE001 - never block a dialog
                        pass

        try:
            from ..repl.handoff_guard import suspend_handoff_guard
            from ..repl.playwright_handle import _agent_page_targets
            from ..session import current_session

            with suspend_handoff_guard():
                target_id = page._sync(asyncio.wait_for(probe(), timeout=1.5))
                if not target_id:
                    return False
                targets = _agent_page_targets(current_session())
            return any(t.get("targetId") == target_id for t in targets)
        except Exception:  # noqa: BLE001 - doubt -> leave it alone
            return False

    def _has_agent_dialog_listener(self, dialog: Any) -> bool:
        """Whether agent code registered a dialog handler (ours don't count)."""
        internal_handlers = (
            self._dialog_guard_handler, self._shared_dialog_handler,
        )
        for obj in (self._context, getattr(dialog, "page", None)):
            if obj is None:
                continue
            try:
                impl = getattr(obj, "_impl_obj", obj)
                ours = {
                    obj._wrap_handler(h) if hasattr(obj, "_wrap_handler") else h
                    for h in internal_handlers if h is not None
                }
                if any(handler not in ours for handler in impl.listeners("dialog")):
                    return True
            except Exception:  # noqa: BLE001 - unknown -> leave dialog alone
                return True
        return False

    def _handle_shared_attach_dialog(self, dialog: Any) -> None:
        """Per-dialog ownership decision for attach-owned shared browsers.

        Not ours → do nothing (leave the dialog for its owner).
        Ours + handoff pending → do nothing (the takeover page answers).
        Ours + an agent handler → do nothing (Playwright calls theirs).
        Ours otherwise → mirror Playwright's default (accept beforeunload,
        dismiss anything else) so an agent's own page never wedges.
        """
        try:
            page = getattr(dialog, "page", None)
            ours = self._dialog_page_is_owned(page)
            if not ours:
                return
            from ..repl.handoff_guard import current_handoff_id

            if current_handoff_id() is not None:
                return
            if self._has_agent_dialog_listener(dialog):
                return
            dtype = str(getattr(dialog, "type", "") or "")
            if dtype == "beforeunload":
                dialog.accept()
            else:
                dialog.dismiss()
        except Exception as e:  # noqa: BLE001 - never break the executor
            self._call_warnings.append(
                f"shared-attach dialog handling failed: {e}")

    def _flush_playwright_events(self, context: Any | None) -> None:
        """Pump Playwright's sync dispatcher so listener subscription changes
        reach the driver and any pending dialog events are delivered now rather
        than at the next unrelated sync call (e.g. ``page.title()``).

        This is internal plumbing: suspend the handoff guard (``expect_page``
        is blocked for agent code) so arming mid-call flushes too.
        """
        if context is None:
            return
        try:
            from ..repl.handoff_guard import suspend_handoff_guard
            from ..repl.playwright_handle import drain_page_events

            with suspend_handoff_guard():
                drain_page_events(context, timeout=0.01)
        except Exception:  # noqa: BLE001 - best effort
            pass

    def _reconcile_page_binding(self) -> None:
        """Before each execute, rebind the live page if the session's DURABLE
        current target (ledger) moved — e.g. an in-process CLI heredoc called
        ``bind_target`` / ``close_session_tab`` without touching the page
        surface, or a previous call left the ledger ahead of this executor.

        Issue #86 rides on the same pre-call hook: a page whose tab is GONE is
        rebound here too. The ledger comparison below cannot see that case —
        when a tab dies without anyone telling browserwright, the ledger still
        names the dead target, so it matches ``_page_target_id`` and the
        reconcile returned early. Checking liveness is what makes the dead
        binding recoverable instead of permanent, and it is cheap: both probes
        in ``page_is_dead`` are local, with no CDP round-trip."""
        if not self._connected or self._context is None or self._page is None:
            return
        if self._rebinding_page:
            return
        if self._page_maybe_dead or self._live_page_is_dead():
            # `_live_page_is_dead()` pumps Playwright events via
            # `drain_page_events`. If `Browser.disconnected` arrived during
            # that pump, `_on_facade_dead` cleared `self._connected` and
            # `self._context` — that is a dropped browser/facade transport,
            # NOT a single dead tab, so re-enter cold-start reconnect instead
            # of passing `self._context=None` into `rebind_dead_page`.
            if not self._connected or self._context is None:
                self._ensure_cold_started()
                return
            self._rebind_dead_page()
            return
        try:
            from .. import session_registry as reg
            rec = reg.get(self._session_id)
            ledger_target = ((rec.get("runtime") or {}).get("current_target_id")
                             if isinstance(rec, dict) else None)
        except Exception:  # noqa: BLE001 - best-effort reconcile
            return
        if not isinstance(ledger_target, str) or ledger_target == self._page_target_id:
            return
        from ..session import current_session
        sess = current_session()
        sess.current_target_id = ledger_target
        self._rebinding_page = True
        try:
            self._rebind_page(sess)
        finally:
            self._rebinding_page = False

    def _reset(self) -> None:
        """Request terminal executor recycle without touching browser tabs.

        Reconnecting in-place used to abandon the old facade CDP transport,
        leaking one bridge per reset.  Reset is now terminal control flow:
        statements after ``reset()`` do not run, the response is flushed, and
        the thin client asks the daemon to reap this exact executor instance.
        The next command cold-starts and rebinds the session's current tab.
        """
        raise _ResetRequested()

    def _arm_facade_death(self) -> None:
        """Fork 4: when the facade transport drops (daemon restarted → facade ws
        gone), self-exit cleanly rather than live-reconnecting. The daemon's
        crash-reaper then drops us from the registry, and the NEXT heredoc
        cold-starts a fresh executor that re-binds the session's current tab via
        the ledger fast-path. `state` is LOST on this path — acceptable + by
        design (same as `reset()`); the cold restart is simpler + already
        correct vs patching a live connection.

        Playwright fires the browser `disconnected` event from its own driver
        thread; we hard-exit the process from there so the worker thread (which
        may be blocked in a queue.get) doesn't have to notice.

        The handler reference is retained for testability and lifecycle
        introspection."""
        # Capture the exact connection this callback belongs to.  A
        # disconnected event from the old daemon can be delivered late while
        # the worker is already connecting a replacement Browser; that stale
        # callback must not clear the newly assigned objects.
        armed_browser = self._browser

        def handler(*_):
            return self._on_facade_dead(armed_browser)

        try:
            self._browser.on("disconnected", handler)
            self._facade_death_handler = handler
        except Exception:  # noqa: BLE001 - never let arming break cold-start
            self._facade_death_handler = None

    def _on_facade_dead(self, browser: Any | None = None) -> None:
        """ADR-0013 rule 1: survive the daemon, reconnect lazily.

        This used to ``os._exit(0)`` ("Fork 4"), which made every daemon
        restart destroy every session's ``state``. Now the executor only
        forgets its Playwright objects; the next call finds ``_connected``
        False and re-runs :meth:`_connect_and_bind` on the same live driver —
        the exact path a failed cold-start already retries. The replacement
        daemon adopts this process from its discovery record, so the agent's
        variables survive the swap. If no daemon comes back, the reconnect
        fails with an actionable error and the flag stays False for the next
        attempt; the daemon's idle reaper eventually retires us.

        Fires on Playwright's driver thread; only flags and references are
        touched here, never the (thread-affine) Playwright objects."""
        if browser is not None and self._browser is not browser:
            return
        sys.stderr.write(
            f"executor {self._session_id}: facade transport dropped "
            "(daemon restart, or the link to the browser); will reconnect on "
            "the next call\n")
        self._connected = False
        self._facade_death_handler = None
        self._facade_daemon_pid = None
        self._browser = None
        self._context = None
        self._page = None
        self._live_page_holder.page = None
        # #153: the armed dialog handlers (and their pages) died with the old
        # context; forget them so the next cold start re-arms cleanly.
        self._dialog_guard_armed = False
        self._dialog_guard_ctx = None
        self._dialog_guard_handler = None
        self._dialog_page_handler = None
        self._dialog_guard_pages = []
        # The context (and its F1 listener) died with the connection; it is
        # re-registered on the next cold start.
        self._shared_dialog_handler = None
        self._shared_dialog_ctx = None
        # The session's control-plane socket to the old daemon is dead too;
        # drop it so the rebind dials the replacement instead of a corpse.
        try:
            from ..session import current_session
            sess = current_session()
            close = getattr(sess, "close", None)
            if callable(close):
                close()
            invalidate = getattr(getattr(sess, "daemon", None), "invalidate", None)
            if callable(invalidate):
                invalidate()
        except Exception:  # noqa: BLE001 - best-effort; the rebind re-dials
            pass

    def _execute(self, req: ExecuteRequest) -> ExecuteResponse:
        """Run one code blob in the persistent namespace, capturing stdout +
        the full PR3 output protocol (return value / warnings / screenshots /
        truncation / error-with-traceback).

        Runs on the worker thread (Playwright thread-affinity). The per-call
        timeout is enforced by :meth:`submit` on the executor's main thread;
        this method itself runs the code until completion or process exit.

        Cold-start (connect_over_cdp + bind) is performed HERE, lazily, on the
        first execute — so the slow connect is absorbed by this data-plane call,
        not the control-plane `ensureExecutor` RPC. A cold-start failure becomes
        an actionable error response (the agent should `reset()` / retry once
        the facade is up); `_connected` stays False so the next execute retries."""
        self._call_warnings = []
        self._call_screenshots = []
        self._rebinds_this_call = 0
        self._call_recovery_event = None
        # Apply daemon's authoritative handoff stamp (sticky by gen) before
        # running user code. Internal cold-start / tab-reconcile plumbing runs
        # with the guard temporarily suspended so read calls still work on a
        # cold executor while a handoff is active.
        from ..repl.handoff_guard import apply_stamp, suspend_handoff_guard

        if isinstance(req.handoff, dict):
            apply_stamp(req.handoff.get("id"), req.handoff.get("gen", -1))
        try:
            with suspend_handoff_guard():
                self._ensure_cold_started()
        except BrowserwrightError as e:
            return self._finish(
                io.StringIO(), error=serialize(e), exit_code=e.exit_code)
        except BaseException as e:  # noqa: BLE001 - surface cold-start failure
            return self._finish(
                io.StringIO(),
                error={
                    "type": type(e).__name__,
                    "msg": f"executor cold-start failed: {e}",
                    "fix": ("the facade/browser was not reachable on first use; "
                            "retry the call (a fresh connect is attempted), or "
                            "end the session to recycle the executor if it "
                            "persists"),
                    "traceback": traceback.format_exc(),
                },
                exit_code=3)
        # #153: an already-connected executor must arm/disarm the dialog guard
        # for this request's stamp before running user code or pumping events.
        try:
            self._sync_dialog_guard()
        except Exception as e:  # noqa: BLE001 - the call itself must still run
            self._call_warnings.append(f"handoff dialog guard sync failed: {e}")
        # Issue #21: a mid-call target change (switch_tab) must swap the
        # running heredoc's `page` name too, not just the next call's.
        # Also reconcile the live page against the session's DURABLE current
        # target before running this call (a separate process may have moved
        # the ledger binding without this executor noticing) — and, issue #86,
        # rebind if the tab the live page points at is gone.
        try:
            with suspend_handoff_guard():
                self._reconcile_page_binding()
        except TabRebindFailed as e:
            # The tab is gone AND opening a replacement failed. This is the
            # bound on issue #86's recovery: escalate to the pre-existing
            # cold-restart (terminal recycle) instead of attempting another
            # rebind, and answer with the DISTINCT error so the caller can tell
            # "the tab died" from "the browser cannot give me a tab at all".
            self._report_recovery(RECOVERY_TARGET_GONE, str(e)[:200])
            return self._finish(
                io.StringIO(), error=serialize(e), exit_code=e.exit_code,
                terminal_reason=TERMINAL_TARGET_CLOSED)
        except BrowserwrightError as e:
            # A dropped facade during reconcile re-enters `_ensure_cold_started()`.
            # Surface `FacadeUnavailable` / `PageBindTimeout` identically to the
            # cold-start path above (non-terminal, retryable, preserving `state`
            # per ADR-0013) instead of letting it escape to `_internal_error_response`.
            return self._finish(
                io.StringIO(), error=serialize(e), exit_code=e.exit_code)
        self._active_globals = globals_ = self._build_globals()
        buf = io.StringIO()
        return_value: str | None = None
        task_result_json: str | None = None
        try:
            with _request_environment(req.env):
                try:
                    with redirect_stdout(buf):
                        if req.task is None:
                            return_value = self._exec_with_return(req.code, globals_)
                        else:
                            result = self._run_task_on_live_surface(
                                req.task.site,
                                req.task.name,
                                isolated=req.task.isolated,
                                **req.task.args,
                            )
                            try:
                                return_value = repr(result)
                            except Exception:  # noqa: BLE001
                                return_value = (
                                    f"<{type(result).__name__} (repr failed)>"
                                )
                            task_result_json = json.dumps(result, default=str)
                except _ResetRequested:
                    return self._finish(
                        buf,
                        warnings=[
                            (
                                "executor reset requested; statements after "
                                "reset() were not run"
                            )
                        ],
                        terminal_reason=TERMINAL_RESET_REQUESTED,
                    )
                except BrowserwrightError as e:
                    # Issue #86: `page.goto` failures arrive here, not in the
                    # raw-exception branch below — `repl._smart_goto` has
                    # already translated the underlying TargetClosedError into
                    # `PageLoadFailed(reason="target-closed")`. That is why the
                    # target-closed recovery under this branch's sibling was
                    # unreachable for the most common way a session meets a
                    # dead tab, and why a dead tab stayed dead forever.
                    if _is_target_closed_family(e):
                        return self._target_closed_response(
                            buf, serialize(e), e.exit_code)
                    error = serialize(e)
                    if isinstance(e, OperationTimeout):
                        # Smart goto's timeout: keep the traceback, which
                        # says WHICH call ran out.
                        error["traceback"] = traceback.format_exc()
                    return self._finish(
                        buf, error=error, exit_code=e.exit_code)
                except SystemExit as e:
                    code = int(e.code) if isinstance(e.code, int) else 0
                    return self._finish(buf, exit_code=code)
                except BaseException as e:  # noqa: BLE001 - surface to the client
                    # Restore traceback fidelity: the in-process path writes
                    # `traceback.format_exc()` to stderr; a shipped heredoc must
                    # show the SAME traceback. We carry it on the serialized error.
                    from ..errors import (
                        operation_timeout_from,
                        playwright_error_fix,
                    )

                    op = operation_timeout_from(e)
                    if op is not e:
                        # ADR-0014: inside the code a Playwright call raises
                        # Playwright's own TimeoutError (we never patch it);
                        # escaping the code, it is REPORTED as an operation
                        # timeout — exit 8, executor kept. The traceback (the
                        # original frames, ending in the reported type) says
                        # which call ran out.
                        error = serialize(op)
                        error["traceback"] = "".join(
                            traceback.format_exception(op))
                        return self._finish(
                            buf, error=error, exit_code=op.exit_code)
                    error = {
                        "type": type(e).__name__,
                        "msg": str(e),
                        "traceback": traceback.format_exc(),
                    }
                    fix = playwright_error_fix(e)
                    if fix:
                        error["fix"] = fix
                    if _is_target_closed_family(e):
                        return self._target_closed_response(buf, error, 3)
                    return self._finish(buf, error=error, exit_code=3)
        finally:
            self._active_globals = None
            # #153: apply the guard state after user code. handoff() raises the
            # guard mid-call; arming here (plus flushing events) means the very
            # next call cannot auto-dismiss a dialog the human is about to see.
            try:
                self._sync_dialog_guard()
            except Exception:  # noqa: BLE001 - never fail the response over this
                pass
        return self._finish(
            buf,
            return_value=return_value,
            task_result_json=task_result_json,
            exit_code=0,
        )

    def _target_closed_response(
        self, buf: io.StringIO, error: dict[str, Any], exit_code: int,
    ) -> ExecuteResponse:
        """Answer a call that died because the session's tab is gone.

        Issue #86 changed what "answer" means here. The old behaviour was
        terminal-only: flush the error and exit the executor so the NEXT
        command cold-starts and re-attaches. That was correct but never
        reached for `page.goto` (see the BrowserwrightError branch), and even
        where it was reached it threw away the executor's `state`.

        Now: try ONE in-place rebind first. It goes through
        ``resolve_current_target``, so the replacement tab lands in this
        session's tab group and the ledger stays in step. If it works, the
        session is usable again on the very next statement and the error says
        so — retry, do NOT create a new session. If it does not, fall back to
        exactly the old terminal recycle. One attempt, two clearly different
        outcomes, no loop.
        """
        sid = self._session_id or "<id>"
        if self._transport_lost():
            # Not the tab: the executor's connection to the browser is gone,
            # and with it every Page and the context. Rebinding here would run
            # on no context, and forgetting the binding would abandon a tab
            # that is still alive. The next call reconnects and re-binds the
            # SAME tab (`_ensure_connected`), with `state` intact.
            error["fix"] = (
                "the executor's connection to the browser dropped mid-call "
                "(the tab itself was not closed). It reconnects to the same "
                "tab on the next call and `state` is kept — RETRY the call. "
                "Do not create a new session; if this repeats, check the link "
                "to the browser (`browserwright-daemon` log names why the "
                "connection ended).")
            return self._finish(buf, error=error, exit_code=exit_code)
        failure: str | None = None
        try:
            if not self._rebind_dead_page():
                failure = (
                    "the tab died again after this call already rebound once")
        except BaseException as rebind_exc:  # noqa: BLE001 - fall back, never raise
            failure = str(rebind_exc)
        if failure is not None:
            error["fix"] = (
                "the session's tab binding is gone (extension "
                "reloaded/updated, daemon restarted, or the tab was closed) "
                f"and re-binding a fresh tab failed ({failure}). The "
                "executor recycled itself. Run "
                f"`browserwright recover --session {sid}`; it re-attaches or "
                "opens the session tab and returns healthy before you retry."
            )
            self._report_recovery(
                RECOVERY_TARGET_GONE, f"tab gone; rebind failed: {failure}"[:200])
            return self._finish(
                buf, error=error, exit_code=exit_code,
                terminal_reason=TERMINAL_TARGET_CLOSED,
            )
        error["fix"] = (
            "the tab this session was bound to is gone (closed by the page, "
            "by the user, or by a renderer crash). A fresh tab has been opened "
            "in THIS session's tab group and `page` is bound to it — RETRY the "
            "call. The session does not need to be recreated; if this keeps "
            "happening on the same URL, that page is closing its own tab."
        )
        return self._finish(buf, error=error, exit_code=exit_code)

    def _transport_lost(self) -> bool:
        """Is the Playwright Browser disconnected from the cdp surface?

        A dropped connection closes every Page at once, so the call fails with
        the same TargetClosedError a dead tab produces. Playwright usually
        dispatched ``disconnected`` while the failing call pumped events; if it
        has not yet, its ``is_connected()`` already reads False and the armed
        handler is run here."""
        if not self._connected:
            return True
        is_connected = getattr(self._browser, "is_connected", None)
        try:
            alive = bool(is_connected()) if callable(is_connected) else True
        except HandoffActive:
            alive = True
        except Exception:  # noqa: BLE001 - a failed probe is disconnected
            alive = False
        if not alive:
            self._on_facade_dead(self._browser)
        return not alive

    @staticmethod
    def _exec_with_return(code: str, globals_: dict[str, Any]) -> str | None:
        """Exec ``code``; if the LAST statement is a bare expression, return its
        ``repr`` (playwriter's ``[return value]``), else None.

        We split the trailing expression off and ``eval`` it so its value is
        observable — a plain ``exec`` of an expression statement discards the
        value. Non-expression-ending code (assignments, loops, defs) returns
        None. A failed ``repr`` degrades to a type marker, never raising."""
        tree = ast.parse(code, "<executor>", "exec")
        last_value_expr: ast.Expression | None = None
        if tree.body and isinstance(tree.body[-1], ast.Expr):
            last = tree.body.pop()
            last_value_expr = ast.Expression(last.value)  # type: ignore[attr-defined]
            ast.copy_location(last_value_expr, last)
        exec(compile(tree, "<executor>", "exec"), globals_)
        if last_value_expr is None:
            return None
        value = eval(compile(last_value_expr, "<executor>", "eval"), globals_)
        if value is None:
            return None
        try:
            return repr(value)
        except Exception:  # noqa: BLE001 - a hostile __repr__ must not crash us
            return f"<{type(value).__name__} (repr failed)>"

    def _finish(
        self,
        buf: io.StringIO,
        *,
        return_value: str | None = None,
        error: dict[str, Any] | None = None,
        exit_code: int = 0,
        warnings: list[str] | None = None,
        terminal_reason: str | None = None,
        task_result_json: str | None = None,
    ) -> ExecuteResponse:
        """Assemble the response with EVERY text channel bounded, and attach the
        warnings/screenshots collected during the call.

        All four text channels are capped here, not just ``console``. An
        expression-valued last statement is an entirely ordinary thing for an
        agent to write, and an uncapped ``return_value`` big enough to exceed
        ``protocol._MAX_FRAME`` does not merely ship megabytes: the client reads
        it as a transport error and reaps this executor, taking the session's
        live ``page`` and persistent ``state`` with it. Bounding the response by
        construction is what makes that unreachable.
        """
        console, console_cut, console_path = _cap_text(
            buf.getvalue(), prefix="console"
        )
        rv_cut, rv_path = False, None
        if return_value is not None:
            return_value, rv_cut, rv_path = _cap_text(
                return_value, prefix="return-value"
            )
        task_result_json, task_cut = _cap_task_result_json(task_result_json)

        raw_warnings = (
            list(self._call_warnings) if warnings is None else list(warnings)
        )
        # The cut is reported out-of-band (ADR-0007 §5): stdout is content,
        # warnings are metadata. Without this the agent sees a short payload and
        # has no way to tell it was ever longer, nor where the rest went.
        if console_cut:
            raw_warnings.append(_cut_notice("output", console_path))
        if rv_cut:
            raw_warnings.append(_cut_notice("[return value]", rv_path))
        if task_cut:
            raw_warnings.append(
                f"task result exceeded the {MAX_TEXT_CHARS}-char response bound "
                f"and was replaced by a marker; use --output json to read it"
            )
        capped_warnings, warn_cut = _cap_warnings(raw_warnings)

        # Only a completed call proves the held page is live; a failed one
        # makes no claim unless a rebind above already reported one.
        recovery_event = self._call_recovery_event
        if (recovery_event is None and error is None
                and terminal_reason is None and self._page is not None):
            recovery_event = {"kind": RECOVERY_BOUND,
                              "detail": "executor completed a call on a live tab"}

        return ExecuteResponse(
            console=console,
            return_value=return_value,
            error=error,
            exit_code=exit_code,
            warnings=capped_warnings,
            screenshots=list(self._call_screenshots),
            truncated=console_cut or rv_cut or warn_cut or task_cut,
            terminal_reason=terminal_reason,
            task_result_json=task_result_json,
            recovery_event=recovery_event,
        )

    def _run_task_on_live_surface(
        self,
        site: str,
        name: str | None = None,
        *,
        isolated: bool = False,
        **kwargs: Any,
    ) -> Any:
        """Run a task while borrowing this executor's sole browser surface."""
        from ..repl.handoff_guard import check_guard
        from ..task_runner import BrowserSurface, _run_task_on_surface

        check_guard("run_task")

        if name is None and "/" in site:
            site, name = site.split("/", 1)
        if name is None:
            raise ValueError(
                "run_task: missing task name. Pass '<site>/<name>' or two "
                "positional args."
            )
        return _run_task_on_surface(
            site,
            name,
            browser_surface=BrowserSurface(
                page=self._page,
                context=self._context,
                snapshot=self._snapshot,
            ),
            isolated=isolated,
            **kwargs,
        )

    def _build_globals(self) -> dict[str, Any]:
        """The exec namespace: the Phase C surface with every lazy name replaced
        by this executor's live equivalent.

        We reuse ``_namespace.build_globals()`` so the agent helper layer +
        EXPORTS stay identical to the heredoc, and hand it
        :meth:`_bind_live_surface` as its live-surface hook so the swap lands
        *before* the agent helper layer loads (issue #59)."""
        from ..repl import _namespace

        return _namespace.build_globals(self._bind_live_surface)

    def _bind_live_surface(self, g: dict[str, Any]) -> None:
        """Replace the lazily-bound namespace entries with the live ones.

        Everything ``_namespace.build_globals`` binds to its lazy
        ``PlaywrightHandle`` must be listed here. Resolving that handle on the
        worker thread re-enters ``sync_playwright()`` inside the executor's
        running asyncio loop and raises "Sync API inside the asyncio loop" —
        which is what shipped for ``read_markdown`` (issue #59). The handle
        itself is dropped: the executor owns teardown, not the per-call
        namespace.

        Called by ``build_globals`` BEFORE ``_load_agent_helpers``, so the
        helper modules are seeded from the live surface too.
        """
        from ..repl.handoff_guard import install_handoff_guard
        from ..repl.human_input import install_human_input
        from ..repl.markdown import make_read_markdown
        from ..repl.screenshot_defaults import install_screenshot_defaults

        install_screenshot_defaults(self._context)
        install_human_input(
            self._context,
            enabled=getattr(self, "_session_human_input", True),
        )
        # Install outermost so HandoffActive fires before human_input or any
        # Playwright CDP traffic runs.
        install_handoff_guard()

        g.pop("__bw_playwright_handle__", None)
        g["page"] = self._page
        g["context"] = self._context
        g["state"] = self._state  # same dict object each call → persistent
        if self._snapshot is not None:
            g["snapshot"] = self._snapshot
        # The other view. Bound to the shared live-page holder (so it follows a
        # mid-call target change exactly like `snapshot`), and handed THIS call's
        # globals so its notes find the `_bw_warn` channel injected just below —
        # `make_read_markdown` reads the namespace lazily for that reason.
        g["read_markdown"] = make_read_markdown(self._live_page_holder, g)
        # Task invocations inside inline code borrow the same resident surface;
        # never let the public task runner allocate a second Playwright handle.
        g["run_task"] = self._run_task_on_live_surface
        # ``reset()`` is injected terminal control flow.  The response tells the
        # client to reap this exact process; the next command reconnects and
        # binds the session's durable current target.
        g["reset"] = self._reset
        # Output-protocol producers the agent (or helpers) can call to surface a
        # `[WARNING]` line or a screenshot path back through the response.
        g["_bw_warn"] = self._call_warnings.append
        g["_bw_record_screenshot"] = self._record_screenshot

    def _record_screenshot(self, path: str, **meta: Any) -> str:
        """Register a screenshot the heredoc captured so its path surfaces in
        the response's ``screenshots`` block (path-based — the bytes stay on
        disk, shared between executor + client). Returns the path so it can be
        used inline (e.g. ``page.screenshot(path=_bw_record_screenshot(p))``)."""
        block: dict[str, Any] = {"path": str(path)}
        block.update(meta)
        self._call_screenshots.append(block)
        return str(path)

    def _teardown(self) -> None:
        """Disconnect the facade transport WITHOUT closing the user's tabs.

        Mirrors ``PlaywrightHandle.close``: only ``__exit__`` the
        ``sync_playwright()`` manager (stops the driver = severs CDP). NEVER
        ``page/context/browser.close()`` (would kill the user's real tab / hang
        over the facade)."""
        self._browser = None
        self._context = None
        self._page = None
        # Issue #21: clear the target-changed hook so a recycled executor's
        # hook can never fire against another executor's (or a CLI process's)
        # live objects.
        from ..session_runtime import set_target_changed_hook
        set_target_changed_hook(None)
        if self._pw_cm is not None:
            with _suppress():
                self._pw_cm.__exit__(None, None, None)
        self._pw_cm = None
        self._pw = None


class _suppress:
    """Local ``contextlib.suppress(BaseException)`` clone for teardown paths."""

    def __enter__(self) -> "_suppress":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return exc_type is not None


def _serve(session_id: str, sock: socket.socket, worker: _Worker) -> None:
    """Accept loop: one request → one response per connection (serial).

    Connections are handled one at a time on the main thread; the worker thread
    runs the code, so even concurrent clients serialize through the worker queue
    (Fork 3). Each client opens, sends one ExecuteRequest, gets one response.

    PR2 idle signal: after every served call we touch the discovery file's mtime
    so the daemon's idle-watchdog can tell when this executor last did work
    WITHOUT a separate heartbeat channel — the file already exists (we wrote it
    at startup) and the daemon already reads it. A spawn-time write plus a
    per-call touch gives the watchdog an accurate "last did work" clock (read
    daemon-side via `ExecutorHandle.idle_seconds`)."""
    from ..daemon import _ipc

    while True:
        try:
            conn, _addr = sock.accept()
        except OSError:
            break
        with conn:
            try:
                msg = recv_message(conn)
            except (ConnectionError, ValueError, OSError):
                continue
            try:
                req = ExecuteRequest.from_dict(msg)
            except ValueError as e:
                send_message(conn, ExecuteResponse(
                    error={"type": "ValueError", "msg": str(e)},
                    exit_code=3).to_dict())
                continue
            # `from_dict` copied the selected environment into `req.env`; clear
            # the decoded frame's duplicate mapping before submit blocks.
            raw_env = msg.get("env")
            if isinstance(raw_env, dict):
                raw_env.clear()
            msg.clear()
            if req.executor_id is not None and req.executor_id != worker._executor_id:
                send_message(
                    conn,
                    ExecuteResponse(
                        error={
                            "type": "ExecutorIdentityMismatch",
                            "msg": (
                                "executor lease no longer matches the process "
                                "serving this socket"
                            ),
                        },
                        exit_code=3,
                    ).to_dict(),
                )
                continue
            resp = worker.submit(req)
            # The worker loop clears req.env before publishing its response.
            # Drop the now-empty request reference on the serving thread too.
            del req
            _touch_discovery(session_id, _ipc)
            try:
                send_message(conn, resp.to_dict())
            except OSError:
                pass
            if resp.terminal_reason is not None:
                # The response has been flushed.  Returning lets main clean the
                # socket/discovery record and exit even if the daemon/client
                # disappears before issuing its exact-instance reap RPC.
                return


def _touch_discovery(session_id: str, _ipc: Any) -> None:
    """Bump the discovery file mtime = "this executor just did work" (PR2 idle
    signal read by the daemon idle-watchdog). Best-effort — a failed touch only
    costs us an earlier idle reap, never correctness."""
    try:
        os.utime(_ipc.executor_file_path(session_id), None)
    except OSError:
        pass


def main(argv: list[str] | None = None) -> int:
    import argparse

    from ..daemon import _ipc
    from ..daemon.observability import install_sigusr1_traceback

    parser = argparse.ArgumentParser(prog="browserwright._executor")
    parser.add_argument(
        "--session", required=True, help="the session id this executor serves"
    )
    parser.add_argument(
        "--executor-id",
        required=True,
        help="opaque daemon-issued executor instance identity",
    )
    args = parser.parse_args(argv)
    session_id = args.session
    # Keep the env marker for helper code that still reads it; the --session
    # flag is authoritative for binding.
    os.environ["BD_SESSION"] = session_id
    import logging
    # stderr is the daemon-kept executor log; stamp each line so a post-mortem
    # can line it up with the daemon log.
    logging.basicConfig(
        level=logging.WARNING,
        format=f"%(asctime)s session={session_id} %(levelname)s %(name)s: %(message)s")

    executor_id = args.executor_id
    worker = _Worker(session_id, executor_id=executor_id)
    worker.start()

    # Bind the socket + publish the discovery file BEFORE any cold-start, so the
    # daemon's `ensureExecutor` (which only waits for the discovery file) returns
    # the moment we are LISTENING — sub-second, off the slow connect's path. The
    # facade cold-start (connect_over_cdp + bind, ~10-35s on a daemon-restart
    # race) is deferred to the worker's first execute (the client's data-plane
    # call absorbs it). This decouples executor READINESS (socket up) from
    # CONNECTEDNESS (browser bound), keeping the keepalive-sensitive control
    # plane fast.
    sock = _ipc.make_executor_socket(session_id)
    _ipc.write_executor_file(
        session_id,
        str(_ipc.executor_sock_path(session_id)),
        os.getpid(),
        executor_id=executor_id,
    )

    # Defense-in-depth: clean our own discovery file + socket on SIGTERM (the
    # daemon's `registry.kill` also cleans them daemon-side, but a kill from any
    # path — manual SIGTERM, orphan-sweep — must not leave a stale file the next
    # daemon's `ensureExecutor` could latch onto). We can't run the normal
    # `finally` from a default-SIGTERM-killed process, so install a handler that
    # unlinks the discovery file/socket then hard-exits.
    _install_sigterm_cleanup(session_id)
    install_sigusr1_traceback("executor")

    try:
        _serve(session_id, sock, worker)
    finally:
        worker.shutdown()
        with _suppress():
            sock.close()
        _ipc.cleanup_executor(session_id)
    return 0


def _install_sigterm_cleanup(session_id: str) -> None:
    """Install a SIGTERM handler that unlinks this executor's discovery file +
    socket before exiting. POSIX-only (no SIGTERM on Windows); best-effort."""
    import signal

    from ..daemon import _ipc

    if not hasattr(signal, "SIGTERM"):
        return

    def _handler(_signum, _frame):  # noqa: ANN001
        with _suppress():
            _ipc.cleanup_executor(session_id)
        # Hard-exit: avoid re-entering the (about-to-die) Playwright driver via
        # atexit/finalizers, which can hang. The daemon reaps our pid.
        os._exit(0)

    try:
        signal.signal(signal.SIGTERM, _handler)
    except (ValueError, OSError):
        # Not on the main thread / unsupported — daemon-side cleanup covers us.
        pass
