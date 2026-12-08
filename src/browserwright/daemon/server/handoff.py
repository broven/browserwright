"""In-memory handoff registry owned by the daemon (ADR-0018).

A handoff pauses the agent's mutating browser calls on one session while a
human completes an auth wall, 2FA, or captcha on the takeover page and
explicitly hands the session back (or declines).

Invariants:
  - In memory only: a daemon restart forgets every handoff, so old ids become
    unknown (CLI exit 1).
  - At most one pending handoff per session: starting while one is already
    pending returns the existing handoff unchanged (``created=False``) and
    does not re-fire creation hooks.
  - Per-session monotonic generation counter (``gen``): bumped on every state
    change of that session's handoff, stamped onto every ``/exec`` request so
    the resident executor enforces the read-allowlist with sticky semantics.
  - Expiry is driven by ``loop.call_later`` so ``wait()`` wakes on time.
  - Ended handoffs are retained for ``ended_retention_s`` (default 1 h) so
    late ``wait`` / page loads still observe the final state, then pruned.
"""
from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import re as _re
import secrets
import time
import urllib.parse
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_HANDOFF_TIMEOUT_S = 900
MIN_HANDOFF_TIMEOUT_S = 1
MAX_HANDOFF_TIMEOUT_S = 3600
ENDED_RETENTION_S = 3600.0

STATE_PENDING = "pending"
STATE_HANDED_BACK = "handed_back"
STATE_DECLINED = "declined"
STATE_EXPIRED = "expired"
STATE_CANCELLED = "cancelled"

ENDED_STATES = frozenset({
    STATE_HANDED_BACK,
    STATE_DECLINED,
    STATE_EXPIRED,
    STATE_CANCELLED,
})

#: Dedicated JSON-RPC error code when a handoff id is unknown (maps to CLI exit 1).
HANDOFF_UNKNOWN_ERROR_CODE = -32004

ReadFrontTabFn = Callable[[str], Awaitable[dict[str, str]]]
HandoffHook = Callable[["Handoff"], Any]


#: Top-level message fields that are daemon-made protocol, kept verbatim only
#: when their value is from a fixed vocabulary (or a number/bool). Everything
#: else, and everything nested, is scrubbed: a key name says nothing about
#: where nested data came from (an editable's `type` is page data).
_MESSAGE_TYPES = frozenset({
    "binding", "dialog", "dialog-closed", "editables", "error", "frame",
    "state", "stream", "tab", "tabs", "vault-results", "vault-status",
})
_PROTOCOL_ENUMS: dict[str, frozenset[str]] = {
    "type": _MESSAGE_TYPES,
    "state": frozenset({
        "pending", "handed_back", "declined", "expired", "cancelled",
        # vault-status states
        "waiting", "pending-approval", "filled", "error", "confirm",
    }),
    "dialogType": frozenset({"alert", "confirm", "prompt", "beforeunload"}),
}
#: Protocol enums that only apply to one message type.
_TYPED_ENUMS: dict[tuple[str, str], frozenset[str]] = {
    ("stream", "reason"): frozenset({"hidden"}),
}
#: Daemon-made identifiers / numbers at the top level of a message.
_PROTOCOL_IDS = frozenset({
    "id", "code", "targetId", "dialogId", "bindingId", "requestId", "focusGen",
    "gen", "seq", "created", "guard_id", "active", "session_id", "expires_at",
    "timeout_s",
})
_ID_RE = _re.compile(r"[A-Za-z0-9_.:-]{1,80}")
#: Backend-provided ids nested inside a message's list items:
#: (message type, list key, item field). Kept when id-shaped; the client
#: echoes them back to route actions (e.g. the tab switcher's targetId).
_NESTED_IDS = frozenset({("tabs", "tabs", "targetId")})


def _is_protocol_value(msg_type: Any, key: str, value: Any) -> bool:
    if value is None or isinstance(value, (bool, int, float)):
        return key in _PROTOCOL_ENUMS or key in _PROTOCOL_IDS or (msg_type, key) in _TYPED_ENUMS
    if not isinstance(value, str):
        return False
    if key in _PROTOCOL_ENUMS:
        return value in _PROTOCOL_ENUMS[key]
    if (msg_type, key) in _TYPED_ENUMS:
        return value in _TYPED_ENUMS[(msg_type, key)]
    if key in _PROTOCOL_IDS:
        return bool(_ID_RE.fullmatch(value))
    return False


