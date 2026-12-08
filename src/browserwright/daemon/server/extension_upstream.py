"""Extension implementation of the session-shaped ``Upstream`` protocol.

When `backend=extension` is active in Mode B, the daemon's "upstream" is no
longer a real Chrome CDP ws — it's the RelayServer plus the connected
extension's `chrome.debugger` calls. This wrapper translates the CDP frames
the router emits into relay operations, and vice versa.

CDP commands intercepted here (not forwarded as `chrome.debugger.sendCommand`):

  - `Target.getTargets` → answered from `RelayServer.list_ghost_targets()`
  - `Target.attachToTarget` → `RelayServer.attach_tab(tabId)` + fabricated
    sessionId
  - `Target.detachFromTarget` → `RelayServer.detach_tab(tabId)`
  - `Target.setDiscoverTargets` / `Target.setAutoAttach` → silent ack
    (we don't need Chrome's discover stream — ghost targets come from the
    extension via "attached"/"detached" event types instead)
  - `Browser.getVersion` → extension-reported browser identity (heartbeat shape)
  - `Browser.crash`, `Browser.close` and other unsupported browser-level
    methods → -32601 ("method not implemented in extension backend")

Session-scoped commands (have `sessionId`) → routed through
`RelayServer.send_cdp(tab_id, method, params)` where `tab_id` is recovered
from the session-id naming convention (`ext-sid-<tabId>-<random>`).
"""
from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import os
import re
import secrets
import time
from typing import Any, Awaitable, Callable, TYPE_CHECKING

from ... import session_registry
from .. import __version__
from ..errors import Unavailable
from .relay import RelayServer, GhostTarget, _CommandError
from .upstream import PageChannel, PageEventCallback, _await_callback

logger = logging.getLogger(__name__)

# A (auto-recovery): wait this long after an extension hello before
# re-attaching sessions, so a version-drift reload (which kills the SW right
# after this hello) has time to land first; and throttle consecutive recovery
# sweeps so a reconnect burst (maintainLoop backoff) does not hammer the
# extension with attach round-trips.
_AUTO_RECOVER_DELAY_S = 3.0
_AUTO_RECOVER_THROTTLE_S = 10.0


def _executor_ready_budget_s() -> float:
    """Bound extension reconnect grace below the control-plane deadline."""
    try:
        return float(os.environ.get("BW_EXT_READY_BUDGET_S", "") or 10.0)
    except (TypeError, ValueError):
        return 10.0


_EXECUTOR_READY_BUDGET_S = _executor_ready_budget_s()

_NO_EXTENSION_CONNECTED_MSG = (
    "no browserwright extension is connected to the daemon (session {sid}). "
    "Open the browser where the extension is installed and ensure it is "
    "enabled; if you just installed or upgraded browserwright, reload the "
    "extension at chrome://extensions so its service worker reconnects to the "
    "daemon relay. Then retry. (Use --backend=cdp --create for an isolated "
    "Chrome that needs no extension.)"
)

if TYPE_CHECKING:
    from .proxy import Router


# Browser-level methods that have no meaningful chrome.debugger analog.
# v0.4 returns -32601 per spec §8.4.
_UNSUPPORTED_BROWSER_METHODS = frozenset({
    "Browser.crash",
    "Browser.close",
    "Browser.setDownloadBehavior",
    "Browser.getWindowForTarget",
    "Browser.getWindowBounds",
    "Browser.setWindowBounds",
})


def _build_requires_session_error(method: str) -> str:
    return (
        f"{method!r} requires a sessionId in extension backend — "
        "no tab attached. Attach one first via "
        "BrowserwrightDaemon.attachActiveTab (focused tab) or "
        "BrowserwrightDaemon.openBackgroundTab (background tab), then retry."
    )


def _build_create_target_error() -> str:
    """Target.createTarget can't be honored by the extension backend (it can't
    issue browser-level CDP). The old code reported the misleading 'requires a
    sessionId' error; instead point clients at the real tab-opening verbs."""
    return (
        "Target.createTarget is not supported by the extension backend — "
        "it cannot open browser-level targets. Open a tab via the skill "
        "primitive open_background(url, group=\"Agent\") (or "
        "BrowserwrightDaemon.openBackgroundTab for a background tab) instead. "
        "new_tab() works only on the cdp/env backend."
    )


def _build_unknown_session_error(session_id: str) -> str:
    return (
        f"unknown sessionId {session_id!r} — likely from a transient ws "
        "(e.g. CLI subprocess) which the daemon has since released. "
        "Re-attach from the same ws that will send subsequent commands."
    )


def _new_upstream_session_id(tab_id: int) -> str:
    """Synthetic upstream sessionId. Format chosen so the upstream side
    parser in `UpstreamSession.from_id` can recover the tabId without an
    extra table."""
    return f"ext-sid-{tab_id}-{secrets.token_hex(6).upper()}"


def _tab_id_from_session_id(session_id: str) -> int | None:
    if not session_id.startswith("ext-sid-"):
        return None
    rest = session_id[len("ext-sid-"):]
    head, _, _ = rest.partition("-")
    try:
        return int(head)
    except ValueError:
        return None


def _tab_id_from_target_id(target_id: str) -> int | None:
    if not target_id.startswith("ext-tab-"):
        return None
    try:
        return int(target_id[len("ext-tab-"):])
    except ValueError:
        return None


def session_group_title(session_id: str | None) -> str | None:
    """The Chrome tab group title that IS this session's binding (ADR-0009).

    ``<name>-BW<sid>``. Derived from the ledger, never supplied by a caller —
    an override would let two callers disagree about a session's identity,
    which is the whole failure mode #29 was created to stop.

    Unique by construction rather than by entropy: ``sid`` comes from the
    ledger's monotonic ``next_id`` and is never reused. The visible ``-BW``
    token is what guarantees a title match can never land on a group the user
    created themselves.

    Returns None when the session has no ledger row — the caller then has no
    group to look for.
    """
    if not session_id:
        return None
    record = session_registry.get(session_id)
    if not isinstance(record, dict):
        return None
    name = record.get("name")
    name = name.strip() if isinstance(name, str) else ""
    return f"{name or 'session'}-BW{session_id}"


def make_target_info(*, target_id: str, type: str = "page", url: str = "",
                     title: str = "", attached: bool = True,
                     browser_context_id: str = "") -> dict:
    """The ONE builder for the CDP ``targetInfo`` shape the extension backend
    reports. Both the agent path (`Target.getTargets` interception,
    `scoped_target_infos`) and the Playwright facade (`facade_extension.py`)
    synthesize targetInfos through this, so the shape can't drift between the
    two paths."""
    return {
        "targetId": target_id,
        "type": type,
        "url": url,
        "title": title,
        "attached": attached,
        "canAccessOpener": False,
        "browserContextId": browser_context_id,
    }


def _ghost_target_info(g: GhostTarget, live: dict | None = None) -> dict:
    """targetInfo for a relay ghost target, as enumerated by the agent path.

    ``live`` is an optional live Chrome tab record for the same tab (from the
    extension's ``chrome.tabs`` group query). When given, its url/title win
    unconditionally — they are read from Chrome at call time, while the ghost
    only carries what it saw at create/attach. An empty string is a real live
    value, not a cue to fall back to the stale cache (GH#116).
    """
    url = g.url
    title = g.title
    if live is not None:
        live_url = live.get("url")
        live_title = live.get("title")
        if isinstance(live_url, str):
            url = live_url
        if isinstance(live_title, str):
            title = live_title
    return make_target_info(
        target_id=g.target_id, type=g.type, url=url, title=title)


def _filter_target_infos(infos: list[dict], params: dict) -> list[dict]:
    """Apply CDP TargetFilter's ordered first-match include/exclude rules."""
    rules = params.get("filter")
    if not isinstance(rules, list):
        return infos
    out: list[dict] = []
    for info in infos:
        for rule in rules:
            if not isinstance(rule, dict):
                continue
            rule_type = rule.get("type")
            if rule_type is not None and rule_type != info.get("type"):
                continue
            if rule.get("exclude") is not True:
                out.append(info)
            break
    return out


class ExtensionUpstream:
    """Tab-group-backed implementation of the declared ``Upstream`` protocol.

    The listener wires this in as `self.upstream` when backend=extension; the
    router calls `send_text` on every client frame, and the adapter handles
    interception + translation.
    """

    def __init__(
        self,
        relay: RelayServer,
        on_frame: Callable[[str], Awaitable[None]],
        on_close: Callable[[str], Awaitable[None]],
        *,
        group_owner: "ExtensionUpstream | None" = None,
        open_timeout: float = 30.0,
    ):
        self._relay = relay
        self._on_frame = on_frame
        self._on_close = on_close
        self._open = False
        self._open_timeout = open_timeout
        # Set by the first successful open. Until then no client has asked for
        # this browser, so relay events have nothing to re-attach for (the
        # hello still updates the recovery state).
        self._opened_once = False
        # ADR-0013: the daemon's recovery state machine and its executor
        # liveness oracle (`bind_recovery`). None on a facade bridge's
        # secondary adapter, which reports nothing.
        self._recovery: Any | None = None
        self._executor_alive: Callable[[str], bool] = lambda _sid: False
        self._last_auto_recover: float = 0.0
        # A sweep is queued and has not started yet; later hellos ride on it.
        self._auto_recover_queued: bool = False
        self._auto_recover_hello: tuple[str, bool] = ("", False)
        # Map: upstream sessionId → tabId (for the rare path where commands
        # specify sessionId without our naming convention).
        self._sessions: dict[str, int] = {}
        # The session IS a tab group (docs "extension browser = tab group").
        # The group's live membership (chrome.tabs.query({groupId})) is the
        # SINGLE source of truth for what's in the session — there is no
        # owned/borrowed bookkeeping. The group itself is identified by its
        # TITLE, ``<name>-BW<sid>`` (ADR-0009); this map caches the numeric id
        # Chrome currently uses for it, per relay generation.
        self._groups: dict[str, int] = (
            group_owner._groups if group_owner is not None else {})
        # All adapters over the same relay/binding owner (agent path + each
        # Playwright facade bridge) must serialize first-bind operations for a
        # session together. Separate lock maps would still permit one group per
        # adapter under a concurrent first open.
        self._group_locks: dict[str, asyncio.Lock] = (
            group_owner._group_locks if group_owner is not None else {})
        self._group_generations: dict[str, int] = (
            group_owner._group_generations if group_owner is not None else {})
        # Per-instance title overrides for AUTO-assigned facade groups (no
        # ledger row, so `session_group_title` cannot derive one). A bridge
        # for a sessionless extension connection binds its own
        # ``<label>-BWauto-<sid>`` title here; every group-sensitive path then
        # resolves the group by that title exactly like a ledger session
        # (ADR-0009). Never shared with `group_owner`: each connection's auto
        # title is private to that connection.
        self._title_overrides: dict[str, str] = {}

    def bind_group_title(self, session_id: str, title: str) -> None:
        """Record an in-memory group title for a sessionless/auto session."""
        self._title_overrides[session_id] = title

    def _group_title_for(self, session_id: str | None) -> str | None:
        """Group title for ``session_id``: override first (auto sessions),
        then the ledger-derived title (ADR-0009)."""
        if not session_id:
            return None
        override = self._title_overrides.get(session_id)
        if override:
            return override
        return session_group_title(session_id)

    def reset_session_announce(self, session_id: str | None) -> None:
        self._relay.reset_session_announce(session_id)

    async def wait_session_announce(self, session_id: str,
                                    timeout: float = 2.0) -> bool:
        return await self._relay.wait_session_announce(session_id, timeout)

    async def reload_extensions(
        self,
        *,
        reason: str = "manual",
        expected_version: str | None = None,
    ) -> dict:
        result = await self._relay.reload_extensions(
            reason=reason,
            expected_version=expected_version,
        )
        return {
            **result,
            "applicable": True,
            "reason": "extension backend supports reload",
        }

    # ---- per-session group binding helpers -------------------------------

    def _bind_group(self, session_id: str, group_id: int) -> None:
        """Record the session's durable groupId (the session's browser id).
        A negative/invalid id is ignored — the group may have been auto-deleted
        (empty) and will be recreated on the next open."""
        if isinstance(group_id, int) and group_id >= 0:
            conflict = next(
                (owner for owner, bound in self._groups.items()
                 if owner != session_id and bound == group_id),
                None,
            )
            if conflict is not None:
                raise RuntimeError(
                    f"group ownership conflict: group {group_id} is already "
                    f"bound to session {conflict!r}")
            self._groups[session_id] = group_id
            self._group_generations[session_id] = self._relay_generation()

    def _relay_generation(self) -> int:
        generation = getattr(self._relay, "connection_generation", 0)
        return generation if isinstance(generation, int) else 0

    def _lock_for(self, session_id: str) -> asyncio.Lock:
        lock = self._group_locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._group_locks[session_id] = lock
        return lock

    def group_for_session(self, session_id: str | None) -> int | None:
        """Return the adapter-owned live group binding for ``session_id``."""
        return self._groups.get(session_id) if session_id else None

    async def _resolve_session_group(
        self,
        session_id: str | None,
        *,
        timeout: float | None = None,
    ) -> tuple[int | None, dict | None]:
        """Resolve one session's group before any group-sensitive operation.

        ADR-0009: the group is found by TITLE — ``<name>-BW<sid>``, which we
        write at group creation and Chrome restores along with the group. It is
        the only anchor that is both ours and survives a browser restart, which
        is the one situation where a stale group can still exist. There is no
        second anchor: the numeric groupId is Chrome's handle (recycled across
        restarts, dropped when the group empties) and per-tab ownership markers
        are gone with #29.

        Adapter memory is the steady-state fast path, so the title lookup only
        costs a relay round trip after a daemon restart or an extension
        reconnect. The returned group query is reusable by membership callers,
        avoiding a second round trip on that cold path. Transport errors
        deliberately propagate: a transient failure must not be mistaken for
        permission to create a second group.

        Returns ``(None, None)`` when no group carries this session's title —
        which, per ADR-0009, means the group does not exist. A user who renames
        the group takes it out of the session by that act; we do not go looking
        for it under any other name.
        """
        if session_id:
            live = self._groups.get(session_id)
            live_generation = self._group_generations.get(session_id)
            if (isinstance(live, int) and live >= 0
                    and live_generation == self._relay_generation()):
                return live, None

        title = self._group_title_for(session_id)
        if not title:
            return None, None

        query_generation = self._relay_generation()
        query_kwargs: dict = {"group_name": title}
        if timeout is not None:
            query_kwargs["timeout"] = max(0.001, timeout)
        info = await self._relay.query_group_tabs(**query_kwargs)
        if query_generation != self._relay_generation():
            raise RuntimeError(
                f"extension reconnected while resolving group {title!r}")
        if info is None:
            raise RuntimeError(
                "extension group membership is unknown: no extension is connected")
        if not isinstance(info, dict):
            raise RuntimeError(
                f"could not resolve group {title!r}: "
                f"malformed relay response {info!r}")
        resolved = info.get("groupId")
        if not isinstance(resolved, int):
            raise RuntimeError(
                f"could not resolve group {title!r}: "
                f"malformed groupId {resolved!r}")
        if resolved < 0:
            return None, None
        if session_id:
            self._bind_group(session_id, resolved)
        return resolved, info

    @staticmethod
    def _group_required(*, group_name: str | None,
                        session_id: str | None) -> bool:
        """Whether this operation promised to land the tab in a session group."""
        return bool(group_name) or bool(session_id)

    @staticmethod
    def _require_group_result(group_id: int, *, op: str) -> None:
        if group_id < 0:
            raise RuntimeError(
                f"{op} did not return a tab group id; the extension failed to "
                "place the tab in the session tab group")

    async def _group_member_infos(
        self, session_id: str | None, *,
        timeout: float | None = None,
    ) -> tuple[int, list[dict]]:
        """Resolve the session's live group membership = the source of truth.
        Returns ``(group_id, [live_tab_info, ...])`` where each entry is the
        extension's live ``{tabId,url,title,active,lastAccessed}`` record —
        URL and title are read from Chrome at call time, never from the
        create/attach-time ghost cache. The group is found by TITLE
        (ADR-0009); the numeric id in the return value is Chrome's current
        handle for it, useful for the rest of this call and nothing longer.
        Empty list when the session has no live group — it never opened a tab,
        or its last tab closed and Chrome auto-deleted the group."""
        deadline = (
            None if timeout is None else time.monotonic() + max(0.0, timeout))
        gid, info = await self._resolve_session_group(
            session_id,
            timeout=(None if deadline is None
                     else max(0.001, deadline - time.monotonic())))
        if info is None:
            query_generation = self._relay_generation()
            query_kwargs: dict = {"group_name": self._group_title_for(session_id)}
            if deadline is not None:
                query_kwargs["timeout"] = max(
                    0.001, deadline - time.monotonic())
            info = await self._relay.query_group_tabs(**query_kwargs)
            if query_generation != self._relay_generation():
                raise RuntimeError(
                    "extension reconnected while resolving group membership")
        if info is None:
            raise RuntimeError(
                "extension group membership is unknown: no extension is connected")
        if not isinstance(info, dict):
            raise RuntimeError(
                f"extension group membership is unknown: malformed response {info!r}")
        live_gid = info.get("groupId")
        if not isinstance(live_gid, int):
            raise RuntimeError(
                "extension group membership is unknown: response has no groupId")
        # A live id that disagrees with the in-memory binding is not an error
        # any more — it is the case ADR-0009 exists to handle. We asked by
        # title; whatever numeric id Chrome hands back for that title IS the
        # group, and the cached number is simply out of date (Chrome reassigns
        # ids across a browser restart). Under the old id-keyed lookup this
        # disagreement could only mean corruption, so it raised; keeping the
        # raise now would fail exactly the restart recovery we just enabled.
        # The rebind below adopts the live id.
        raw_tabs = info.get("tabs")
        if not isinstance(raw_tabs, list):
            raise RuntimeError(
                "extension group membership is unknown: response has no tabs list")
        if session_id and live_gid >= 0:
            self._groups[session_id] = live_gid
        return live_gid, [t for t in raw_tabs if isinstance(t, dict)]

    async def _group_member_tabs(
        self, session_id: str | None, *,
        timeout: float | None = None,
    ) -> tuple[int, list[int]]:
        """The tab ids of the session's live group — ``_group_member_infos``
        reduced to the identity callers that only need membership. Sorted and
        de-duplicated so the result is stable across a Chrome re-query."""
        live_gid, infos = await self._group_member_infos(
            session_id, timeout=timeout)
        tabs = sorted({
            t.get("tabId") for t in infos
            if isinstance(t.get("tabId"), int)
        })
        return (live_gid, list(tabs))

    # ---- fabricated CDP-session helpers (shared with the facade) ----------

    def register_session(self, tab_id: int, sid: str | None = None) -> str:
        """Bind (fabricating if needed) an upstream sessionId for ``tab_id``.
        Every path that hands out a session — Target.attachToTarget emulation,
        attach_active_tab, open_background_tab, recover_session, and the
        Playwright facade's announce — goes through here."""
        if sid is None:
            sid = _new_upstream_session_id(tab_id)
        self._sessions[sid] = tab_id
        return sid

    async def attach_target(self, tab_id: int, *, sid: str | None = None,
                            timeout: float = 10.0) -> str:
        """chrome.debugger attach (idempotent in the relay) + session binding —
        the single Target.attachToTarget core both the agent path and the
        Playwright facade drive. Raises `_CommandError` / other exceptions from
        the relay; callers map them to CDP errors."""
        # Both callers reach this method immediately after their live-membership
        # await; capture before our first await so that exact authorization
        # epoch, rather than a replacement relay's recycled tab id, reaches the
        # write boundary.
        validated_generation = self._relay_generation()
        await self._relay.attach_tab(
            tab_id, timeout=timeout,
            expected_generation=validated_generation)
        return self.register_session(tab_id, sid)

    def resolve_tab_id(self, session_id: str) -> int | None:
        """tabId for an upstream sessionId: the session table first, else the
        ``ext-sid-<tabId>-…`` naming convention."""
        return self._sessions.get(session_id) or _tab_id_from_session_id(session_id)

    def session_for_tab(self, tab_id: int) -> str | None:
        """A sessionId previously handed out for ``tab_id``, if any."""
        return next((s for s, t in self._sessions.items() if t == tab_id), None)

    def evict_tab_sessions(self, tab_id: int) -> None:
        """Drop every fabricated session bound to a (closed) tab."""
        for sid in [s for s, t in self._sessions.items() if t == tab_id]:
            self._sessions.pop(sid, None)

    async def end_session(self, session_id: str, *,
                          deadline: float | None = None) -> dict:
        """Tear down a session's browser (DECIDED): close the WHOLE tab group —
        every member tab — then the group disappears. The group is found by its
        title (ADR-0009); membership comes from the live group, never from an
        owned/borrowed set. Returns an honest ``{ok, closed, failed, kept}``
        result (``kept`` is always empty — there is no borrowed distinction;
        drag a tab out of the group to spare it). The user's Chrome is never
        ours to close: extension sessions are always attach-owned.

        Readiness is part of the teardown: with a ``deadline`` a disconnected
        extension gets until then to reconnect (the #32 budget). Without one
        (the unattended auto-prune sweep) a disconnected extension is not
        waited for — a session that never bound a tab has nothing to prove and
        is clean; any other is deferred, because a group we cannot see is not
        a group we may declare gone.
        """
        if deadline is None and not self._relay.is_ready:
            record = session_registry.get(session_id)
            if isinstance(record, dict) and not record.get("runtime"):
                # ADR-0009: an empty `runtime` is the "never touched Chrome"
                # signal — not a missing `runtime.group_id`, a field that no
                # longer exists and would read as unbound for every session.
                return {"ok": True, "backend": "extension", "closed": [],
                        "failed": [], "kept": []}
            raise RuntimeError("extension not connected; deferring teardown")
        if deadline is not None and not self._relay.is_ready:
            try:
                await self._relay.wait_ready(
                    timeout=max(0.0, deadline - time.monotonic()))
            except Exception:  # noqa: BLE001 - timeout: honest budget miss
                return self._budget_exhausted_result(session_id)
        async with self._lock_for(session_id):
            return await self._end_session_locked(
                session_id, deadline=deadline)

    async def close_auto_group(self, session_id: str) -> dict:
        """Teardown an AUTO-assigned facade group (sessionless connection).

        Closes every tab in the group, then drops the in-memory group binding
        and title override. Best-effort: the Chrome group disappears on its
        own once empty, and an empty/unbound group is a no-op. Leaves the
        user's real Chrome running — only the connection's own tabs are
        agent-owned (docs: extension teardown semantics).
        """
        async with self._lock_for(session_id):
            try:
                _gid, members = await self._group_member_tabs(
                    session_id, timeout=5.0)
            except asyncio.TimeoutError:
                members = []
            except Exception:  # noqa: BLE001 - best-effort sweep
                members = []
            generation = self._relay_generation()
            closed: list[int] = []
            failed: list[int] = []
            for tab_id in members:
                try:
                    await self._relay.close_tab(
                        tab_id, timeout=5.0,
                        expected_generation=generation)
                    closed.append(tab_id)
                except Exception:  # noqa: BLE001 - best-effort
                    failed.append(tab_id)
                self.evict_tab_sessions(tab_id)
            self._groups.pop(session_id, None)
            self._group_generations.pop(session_id, None)
            self._title_overrides.pop(session_id, None)
            return {"closed": closed, "failed": failed}

    async def _end_session_locked(self, session_id: str, *,
                                  deadline: float | None = None) -> dict:
        def budget_left() -> float | None:
            if deadline is None:
                return None
            return max(0.0, deadline - time.monotonic())

        initial_timeout = budget_left()
        if initial_timeout is not None and initial_timeout <= 0:
            return self._budget_exhausted_result(session_id)
        try:
            group_id, members = await self._group_member_tabs(
                session_id, timeout=initial_timeout)
        except asyncio.TimeoutError:
            return self._budget_exhausted_result(session_id)

        # ADR-0009 removed the pre-close checkpoint that used to run here.
        # It existed because the group could only be found by numeric id, so a
        # retry had to be handed the tab ids in advance. The title finds the
        # group again on its own, and re-querying it yields the survivors
        # directly — which was always the more truthful answer anyway.
        teardown_generation = self._relay_generation()
        closed: list[int] = []
        uncertain: list[int] = []
        attempted: set[int] = set()
        timed_out = False
        for tab_id in members:
            close_timeout = budget_left()
            if close_timeout is not None and close_timeout <= 0:
                timed_out = True
                break
            attempted.add(tab_id)
            try:
                if close_timeout is None:
                    await self._relay.close_tab(
                        tab_id, expected_generation=teardown_generation)
                else:
                    await self._relay.close_tab(
                        tab_id, timeout=min(5.0, close_timeout),
                        expected_generation=teardown_generation)
            except asyncio.TimeoutError:
                uncertain.append(tab_id)
                timed_out = True
                break
            except asyncio.CancelledError:
                # The pre-close checkpoint already contains every possible
                # survivor. Do not risk masking cancellation with another
                # persistence error while the close outcome is unknown.
                raise
            except ConnectionError as e:
                uncertain.append(tab_id)
                logger.warning(
                    "end_session(%s) stopped at generation boundary: %r",
                    session_id, e)
                break
            except Exception as e:  # noqa: BLE001 — report every failed tab
                uncertain.append(tab_id)
                logger.warning(
                    "end_session(%s) could not close tab %d: %r",
                    session_id, tab_id, e)
            else:
                closed.append(tab_id)
                # Evict only after Chrome confirmed the tab is gone.
                self.evict_tab_sessions(tab_id)
                survivors = sorted(set(members) - set(closed))
                self._persist_current_target(
                    session_id,
                    survivors[0] if len(survivors) == 1 else None)
        unattempted = sorted(set(members) - attempted)
        membership_unknown = False
        if uncertain and not timed_out:
            try:
                query_timeout = budget_left()
                if query_timeout is not None and query_timeout <= 0:
                    raise asyncio.TimeoutError
                _live_gid, remaining = await self._group_member_tabs(
                    session_id, timeout=query_timeout)
            except Exception as e:  # noqa: BLE001 - uncertainty is the result
                membership_unknown = True
                remaining = list(uncertain)
                if isinstance(e, asyncio.TimeoutError):
                    timed_out = True
                logger.warning(
                    "end_session(%s) could not reconcile close results: %r",
                    session_id, e)
            else:
                # Re-query resolves the UNCERTAIN tabs only. A close that
                # returned success is a known fact and must not be erased by
                # an inference — group membership can lag or come back stale,
                # and dropping tab N from `closed` after we watched it close
                # makes the caller retry a tab that is already gone.
                remaining_set = set(remaining)
                closed = sorted(set(closed) | (set(uncertain) - remaining_set))
                for tab_id in closed:
                    self.evict_tab_sessions(tab_id)
        elif uncertain:
            membership_unknown = True
            remaining = list(uncertain)
        else:
            remaining = []
        # Symmetric to `closed` above: a tab we watched close is not "failed"
        # just because a lagging membership query still lists it. Only tabs we
        # could not confirm gone are failures.
        failed = sorted(
            (set(remaining) | set(unattempted)) - set(closed))
        if not failed:
            self._groups.pop(session_id, None)
            self._group_generations.pop(session_id, None)
        else:
            # A partial close keeps the live binding and points the current
            # target at a tab Chrome explicitly refused to close. Nothing
            # durable is needed for the retry itself: it finds the group again
            # by title and re-queries the survivors (ADR-0009).
            self._persist_current_target(
                session_id, failed[0] if len(failed) == 1 else None)
        return {
            "ok": not failed and not timed_out,
            "closed": closed,
            "failed": failed,
            "unknown": sorted(set(uncertain)) if membership_unknown else [],
            "kept": [],
            "backend": "extension",
            **({"partial": True, "timedOut": True} if timed_out else {}),
        }

    def _budget_exhausted_result(self, session_id: str) -> dict:
        """Teardown ran out of budget before it could see the group.

        ADR-0009 removed the persisted retry anchors this used to enumerate,
        and nothing is lost by that: the tabs were never named here anyway
        (the budget expired before the membership query), and the retry finds
        the group again by title. Reporting an honest "unknown" beats
        reporting a stale list as if it were fact.
        """
        return {
            "ok": False,
            "partial": True,
            "timedOut": True,
            "closed": [],
            "failed": [],
            "unknown": [],
            "kept": [],
            "backend": "extension",
        }

    @staticmethod
    def _persist_current_target(session_id: str, current: int | None) -> None:
        """Record which tab this session is currently driving.

        ADR-0009 dropped the retry anchors this used to write beside it
        (``group_id`` / ``retry_target_ids``). A retry no longer needs to
        remember which tabs might still be alive: it finds the group by title
        and re-queries it, and live membership was always the source of truth.

        Best-effort on purpose. The old version raised when the ledger write
        failed, which let a local file error abort a browser teardown midway —
        two unrelated facts welded together.
        """
        record = session_registry.get(session_id)
        if not isinstance(record, dict):
            return
        runtime = dict(record.get("runtime") or {})
        runtime["updated_at"] = time.time()
        runtime["current_target_id"] = (
            f"ext-tab-{current}" if current is not None else None)
        with contextlib.suppress(Exception):
            session_registry.update(session_id, runtime=runtime)

    async def close_session_tab(self, session_id: str, target_id: str) -> dict:
        """Authorize, close, and durably re-anchor one extension tab."""
        tab_id = _tab_id_from_target_id(target_id)
        if tab_id is None:
            raise ValueError(f"unknown targetId {target_id!r}")
        async with self._lock_for(session_id):
            _group_id, members = await self._group_member_tabs(session_id)
            validated_generation = self._relay_generation()
            if tab_id not in set(members):
                raise ValueError(
                    f"target {target_id} does not belong to session "
                    f"{session_id!r}")
            await self._relay.close_tab(
                tab_id, expected_generation=validated_generation)
            self.evict_tab_sessions(tab_id)
            survivors = sorted(set(members) - {tab_id})
            self._persist_current_target(
                session_id, survivors[0] if survivors else None)
            if not survivors:
                self._groups.pop(session_id, None)
                self._group_generations.pop(session_id, None)
            return {"ok": True, "tabId": tab_id}

    async def scoped_target_infos(self, session_id: str | None) -> list[dict]:
        """CDP ``targetInfos`` for the session's browser = its tab group ONLY.

        The source of truth is the live group membership (by the session's bound
        groupId); we filter the global ghost list down to tabs that belong to
        this session's group so two sessions sharing one Chrome stay mutually
        invisible at enumeration. Shape matches the unscoped ``Target.getTargets``
        interception.

        URL and title come from the LIVE group query (GH#116): the relay's
        GhostTarget cache only records them at create/attach time, so a tab
        that attached on ``about:blank`` and later navigated would otherwise
        enumerate as ``about:blank`` — and ``session_tabs(include_internal=
        False)`` would drop it, hiding real tabs from ``tabs()``. Only the
        ghost row decides visibility (so an unattached group member is not
        announced as a Playwright target); the live query decides its url.
        """
        _gid, member_records = await self._group_member_infos(session_id)
        live_by_tab: dict[int, dict] = {}
        for record in member_records:
            tab_id = record.get("tabId")
            if isinstance(tab_id, int):
                live_by_tab[tab_id] = record
        out: list[dict] = []
        for g in self._relay.list_ghost_targets():
            tab_id = _tab_id_from_target_id(g.target_id)
            if tab_id is None:
                continue
            live = live_by_tab.get(tab_id)
            if live is None:
                continue
            out.append(_ghost_target_info(g, live))
        return out

    @property
    def ws_url(self) -> str | None:
        # Pseudo-URL for log / state.upstream_ws_url. The proxy never opens
        # a ws to this; it's just informational.
        return f"ws://127.0.0.1:{self._relay.port}/__extension_relay__"

    @property
    def is_open(self) -> bool:
        return self._open

    def attach(self, router: "Router") -> None:
        current = router.upstream
        if current is not None and current is not self:
            raise RuntimeError("router already has an upstream")
        router.upstream = self

    def detach(self, router: "Router") -> None:
        if router.upstream is self:
            router.upstream = None

    # ---- lifecycle -------------------------------------------------------

    @property
    def relay(self) -> RelayServer:
        """The relay this adapter speaks through (status, doctor, cdp surface)."""
        return self._relay

    async def start(self) -> None:
        """Bind the relay's listening socket (daemon lifetime, not connection
        lifetime: it stays up across idle close so the extension's persistent
        ws to us stays warm). Only the agent adapter that owns the relay calls
        this; facade bridges share it."""
        port = await self._relay.start()
        logger.info("extension relay started on port %d", port)

    async def stop(self) -> None:
        await self._relay.stop()

    def observe_relay(self) -> None:
        """Take the relay's lifecycle events: extension hello, extension
        closed, and Target attach/detach. Called once, by the context factory,
        before the relay starts accepting connections — a hello that arrives
        before this is lost."""
        self._relay.on_extension_hello = self._on_extension_hello
        self._relay.on_extension_closed = self._on_extension_closed
        self._relay.add_event_listener(self._on_target_event)

    def bind_recovery(self, machine: Any,
                      executor_alive: Callable[[str], bool]) -> None:
        self._recovery = machine
        self._executor_alive = executor_alive

    async def await_browser(self, session_id: str) -> None:
        """Step 1 of the drivable path.

        Give the extension's service worker a short reconnect grace, then fail
        with the useful diagnosis before the normal 60-second interactive open
        can outlive the control-plane response deadline. Never mutates the
        upstream state machine, so a later reconnect stays recoverable.
        """
        if self._relay.is_ready:
            return
        try:
            await self._relay.wait_ready(timeout=_EXECUTOR_READY_BUDGET_S)
        except Exception:  # noqa: BLE001 - timeout + relay reconnect hiccups
            pass
        if not self._relay.is_ready:
            raise Unavailable(
                _NO_EXTENSION_CONNECTED_MSG.format(sid=session_id))

    async def converge(self, session_id: str, *,
                       force: bool = False) -> dict | None:
        """Make an extension session own one live tab, once and bounded.

        Step 3 of the drivable path, after ``await_browser`` and the open;
        forced by the explicit recovery verbs. Existing healthy
        sessions stay on the fast path. If the prior group vanished, opening
        one blank tab is the deterministic replacement; returning ``healthy``
        while merely promising that a later call might open it was the
        ambiguity ADR-0013 removes.
        """
        machine = self._recovery
        if (not force and machine is not None
                and machine.state_of(session_id) == "healthy"):
            return None
        generation = getattr(self._relay, "connection_generation", None)
        try:
            result = await self.recover_session(session_id)
            detail = "tab group re-attached"
        except Exception:
            result = await self.open_background_tab(
                "about:blank", session_id=session_id, background=True)
            detail = "fresh tab opened in the session group"
        self._note(session_id, "tab_recovered", generation=generation,
                   reason=detail)
        logger.info("recovery: converged session %s (%s, target=%s)",
                    session_id, detail,
                    result.get("targetId") if isinstance(result, dict) else "-")
        return result

    async def reconnect(self, session_id: str) -> str | None:
        """Recovery rung 1: wait for the extension within the relay's
        reconnect window.

        Also corrects a stale ``extension-disconnected`` diagnosis when the
        relay is in fact ready: the hello that would have said so may have
        predated this session's record.
        """
        from .relay import RECONNECT_WAIT_TIMEOUT
        from .session_state import EXTENSION_DISCONNECTED, EXTENSION_HELLO

        machine = self._recovery
        stale = (machine is not None and machine.state_of(session_id)
                 == EXTENSION_DISCONNECTED)
        if self._relay.is_ready and not stale:
            return None
        if not self._relay.is_ready:
            try:
                await self._relay.wait_ready(timeout=RECONNECT_WAIT_TIMEOUT)
            except Exception:  # noqa: BLE001 - timeout + reconnect hiccups
                pass
        if not self._relay.is_ready:
            raise Unavailable(
                "the Chrome extension is not connected: is Chrome running "
                "with the browserwright extension enabled? "
                "`browserwright doctor` shows the relay state")
        self._note(session_id, EXTENSION_HELLO,
                   generation=getattr(self._relay, "connection_generation",
                                      None),
                   reason="extension connected during recover")
        return "extension connected"

    async def open(self, ws_url: str | None = None, *,
                   timeout: float | None = None) -> None:
        """Wait for the relay to have at least one extension connected.

        `ws_url` is ignored. `timeout` defaults to the adapter's open budget,
        generous on purpose (spec §8.4 'extension-permission' ux_cost: the
        user may have to load or enable the extension first).
        """
        try:
            await self._relay.wait_ready(
                timeout=self._open_timeout if timeout is None else timeout)
        except asyncio.TimeoutError:
            raise Unavailable(
                "no extension connected within timeout — load the daemon's "
                "Chrome extension from `chrome-extension/`") from None
        # Wire event fan-in so async events (Page.frameNavigated etc.) get
        # surfaced into the daemon's normal event router.
        self._relay.set_event_handler(self._handle_extension_event)
        self._open = True
        self._opened_once = True

    async def close(self, *, code: int = 1000, reason: str = "") -> None:
        self._open = False
        self._relay.set_event_handler(None)
        # The relay is not stopped here: it outlives connections (see
        # `start` / `stop`).

    async def userscript_request(self, verb: str, payload: dict, **kw):
        return await self._relay.userscript_request(verb, payload, **kw)

    async def send_text(self, frame: str) -> None:
        """Client → 'upstream' CDP frame. We parse, intercept Target.* +
        Browser.*, and route session-scoped commands via the relay.
        """
        try:
            msg = json.loads(frame)
        except (ValueError, TypeError):
            logger.warning("extension upstream got non-JSON: %s", frame[:80])
            return
        if not isinstance(msg, dict):
            return

        method = msg.get("method")
        req_id = msg.get("id") if isinstance(msg.get("id"), int) else None
        params = msg.get("params") or {}
        session_id = msg.get("sessionId") if isinstance(msg.get("sessionId"), str) else None

        # --- intercepted browser-level methods ---
        if method == "Target.setDiscoverTargets" or method == "Target.setAutoAttach":
            # Silent ack — extension-driven discovery happens via push events.
            await self._respond(req_id, {})
            return

        if method == "Target.getTargets":
            ghosts = self._relay.list_ghost_targets()
            await self._respond(req_id, {
                "targetInfos": [_ghost_target_info(g) for g in ghosts],
            })
            return

        if method == "Target.attachToTarget":
            target_id = params.get("targetId")
            tab_id = _tab_id_from_target_id(target_id) if isinstance(target_id, str) else None
            if tab_id is None:
                await self._error(req_id, -32602,
                                  f"unknown extension target {target_id!r}")
                return
            try:
                sid = await self.attach_target(tab_id, timeout=10.0)
            except _CommandError as e:
                await self._error(req_id, e.code, e.message)
                return
            except Exception as e:
                await self._error(req_id, -32603, f"attach failed: {e!r}")
                return
            await self._respond(req_id, {"sessionId": sid})
            return

        if method == "Target.detachFromTarget":
            sid = params.get("sessionId") or session_id
            tab_id = self._sessions.pop(sid, None) if isinstance(sid, str) else None
            if tab_id is None:
                # CDP doesn't error on detach of unknown — return empty result.
                await self._respond(req_id, {})
                return
            try:
                await self._relay.detach_tab(tab_id)
            except Exception as e:
                logger.warning("relay detach failed: %r", e)
            await self._respond(req_id, {})
            return

        if method == "Browser.getVersion":
            # Same stable CDP shape heartbeat callers rely on, carrying the
            # extension-reported browser identity when there is one.
            await self._respond(req_id, self._browser_version())
            return

        if isinstance(method, str) and method in _UNSUPPORTED_BROWSER_METHODS:
            await self._error(req_id, -32601,
                              "method not implemented in extension backend")
            return

        # --- session-scoped commands → forward via relay ---
        if session_id is None:
            # Browser-level method we don't intercept (e.g., Target.activateTarget).
            # Best effort: report -32601 since extensions can't issue
            # browser-level CDP without a session.
            if isinstance(method, str) and method.startswith("Target."):
                # Target.createTarget: the extension can't open browser-level
                # targets — fast-fail with a message naming the real verbs
                # (new_page / openBackgroundTab) rather than the misleading
                # "requires a sessionId".
                if method == "Target.createTarget":
                    await self._error(req_id, -32601, _build_create_target_error())
                    return
                # Target.activateTarget(targetId) → translate to chrome.tabs.update
                if method == "Target.activateTarget":
                    target_id = params.get("targetId")
                    tab_id = (_tab_id_from_target_id(target_id)
                              if isinstance(target_id, str) else None)
                    if tab_id is not None:
                        # We don't have a relay verb for tab activate yet;
                        # punt as success (the popup-driven attach model
                        # means user-driven activation already happened).
                        await self._respond(req_id, {})
                        return
            await self._error(req_id, -32601,
                              _build_requires_session_error(method or "<unknown>"))
            return

        tab_id = self.resolve_tab_id(session_id)
        if tab_id is None:
            await self._error(req_id, -32602, _build_unknown_session_error(session_id))
            return

        try:
            result = await self._relay.send_cdp(tab_id, method or "", params)
            await self._respond(req_id, result)
        except _CommandError as e:
            await self._error(req_id, e.code, e.message)
        except Exception as e:
            await self._error(req_id, -32603, f"relay send failed: {e!r}")

    async def send_cdp(self, frame: str) -> None:
        await self.send_text(frame)

    async def attach_active_tab(self, *, session_id: str | None = None,
                                group_name: str | None = None) -> dict:
        """Daemon-driven ADOPT (docs C1): the relay asks the extension to move
        the focused-window active tab INTO this session's tab group and attach
        it. We fabricate a sessionId the same shape `Target.attachToTarget`
        would. Returned dict: `{sessionId, targetId, tabId, url, title,
        groupId}`.

        The adopted tab becomes a regular group member — it closes with the
        group on `end_session` (no separate borrowed flag). The extension
        REFUSES (raises) if the focused tab already belongs to ANY other tab
        group (the user's own manual groups count as occupied); that error
        propagates to the caller.
        """
        if session_id is not None:
            async with self._lock_for(session_id):
                return await self._attach_active_tab_locked(
                    session_id=session_id, group_name=group_name)
        return await self._attach_active_tab_locked(
            session_id=session_id, group_name=group_name)

    async def _attach_active_tab_locked(
        self, *, session_id: str | None, group_name: str | None,
    ) -> dict:
        # ADR-0009: a group either carries this session's title or it is not
        # this session's group. There is no "exists but unproven" state left
        # for attachActiveTab to escape from — the extension joins the group
        # with this title or creates it. The title is DERIVED, never taken from
        # the caller: honouring a passed name would let two callers put one
        # session in two groups, the split #29 existed to prevent.
        group_name = self._group_title_for(session_id) or group_name
        validated_generation = self._relay_generation()
        ghost = await self._relay.attach_active_tab(
            group_name=group_name, timeout=10.0,
            expected_generation=validated_generation)
        group_id = getattr(ghost, "group_id", -1)
        group_id = int(group_id) if isinstance(group_id, int) else -1
        if self._group_required(
                group_name=group_name, session_id=session_id):
            self._require_group_result(group_id, op="attachActive")
        sid = self.register_session(ghost.tab_id)
        if session_id is not None:
            self._bind_group(session_id, group_id)
        return {
            "sessionId": sid,
            "targetId": ghost.target_id,
            "tabId": ghost.tab_id,
            "url": ghost.url,
            "title": ghost.title,
            "groupId": group_id,
        }

    async def open_background_tab(
        self,
        url: str,
        *,
        group_name: str | None = "Agent",
        session_id: str | None = None,
        background: bool = True,
        skip_post_attach_commands: bool = False,
    ) -> dict:
        """Open a background tab in the session's tab group via the relay,
        fabricate a sessionId, and return
        ``{sessionId, targetId, tabId, url, title, groupId}``.

        The session's group is keyed on its TITLE (ADR-0009), derived from the
        ledger rather than taken from ``group_name`` — that parameter only
        applies to the sessionless path. The returned groupId is (re)bound to
        the session as a live cache; membership comes from the live group."""
        if session_id is not None:
            async with self._lock_for(session_id):
                return await self._open_background_tab_locked(
                    url, group_name=group_name, session_id=session_id,
                    background=background,
                    skip_post_attach_commands=skip_post_attach_commands)
        return await self._open_background_tab_locked(
            url, group_name=group_name, session_id=session_id,
            background=background,
            skip_post_attach_commands=skip_post_attach_commands)

    async def _open_background_tab_locked(
        self,
        url: str,
        *,
        group_name: str | None,
        session_id: str | None,
        background: bool,
        skip_post_attach_commands: bool,
    ) -> dict:
        # ADR-0009: the group title is DERIVED, never taken from the caller.
        # Honouring a passed name would let two callers put one session in two
        # different groups — the split #29 existed to prevent. The parameter
        # survives only for the sessionless path, which has no title to derive.
        group_name = self._group_title_for(session_id) or group_name
        validated_generation = self._relay_generation()
        self.reset_session_announce(session_id)
        gt = await self._relay.create_background_tab(
            url,
            group_name=group_name,
            background=background,
            skip_post_attach_commands=skip_post_attach_commands,
            expected_generation=validated_generation,
        )
        group_id = getattr(gt, "group_id", -1)
        group_id = int(group_id) if isinstance(group_id, int) else -1
        if self._group_required(
                group_name=group_name, session_id=session_id):
            self._require_group_result(group_id, op="createTab")
        sid = self.register_session(gt.tab_id)
        if session_id is not None:
            self._bind_group(session_id, group_id)
        return {
            "sessionId": sid,
            "targetId": gt.target_id,
            "tabId": gt.tab_id,
            "url": gt.url,
            "title": gt.title,
            "groupId": group_id,
        }

    async def open_tab(
        self,
        url: str,
        *,
        background: bool = True,
        session_id: str | None = None,
        group_name: str | None = None,
        skip_post_attach_commands: bool = False,
    ) -> dict:
        return await self.open_background_tab(
            url,
            group_name=group_name,
            session_id=session_id,
            background=background,
            skip_post_attach_commands=skip_post_attach_commands,
        )

    async def list_tabs(self, session_id: str | None = None) -> list[dict]:
        """Live-view membership includes every group tab, not only CDP ghosts."""
        _gid, members = await self._group_member_infos(session_id)
        attached = {g.target_id for g in self._relay.list_ghost_targets()}
        out: list[dict] = []
        seen: set[int] = set()
        for tab in members:
            tab_id = tab.get("tabId")
            if not isinstance(tab_id, int) or isinstance(tab_id, bool) or tab_id in seen:
                continue
            seen.add(tab_id)
            target_id = f"ext-tab-{tab_id}"
            out.append(make_target_info(
                target_id=target_id, url=str(tab.get("url") or ""),
                title=str(tab.get("title") or ""), attached=target_id in attached,
            ))
        return out

    async def get_targets(self, params: dict,
                          session_id: str | None = None) -> dict:
        """Synthesize the session's tab-group-scoped browser enumeration."""
        infos = await self.scoped_target_infos(session_id)
        return {"result": {"targetInfos": _filter_target_infos(infos, params)}}

    async def target_belongs_to_session(
        self, session_id: str, target_id: str,
    ) -> bool:
        """Authorize from live group membership, never a facade/session cache."""
        tab_id = _tab_id_from_target_id(target_id)
        if tab_id is None:
            return False
        _group_id, members = await self._group_member_tabs(session_id)
        return tab_id in set(members)

    def note_owned_target(self, target_id: str) -> None:
        """Extension ownership is Chrome's live tab group, not an adapter set."""
        return None

    async def current_page(self, session_id: str | None = None) -> dict:
        infos = await self.scoped_target_infos(session_id)
        if not infos:
            return await self.open_tab(
                "about:blank", session_id=session_id,
                group_name=self._group_title_for(session_id) or "Agent")
        info = infos[0]
        tab_id = _tab_id_from_target_id(str(info.get("targetId", "")))
        if tab_id is None:
            raise RuntimeError(f"malformed extension target: {info!r}")
        sid = self.session_for_tab(tab_id)
        if sid is None:
            sid = await self.attach_target(tab_id)
        group_id = self.group_for_session(session_id)
        return {
            "sessionId": sid,
            "targetId": info["targetId"],
            "tabId": tab_id,
            "url": info.get("url", ""),
            "title": info.get("title", ""),
            "groupId": group_id if group_id is not None else -1,
        }

    async def attach_active(self, *, session_id: str | None = None,
                            group_name: str | None = None) -> dict:
        return await self.attach_active_tab(
            session_id=session_id, group_name=group_name)

    async def recover_session(self, session_id: str | None) -> dict:
        """Session-reconnect-recovery: after a daemon restart (Chrome still
        running) the in-memory session→tab bindings are gone, but the Chrome
        tab group survives. Find that group **by its title** (ADR-0009),
        re-attach the debugger to each of its tabs, rebuild ``_sessions`` /
        ``_groups``, and return a representative target with the same shape as
        ``open_background_tab``.

        Since ADR-0009 this also survives a browser restart: the title comes
        back with the restored group, where the numeric id would not and the
        old per-tab markers were wiped. A user who renames the group takes it
        out of the session by that act, and recovery reports nothing to
        recover.

        Raises (proxy maps to a CDP error) when no group matches or it has no
        tabs."""
        if not session_id:
            raise ValueError("extension recovery requires a session id")
        async with self._lock_for(session_id):
            return await self._recover_session_locked(session_id)

    async def _recover_session_locked(self, session_id: str) -> dict:
        resolved_group_id, info = await self._resolve_session_group(session_id)
        # The adapter-memory fast path returns ``(gid, None)`` — the group
        # query is deferred to the caller. Mirror `_group_member_tabs` and
        # re-query before concluding the group is empty (e2e recovery test: an
        # in-daemon session that just opened a tab hits the memory path and
        # would otherwise be reported "group missing" despite a live group).
        if info is None and isinstance(resolved_group_id, int) and resolved_group_id >= 0:
            query_generation = self._relay_generation()
            info = await self._relay.query_group_tabs(
                group_name=self._group_title_for(session_id))
            if query_generation != self._relay_generation():
                raise RuntimeError(
                    "extension reconnected while resolving group membership")
        if not info or not info.get("tabs"):
            raise RuntimeError(
                f"no recoverable tabs for session {session_id!r} "
                f"(no group titled {self._group_title_for(session_id)!r}, "
                "or it is empty)")
        group_id = int(resolved_group_id if resolved_group_id is not None else -1)
        tabs = info["tabs"]
        validated_generation = self._relay_generation()
        recovered: list[int] = []
        # tab_id → (sid, url, title, lastAccessed) for picking a representative.
        meta: dict[int, dict] = {}
        for tab in tabs:
            tab_id = tab.get("tabId")
            if not isinstance(tab_id, int):
                continue
            # Idempotent: re-attaches the debugger (relay short-circuits if the
            # ghost already exists from a popup attach / re-announce). NOTE:
            # deliberately NOT `attach_target` — recovery keeps the relay's
            # default attach timeout, not the emulation path's 10s.
            await self._relay.attach_tab(
                tab_id, expected_generation=validated_generation)
            sid = self.register_session(tab_id)
            url = str(tab.get("url", ""))
            recovered.append(tab_id)
            meta[tab_id] = {
                "sid": sid,
                "url": url,
                "title": str(tab.get("title", "")),
                "lastAccessed": tab.get("lastAccessed", 0) or 0,
            }
        if not recovered:
            raise RuntimeError(
                f"group id {group_id} had tabs but none had a usable tabId")
        self._bind_group(session_id, group_id)
        # Representative tab: most-recently-accessed, else first.
        rep_id = max(recovered, key=lambda t: meta[t]["lastAccessed"])
        rep = meta[rep_id]
        return {
            "sessionId": rep["sid"],
            "targetId": f"ext-tab-{rep_id}",
            "tabId": rep_id,
            "url": rep["url"],
            "title": rep["title"],
            "groupId": group_id,
            "recovered": recovered,
        }

    async def close_tab(self, target: str) -> dict:
        """Close a tab addressed by upstream sessionId or targetId.

        Supporting both forms keeps the protocol session-shaped while covering
        the targetId fallback used after the original downstream opener has
        disconnected and its per-client binding was reaped.
        """
        tab_id = self._sessions.get(target)
        if tab_id is None:
            tab_id = _tab_id_from_session_id(target)
        if tab_id is None:
            tab_id = _tab_id_from_target_id(target)
        if tab_id is None:
            raise ValueError(f"unknown sessionId/targetId {target!r}")
        await self._relay.close_tab(tab_id)
        self.evict_tab_sessions(tab_id)
        return {"ok": True, "tabId": tab_id}

    async def close_tab_by_target_id(
        self, target_id: str, *, expected_generation: int | None = None,
    ) -> dict:
        """Close-tab path used when the daemon proxy can't resolve a session
        binding (e.g. the original opener's transient ws disconnected and the
        per-client attacher was reaped). Derives tabId from ``ext-tab-N`` and
        calls the relay directly — no session lookup required. Also evicts
        any matching tab from ``_sessions`` to keep state tidy."""
        tab_id = _tab_id_from_target_id(target_id)
        if tab_id is None:
            raise ValueError(f"unknown targetId {target_id!r}")
        await self._relay.close_tab(
            tab_id, expected_generation=expected_generation)
        # Drop sessions only after the relay confirmed Chrome closed the tab.
        self.evict_tab_sessions(tab_id)
        return {"ok": True, "tabId": tab_id}

    async def send_command(self, method: str, params: dict | None = None,
                           session_id: str | None = None,
                           timeout: float = 10.0) -> dict:
        """Daemon-internal command path (heartbeat, setDiscoverTargets).

        For the extension backend these are no-ops or trivial — we don't
        actually need them to hit Chrome. Return a synthesized success so
        the listener's startup sequence doesn't fail.
        """
        if method == "Target.setDiscoverTargets":
            return {}
        if method == "Browser.getVersion":
            return self._browser_version()
        return {}

    def _browser_version(self) -> dict:
        """`Browser.getVersion`, which chrome.debugger cannot answer itself.

        Playwright derives the browser platform from ``userAgent``
        (``Macintosh`` → mac) and uses it to resolve ``ControlOrMeta`` and to
        attach macOS editing commands to shortcuts such as Meta+A. The
        extension's service worker reports its own user agent in the relay
        hello; no page is read. Older extensions that don't report one keep
        the legacy identity.
        """
        user_agent = self._relay.browser_user_agent()
        version = re.search(r"\b(?:Headless)?Chrome/[\d.]+", user_agent)
        return {
            "product": version.group(0) if version else
                f"browserwright-daemon-extension/{__version__}",
            "userAgent": user_agent or "extension-relay",
            "protocolVersion": "1.3",
            "revision": "0",
            "jsVersion": "0",
        }

    # ---- helpers ---------------------------------------------------------

    # ---- relay lifecycle events (ADR-0013 inputs) ------------------------

    async def _on_extension_hello(
        self, *, install_id: str = "", first_seen: bool = False,
    ) -> None:
        """A (auto-recovery): extension (re)connected with a fresh SW.

        A reloaded/updated SW reconnects with an EMPTY ``attachedTabs`` set,
        so the relay's ghost table for every extension session's tabs is gone
        and nothing re-announces it. Re-attach each session's tab group by
        its title (ADR-0009) so the tabs become drivable again WITHOUT any
        client action. Idempotent: sessions whose ghost survived (same-SW ws
        reconnect, re-announce) short-circuit in ``attach_tab``.

        Runs fire-and-forget with a short delay: a version-drift reload may
        land right after this hello and would kill the SW mid-recovery; and
        a reconnect burst (maintainLoop backoff) is throttled so we don't
        hammer the extension with attach round-trips.
        """
        from .session_state import EXTENSION_HELLO
        generation = getattr(self._relay, "connection_generation", None)
        self._note_extension_sessions(EXTENSION_HELLO, generation=generation,
                                      reason="extension connected; re-attaching tabs")

        # GH#106: the throttle defers, it never drops. It used to `return` for
        # a hello inside the window, so a service worker that restarted within
        # 10s of the previous sweep (e.g. a drift reload right after the first
        # hello) lost its tabs for good: nothing else re-attaches them.
        self._auto_recover_hello = (install_id, first_seen)
        if self._auto_recover_queued:
            return
        self._auto_recover_queued = True

        async def _recover() -> None:
            try:
                await asyncio.sleep(_AUTO_RECOVER_DELAY_S)
                wait = (self._last_auto_recover + _AUTO_RECOVER_THROTTLE_S
                        - time.monotonic())
                if wait > 0:
                    await asyncio.sleep(wait)
            except asyncio.CancelledError:
                self._auto_recover_queued = False
                return
            # Unqueue before sweeping: a hello that lands mid-sweep may come
            # from a SW that lost the tabs this sweep is re-attaching.
            self._auto_recover_queued = False
            self._last_auto_recover = time.monotonic()
            install_id, first_seen = self._auto_recover_hello
            generation = getattr(self._relay, "connection_generation", None)
            if not self._opened_once:
                return
            try:
                rows = session_registry.list_all()
            except Exception as e:  # noqa: BLE001 - recovery is best-effort
                logger.warning("auto-recover: ledger unreadable: %r", e)
                return
            for rec in rows:
                sid = str(rec.get("id") or "")
                if rec.get("backend") != "extension":
                    continue
                try:
                    await self.recover_session(sid)
                    self._note(sid, "tab_recovered", generation=generation,
                               reason="tab group re-attached after extension hello")
                    # GH#79: say which of the two it was. This line used to
                    # read "after extension reconnect" unconditionally — it
                    # fires on EVERY hello, including the very first one from
                    # a brand-new browser profile, and reading it in a
                    # session-scoped e2e log is what made a fresh Chrome per
                    # test look like a service worker churning between
                    # commands.
                    logger.info(
                        "auto-recovered session %s after extension %s "
                        "(install_id=%s)",
                        sid,
                        "first connect" if first_seen else "reconnect",
                        install_id or "(unknown)")
                except Exception as e:  # noqa: BLE001 - no group / empty group /
                    # still reconnecting -- the next hello retries.
                    self._note(sid, "tab_recover_failed", generation=generation,
                               reason=str(e)[:200])

        asyncio.create_task(_recover())

    async def _on_extension_closed(self, *, install_id: str = "") -> None:
        """The last ready extension connection went away (ADR-0013)."""
        self._note_extension_sessions(
            "extension_lost",
            reason=f"extension disconnected (install_id={install_id or 'unknown'})")

    async def _on_target_event(self, msg: dict) -> None:
        """Validate Target lifecycle against the canonical tab group."""
        kind = msg.get("type")
        tab_id = msg.get("tabId")
        if kind not in ("attached", "detached") or not isinstance(tab_id, int):
            return
        if not self._opened_once:
            # Before the first open nobody drives this browser; the hello
            # recovery sweep will establish and report the facts.
            return
        generation = msg.get("_relay_generation")
        if not isinstance(generation, int):
            generation = getattr(self._relay, "connection_generation", None)
        target_id = f"ext-tab-{tab_id}"
        try:
            from .session_state import TAB_RECOVER_FAILED, TAB_RECOVERED

            for row in session_registry.list_all():
                if row.get("backend") != "extension":
                    continue
                runtime = row.get("runtime") or {}
                if runtime.get("current_target_id") != target_id:
                    continue
                sid = str(row.get("id") or "")
                current = (self._recovery.get(sid)
                           if self._recovery is not None else None)
                if (isinstance(generation, int) and current is not None
                        and isinstance(current.get("generation"), int)
                        and generation < current["generation"]):
                    continue
                if kind == "detached":
                    # `chrome.debugger` detached can mean tab removal OR a
                    # DevTools takeover. Re-resolve the named group and attempt
                    # the normal bounded re-attach before deciding which.
                    try:
                        await self.recover_session(sid)
                    except Exception as e:  # noqa: BLE001
                        self._note(sid, TAB_RECOVER_FAILED,
                                   generation=generation,
                                   reason=f"current target could not be re-attached: {e}")
                    else:
                        self._note(sid, TAB_RECOVERED, generation=generation,
                                   reason="current target re-attached after Target detach")
                else:
                    # An attached debugger says nothing about workspace
                    # ownership. Promote only after the live tab group proves
                    # this target belongs to the session.
                    if await self.target_belongs_to_session(sid, target_id):
                        self._note(sid, TAB_RECOVERED, generation=generation,
                                   reason="current target attached in session group")
        except Exception as e:  # noqa: BLE001 - observation cannot break relay
            logger.debug("recovery: target event could not be recorded: %r", e)

    def _note(self, sid: str, event: str, *, generation=None, reason: str = "") -> None:
        machine = self._recovery
        if machine is None:
            return
        try:
            machine.note(sid, event, reason=reason, generation=generation,
                         executor_alive=self._executor_alive(sid))
        except Exception as e:  # noqa: BLE001 - never let bookkeeping break the relay path
            logger.debug("recovery note %s for %s failed: %r", event, sid, e)

    def _note_extension_sessions(self, event: str, *, generation=None,
                                 reason: str = "") -> None:
        if self._recovery is None:
            return
        try:
            rows = session_registry.list_all()
        except Exception:  # noqa: BLE001
            return
        for rec in rows:
            if rec.get("backend") == "extension":
                self._note(str(rec.get("id") or ""), event,
                           generation=generation, reason=reason)

    async def _respond(self, req_id: int | None, result: dict) -> None:
        await self._on_frame(json.dumps({"id": req_id, "result": result}))

    async def _error(self, req_id: int | None, code: int, msg: str) -> None:
        await self._on_frame(json.dumps({
            "id": req_id, "error": {"code": code, "message": msg},
        }))

    async def _handle_extension_event(self, ext_msg: dict) -> None:
        """Translate an extension's `{"type":"event",...}` push into the
        equivalent CDP event frame so the daemon's router can fan it out.
        """
        tab_id = ext_msg.get("tabId")
        if ext_msg.get("type") == "detached" and isinstance(tab_id, int):
            sessions = [
                sid for sid, bound_tab in self._sessions.items()
                if bound_tab == tab_id
            ]
            self.evict_tab_sessions(tab_id)
            for sid in sessions:
                await self._on_frame(json.dumps({
                    "method": "Target.detachedFromTarget",
                    "params": {
                        "sessionId": sid,
                        "targetId": f"ext-tab-{tab_id}",
                    },
                }))
            return
        method = ext_msg.get("method")
        params = ext_msg.get("params") or {}
        if not isinstance(tab_id, int) or not isinstance(method, str):
            return
        # Find a sessionId we previously handed out for this tab.
        sid = self.session_for_tab(tab_id)
        if sid is None:
            # Page/Runtime/Network events are tab-scoped even when the facade
            # (which has its own CDP sid table) created the tab. Emitting them
            # without a sid makes Router treat them as browser-level and
            # broadcast across every extension session. The facade receives
            # the same relay event through its own fan-out listener; the agent
            # path must drop an event it cannot route to a bound CDP session.
            return
        out: dict[str, Any] = {"method": method, "params": params}
        out["sessionId"] = sid
        await self._on_frame(json.dumps(out))

    async def open_page_channel(
        self, session_id: str | None, target_id: str,
    ) -> PageChannel:
        """Open a daemon-side CDP channel to one extension tab target.

        Maps ``target_id`` (``ext-tab-<tabId>``) to its Chrome ``tabId``;
        commands go through ``relay.send_cdp(tab_id, ...)`` and events are
        subscribed via ``relay.add_event_listener`` filtered to ``tab_id``.
        With a ``session_id`` the target must still be a live member of that
        session's tab group (the live view can hold a stale target id).
        """
        tab_id = _tab_id_from_target_id(target_id)
        if tab_id is None:
            tab_id = self.resolve_tab_id(target_id)
        if tab_id is None:
            raise ValueError(f"unknown targetId {target_id!r}")
        if session_id:
            if not await self.target_belongs_to_session(session_id, target_id):
                raise RuntimeError(
                    f"target {target_id!r} does not belong to session {session_id!r}"
                )
        # list_tabs also exposes group members not yet represented by a ghost.
        # Page channels attach on demand; facade target enumeration stays scoped
        # to attached ghosts and is deliberately unchanged.
        async with self._relay.page_attachment(tab_id, expected_generation=self._relay_generation()):
            if session_id and not await self.target_belongs_to_session(session_id, target_id):
                raise RuntimeError(f"target {target_id!r} does not belong to session {session_id!r}")
            return _ExtensionPageChannel(self._relay, target_id, tab_id)