@dataclass
class Handoff:
    """One handoff record in daemon memory."""

    id: str
    session_id: str
    session_name: str
    reason: str
    created_at: float
    expires_at: float
    timeout_s: float
    state: str = STATE_PENDING
    ended_at: float | None = None
    final: dict[str, str] | None = None
    # Exact vault values filled during this handoff, in memory only, dropped
    # with this record when the registry prunes it. Outgoing payloads and pages
    # replace any field that contains one (raw or URL-decoded).
    sensitive_values: list[str] = field(default_factory=list, repr=False, compare=False)
    # Values filled during *other* retained handoffs of this session (a page
    # can still echo them). Read live from the registry, so they stop being
    # scrubbed-for exactly when those records are pruned — never copied.
    _session_values: Callable[[], list[str]] | None = field(default=None, repr=False, compare=False)
    # Snapshot of the *own* filled values of earlier retained handoffs of the
    # session at creation: owned by this record and dropped with it, so a
    # still-pending later handoff never re-emits a value it already knew
    # (and only own values are copied, so nothing chains across records).
    inherited_values: list[str] = field(default_factory=list, repr=False, compare=False)
    _event: asyncio.Event = field(default_factory=asyncio.Event, repr=False, compare=False)
    _timer: asyncio.TimerHandle | None = field(default=None, repr=False, compare=False)
    _handback_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False, compare=False)
    _arming_task: asyncio.Task[Any] | None = field(default=None, repr=False, compare=False)

    @property
    def is_pending(self) -> bool:
        return self.state == STATE_PENDING

    def remaining_s(self, now: float | None = None) -> float:
        if not self.is_pending:
            return 0.0
        t = time.time() if now is None else now
        return max(0.0, self.expires_at - t)

    def age_s(self, now: float | None = None) -> float:
        t = time.time() if now is None else now
        return max(0.0, t - self.created_at)

    def remember_sensitive_value(self, value: str) -> None:
        if value and value not in self.sensitive_values:
            self.sensitive_values.append(value)

    def _all_sensitive(self) -> list[str]:
        values = list(self.sensitive_values) + list(self.inherited_values)
        if self._session_values is not None:
            values.extend(self._session_values())
        return values

    def _contains_sensitive(self, text: str) -> bool:
        values = self._all_sensitive()
        if not values:
            return False
        variants = (text, urllib.parse.unquote(text), urllib.parse.unquote_plus(text))
        return any(value in seen for value in values for seen in variants)

    def _redacted_field(self, text: str) -> str:
        try:
            parts = urllib.parse.urlsplit(text)
        except ValueError:
            return "•••"
        # Keep the origin only when the value isn't in it (userinfo, host).
        origin = f"{parts.scheme}://{parts.netloc}"
        if (parts.scheme in ("http", "https") and parts.netloc
                and not self._contains_sensitive(origin)):
            return f"{parts.scheme}://{parts.netloc}/•••"
        return "•••"

    def scrub_field(self, value: Any) -> Any:
        """Replace a whole field that carries a filled value (raw or decoded)."""
        if not isinstance(value, str) or not value:
            return value
        return self._redacted_field(value) if self._contains_sensitive(value) else value

    def has_sensitive(self) -> bool:
        """Whether anything (own, snapshot or live session values) must be scrubbed."""
        return bool(self._all_sensitive())

    def scrub_payload(self, value: Any) -> Any:
        """Recursively scrub one outgoing payload (ws text or HTTP JSON).

        Protocol fields are never rewritten: they are daemon-made, never carry
        page text, and a value that happens to equal one ('pending') must not
        change the protocol.
        """
        return self._scrub(value, top=True)

    def _scrub_item(self, msg_type: Any, list_key: str, item: Any) -> Any:
        if not isinstance(item, dict):
            return self._scrub(item, top=False)
        return {
            f: (v if (msg_type, list_key, f) in _NESTED_IDS and isinstance(v, str)
                and _ID_RE.fullmatch(v) else self._scrub(v, top=False))
            for f, v in item.items()
        }

    def _scrub(self, value: Any, *, top: bool) -> Any:
        if isinstance(value, str):
            return self.scrub_field(value)
        if isinstance(value, dict):
            msg_type = value.get("type") if top else None
            out: dict[str, Any] = {}
            for key, item in value.items():
                if top and _is_protocol_value(msg_type, key, item):
                    out[key] = item  # fixed vocabulary / daemon id: never page text
                elif top and isinstance(item, list) and any(
                        (msg_type, key, f) in _NESTED_IDS for f in ("targetId",)):
                    out[key] = [self._scrub_item(msg_type, key, x) for x in item]
                else:
                    out[key] = self._scrub(item, top=False)
            return out
        if isinstance(value, (list, tuple)):
            return [self._scrub(item, top=False) for item in value]
        return value

    def to_dict(self, *, base_url: str | None = None, now: float | None = None) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "session_id": self.session_id,
            "session_name": self.session_name,
            "reason": self.reason,
            "state": self.state,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "timeout_s": self.timeout_s,
            "remaining_s": round(self.remaining_s(now), 2),
            "age_s": round(self.age_s(now), 2),
            "ended_at": self.ended_at,
            "final": self.final,
        }
        if base_url:
            out["url"] = f"{base_url.rstrip('/')}/h/{self.id}"
        return out


class HandoffRegistry:
    """In-memory handoff state machine owned by ``Daemon``."""

    def __init__(
        self,
        *,
        read_front_tab: ReadFrontTabFn | None = None,
        ended_retention_s: float = ENDED_RETENTION_S,
    ) -> None:
        self._read_front_tab = read_front_tab
        self._ended_retention_s = float(ended_retention_s)
        self._by_id: dict[str, Handoff] = {}
        self._pending_by_session: dict[str, str] = {}
        self._session_gen: dict[str, int] = {}
        self._on_created_hooks: list[HandoffHook] = []
        self._on_state_change_hooks: list[HandoffHook] = []
        self._hook_tasks: set[asyncio.Task[Any]] = set()
        self._start_barrier: Callable[[Handoff], Awaitable[None]] | None = None

    def _on_hook_task_done(self, task: asyncio.Task[Any]) -> None:
        self._hook_tasks.discard(task)
        if task.cancelled():
            return
        try:
            exc = task.exception()
        except asyncio.CancelledError:
            return
        if exc is not None:
            # Log exception type only — never payload/args that might carry
            # takeover URLs, tokens, or secrets.
            logger.warning("handoff async hook failed: %s", type(exc).__name__)

    def _fire_hooks(self, hooks: list[HandoffHook], handoff: Handoff) -> None:
        """Invoke registered hooks; track async hook tasks strongly so they
        cannot be garbage-collected mid-flight and retrieve their exceptions."""
        for hook in list(hooks):
            try:
                res = hook(handoff)
                if inspect.isawaitable(res):
                    try:
                        loop = asyncio.get_running_loop()
                    except RuntimeError:
                        if hasattr(res, "close"):
                            res.close()
                        continue
                    task = loop.create_task(res)
                    self._hook_tasks.add(task)
                    task.add_done_callback(self._on_hook_task_done)
            except Exception as exc:  # noqa: BLE001 - hooks must not break registry state
                logger.warning("handoff hook failed: %s", type(exc).__name__)

    def set_start_barrier(self, callback: Callable[[Handoff], Awaitable[None]]) -> None:
        """Install the takeover watcher-arming callback (separate from notifiers).

        The verb bounds its wait; timing out the RPC must not cancel arming.
        The task itself belongs to the pending handoff and is retained here.
        """
        self._start_barrier = callback

    def _begin_arming(self, handoff: Handoff) -> None:
        if self._start_barrier is None or handoff._arming_task is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        barrier = self._start_barrier

        async def run_barrier() -> None:
            await barrier(handoff)

        task = loop.create_task(run_barrier())
        handoff._arming_task = task
        self._hook_tasks.add(task)
        task.add_done_callback(self._on_hook_task_done)

    async def wait_armed(self, handoff_id: str) -> None:
        handoff = self._by_id.get(handoff_id)
        if handoff is None or not handoff.is_pending:
            return
        self._begin_arming(handoff)
        task = handoff._arming_task
        if task is not None:
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                if not handoff.is_pending and task.cancelled():
                    return
                raise

    def on_created(self, callback: HandoffHook) -> None:
        """Register a creation-only hook, fired once when a new handoff is created.

        Not called when ``start()`` returns an already-pending handoff.
        Downstream notifiers (e.g. Bark in #154) plug in here.
        """
        self._on_created_hooks.append(callback)

    def on_state_change(self, callback: HandoffHook) -> None:
        """Register a hook fired whenever a handoff leaves ``pending``."""
        self._on_state_change_hooks.append(callback)

    def stamp_for_session(self, session_id: str) -> dict[str, Any]:
        """Current authority stamp for ``exec_relay`` frames."""
        pending_id = self._pending_by_session.get(session_id)
        if pending_id is not None:
            h = self._by_id.get(pending_id)
            if h is None or not h.is_pending:
                self._pending_by_session.pop(session_id, None)
                pending_id = None
        return {
            "id": pending_id,
            "gen": self._session_gen.get(session_id, 0),
        }

    def pending_for_session(self, session_id: str) -> Handoff | None:
        hid = self._pending_by_session.get(session_id)
        if not hid:
            return None
        h = self._by_id.get(hid)
        if h is None or not h.is_pending:
            self._pending_by_session.pop(session_id, None)
            return None
        return h

    def get(self, handoff_id: str) -> Handoff | None:
        return self._by_id.get(handoff_id)

    def list_pending(self) -> list[Handoff]:
        self.prune()
        out = [h for h in self._by_id.values() if h.is_pending]
        out.sort(key=lambda h: h.created_at)
        return out

    def start(
        self,
        session_id: str,
        session_name: str,
        reason: str,
        *,
        timeout_s: float = DEFAULT_HANDOFF_TIMEOUT_S,
    ) -> tuple[Handoff, bool, int]:
        """Start a handoff for ``session_id`` (idempotent while pending).

        Returns ``(handoff, created, gen)``.
        """
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("handoff reason must be a non-empty string")
        if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)):
            raise ValueError("handoff timeout_s must be a number")
        timeout = float(timeout_s)
        if timeout < MIN_HANDOFF_TIMEOUT_S or timeout > MAX_HANDOFF_TIMEOUT_S:
            raise ValueError(
                f"handoff timeout_s must be between {MIN_HANDOFF_TIMEOUT_S} "
                f"and {MAX_HANDOFF_TIMEOUT_S}, got {timeout_s!r}"
            )

        self.prune()
        existing = self.pending_for_session(session_id)
        if existing is not None:
            return existing, False, self._session_gen.get(session_id, 0)

        now = time.time()
        # The id is a CLI positional (`handoff wait <id>`): a leading '-'
        # would be parsed as a flag, so it always starts with a letter.
        hid = "h" + secrets.token_urlsafe(16)
        h = Handoff(
            id=hid,
            session_id=session_id,
            session_name=session_name or session_id,
            reason=reason.strip(),
            created_at=now,
            expires_at=now + timeout,
            timeout_s=timeout,
            state=STATE_PENDING,
        )
        # A page can still echo a value filled during an earlier handoff of
        # this session: scrub for it while that record is retained.
        h.inherited_values = [
            v for r in self._by_id.values() if r.session_id == session_id
            for v in r.sensitive_values
        ]
        h._session_values = lambda sid=session_id, me=h: [
            v for r in self._by_id.values()
            if r.session_id == sid and r is not me for v in r.sensitive_values
        ]
        self._by_id[hid] = h
        self._pending_by_session[session_id] = hid
        gen = self._bump_gen(session_id)

        try:
            loop = asyncio.get_running_loop()
            h._timer = loop.call_later(timeout, self._on_timeout, hid)
        except RuntimeError:
            h._timer = None

        self._begin_arming(h)
        self._fire_hooks(self._on_created_hooks, h)
        return h, True, gen

    async def hand_back(
        self, handoff_id: str, *, final: dict[str, str] | None = None,
    ) -> Handoff | None:
        """Read the session's front tab URL + title, then mark ``handed_back``.

        ``final`` lets the caller supply the tab the user was actually looking
        at (the takeover live view's shown target, e.g. a popup the page
        opened). When omitted, the registry reads the session's front tab.
        """
        h = self._by_id.get(handoff_id)
        if h is None:
            return None
        async with h._handback_lock:
            if not h.is_pending:
                return h
            resolved: dict[str, str] = {"url": "", "title": ""}
            if final is not None:
                resolved = {
                    "url": str(final.get("url") or ""),
                    "title": str(final.get("title") or ""),
                }
            elif self._read_front_tab is not None:
                try:
                    info = await asyncio.wait_for(
                        self._read_front_tab(h.session_id), timeout=5.0
                    )
                    if isinstance(info, dict):
                        resolved = {
                            "url": str(info.get("url") or ""),
                            "title": str(info.get("title") or ""),
                        }
                except Exception as e:  # noqa: BLE001 - never wedge handback
                    logger.warning(
                        "handoff %s: could not read front tab on handback: %r",
                        handoff_id, e,
                    )
            if not h.is_pending:
                return h
            # The final URL/title goes back to the agent (`handoff wait`) and
            # to pages: never with a vault value the page echoed into them.
            self._finish(h, STATE_HANDED_BACK, final=h.scrub_payload(resolved))
            return h

    def decline(self, handoff_id: str) -> Handoff | None:
        h = self._by_id.get(handoff_id)
        if h is None:
            return None
        if h.is_pending:
            self._finish(h, STATE_DECLINED)
        return h

    def cancel(self, handoff_id: str) -> Handoff | None:
        h = self._by_id.get(handoff_id)
        if h is None:
            return None
        if h.is_pending:
            self._finish(h, STATE_CANCELLED)
        return h

    def cancel_for_session(self, session_id: str) -> Handoff | None:
        h = self.pending_for_session(session_id)
        if h is None:
            return None
        self._finish(h, STATE_CANCELLED)
        return h

    async def wait(self, handoff_id: str, timeout_s: float) -> Handoff | None:
        """Wait until ``handoff_id`` leaves ``pending``, or until ``timeout_s``."""
        h = self._by_id.get(handoff_id)
        if h is None:
            return None
        if not h.is_pending:
            return h
        if timeout_s > 0:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(h._event.wait(), timeout=timeout_s)
        return h

    def prune(self, now: float | None = None) -> int:
        """Remove ended handoffs older than ``ended_retention_s``."""
        t = time.time() if now is None else now
        stale = [
            hid for hid, h in self._by_id.items()
            if not h.is_pending
            and h.ended_at is not None
            and (t - h.ended_at) >= self._ended_retention_s
        ]
        for hid in stale:
            self._by_id.pop(hid, None)
        return len(stale)

    def close(self) -> None:
        """Cancel all active expiry timers (sync cleanup)."""
        for h in self._by_id.values():
            if h._timer is not None:
                h._timer.cancel()
                h._timer = None

    async def aclose(self, *, timeout: float = 2.0) -> None:
        """Cancel all active expiry timers and briefly drain pending hook tasks."""
        self.close()
        tasks = list(self._hook_tasks)
        if not tasks:
            return
        for task in tasks:
            if not task.done():
                task.cancel()
        with contextlib.suppress(Exception):
            await asyncio.wait(tasks, timeout=timeout)
        self._hook_tasks.clear()

    def advance_gen(self, session_id: str) -> int:
        """Bump the session's stamp generation without a state change."""
        return self._bump_gen(session_id)

    def _bump_gen(self, session_id: str) -> int:
        gen = self._session_gen.get(session_id, 0) + 1
        self._session_gen[session_id] = gen
        return gen

    def _on_timeout(self, handoff_id: str) -> None:
        h = self._by_id.get(handoff_id)
        if h is None or not h.is_pending:
            return
        self._finish(h, STATE_EXPIRED)

    def _finish(
        self,
        h: Handoff,
        new_state: str,
        *,
        final: dict[str, str] | None = None,
    ) -> None:
        if h._timer is not None:
            h._timer.cancel()
            h._timer = None
        h.state = new_state
        h.ended_at = time.time()
        if h._arming_task is not None and not h._arming_task.done():
            h._arming_task.cancel()
        if final is not None:
            h.final = final
        if self._pending_by_session.get(h.session_id) == h.id:
            self._pending_by_session.pop(h.session_id, None)
        self._bump_gen(h.session_id)
        h._event.set()
        self._fire_hooks(self._on_state_change_hooks, h)