class _ExtensionPageChannel:
    """Extension-backed ``PageChannel`` filtering relay events by ``tabId``."""

    def __init__(self, relay: Any, target_id: str, tab_id: int) -> None:
        self._relay = relay
        self._target_id = target_id
        self._tab_id = tab_id
        self._subscribers: list[PageEventCallback] = []
        self._closed = False
        self._listener_registered = False

    @property
    def target_id(self) -> str:
        return self._target_id

    @property
    def tab_id(self) -> int:
        return self._tab_id

    async def send(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float = 10.0,
        guard: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        if self._closed:
            raise RuntimeError("page channel is closed")
        if guard is None:
            coro = self._relay.send_cdp(
                self._tab_id, method, params if params is not None else {},
            )
        else:
            coro = self._relay.send_cdp(
                self._tab_id, method, params if params is not None else {}, guard=guard,
            )
        res = await asyncio.wait_for(coro, timeout=timeout)
        return res if isinstance(res, dict) else {}

    async def _on_relay_msg(self, msg: dict[str, Any]) -> None:
        if self._closed:
            return
        if msg.get("tabId") != self._tab_id:
            return
        kind = msg.get("type")
        if kind == "event":
            method = msg.get("method")
            if not isinstance(method, str):
                return
            event: dict[str, Any] = {
                "method": method,
                "params": msg.get("params") or {},
            }
        elif kind == "detached":
            event = {
                "method": "Target.detachedFromTarget",
                "params": {"targetId": self._target_id},
            }
        else:
            return
        for cb in list(self._subscribers):
            try:
                res = cb(event)
                if inspect.isawaitable(res):
                    asyncio.create_task(_await_callback(res))
            except Exception as e:  # noqa: BLE001
                logger.warning("extension page channel subscriber raised: %r", e)

    def subscribe(self, callback: PageEventCallback) -> Callable[[], None]:
        if not self._closed:
            if not self._listener_registered:
                self._relay.add_event_listener(self._on_relay_msg)
                self._listener_registered = True
            if callback not in self._subscribers:
                self._subscribers.append(callback)

        def _unsubscribe() -> None:
            with contextlib.suppress(ValueError):
                self._subscribers.remove(callback)
            if not self._subscribers and self._listener_registered:
                self._relay.remove_event_listener(self._on_relay_msg)
                self._listener_registered = False

        return _unsubscribe

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._subscribers.clear()
        if self._listener_registered:
            with contextlib.suppress(Exception):
                self._relay.remove_event_listener(self._on_relay_msg)
            self._listener_registered = False
        with contextlib.suppress(Exception):
            await asyncio.wait_for(
                self._relay.send_cdp(self._tab_id, "Page.stopScreencast", {}),
                timeout=3.0,
            )
