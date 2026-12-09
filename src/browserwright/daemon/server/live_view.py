"""Per-handoff live screencast fan-out & interactive control over the takeover WebSocket (ADR-0018).

A ``HandoffLiveView`` belongs to each pending handoff, with zero or more viewers:
  - At handoff start: resolves the session's front tab and opens Page-enabled
    watcher channels through ``Upstream.open_page_channel`` for its session tab
    set. Watchers and the tab poll survive viewer disconnects until handoff end.
  - With viewers: reuses the shown tab's watcher channel, brings that tab to the
    front and starts its screencast. Losing the last viewer stops only frames.
  - Never calls any ``Emulation.*`` method on the remote page.
  - Wire format per frame: one text JSON message
    ``{"type":"frame","seq":n,"metadata":{...},"targetId":"..."}`` immediately
    followed by one binary message carrying the raw JPEG bytes.
  - Tab updates: text JSON ``{"type":"tab","targetId","url","title"}`` on
    initial attach, ``switch_to(target_id)``, main-frame ``Page.frameNavigated``
    / ``Page.navigatedWithinDocument``, and ``Target.targetInfoChanged``.
  - Session tab set (#153): backend-agnostic polling of ``Upstream.list_tabs``
    while a handoff is pending (plus fast pokes after taps/navigations/target
    events) sends ``{"type":"tabs","tabs":[{targetId,url,title,shown}]}`` on
    change and auto-follows newly opened popups.
  - Interactive actions (#153): ``tap`` (``Input.dispatchMouseEvent``),
    ``navigate`` (``Page.navigate``), ``switch`` (``switch_to_session_tab``),
    and JS dialogs (``Page.javascriptDialogOpening`` / ``Closed`` +
    ``Page.handleJavaScriptDialog``, including switching to a non-shown session
    tab that raises a dialog).
  - Phone keyboard input (#155): an isolated-world collector on the main frame
    reports the visible editable rects, refreshed on scroll metadata changes,
    navigation/load and a ~750 ms timer and sent as ``{"type":"editables",...}``
    only when changed. Taps, ``insert`` (``Input.insertText``) and the
    Backspace/Enter/Tab whitelist (``Input.dispatchKeyEvent``) share one FIFO
    worker so a tap's remote focus lands before the text typed after it. Typed
    text is never logged or persisted.
  - Backpressure: each ``Page.screencastFrame`` is acked with
    ``Page.screencastFrameAck`` **after** handing the frame to every viewer's
    single-slot send queue (slow viewers drop older unsent frames rather than
    buffering).
  - Teardown: stops the screencast when the last viewer leaves, and closes all
    ``PageChannel``s when the handoff leaves ``pending``.
  - Logging: never logs frame payloads, URLs, dialog text, or ws message
    bodies; only counts/types at DEBUG on the takeover logger.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from .upstream import PageChannel

logger = logging.getLogger("browserwright.daemon.server.takeover")

SCREENCAST_FORMAT = "jpeg"
SCREENCAST_QUALITY = 70
SCREENCAST_MAX_WIDTH = 1600
SCREENCAST_MAX_HEIGHT = 1280
SCREENCAST_EVERY_NTH_FRAME = 1
TAB_POLL_INTERVAL_S = 0.75
EDITABLES_POLL_INTERVAL_S = 0.75
VISIBILITY_POLL_INTERVAL_S = 3.0
INPUT_MEMBERSHIP_CACHE_S = 0.3
EDITABLES_EVAL_TIMEOUT_S = 3.0
EDITABLES_WORLD_NAME = "browserwright-editables"

#: After a tap on an editable field, decide whether the click focused the
#: field under it. The *browser* picks the node at the point
#: (DOM.getNodeForLocation: frames, CSS transforms and shadow DOM included);
#: this function, called on that node, compares its field with the focused
#: element. Verdicts: "match" (text may follow), "mismatch" (focus is
#: verifiably elsewhere: re-tap), "unknown" (can't tell, e.g. a cross-origin
#: frame: the explicit Keyboard fallback is allowed). Reads no values.
FOCUS_VERDICT_FN = r"""function () { try {
  const E = Element.prototype;
  const tagOf = (el) => String(Object.getOwnPropertyDescriptor(E, "tagName").get.call(el)).toLowerCase();
  const isNative = (el) => { const t = tagOf(el); return t === "input" || t === "textarea" || t === "select"; };
  const editable = (el) => el && el.isContentEditable === true;
  const closest = (el, sel) => E.closest.call(el, sel);
  let hit = this;
  if (hit && hit.nodeType !== 1) hit = hit.parentElement;
  if (!hit) return "unknown";
  // The hit's frame must hold focus all the way to the top (same-origin).
  let w = hit.ownerDocument.defaultView;
  for (let i = 0; i < 64 && w && w !== w.parent; i++) {
    let fe = null;
    try { fe = w.frameElement; } catch (e) { return "unknown"; }
    if (!fe) return "unknown";
    for (let n = fe, j = 0; n && j < 64; j++) {
      const r = n.getRootNode();
      if (r.activeElement !== n) return "mismatch";
      n = (r.nodeType === 11) ? r.host : null;
    }
    w = w.parent;
  }
  let active = hit.ownerDocument.activeElement;
  for (let i = 0; i < 64 && active && active.shadowRoot && active.shadowRoot.activeElement; i++) {
    active = active.shadowRoot.activeElement;
  }
  if (tagOf(hit) === "iframe") return active === hit ? "unknown" : "mismatch";  // E3
  if (isNative(hit)) return active === hit ? "match" : "mismatch";
  const label = closest(hit, "label");
  if (label && label.control) return label.control === active ? "match" : "mismatch";
  if (editable(hit)) {
    let host = hit;  // editing host: the topmost editable ancestor of the hit
    while (host.parentElement && editable(host.parentElement)) host = host.parentElement;
    return active === host ? "match" : "mismatch";
  }
  const box = closest(hit, "[role=textbox]");
  if (box) return (active === box || box.contains(active)) ? "match" : "mismatch";
  const t = active ? tagOf(active) : "";
  const activeIsField = active && (isNative(active) || editable(active)
      || E.getAttribute.call(active, "role") === "textbox");
  return activeIsField && t !== "body" && t !== "html" ? "mismatch" : "unknown";
} catch (e) { return "unknown"; } }"""


#: Focus watch for an active input binding, kept in the editables isolated
#: world (the page can't see or change it). After a verified tap (or an
#: explicit Keyboard bind) it remembers the focused element; before each
#: insert/key it checks focus is still there. Focus may *follow our own
#: input* (phone Tab, OTP boxes that jump on their own, also via
#: setTimeout): a focus change within FOLLOW_MS after our last input
#: started is adopted. Any other change (desktop Tab, a page script later) revokes the
#: binding. Reads no values.
FOCUS_WATCH_JS = r"""(() => {
  if (!globalThis.__bwFocusWatch) {
    const deep = () => {
      let a = document.activeElement;
      for (let i = 0; i < 64 && a; i++) {
        if (a.shadowRoot && a.shadowRoot.activeElement) { a = a.shadowRoot.activeElement; continue; }
        if (a.tagName === "IFRAME") {
          let d = null;
          try { d = a.contentDocument; } catch (e) { d = null; }
          if (d && d.activeElement && d.activeElement !== d.body) { a = d.activeElement; continue; }
        }
        break;
      }
      return a;
    };
    const w = { bound: null, id: null, changedAt: -1e9, inputAt: -1e9, deep, seen: new WeakSet() };
    const mark = () => { w.changedAt = performance.now(); };
    // focusin is composed (crosses shadow roots) but not frames: listen in
    // every same-origin frame document too, including ones added later.
    const on = (root) => { if (root && !w.seen.has(root)) { w.seen.add(root); root.addEventListener("focusin", mark, true); } };
    w.listen = () => {
      const docs = [document];
      for (let i = 0; i < docs.length && i < 256; i++) {
        const d = docs[i];
        on(d);
        for (const f of d.querySelectorAll("iframe")) {
          let c = null;
          try { c = f.contentDocument; } catch (e) { c = null; }
          if (c) docs.push(c);
        }
      }
      // A move between two fields of one shadow root never reaches the
      // document (its retargeted focusin is stopped at the root): listen on
      // every shadow root along the focused chain as well.
      let a = document.activeElement;
      for (let i = 0; i < 64 && a; i++) {
        if (a.shadowRoot) { on(a.shadowRoot); if (a.shadowRoot.activeElement) { a = a.shadowRoot.activeElement; continue; } }
        if (a.tagName === "IFRAME") {
          let d = null;
          try { d = a.contentDocument; } catch (e) { d = null; }
          // A frame inside a shadow root isn't found by querySelectorAll on
          // the document: listen on every frame document on the chain too.
          if (d) on(d);
          if (d && d.activeElement) { a = d.activeElement; continue; }
        }
        break;
      }
    };
    globalThis.__bwFocusWatch = w;
  }
  globalThis.__bwFocusWatch.listen();
  return true;
})()"""
FOCUS_FOLLOW_MS = 1000


def focus_watch_call(op: str, binding_id: int) -> str:
    """Expression for one focus-watch operation (``capture`` or ``check``)."""
    bid = int(binding_id)
    if op == "capture":
        body = f"w.bound = w.deep(); w.id = {bid}; w.inputAt = -1e9; return !!w.bound;"
    else:  # check-and-mark, one step right before our input is sent
        body = (
            f"if (w.id !== {bid} || !w.bound) return false;"
            " const a = w.deep();"
            " if (a !== w.bound) {"
            # Follow only a change that came after an input of ours started.
            "   const dt = w.changedAt - w.inputAt;"
            f"   if (!(w.inputAt > 0 && dt > 0 && dt <= {FOCUS_FOLLOW_MS} && a && a !== document.body))"
            "     return false;"
            # Never follow into a frame we can't see inside (another site).
            "   if (a.tagName === 'IFRAME') return false;"
            "   w.bound = a;"
            " }"
            " w.inputAt = performance.now(); return true;"
        )
    return f"(() => {{ const w = globalThis.__bwFocusWatch; if (!w) return false; {body} }})()"


async def focus_verdict(send: Callable[..., Awaitable[Any]], x: float, y: float) -> str:
    """"match" | "mismatch" | "unknown" for a tap at viewport CSS (x, y).

    ``send(method, params)`` talks to the page (a PageChannel's send).
    """
    try:
        # Taps are viewport CSS pixels; getNodeForLocation wants *document*
        # coordinates, so add the visual viewport's scroll offset.
        metrics = await send("Page.getLayoutMetrics", {})
        vv = (metrics or {}).get("cssVisualViewport") or {}
        px, py = float(vv.get("pageX") or 0.0), float(vv.get("pageY") or 0.0)
        loc = await send("DOM.getNodeForLocation", {
            "x": int(round(x + px)), "y": int(round(y + py)),
            "includeUserAgentShadowDOM": False, "ignorePointerEventsNone": False,
        })
        backend = loc.get("backendNodeId") if isinstance(loc, dict) else None
        if not isinstance(backend, int):
            return "unknown"
        obj = await send("DOM.resolveNode", {
            "backendNodeId": backend, "objectGroup": "bw-focus-verdict",
        })
        object_id = ((obj or {}).get("object") or {}).get("objectId")
        if not object_id:
            return "unknown"
        try:
            res = await send("Runtime.callFunctionOn", {
                "objectId": object_id, "functionDeclaration": FOCUS_VERDICT_FN,
                "returnByValue": True,
            })
        finally:
            with contextlib.suppress(Exception):
                await send("Runtime.releaseObjectGroup", {"objectGroup": "bw-focus-verdict"})
        value = ((res or {}).get("result") or {}).get("value")
        return value if value in ("match", "mismatch", "unknown") else "unknown"
    except Exception:  # noqa: BLE001 - can't tell; never "match"
        return "unknown"

#: The only keys the takeover page may forward (keyboard whitelist, #155).
#: Maps key -> (DOM ``code``, Windows virtual key code); CDP also uses the
#: virtual key as ``nativeVirtualKeyCode``.
KEY_WHITELIST: dict[str, tuple[str, int]] = {
    "Backspace": ("Backspace", 8),
    "Enter": ("Enter", 13),
    "Tab": ("Tab", 9),
}
KEY_MODIFIER_SHIFT = 8  # CDP's Input modifier bitmask
STALE_INPUT_MESSAGE = "Focus moved; tap the field again"
INPUT_DRAIN_TIMEOUT_S = 2.0
EDITABLES_MIN_RESCAN_S = 0.25


#: Reads only the focused editable's *type* (never its value): a password
#: fill may land in a password input directly, but any other field needs an
#: explicit plaintext confirmation on the phone.
FOCUSED_TYPE_JS = r"""/*bw-focused-type*/(() => { try {
  let a = document.activeElement;
  for (let i = 0; i < 16 && a; i++) {
    if (a.shadowRoot && a.shadowRoot.activeElement) { a = a.shadowRoot.activeElement; continue; }
    if (String(a.tagName || "").toLowerCase() === "iframe") {
      let inner = null;
      try { inner = a.contentDocument && a.contentDocument.activeElement; } catch (e) { inner = null; }
      if (inner) { a = inner; continue; }
      return null;  // cross-origin: cannot verify the type
    }
    break;
  }
  if (!a) return null;
  const tag = String(a.tagName || "").toLowerCase();
  if (tag === "input") return String(a.getAttribute("type") || "text").toLowerCase();
  if (tag === "textarea") return "textarea";
  if (a.isContentEditable) return "contenteditable";
  return null;
} catch (e) { return null; } })()"""


def stale_input_payload(
    target_id: Any, focus_gen: Any, binding_id: int | None = None, request_id: Any = None,
) -> dict[str, Any]:
    return {
        "type": "error", "code": "focus_moved", "message": STALE_INPUT_MESSAGE,
        "targetId": target_id, "focusGen": focus_gen,
        "bindingId": binding_id, "requestId": request_id,
    }


@dataclass(frozen=True)
class FocusBinding:
    id: int
    owner: Any
    target_id: str
    focus_gen: int
    # Viewport CSS coordinates of the accepted focus tap. Keyboard claims have
    # none; a vault fill needs this to re-prove focus at the final send point.
    tap_xy: tuple[float, float] | None = None
    tap_editable: bool = False


class _FocusMoved(Exception):
    """The field the vault fill targeted is no longer the focused element."""


class _HandoffEnded(Exception):
    """The handoff ended between accepting input and its final send point."""


class _FocusNotConfirmed(Exception):
    """The click happened but the tapped field didn't verifiably get focus."""

    def __init__(self, verdict: str) -> None:
        super().__init__(verdict)
        self.verdict = verdict


@dataclass(frozen=True)
class QueuedInput:
    channel_gen: int
    channel: PageChannel
    binding: FocusBinding
    kind: str
    args: tuple[Any, ...] = ()
    request_id: Any = None
    predecessor_id: int | None = None
    sequence: int = 0
    completion: asyncio.Future[str] | None = None

#: Collector evaluated in a main-frame isolated world through the page
#: channel. Returns visible editable elements of the top document as
#: ``{x,y,w,h,type,autocomplete,inputmode,enterkeyhint,disabled,readonly}``.
#: Deliberately returns no element handles and never reads field values.
EDITABLES_JS = r"""
(() => {
  const out = [];
  const NON_EDITABLE_INPUT_TYPES = ["hidden", "button", "submit", "reset", "image"];
  const round2 = (v) => Math.round(v * 100) / 100;
  const attr = (el, name) => {
    const v = el.getAttribute(name);
    return typeof v === "string" ? v : "";
  };
  const candidates = document.querySelectorAll(
    'input, textarea, [contenteditable]:not([contenteditable="false"]), [role="textbox"]'
  );
  // Bound style/layout work to the first 500 candidates in DOM order. Fields
  // beyond the cap still work through the manual keyboard fallback.
  let examined = 0;
  for (const el of candidates) {
    if (examined++ >= 500) break;
    if (el.tagName === "INPUT" && NON_EDITABLE_INPUT_TYPES.includes(el.type)) continue;
    const rect = el.getBoundingClientRect();
    if (rect.width < 2 || rect.height < 2) continue;
    if (rect.bottom <= 0 || rect.right <= 0) continue;
    if (rect.top >= window.innerHeight || rect.left >= window.innerWidth) continue;
    const style = window.getComputedStyle(el);
    if (!style || style.display === "none" || style.visibility === "hidden") continue;
    out.push({
      x: round2(rect.left),
      y: round2(rect.top),
      w: round2(rect.width),
      h: round2(rect.height),
      type: el.tagName === "INPUT" ? el.type : "text",
      autocomplete: attr(el, "autocomplete"),
      inputmode: attr(el, "inputmode"),
      enterkeyhint: attr(el, "enterkeyhint"),
      disabled: el.matches(":disabled") || attr(el, "aria-disabled") === "true",
      readonly: Boolean(el.readOnly) || attr(el, "aria-readonly") === "true",
    });
  }
  return out;
})()
"""

OpenChannelFn = Callable[[str, str], Awaitable[PageChannel]]
ResolveFrontTabFn = Callable[[str], Awaitable[dict[str, str]]]
ListTabsFn = Callable[[str], Awaitable[list[dict[str, Any]]]]


class LiveViewViewer:
    """Per-socket outbound pump with single-slot frame dropping backpressure."""

    def __init__(self, conn: Any, *, handoff_id: str,
                 scrub_json: Callable[[str], str] | None = None) -> None:
        self.conn = conn
        self._handoff_id = handoff_id
        self._scrub_json = scrub_json or (lambda raw: raw)
        self._pending_control: list[str] = []
        self._pending_frame: tuple[str, bytes] | None = None
        self._wake = asyncio.Event()
        self._closed = False
        self.dropped_frames = 0
        self.sent_frames = 0
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self._task is None and not self._closed:
            self._task = asyncio.create_task(self._sender_loop())

    def enqueue_control(self, msg_json: str) -> None:
        if self._closed:
            return
        # Keep only the latest control messages if a viewer stalls.
        if len(self._pending_control) >= 32:
            self._pending_control.pop(0)
        self._pending_control.append(msg_json)
        self._wake.set()

    def enqueue_tab(self, tab_json: str) -> None:
        self.enqueue_control(tab_json)

    def enqueue_frame(self, header_json: str, jpeg_bytes: bytes) -> None:
        if self._closed:
            return
        if self._pending_frame is not None:
            self.dropped_frames += 1
        self._pending_frame = (header_json, jpeg_bytes)
        self._wake.set()

    def drop_pending_frame(self) -> None:
        """Forget a queued, not yet sent frame (the stream it came from stopped)."""
        self._pending_frame = None

    async def stop(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._pending_control.clear()
        self._pending_frame = None
        self._wake.set()
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    async def _sender_loop(self) -> None:
        try:
            while not self._closed:
                await self._wake.wait()
                self._wake.clear()
                while not self._closed:
                    if self._pending_control:
                        ctrl_msg = self._pending_control.pop(0)
                        await self.conn.send(self._scrub_json(ctrl_msg))
                        continue
                    frame = self._pending_frame
                    if frame is not None:
                        self._pending_frame = None
                        header_json, jpeg_bytes = frame
                        await self.conn.send(self._scrub_json(header_json))
                        await self.conn.send(jpeg_bytes)
                        self.sent_frames += 1
                        continue
                    break
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - socket closed or broken
            logger.debug(
                "live_view(%s): viewer sender ended (%s)",
                self._handoff_id,
                type(e).__name__,
            )
            self._closed = True
            self._pending_control.clear()
            self._pending_frame = None


class HandoffLiveView:
    """Single CDP screencast stream fanned out to all viewers of one handoff."""

    def __init__(
        self,
        *,
        handoff_id: str,
        session_id: str,
        open_channel: OpenChannelFn,
        resolve_front_tab: ResolveFrontTabFn,
        list_tabs: ListTabsFn | None = None,
        tab_poll_interval_s: float = TAB_POLL_INTERVAL_S,
        is_pending: Callable[[], bool] | None = None,
        scrub_json: Callable[[str], str] | None = None,
    ) -> None:
        self.handoff_id = handoff_id
        self.session_id = session_id
        self._open_channel = open_channel
        self._resolve_front_tab = resolve_front_tab
        self._list_tabs = list_tabs
        self._tab_poll_interval_s = max(0.1, float(tab_poll_interval_s))
        self._is_pending = is_pending
        self._scrub_json = scrub_json
        self._lock = asyncio.Lock()
        self._viewers: set[LiveViewViewer] = set()
        self._channel: PageChannel | None = None
        self._channel_gen = 0
        self._target_id = ""
        self._focus_gen = 0
        self._accepting_inputs = True
        self._finish_input_lock = asyncio.Lock()
        self._tab_url = ""
        self._tab_title = ""
        self._main_frame_id: str | None = None
        self._seq = 0
        self._last_frame: tuple[str, bytes] | None = None
        self._incoming: asyncio.Queue[tuple[int, int, int, PageChannel, dict[str, Any]] | None] = (
            asyncio.Queue()
        )
        self._worker_task: asyncio.Task[None] | None = None
        self._tab_poll_task: asyncio.Task[None] | None = None
        self._tab_poll_wake = asyncio.Event()
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        # Session tabs & background dialog watchers (non-shown session tabs).
        self._tabs: list[dict[str, str]] = []
        # Session membership as of the latest fresh query: decides whether a
        # tab's dialogs are accepted and whether it may be shown.
        self._known_tab_ids: set[str] = set()
        # Tabs the tab poll has already considered for auto-follow. Separate
        # from membership: a tab first seen outside the poll (e.g. by a heal)
        # is a member at once but must still be followed by the next poll.
        self._followed_ids: set[str] = set()
        self._previous_target_id: str = ""
        self._last_tabs_json: str | None = None
        # One cleanup owner and one stable subscription per target throughout
        # the handoff. Changing shown/watcher roles never removes either.
        self._channels: dict[str, PageChannel] = {}
        self._channel_subscriptions: dict[str, Callable[[], None]] = {}
        # Issue #176: per-channel virtual WebAuthn authenticator ids installed
        # while a tab is actively screencasted so invisible native passkey
        # prompts reject immediately and let login flows fall back to password/2FA.
        self._webauthn_auth_ids: dict[PageChannel, str | None] = {}
        # Open JS dialogs keyed by target: a dialog stays open in its tab even
        # when the user switches the live view away, so switching back must
        # re-show its modal (CDP never re-emits javascriptDialogOpening).
        self._open_dialogs: dict[str, dict[str, Any]] = {}
        self._dialog_seq = 0
        self._started = False
        self._streaming = False
        self._gap_announced = False
        self._gap_epoch = 0
        self._gap_reason: str | None = None
        self._frame_after_gap = False
        self._visibility_hidden = False
        # Editable rects for phone keyboard input (#155). The isolated-world
        # execution context is tied to one channel generation and re-created
        # after navigation; the last payload is replayed to joining viewers.
        self._editables_task: asyncio.Task[None] | None = None
        self._editables_wake = asyncio.Event()
        self._editables_doc_gen = 0
        self._editables_ctx: tuple[int, int, int] | None = None
        self._last_editables_json: str | None = None
        self._last_frame_meta_key: tuple[float, ...] | None = None
        # Taps, inserts and whitelisted keys are serialized through ONE FIFO
        # worker: a tap's remote click must focus the remote field before the
        # text typed after it, without blocking the WebSocket reader on a click
        # that opens a JS dialog.
        self._action_queue: asyncio.Queue[QueuedInput] = asyncio.Queue()
        self._action_worker: asyncio.Task[None] | None = None
        self._active_input_action: QueuedInput | None = None
        self._input_member_cache: tuple[int, str, float, bool] | None = None
        self._binding_counter = 0
        self._current_binding: FocusBinding | None = None
        self._bindings: dict[int, FocusBinding] = {}
        # A binding is confirmed only after its queue barrier (focus tap or
        # explicit Keyboard claim) actually ran and succeeded.
        self._binding_tap_futures: dict[int, asyncio.Future[bool]] = {}
        self._accepted_input_seq = 0
        self._undelivered_input = False
        self._undelivered_warned = False
        # Set when a focus tap fails; a Keyboard claim can't fall back to
        # "whatever is focused" until a later tap establishes focus again.
        self._focus_failed = False
        self._stopped = False

    @property
    def is_active(self) -> bool:
        return not self._stopped and bool(self._viewers) and self._streaming

    @property
    def target_id(self) -> str:
        return self._target_id

    @property
    def tab_url(self) -> str:
        """URL of the tab the live view is currently showing ('' when none)."""
        return self._tab_url

    @property
    def tab_title(self) -> str:
        """Title of the tab the live view is currently showing ('' when none)."""
        return self._tab_title

    @property
    def focus_generation(self) -> int:
        return self._focus_gen

    def matches_input_focus(self, target_id: Any, focus_gen: Any) -> bool:
        return (
            not self._stopped
            and self._channel is not None
            and isinstance(target_id, str)
            and bool(target_id)
            and target_id == self._target_id
            and isinstance(focus_gen, int)
            and not isinstance(focus_gen, bool)
            and focus_gen == self._focus_gen
        )

    @contextlib.asynccontextmanager
    async def finishing_inputs(self, timeout: float = INPUT_DRAIN_TIMEOUT_S):
        """Freeze admission and drain accepted input through the final read.

        On timeout the caller leaves the handoff pending and can retry. Holding
        this context through the registry transition prevents another viewer's
        newly accepted input from being lost during the final URL/title read.
        """
        async with self._finish_input_lock:
            self._accepting_inputs = False
            try:
                try:
                    await asyncio.wait_for(self._action_queue.join(), timeout=timeout)
                except asyncio.TimeoutError:
                    yield False
                else:
                    yield True
            finally:
                self._accepting_inputs = not self._stopped

    @property
    def viewer_count(self) -> int:
        return len(self._viewers)

    def _spawn_bg(self, coro: Awaitable[Any]) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)

        def _done(t: asyncio.Task[Any]) -> None:
            self._bg_tasks.discard(t)
            if not t.cancelled():
                exc = t.exception()
                if exc is not None:
                    logger.debug(
                        "live_view(%s): background task ended with %s",
                        self.handoff_id,
                        type(exc).__name__,
                    )

        task.add_done_callback(_done)
        return task

    def _tab_payload_json(self) -> str:
        return json.dumps({
            "type": "tab",
            "targetId": self._target_id,
            "focusGen": self._focus_gen,
            "url": self._tab_url,
            "title": self._tab_title,
        })

    def _broadcast_control(self, payload_json: str) -> None:
        for v in list(self._viewers):
            v.enqueue_control(payload_json)

    def _broadcast_tab(self) -> None:
        if not self._target_id and not self._tab_url and not self._tab_title:
            return
        self._broadcast_control(self._tab_payload_json())

    def _broadcast_tabs_if_changed(self, *, force: bool = False) -> None:
        if self._list_tabs is None:
            return
        formatted = [
            {
                "targetId": t["targetId"],
                "url": t["url"],
                "title": t["title"],
                "shown": t["targetId"] == self._target_id,
            }
            for t in self._tabs
        ]
        payload = json.dumps({"type": "tabs", "tabs": formatted})
        if force or payload != self._last_tabs_json:
            self._last_tabs_json = payload
            self._broadcast_control(payload)

    def _dialog_payload(self, target_id: str, params: dict[str, Any]) -> dict[str, Any]:
        """Build the wire record for a dialog; ``dialogId`` binds answers to it."""
        self._dialog_seq += 1
        return {
            "type": "dialog",
            "dialogId": f"d{self._dialog_seq}",
            "dialogType": str(params.get("type") or "alert"),
            "message": str(params.get("message") or ""),
            "defaultPrompt": str(params.get("defaultPrompt") or ""),
            "targetId": target_id,
        }

    def _broadcast_dialog(self, dialog: dict[str, Any]) -> None:
        target_id = str(dialog.get("targetId") or "")
        if target_id:
            self._open_dialogs[target_id] = dialog
        self._broadcast_control(json.dumps(dialog))

    def _broadcast_dialog_closed(self, target_id: str) -> None:
        self._open_dialogs.pop(target_id, None)
        self._broadcast_control(json.dumps({
            "type": "dialog-closed",
            "targetId": target_id,
        }))

    def _hide_dialog_modal_for(self, target_id: str) -> None:
        """Hide the phone's modal without forgetting that the dialog is still
        open in ``target_id`` (so switching back re-shows it)."""
        if target_id:
            self._broadcast_control(json.dumps({
                "type": "dialog-closed",
                "targetId": target_id,
            }))

    async def start(self) -> None:
        """Arm Page-enabled channels from handoff start, before any viewer.

        Chrome only emits dialog-opening events once. These channels (and the
        tab poll) therefore belong to the pending handoff, not to its viewers.
        """
        async with self._lock:
            if self._stopped or self._started:
                return
            await self._start_initial_locked()
            self._started = True

    async def add_viewer(self, conn: Any) -> LiveViewViewer:
        viewer = LiveViewViewer(conn, handoff_id=self.handoff_id, scrub_json=self._scrub_json)
        async with self._lock:
            if self._stopped:
                raise RuntimeError(f"live view for handoff {self.handoff_id} is stopped")
            self._viewers.add(viewer)
            viewer.start()
            already_started = self._started
            try:
                if not self._started:
                    await self._start_initial_locked()
                    self._started = True
                elif self._channel is not None and not self._streaming:
                    await self._start_screencast_locked(self._channel)
                # Replay the full current state, including a dialog raised
                # before this viewer connected, using the original channel.
                if already_started:
                    if self._target_id or self._tab_url or self._tab_title:
                        viewer.enqueue_tab(self._tab_payload_json())
                    if self._last_tabs_json is not None:
                        viewer.enqueue_control(self._last_tabs_json)
                    active_dialog = self._open_dialogs.get(self._target_id)
                    if active_dialog is not None:
                        viewer.enqueue_control(json.dumps(active_dialog))
                    if self._last_editables_json is not None:
                        viewer.enqueue_control(self._last_editables_json)
                    if self._gap_epoch and not self._frame_after_gap:
                        gap: dict[str, Any] = {"type": "stream", "active": False}
                        if self._gap_reason is not None:
                            gap["reason"] = self._gap_reason
                        viewer.enqueue_control(json.dumps(gap))
                    elif self._last_frame is not None:
                        viewer.enqueue_frame(*self._last_frame)
            except BaseException:
                self._viewers.discard(viewer)
                await viewer.stop()
                raise
        logger.debug(
            "live_view(%s): viewer joined count=%d",
            self.handoff_id,
            len(self._viewers),
        )
        return viewer

    async def remove_viewer(self, viewer: LiveViewViewer) -> bool:
        """Detach a viewer; the pending handoff keeps every Page-enabled watcher."""
        async with self._lock:
            self._viewers.discard(viewer)
            await viewer.stop()
            empty = not self._viewers
            if empty:
                collector = self._editables_task
                self._editables_task = None
                if collector is not None and not collector.done():
                    collector.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await collector
                self._last_editables_json = None
            if empty and self._channel is not None:
                await self._stop_screencast_locked(self._channel)
                self._last_frame = None
            logger.debug(
                "live_view(%s): viewer left remaining=%d",
                self.handoff_id,
                len(self._viewers),
            )
            return empty

    async def switch_to(
        self,
        target_id: str,
        *,
        url: str | None = None,
        title: str | None = None,
    ) -> None:
        """Switch the live screencast to another target."""
        if not isinstance(target_id, str) or not target_id:
            raise ValueError("switch_to requires a non-empty target_id")
        async with self._lock:
            if self._stopped:
                return
            await self._attach_target_locked(
                target_id,
                url=url if url is not None else "",
                title=title if title is not None else "",
            )
            if self._list_tabs is not None:
                await self._sync_bg_channels_locked()
                self._broadcast_tabs_if_changed()

    async def switch_to_session_tab(self, target_id: str) -> None:
        """Switch to ``target_id`` after verifying it belongs to this session's tab set."""
        if not isinstance(target_id, str) or not target_id:
            raise ValueError("switch requires a non-empty targetId")
        async with self._lock:
            if self._stopped:
                return
            if self._list_tabs is not None:
                raw_tabs = await self._fetch_tabs_locked()
                match = next((t for t in raw_tabs if t["targetId"] == target_id), None)
                if match is None:
                    self._known_tab_ids = {t["targetId"] for t in raw_tabs}
                    if target_id == self._target_id and self._channel is not None:
                        # The phone re-selected the shown tab, which has left.
                        self._revoke_shown_locked()
                    raise ValueError("target does not belong to this session")
                self._tabs = [
                    {
                        "targetId": t["targetId"],
                        "url": t["url"],
                        "title": t["title"],
                        "openerId": t.get("openerId", ""),
                    }
                    for t in raw_tabs
                ]
                self._known_tab_ids = {t["targetId"] for t in raw_tabs}
                if target_id != self._target_id:
                    await self._attach_target_locked(
                        target_id,
                        url=match["url"],
                        title=match["title"],
                    )
                    await self._sync_bg_channels_locked()
                else:
                    # Bring to front again if already selected, and restart a
                    # stream that failed to start.
                    if self._channel is not None:
                        with contextlib.suppress(Exception):
                            await self._channel.send("Page.bringToFront", {})
                    await self._restart_screencast_best_effort_locked()
                self._broadcast_tabs_if_changed(force=True)
            else:
                await self._attach_target_locked(target_id)

    async def refresh_tabs(self) -> None:
        """Refresh the session's tab list, auto-following newly opened popups."""
        if self._list_tabs is None:
            return
        async with self._lock:
            if self._stopped:
                return
            await self._refresh_tabs_locked()

    def _notify_input(self, owner: Any, payload: dict[str, Any]) -> None:
        encoded = json.dumps(payload)
        if owner is None:
            self._broadcast_control(encoded)
        else:
            for viewer in list(self._viewers):
                if viewer.conn is owner:
                    viewer.enqueue_control(encoded)

    def _mark_undelivered(self) -> None:
        if self._stopped:
            return
        # Cleared only by the explicit second Hand back press: no later
        # success (another viewer, a re-type) proves this text arrived.
        self._undelivered_input = True
        self._undelivered_warned = False

    def record_rejected_input(self, owner: Any, binding_id: Any) -> None:
        if isinstance(binding_id, int) and not isinstance(binding_id, bool):
            issued = self._bindings.get(binding_id)
            if issued is not None and issued.owner is owner:
                self._mark_undelivered()

    def confirm_undelivered_handback(self) -> bool:
        """False means refuse this press; a second explicit press acknowledges it."""
        if not self._undelivered_input:
            return True
        if not self._undelivered_warned:
            self._undelivered_warned = True
            return False
        self._undelivered_input = False
        self._undelivered_warned = False
        return True

    def _focus_moved(self, action: QueuedInput) -> None:
        if action.completion is not None and not action.completion.done():
            action.completion.set_result("focus-moved")
        tap_future = self._binding_tap_futures.get(action.binding.id)
        if tap_future is not None and not tap_future.done():
            tap_future.set_result(False)
        if action.kind in ("insert", "key"):
            self._mark_undelivered()
        binding = action.binding
        self._notify_input(binding.owner, stale_input_payload(
            binding.target_id, binding.focus_gen, binding.id, action.request_id,
        ))

    def _new_binding(
        self, owner: Any, target_id: str, focus_gen: int,
        tap_xy: tuple[float, float] | None = None, tap_editable: bool = False,
    ) -> FocusBinding:
        self._binding_counter += 1
        binding = FocusBinding(
            self._binding_counter, owner, target_id, focus_gen, tap_xy, tap_editable,
        )
        self._binding_tap_futures[binding.id] = asyncio.get_running_loop().create_future()
        return binding

    def _activate_binding(self, binding: FocusBinding) -> None:
        self._current_binding = binding
        self._bindings[binding.id] = binding

    def _ack_binding(self, binding: FocusBinding, request_id: Any) -> None:
        if binding.owner is not None:
            self._notify_input(binding.owner, {
                "type": "binding", "requestId": request_id, "bindingId": binding.id,
                "targetId": binding.target_id, "focusGen": binding.focus_gen,
            })

    def matches_binding(
        self, owner: Any, binding_id: Any, target_id: Any, focus_gen: Any,
    ) -> bool:
        binding = self._current_binding
        return (
            binding is not None and isinstance(binding_id, int)
            and not isinstance(binding_id, bool) and binding.id == binding_id
            and binding.owner is owner and binding.target_id == target_id
            and binding.focus_gen == focus_gen and self.matches_input_focus(target_id, focus_gen)
        )

    @property
    def keyboard_needs_a_tap(self) -> bool:
        """A focus tap failed and nothing has established focus since."""
        return self._current_binding is None and self._focus_failed

    def request_binding(
        self, owner: Any, target_id: str, focus_gen: int, request_id: Any,
    ) -> bool:
        """Manual Keyboard claim is a barrier behind preceding focus clicks.

        It cannot resurrect a failed preceding click, or win over a newer tap
        received while the barrier was queued. No text is buffered here.
        """
        if not self._accepting_inputs or not self.matches_input_focus(target_id, focus_gen):
            return False
        if self._current_binding is None and self._focus_failed:
            return False
        binding = self._new_binding(owner, target_id, focus_gen)
        predecessor = self._current_binding.id if self._current_binding is not None else None
        channel = self._channel
        assert channel is not None
        self._action_queue.put_nowait(QueuedInput(
            self._channel_gen, channel, binding, "bind", request_id=request_id,
            predecessor_id=predecessor,
        ))
        self._ensure_action_worker()
        return True

    def dispatch_tap(
        self, x: float, y: float, target_id: str, focus_gen: int,
        *, owner: Any = None, request_id: Any = None, verify_focus: bool = False,
    ) -> bool:
        """The last accepted focus tap wins across all viewers of this handoff."""
        if not self._accepting_inputs or not self.matches_input_focus(target_id, focus_gen):
            return False
        binding = self._new_binding(
            owner, target_id, focus_gen, (float(x), float(y)), bool(verify_focus),
        )
        self._retire_input_worker()
        self._activate_binding(binding)
        channel = self._channel
        assert channel is not None
        self._action_queue.put_nowait(QueuedInput(
            self._channel_gen, channel, binding, "tap", (float(x), float(y), bool(verify_focus)),
            request_id,
        ))
        self._ack_binding(binding, request_id)
        self._ensure_action_worker()
        return True

    def _action_context_is_current(self, action: QueuedInput) -> bool:
        return (
            action.channel_gen == self._channel_gen
            and self.matches_input_focus(action.binding.target_id, action.binding.focus_gen)
        )

    def _action_binding_is_current(self, action: QueuedInput) -> bool:
        return self._action_context_is_current(action) and self._current_binding is action.binding

    async def _input_member_is_current(self, action: QueuedInput) -> bool:
        """Check the live tab set before dispatch; share at most 300 ms of truth."""
        if not self._action_binding_is_current(action):
            return False
        if self._list_tabs is None:
            return True
        loop = asyncio.get_running_loop()
        key = (action.channel_gen, action.binding.target_id)
        cached = self._input_member_cache
        if cached is not None and cached[:2] == key and loop.time() - cached[2] < INPUT_MEMBERSHIP_CACHE_S:
            member = cached[3]
        else:
            tabs = None
            for _attempt in range(2):
                # A reply older than the budget can't authorise; on a loaded
                # machine one slow reply shouldn't drop a keystroke, so ask
                # once more before giving up.
                checked_at = loop.time()  # include query latency in the freshness budget
                try:
                    tabs = await asyncio.wait_for(self._fetch_tabs_locked(), timeout=EDITABLES_EVAL_TIMEOUT_S)
                except Exception:  # unknown is fail-closed for input, not a destructive empty set
                    tabs = None
                    break  # a failed query is not retried: it fails closed
                if loop.time() - checked_at < INPUT_MEMBERSHIP_CACHE_S:
                    break
            if not self._action_binding_is_current(action):
                return False
            if tabs is None or loop.time() - checked_at >= INPUT_MEMBERSHIP_CACHE_S:
                # A late reply is already stale when received; it cannot grant
                # even the first dispatch. A failed focus tap must also retire
                # its token before accepted queued text can borrow that focus.
                if action.kind == "tap" and self._current_binding is action.binding:
                    self._current_binding = None
                    self._focus_failed = True
                self._focus_moved(action)
                return False
            member = any(t["targetId"] == action.binding.target_id for t in tabs)
            self._input_member_cache = (*key, checked_at, member)
        if not member:
            # Synchronous revocation retires this worker and all queued input,
            # marking accepted text undelivered before any further CDP send.
            self._revoke_shown_locked()
            return False
        return True

    async def _run_tap(self, action: QueuedInput) -> None:
        self._schedule_tab_pokes()
        x, y = action.args[0], action.args[1]
        for phase in ("mouseMoved", "mousePressed", "mouseReleased"):
            if not await self._input_member_is_current(action):
                return
            params = {"type": phase, "x": x, "y": y}
            if phase != "mouseMoved":
                params.update({"button": "left", "clickCount": 1})
            # Failure propagates to the input worker: a focus-establishing
            # click is not successful merely because its queue item finished.
            await action.channel.send("Input.dispatchMouseEvent", params, timeout=10.0)
        self._tab_poll_wake.set()
        if len(action.args) > 2 and action.args[2] and self._action_binding_is_current(action):
            # Capture first, then judge: a focus change between the two (a
            # desktop Tab) makes the verdict compare the captured element's
            # field with the new focus and fail, instead of binding it.
            captured = await self._focus_watch(action, "capture")
            verdict = await self._tap_focus_verdict(action, x, y)
            if verdict != "match":
                raise _FocusNotConfirmed(verdict)
            if not captured:
                # Verified, but no baseline to watch from: can't keep it.
                raise _FocusNotConfirmed("unknown")
        elif self._action_binding_is_current(action):
            # A plain tap's binding types into whatever the click focused;
            # it follows the same focus watch from here on.
            await self._focus_watch(action, "capture")
        if self._current_binding is action.binding:
            self._focus_failed = False
        tap_future = self._binding_tap_futures.get(action.binding.id)
        if tap_future is not None and not tap_future.done():
            tap_future.set_result(self._current_binding is action.binding)

    async def _focus_watch(self, action: QueuedInput, op: str) -> bool:
        """Run one focus-watch op in the isolated world; any doubt is False."""
        ctx_id = await self._ensure_editables_context(
            action.channel_gen, self._editables_doc_gen, action.channel,
        )
        if ctx_id is None:
            return False
        try:
            for expression in (FOCUS_WATCH_JS, focus_watch_call(op, action.binding.id)):
                res = await action.channel.send("Runtime.evaluate", {
                    "expression": expression, "contextId": ctx_id, "returnByValue": True,
                }, timeout=EDITABLES_EVAL_TIMEOUT_S)
                value = (res.get("result") or {}).get("value") if isinstance(res, dict) else None
                if value is not True:
                    return False
            return True
        except Exception:  # noqa: BLE001 - treated as "not proven"
            return False

    async def _tap_focus_verdict(self, action: QueuedInput, x: float, y: float) -> str:
        """Did the click focus the editable under it? (see ``focus_verdict``)"""
        async def send(method: str, params: dict[str, Any]) -> Any:
            return await action.channel.send(method, params, timeout=EDITABLES_EVAL_TIMEOUT_S)
        return await focus_verdict(send, x, y)

    async def focused_field_type(self, target_id: Any, focus_gen: Any) -> str | None:
        """Type of the focused editable (``input[type]``, textarea, ...).

        Never reads the field's value. ``None`` means "not proven", which the
        vault treats like a non-password field (ask before a plaintext fill).
        """
        if not self.matches_input_focus(target_id, focus_gen):
            return None
        ctx_id = await self._ensure_editables_context(
            self._channel_gen, self._editables_doc_gen, self._channel,
        )
        if ctx_id is None or self._channel is None:
            return None
        try:
            res = await self._channel.send("Runtime.evaluate", {
                "expression": FOCUSED_TYPE_JS, "contextId": ctx_id, "returnByValue": True,
            }, timeout=EDITABLES_EVAL_TIMEOUT_S)
        except Exception:  # noqa: BLE001 - not proven
            return None
        value = (res.get("result") or {}).get("value") if isinstance(res, dict) else None
        return value if isinstance(value, str) else None

    # ---- phone keyboard input (#155) --------------------------------------

    def enqueue_insert(
        self, text: str, *, target_id: str, focus_gen: int, binding_id: int, owner: Any,
    ) -> bool:
        if not isinstance(text, str) or not text:
            return False
        return self._enqueue_action("insert", (text,), owner, binding_id, target_id, focus_gen)

    async def insert_and_wait(
        self, text: str, *, target_id: str, focus_gen: int, binding_id: int, owner: Any,
    ) -> str:
        """Vault delivery receipt on the same FIFO and never-logged insert path."""
        completion = asyncio.get_running_loop().create_future()
        if not self._enqueue_action("vault_insert", (text,), owner, binding_id, target_id, focus_gen, completion):
            return "focus-moved"
        del text
        return await completion

    async def wait_vault_binding(
        self, owner: Any, binding_id: Any, target_id: Any, focus_gen: Any,
        timeout: float = 10.0,
    ) -> bool:
        """True only when this binding's focus barrier finished successfully.

        A vault fill must not create an approval card while its tap is still
        queued/running, or after that tap failed to focus the field.
        """
        if not self.matches_binding(owner, binding_id, target_id, focus_gen):
            return False
        binding = self._current_binding
        if binding is None or binding.tap_xy is None or not binding.tap_editable:
            return False
        future = self._binding_tap_futures.get(binding_id)
        if future is None:
            return False
        if not future.done():
            try:
                await asyncio.wait_for(asyncio.shield(future), timeout)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                return False
        return (
            future.result() and future.done()
            and self.matches_binding(owner, binding_id, target_id, focus_gen)
        )

    async def _run_vault_insert(self, action: QueuedInput) -> None:
        """Final focus proof, then insert — both immediately before the send.

        A page script can move focus while exec waits for Telegram approval;
        landing the value in whatever field happens to be focused would put a
        credential in the wrong place.
        """
        binding = action.binding
        if binding.tap_xy is None:
            raise _FocusMoved
        if not self._still_pending():
            raise _HandoffEnded
        # #155's check-and-mark first, then the tapped-field verdict, then
        # membership as the last await (#156), then the guarded send.
        if not await self._focus_watch(action, "check"):
            raise _FocusMoved
        if await self._tap_focus_verdict(action, binding.tap_xy[0], binding.tap_xy[1]) != "match":
            raise _FocusMoved
        if not self._still_pending():
            raise _HandoffEnded
        if not await self._input_member_is_current(action):
            raise _FocusMoved
        await action.channel.send(
            "Input.insertText", {"text": action.args[0]}, timeout=10.0,
            guard=lambda: self._send_allowed(action),
        )

    def _send_allowed(self, action: QueuedInput) -> bool:
        """Transport-level guard: the handoff is pending and this binding lives.

        Runs synchronously as the channel's last step before its socket write.
        """
        return self._still_pending() and self._current_binding is action.binding

    def _still_pending(self) -> bool:
        return not self._stopped and (self._is_pending is None or self._is_pending())

    def freeze_inputs(self) -> None:
        """Called on handoff end before any teardown await."""
        self._accepting_inputs = False

    def drop_queued_vault_actions(self) -> None:
        """Remove not-yet-sent vault inserts, preserving the rest of the FIFO."""
        kept: list[QueuedInput] = []
        while True:
            try:
                action = self._action_queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if action.kind == "vault_insert":
                if action.completion is not None and not action.completion.done():
                    action.completion.set_result("error")
                self._action_queue.task_done()
            else:
                kept.append(action)
        for action in kept:
            # Balance the get_nowait above; put_nowait re-registers the item.
            self._action_queue.task_done()
            self._action_queue.put_nowait(action)

    def enqueue_key(
        self, key: str, shift: bool = False, *, target_id: str, focus_gen: int,
        binding_id: int, owner: Any,
    ) -> bool:
        if key not in KEY_WHITELIST:
            raise ValueError("key not in the takeover whitelist")
        return self._enqueue_action("key", (key, bool(shift)), owner, binding_id, target_id, focus_gen)

    def _enqueue_action(
        self, kind: str, args: tuple[Any, ...], owner: Any, binding_id: int,
        target_id: str, focus_gen: int, completion: asyncio.Future[str] | None = None,
    ) -> bool:
        if not self._accepting_inputs or not self.matches_binding(owner, binding_id, target_id, focus_gen):
            return False
        channel = self._channel
        binding = self._current_binding
        assert channel is not None and binding is not None
        self._accepted_input_seq += 1
        self._action_queue.put_nowait(QueuedInput(
            self._channel_gen, channel, binding, kind, args, sequence=self._accepted_input_seq,
            completion=completion,
        ))
        self._ensure_action_worker()
        return True

    def _ensure_action_worker(self) -> None:
        if self._stopped:
            return
        if self._action_worker is not None and not self._action_worker.done():
            return
        task = asyncio.create_task(self._action_worker_loop())
        self._action_worker = task

        def done(finished: asyncio.Task[None]) -> None:
            if not finished.cancelled():
                error = finished.exception()
                if error is not None:
                    logger.debug("live_view(%s): input worker ended (%s)",
                                 self.handoff_id, type(error).__name__)
            if self._action_worker is finished:
                self._action_worker = None
                if not self._stopped and not self._action_queue.empty():
                    self._ensure_action_worker()

        task.add_done_callback(done)

    def _retire_input_worker(self) -> None:
        """Retire a focus without letting its CDP wait hold the next focus."""
        active = self._active_input_action
        if active is not None and not self._stopped:
            self._focus_moved(active)
        self._current_binding = None
        task = self._action_worker
        if task is not None and not task.done():
            task.cancel()
        while not self._action_queue.empty():
            try:
                action = self._action_queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if not self._stopped:
                self._focus_moved(action)
            self._action_queue.task_done()

    async def _action_worker_loop(self) -> None:
        try:
            while not self._stopped:
                action = await self._action_queue.get()
                delivered = False
                try:
                    if self._stopped:
                        continue
                    if not self._action_context_is_current(action):
                        self._focus_moved(action)
                        continue
                    if action.kind == "bind":
                        current_id = self._current_binding.id if self._current_binding else None
                        if (self._binding_counter != action.binding.id
                                or current_id != action.predecessor_id
                                or (current_id is None and self._focus_failed)):
                            self._focus_moved(action)
                            continue
                        self._activate_binding(action.binding)
                        # The Keyboard fallback types into whatever is focused
                        # now; from here on it follows the same focus watch.
                        self._active_input_action = action
                        captured = await self._focus_watch(action, "capture")
                        if self._current_binding is not action.binding or not captured:
                            # Superseded by another tap meanwhile (retire already
                            # told the owner), or no baseline: answer either way.
                            if self._current_binding is action.binding:
                                self._current_binding = None
                                self._focus_moved(action)
                            continue
                        tap_future = self._binding_tap_futures.get(action.binding.id)
                        if tap_future is not None and not tap_future.done():
                            tap_future.set_result(True)
                        self._ack_binding(action.binding, action.request_id)
                        continue
                    if not self._action_binding_is_current(action):
                        self._focus_moved(action)
                        continue
                    self._active_input_action = action
                    if action.kind == "key" and not await self._focus_watch(action, "check"):
                        # Focus left the field this binding was verified for
                        # (and not as a result of our own input): revoke.
                        if self._current_binding is action.binding:
                            self._current_binding = None
                        self._focus_moved(action)
                        continue
                    if action.kind in ("insert", "vault_insert") and not self._still_pending():
                        raise _HandoffEnded
                    if action.kind == "tap":
                        await self._run_tap(action)
                    elif action.kind == "insert":
                        # Order: the focus watch's check-and-mark, then
                        # membership as the *last* await (its sample is ≤300 ms
                        # old when it returns), then the guarded send.
                        if not await self._focus_watch(action, "check"):
                            if self._current_binding is action.binding:
                                self._current_binding = None
                            self._focus_moved(action)
                            continue
                        if not self._still_pending():
                            raise _HandoffEnded
                        if await self._input_member_is_current(action):
                            await action.channel.send(
                                "Input.insertText", {"text": action.args[0]}, timeout=10.0,
                                guard=lambda: self._send_allowed(action),
                            )
                    elif action.kind == "vault_insert":
                        await self._run_vault_insert(action)
                    else:
                        await self._dispatch_key(action)
                    delivered = True
                except asyncio.CancelledError:
                    raise
                except _HandoffEnded:
                    # The handoff ended between acceptance and the final send:
                    # nothing may land after that transition.
                    logger.debug("live_view(%s): input %s dropped at handoff end",
                                 self.handoff_id, action.kind)
                except _FocusMoved:
                    if self._current_binding is action.binding:
                        self._current_binding = None
                    self._focus_moved(action)
                    logger.debug("live_view(%s): input %s lost remote focus",
                                 self.handoff_id, action.kind)
                except Exception as error:  # noqa: BLE001 - input errors never log payloads
                    if action.kind == "tap":
                        if self._current_binding is action.binding:
                            self._current_binding = None
                            # A click that failed outright must not be revived
                            # by Keyboard. A click that happened but whose focus
                            # couldn't be confirmed leaves Keyboard available:
                            # it's the explicit "type into whatever the page
                            # focused" fallback (E3), and the page says so.
                            self._focus_failed = not (
                                isinstance(error, _FocusNotConfirmed) and error.verdict == "unknown")
                        self._focus_moved(action)
                        if isinstance(error, _FocusNotConfirmed) and error.verdict == "unknown":
                            self._notify_input(action.binding.owner, {
                                "type": "error", "code": "focus_unconfirmed",
                                "bindingId": action.binding.id, "requestId": action.request_id,
                                "message": "Couldn't confirm that field has focus. Tap it again,"
                                           " or use Keyboard to type into whatever the page has focused.",
                            })
                    elif action.kind in ("insert", "key", "vault_insert"):
                        self._mark_undelivered()
                        # Revoke: after a failed Tab/Enter/insert, remote focus
                        # (or the text) is no longer what the user saw; queued
                        # text for this binding must not go on to some field.
                        if self._current_binding is action.binding:
                            self._current_binding = None
                        self._notify_input(action.binding.owner, {
                            "type": "error", "code": "input_failed",
                            "message": "Some typed text didn't reach the page; check the field",
                            "bindingId": action.binding.id,
                        })
                    logger.debug("live_view(%s): input %s ended (%s)",
                                 self.handoff_id, action.kind, type(error).__name__)
                finally:
                    if action.completion is not None and not action.completion.done():
                        action.completion.set_result("filled" if delivered else "error")
                    # Don't keep the last insert's plaintext in the worker local
                    # while it idles waiting for the next queue item.
                    object.__setattr__(action, "args", ())
                    self._active_input_action = None
                    self._action_queue.task_done()
        except asyncio.CancelledError:
            raise

    async def _dispatch_key(self, action: QueuedInput) -> None:
        key, shift = action.args
        ch = action.channel
        code, vk = KEY_WHITELIST[key]
        base: dict[str, Any] = {
            "key": key,
            "code": code,
            "windowsVirtualKeyCode": vk,
            "nativeVirtualKeyCode": vk,
            "modifiers": KEY_MODIFIER_SHIFT if shift else 0,
        }
        async def emit(event_type: str, **extra: Any) -> bool:
            if not await self._input_member_is_current(action):
                return False
            await ch.send(
                "Input.dispatchKeyEvent", {"type": event_type, **base, **extra}, timeout=10.0,
            )
            return True

        if not await emit("rawKeyDown"):
            return
        # Recheck the binding between every phase: keydown may navigate, and
        # its char/keyup must never be transferred to the replacement document.
        if key == "Enter" and not await emit("char", text="\r", unmodifiedText="\r"):
            return
        await emit("keyUp")

    async def refresh_editables(self) -> None:
        """Collect and broadcast the shown tab's visible editable rects."""
        if self._stopped or not self._viewers:
            return
        ch = self._channel
        gen = self._channel_gen
        doc_gen = self._editables_doc_gen
        focus_gen = self._focus_gen
        target_id = self._target_id
        if ch is None or not target_id:
            return
        ctx_id = await self._ensure_editables_context(gen, doc_gen, ch)
        if ctx_id is None:
            return
        try:
            res = await ch.send(
                "Runtime.evaluate",
                {
                    "expression": EDITABLES_JS,
                    "contextId": ctx_id,
                    "returnByValue": True,
                },
                timeout=EDITABLES_EVAL_TIMEOUT_S,
            )
        except Exception:
            # A navigation destroyed the isolated world; recreate on next tick.
            if self._editables_ctx is not None and self._editables_ctx[:2] == (gen, doc_gen):
                self._editables_ctx = None
            raise
        result = res.get("result") if isinstance(res, dict) else None
        raw = result.get("value") if isinstance(result, dict) else None
        if not isinstance(raw, list):
            return
        rects = [
            cleaned for item in raw
            if isinstance(item, dict)
            for cleaned in (self._sanitize_editable(item),)
            if cleaned is not None
        ]
        if self._stopped or gen != self._channel_gen or doc_gen != self._editables_doc_gen:
            return
        payload = json.dumps({
            "type": "editables",
            "targetId": target_id,
            "focusGen": focus_gen,
            "rects": rects,
        })
        if payload != self._last_editables_json:
            self._last_editables_json = payload
            self._broadcast_control(payload)

    async def refresh_visibility(self) -> None:
        """A hidden shown document is a known gap; ordinary silence is not."""
        ch = self._channel
        gen, doc_gen = self._channel_gen, self._editables_doc_gen
        if self._stopped or not self._viewers or ch is None:
            return
        try:
            ctx_id = await self._ensure_editables_context(gen, doc_gen, ch)
            if ctx_id is None:
                return
            res = await ch.send(
                "Runtime.evaluate",
                {"expression": "document.visibilityState", "contextId": ctx_id,
                 "returnByValue": True},
                timeout=EDITABLES_EVAL_TIMEOUT_S,
            )
            result = res.get("result") if isinstance(res, dict) else None
            visibility = result.get("value") if isinstance(result, dict) else None
            if visibility == "hidden" and self._list_tabs is not None:
                # A tab may have left its group during evaluation. Never bring
                # someone else's tab forward from an old membership snapshot.
                members = await asyncio.wait_for(
                    self._fetch_tabs_locked(), timeout=EDITABLES_EVAL_TIMEOUT_S,
                )
                if not any(t["targetId"] == ch.target_id for t in members):
                    return
        except Exception:  # a failed/timed-out probe means unknown
            return
        if (self._stopped or not self._viewers or ch is not self._channel
                or gen != self._channel_gen or doc_gen != self._editables_doc_gen):
            return
        if visibility == "visible":
            self._visibility_hidden = False
        elif visibility == "hidden" and not self._visibility_hidden:
            self._visibility_hidden = True
            self._announce_stream_gap(reason="hidden")
            with contextlib.suppress(Exception):
                await ch.send("Page.bringToFront", {}, timeout=EDITABLES_EVAL_TIMEOUT_S)

    @staticmethod
    def _sanitize_editable(item: dict[str, Any]) -> dict[str, Any] | None:
        try:
            x = float(item.get("x"))
            y = float(item.get("y"))
            w = float(item.get("w"))
            h = float(item.get("h"))
        except (TypeError, ValueError):
            return None
        if not all(math.isfinite(v) for v in (x, y, w, h)):
            return None
        if w <= 0 or h <= 0:
            return None

        def _attr(name: str) -> str:
            value = item.get(name)
            return value if isinstance(value, str) else ""

        return {
            "x": x,
            "y": y,
            "w": w,
            "h": h,
            "type": _attr("type") or "text",
            "autocomplete": _attr("autocomplete"),
            "inputmode": _attr("inputmode"),
            "enterkeyhint": _attr("enterkeyhint"),
            "disabled": bool(item.get("disabled")),
            "readonly": bool(item.get("readonly")),
        }

    async def _ensure_editables_context(
        self, gen: int, doc_gen: int, ch: PageChannel,
    ) -> int | None:
        cached = self._editables_ctx
        if cached is not None and cached[:2] == (gen, doc_gen):
            return cached[2]
        try:
            tree = await ch.send(
                "Page.getFrameTree", {}, timeout=EDITABLES_EVAL_TIMEOUT_S,
            )
        except Exception:  # noqa: BLE001 - retried by the next refresh
            return None
        frame_tree = tree.get("frameTree") if isinstance(tree, dict) else None
        frame = frame_tree.get("frame") if isinstance(frame_tree, dict) else None
        frame_id = frame.get("id") if isinstance(frame, dict) else None
        if not isinstance(frame_id, str) or not frame_id:
            return None
        if self._stopped or gen != self._channel_gen or doc_gen != self._editables_doc_gen:
            return None
        if self._main_frame_id is None:
            self._main_frame_id = frame_id
        try:
            created = await ch.send(
                "Page.createIsolatedWorld",
                {
                    "frameId": frame_id,
                    "worldName": EDITABLES_WORLD_NAME,
                    "grantUniveralAccess": False,
                },
                timeout=EDITABLES_EVAL_TIMEOUT_S,
            )
        except Exception:  # noqa: BLE001 - retried by the next refresh
            return None
        ctx_id = created.get("executionContextId") if isinstance(created, dict) else None
        if not isinstance(ctx_id, int):
            return None
        if self._stopped or gen != self._channel_gen or doc_gen != self._editables_doc_gen:
            return None
        self._editables_ctx = (gen, doc_gen, ctx_id)
        return ctx_id

    def _ensure_editables_loop(self) -> None:
        if self._stopped:
            return
        if self._editables_task is None or self._editables_task.done():
            self._editables_task = asyncio.create_task(self._editables_loop())

    async def _editables_loop(self) -> None:
        # Scroll metadata may arrive every compositor frame. Coalesce wakes so
        # full DOM/style rescans run at most once per 250 ms, not at frame rate.
        next_scan = 0.0
        next_visibility = 0.0
        loop = asyncio.get_running_loop()
        try:
            while not self._stopped:
                if not self._viewers:
                    return
                delay = next_scan - loop.time()
                if delay > 0:
                    await asyncio.sleep(delay)
                self._editables_wake.clear()
                next_scan = loop.time() + EDITABLES_MIN_RESCAN_S
                try:
                    await self.refresh_editables()
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa: BLE001 - the loop must survive
                    logger.debug(
                        "live_view(%s): editables refresh ended (%s)",
                        self.handoff_id,
                        type(e).__name__,
                    )
                if loop.time() >= next_visibility:
                    next_visibility = loop.time() + VISIBILITY_POLL_INTERVAL_S
                    await self.refresh_visibility()
                if self._editables_wake.is_set():
                    continue
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(
                        self._editables_wake.wait(),
                        timeout=EDITABLES_POLL_INTERVAL_S,
                    )
        except asyncio.CancelledError:
            raise

    def dispatch_navigate(self, url: str) -> None:
        """Navigate the currently shown tab to a pre-validated ``http(s)`` URL."""
        if self._stopped or self._channel is None:
            raise RuntimeError("no active tab to navigate")
        ch = self._channel
        gen = self._channel_gen
        self._spawn_bg(self._run_navigate(gen, ch, url))

    async def _run_navigate(self, gen: int, ch: PageChannel, url: str) -> None:
        if self._stopped or gen != self._channel_gen:
            return
        try:
            await ch.send("Page.navigate", {"url": url}, timeout=15.0)
        except Exception as e:  # noqa: BLE001
            logger.debug(
                "live_view(%s): navigate ended (%s)",
                self.handoff_id,
                type(e).__name__,
            )
        self._schedule_tab_pokes()

    async def answer_dialog(
        self,
        *,
        target_id: str,
        dialog_id: str,
        accept: bool,
        prompt_text: str | None = None,
    ) -> None:
        """Answer the dialog ``dialog_id`` that the user saw on ``target_id``.

        Binds the answer to that exact dialog/target (F4) and sends it through
        the channel that owns it, so a dialog stays answerable after the user
        switched tabs (F3). Never waits on ``self._lock`` (an answer must not
        queue behind a click blocked inside the dialog).
        """
        record = self._open_dialogs.get(target_id)
        if record is None or record.get("dialogId") != dialog_id:
            raise ValueError("dialog is no longer open")
        if self._stopped:
            raise RuntimeError("live view is stopped")
        ch = self._channels.get(target_id)
        if ch is None:
            raise ValueError("dialog is no longer open")
        if self._list_tabs is not None:
            tabs = await self._fetch_tabs_locked()
            if not any(tab["targetId"] == target_id for tab in tabs):
                self._known_tab_ids.discard(target_id)
                self._tabs = [tab for tab in self._tabs if tab["targetId"] != target_id]
                self._broadcast_dialog_closed(target_id)
                self._spawn_bg(self._retire_removed_target(target_id, ch))
                raise ValueError("dialog target is no longer in this session")
        # It may have closed/reopened while membership was being queried.
        if self._open_dialogs.get(target_id) is not record or self._channels.get(target_id) is not ch:
            raise ValueError("dialog is no longer open")
        params: dict[str, Any] = {"accept": bool(accept)}
        if prompt_text is not None:
            params["promptText"] = prompt_text
        logger.debug("live_view(%s): dialog-answer", self.handoff_id)
        await ch.send("Page.handleJavaScriptDialog", params, timeout=10.0)
        # A close event may already have removed this record, or the page may
        # immediately have opened the next dialog. Never clear the newer one.
        if self._open_dialogs.get(target_id) is record:
            self._broadcast_dialog_closed(target_id)

    async def _retire_removed_target(self, target_id: str, channel: PageChannel) -> None:
        async with self._lock:
            if self._channels.get(target_id) is channel:
                await self._close_target_locked(target_id)

    def _schedule_tab_pokes(self) -> None:
        if self._list_tabs is None or self._stopped:
            return

        async def _poke() -> None:
            for delay in (0.15, 0.5):
                await asyncio.sleep(delay)
                if self._stopped:
                    return
                self._tab_poll_wake.set()

        self._spawn_bg(_poke())

    async def stop(self) -> None:
        # Mark stopped and cancel the poll *before* waiting for the lock: a
        # poll may hold it through slow attach attempts (each bounded by its
        # own CDP timeout), and ending the handoff must not queue behind them.
        self._stopped = True
        poll = self._tab_poll_task
        if poll is not None and not poll.done():
            poll.cancel()
        async with self._lock:
            await self._stop_locked()

    async def _start_initial_locked(self) -> None:
        tab = await self._resolve_front_tab(self.session_id)
        target_id = str(tab.get("targetId") or "")
        if not target_id:
            raise RuntimeError(
                f"cannot start live view for session {self.session_id}: no active target"
            )
        await self._attach_target_locked(
            target_id,
            url=str(tab.get("url") or ""),
            title=str(tab.get("title") or ""),
        )
        if self._list_tabs is not None:
            try:
                raw_tabs = await self._fetch_tabs_locked()
            except Exception as e:  # noqa: BLE001 - best-effort initial tab list
                logger.debug(
                    "live_view(%s): initial list_tabs failed (%s)",
                    self.handoff_id,
                    type(e).__name__,
                )
                raw_tabs = [{
                    "targetId": target_id,
                    "url": self._tab_url,
                    "title": self._tab_title,
                    "openerId": "",
                }]
            if not any(t["targetId"] == target_id for t in raw_tabs):
                # The query says the front tab already left: withdraw it
                # rather than re-adding it to the member list.
                if self._channel is not None and self._target_id == target_id:
                    self._revoke_shown_locked()
            self._tabs = [
                {
                    "targetId": t["targetId"],
                    "url": t["url"],
                    "title": t["title"],
                    "openerId": t.get("openerId", ""),
                }
                for t in raw_tabs
            ]
            self._known_tab_ids = {t["targetId"] for t in raw_tabs}
            self._followed_ids = set(self._known_tab_ids)
            await self._sync_bg_channels_locked()
            self._broadcast_tabs_if_changed(force=True)
            if self._tab_poll_task is None or self._tab_poll_task.done():
                self._tab_poll_task = asyncio.create_task(self._tab_poll_loop())

    async def _fetch_tabs_locked(self) -> list[dict[str, str]]:
        assert self._list_tabs is not None
        raw = await self._list_tabs(self.session_id)
        out: list[dict[str, str]] = []
        seen: set[str] = set()
        for item in raw:
            if not isinstance(item, dict):
                continue
            tid = item.get("targetId")
            if not isinstance(tid, str) or not tid or tid in seen:
                continue
            seen.add(tid)
            out.append({
                "targetId": tid,
                "url": str(item.get("url") or ""),
                "title": str(item.get("title") or ""),
                "openerId": str(item.get("openerId") or ""),
            })
        return out

    def _pick_fallback_tab(
        self,
        raw_tabs: list[dict[str, str]],
        *,
        dead_target_id: str,
        dead_opener_id: str = "",
    ) -> dict[str, str] | None:
        """Choose replacement tab when ``dead_target_id`` closes:
        prefer its opener, else the previously shown tab, else first live tab."""
        if not raw_tabs:
            return None
        if dead_opener_id:
            match = next((t for t in raw_tabs if t["targetId"] == dead_opener_id), None)
            if match is not None:
                return match
        if self._previous_target_id and self._previous_target_id != dead_target_id:
            match = next(
                (t for t in raw_tabs if t["targetId"] == self._previous_target_id), None
            )
            if match is not None:
                return match
        return raw_tabs[0]

    async def _handle_shown_target_gone(self, gen: int) -> None:
        """Handle destruction/detachment of the currently shown target so the
        live view never stays active on a dead channel."""
        async with self._lock:
            if self._stopped or gen != self._channel_gen:
                return
            dead_tid = self._target_id
            dead_entry = next((t for t in self._tabs if t["targetId"] == dead_tid), None)
            dead_opener = dead_entry.get("openerId", "") if dead_entry else ""
            # The dialog died with its tab; forget it BEFORE closing so the
            # dead channel is never demoted into a watcher.
            if dead_tid in self._open_dialogs:
                self._broadcast_dialog_closed(dead_tid)
            await self._close_channel_locked()
            if self._list_tabs is not None:
                try:
                    raw_tabs = await self._fetch_tabs_locked()
                except Exception as e:  # noqa: BLE001
                    logger.debug(
                        "live_view(%s): list_tabs after target gone failed (%s)",
                        self.handoff_id,
                        type(e).__name__,
                    )
                    # Unknown is not "empty": keep other watchers (and their
                    # dialogs) for the next poll, but the dead tab's picture
                    # and metadata must go now (hand-back must not report it).
                    self._target_id = ""
                    self._tab_url = ""
                    self._tab_title = ""
                    self._tab_poll_wake.set()
                    self._broadcast_control(json.dumps({
                        "type": "tab",
                        "targetId": "",
                        "url": "",
                        "title": "",
                        "gone": True,
                    }))
                    return
                raw_tabs = [t for t in raw_tabs if t["targetId"] != dead_tid]
                self._tabs = list(raw_tabs)
                self._known_tab_ids = {t["targetId"] for t in raw_tabs}
                fallback = self._pick_fallback_tab(
                    raw_tabs, dead_target_id=dead_tid, dead_opener_id=dead_opener,
                )
                if fallback is not None:
                    logger.debug(
                        "live_view(%s): shown target gone, switching to target=%s",
                        self.handoff_id,
                        fallback["targetId"],
                    )
                    await self._attach_target_locked(
                        fallback["targetId"],
                        url=fallback["url"],
                        title=fallback["title"],
                    )
                    await self._sync_bg_channels_locked()
                    self._broadcast_tabs_if_changed(force=True)
                    return
                await self._sync_bg_channels_locked()
                self._target_id = ""
                self._tab_url = ""
                self._tab_title = ""
                self._broadcast_tabs_if_changed(force=True)
            else:
                self._target_id = ""
                self._tab_url = ""
                self._tab_title = ""
            # No live tab left: notify viewers so the no-frames hint appears.
            self._broadcast_control(json.dumps({
                "type": "tab",
                "targetId": "",
                "url": "",
                "title": "",
                "gone": True,
            }))

    async def _refresh_tabs_locked(self) -> None:
        try:
            raw_tabs = await self._fetch_tabs_locked()
        except Exception as e:  # noqa: BLE001 - transient poll error
            logger.debug(
                "live_view(%s): tab poll failed (%s)",
                self.handoff_id,
                type(e).__name__,
            )
            return

        prev_entry = next(
            (t for t in self._tabs if t["targetId"] == self._target_id), None
        )
        dead_opener = prev_entry.get("openerId", "") if prev_entry else ""
        new_tabs = [t for t in raw_tabs if t["targetId"] not in self._followed_ids]
        self._tabs = [
            {
                "targetId": t["targetId"],
                "url": t["url"],
                "title": t["title"],
                "openerId": t.get("openerId", ""),
            }
            for t in raw_tabs
        ]
        self._known_tab_ids = {t["targetId"] for t in raw_tabs}
        self._followed_ids = set(self._known_tab_ids)

        switched = False
        if new_tabs:
            # Prefer a new tab opened by the currently shown tab, else latest new tab.
            chosen = next(
                (t for t in reversed(new_tabs) if t.get("openerId") == self._target_id),
                new_tabs[-1],
            )
            logger.debug(
                "live_view(%s): auto-following new tab target=%s",
                self.handoff_id,
                chosen["targetId"],
            )
            switched = await self._attach_or_log_locked(chosen)
        elif self._target_id and not any(t["targetId"] == self._target_id for t in raw_tabs):
            fallback = self._pick_fallback_tab(
                raw_tabs, dead_target_id=self._target_id, dead_opener_id=dead_opener,
            )
            if fallback is not None:
                logger.debug(
                    "live_view(%s): shown tab closed, switching to target=%s",
                    self.handoff_id,
                    fallback["targetId"],
                )
                switched = await self._attach_or_log_locked(fallback)
            else:
                if self._target_id in self._open_dialogs:
                    self._broadcast_dialog_closed(self._target_id)
                await self._close_channel_locked()
                self._target_id = ""
                self._tab_url = ""
                self._tab_title = ""
                self._broadcast_control(json.dumps({
                    "type": "tab",
                    "targetId": "",
                    "url": "",
                    "title": "",
                    "gone": True,
                }))
                switched = True

        if not switched:
            shown = next((t for t in raw_tabs if t["targetId"] == self._target_id), None)
            if shown is not None:
                tab_changed = False
                if shown["url"] and shown["url"] != self._tab_url:
                    self._tab_url = shown["url"]
                    tab_changed = True
                if shown["title"] and shown["title"] != self._tab_title:
                    self._tab_title = shown["title"]
                    tab_changed = True
                if tab_changed:
                    self._broadcast_tab()

        await self._sync_bg_channels_locked()
        self._broadcast_tabs_if_changed()

        # Self-heal after a failed or abandoned attach: never leave viewers
        # with no channel while a member tab is live. Membership is queried
        # afresh right here (the sync above awaited), and every member is
        # tried in turn so one unattachable tab can't block a healthy one.
        if self._channel is None and not self._stopped:
            await self._heal_shown_channel_locked()
        # Self-heal a stream whose start failed during a switch.
        await self._restart_screencast_best_effort_locked()

    async def _attach_or_log_locked(self, tab: dict[str, str]) -> bool:
        """Attach ``tab`` as the shown tab; a failure only logs (poll heals)."""
        try:
            return await self._attach_target_locked(
                tab["targetId"], url=tab["url"], title=tab["title"],
            )
        except Exception as e:  # noqa: BLE001 - healed by the next poll
            logger.debug(
                "live_view(%s): attach failed (%s)", self.handoff_id, type(e).__name__,
            )
            return False

    async def _heal_shown_channel_locked(self) -> None:
        try:
            raw_tabs = await self._fetch_tabs_locked()
        except Exception as e:  # noqa: BLE001 - retried by the next poll
            logger.debug(
                "live_view(%s): heal list_tabs failed (%s)",
                self.handoff_id, type(e).__name__,
            )
            return
        self._tabs = list(raw_tabs)
        # Fresh membership (dialogs of a tab first seen here are accepted),
        # but leave `_followed_ids` alone so the next poll still auto-follows
        # a tab first seen here (e.g. a popup opened meanwhile).
        self._known_tab_ids = {t["targetId"] for t in raw_tabs}
        self._followed_ids &= self._known_tab_ids
        candidates = sorted(raw_tabs, key=lambda t: t["targetId"] != self._target_id)
        for tab in candidates:
            if self._stopped or self._channel is not None:
                break
            if await self._attach_or_log_locked(tab):
                await self._sync_bg_channels_locked()
                self._broadcast_tabs_if_changed(force=True)
                return

    async def _tab_poll_loop(self) -> None:
        try:
            while not self._stopped:
                self._tab_poll_wake.clear()
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(
                        self._tab_poll_wake.wait(),
                        timeout=self._tab_poll_interval_s,
                    )
                if self._stopped:
                    return
                try:
                    await self.refresh_tabs()
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa: BLE001 - the poll must survive
                    logger.debug(
                        "live_view(%s): poll iteration failed (%s)",
                        self.handoff_id,
                        type(e).__name__,
                    )
        except asyncio.CancelledError:
            raise

    async def _ensure_channel_locked(self, target_id: str) -> PageChannel:
        existing = self._channels.get(target_id)
        if existing is not None:
            return existing
        ch = await self._open_channel(self.session_id, target_id)
        # Publish cleanup ownership immediately after open, before any await
        # or subscription work. The subscription remains stable across roles.
        self._channels[target_id] = ch
        try:
            self._channel_subscriptions[target_id] = ch.subscribe(
                lambda event, _tid=target_id, _ch=ch: self._on_page_event(_tid, _ch, event)
            )
            await ch.send("Page.enable", {})
        except BaseException:
            await self._close_target_locked(target_id)
            raise
        return ch

    def _reset_editables_for_target(self) -> None:
        self._visibility_hidden = False
        self._editables_doc_gen += 1
        self._editables_ctx = None
        self._last_editables_json = None
        self._last_frame_meta_key = None

    async def _close_target_locked(self, target_id: str) -> None:
        ch = self._channels.get(target_id)
        if ch is None:
            return
        if target_id in self._open_dialogs:
            self._broadcast_dialog_closed(target_id)
        unsubscribe = self._channel_subscriptions.pop(target_id, None)
        if unsubscribe is not None:
            unsubscribe()
        if self._channel is ch:
            self._retire_input_worker()
            self._channel = None
            self._channel_gen += 1
            self._set_streaming(False)
            self._last_frame = None
            self._main_frame_id = None
            self._reset_editables_for_target()
        await self._disable_webauthn_fallback_locked(ch)
        # Retain cleanup ownership if this await is cancelled. Handoff end can
        # still find and close every channel, even an interrupted retirement.
        await ch.close()
        if self._channels.get(target_id) is ch:
            self._channels.pop(target_id, None)

    async def _sync_bg_channels_locked(self) -> None:
        """Keep Page-enabled channels exactly for the session's live tab set.

        A pending dialog never overrides ownership: leaving the session closes
        the watcher and drops the record, even if the dialog remains open.
        """
        if self._list_tabs is None or self._stopped:
            return
        wanted = {tab["targetId"] for tab in self._tabs}
        for target_id in list(self._channels):
            if target_id not in wanted:
                await self._close_target_locked(target_id)
        for target_id in sorted(wanted):
            try:
                await self._ensure_channel_locked(target_id)
            except Exception as exc:  # noqa: BLE001 - a later poll can retry
                logger.debug(
                    "live_view(%s): watcher unavailable (%s)",
                    self.handoff_id, type(exc).__name__,
                )

    async def _close_bg_channels_locked(self) -> None:
        # Despite the historical name this is the complete cleanup registry,
        # including the shown tab and channels in an interrupted role switch.
        for target_id in list(self._channels):
            with contextlib.suppress(Exception):
                await self._close_target_locked(target_id)

    def _on_page_event(
        self, target_id: str, ch: PageChannel, event: dict[str, Any],
    ) -> None:
        """Stable per-target listener: role changes never create an event gap."""
        if self._stopped or self._channels.get(target_id) is not ch:
            return
        method = event.get("method")
        params = event.get("params") or {}
        if method == "Page.javascriptDialogOpening" and isinstance(params, dict):
            if self._started and self._list_tabs is not None and target_id not in self._known_tab_ids:
                return
            # Store identity synchronously before any membership query. A
            # subsequent Closed event can invalidate this exact dialog while
            # that query is in flight.
            record = self._dialog_payload(target_id, params)
            self._open_dialogs[target_id] = record
            if target_id == self._target_id:
                self._broadcast_dialog(record)
            else:
                self._spawn_bg(self._handle_bg_dialog_opening(target_id, record["dialogId"]))
            return
        if method == "Page.javascriptDialogClosed":
            self._broadcast_dialog_closed(target_id)
            return
        if target_id == self._target_id and ch is self._channel:
            self._on_channel_event(self._channel_gen, ch, event)
        elif method in ("Target.targetDestroyed", "Target.detachedFromTarget"):
            self._tab_poll_wake.set()

    async def _handle_bg_dialog_opening(self, target_id: str, dialog_id: str) -> None:
        async with self._lock:
            record = self._open_dialogs.get(target_id)
            if self._stopped or record is None or record["dialogId"] != dialog_id:
                return
            if self._list_tabs is not None:
                try:
                    raw_tabs = await self._fetch_tabs_locked()
                except Exception:  # noqa: BLE001 - uncertainty never grants access
                    return
                # Closed/replaced while the membership query awaited? Do not
                # switch to it, and never re-create a record from a stale event.
                if self._open_dialogs.get(target_id) is not record:
                    return
                self._tabs = raw_tabs
                self._known_tab_ids = {tab["targetId"] for tab in raw_tabs}
                if target_id not in self._known_tab_ids:
                    await self._close_target_locked(target_id)
                    return
            if self._open_dialogs.get(target_id) is not record:
                return
            if self._target_id != target_id:
                tab = next((t for t in self._tabs if t["targetId"] == target_id), {})
                switched = await self._attach_target_locked(
                    target_id, url=tab.get("url", ""), title=tab.get("title", ""),
                    # The dialog may close while the old stream is stopping.
                    still_wanted=lambda: self._open_dialogs.get(target_id) is record,
                )
                if switched:
                    await self._sync_bg_channels_locked()
                    self._broadcast_tabs_if_changed(force=True)
            # No broadcast here: `_attach_target_locked` already announced the
            # record when the switch committed (and a manual switch made while
            # this handler waited for the lock did the same). A second
            # announcement would reset the prompt text the user is typing.

    async def _close_channel_locked(self) -> None:
        if self._channel is not None:
            await self._close_target_locked(self._target_id)

    async def _attach_target_locked(
        self, target_id: str, *, url: str = "", title: str = "",
        still_wanted: Callable[[], bool] | None = None,
    ) -> bool:
        """Make ``target_id`` the shown tab. Returns False if it was abandoned.

        ``still_wanted`` is re-checked after every await, right before the
        switch commits: an auto-switch for a dialog must not land on a tab
        whose dialog closed meanwhile.
        """
        if self._stopped:
            return False
        previous_shown = self._target_id
        previous_channel = self._channel
        switching = previous_shown != target_id or previous_channel is None
        committed = False
        try:
            if switching:
                # The old tab stops accepting taps/navigation *before the
                # first await*: it may be a tab that just left the session.
                self._channel = None
                self._channel_gen += 1
                self._last_frame = None
                self._reset_editables_for_target()
                self._retire_input_worker()
                # Stop its stream first, so `_streaming` never claims a stream
                # while no channel is shown (a later restart would no-op).
                if previous_channel is not None:
                    await self._stop_screencast_locked(previous_channel)
            ch = await self._ensure_channel_locked(target_id)
            # Membership is re-checked by the *last* await before the switch
            # is published, so no caller can grant input from a tab set that
            # was queried before its own awaits (stop, open, Page.enable).
            if self._list_tabs is not None and not self._stopped:
                try:
                    members = await self._fetch_tabs_locked()
                except Exception as exc:  # noqa: BLE001 - unknown is not "ours"
                    # Membership unknown: publish nothing, destroy nothing
                    # (the watcher keeps any dialog it already recorded); the
                    # poll retries the attach.
                    logger.debug(
                        "live_view(%s): commit membership check failed (%s)",
                        self.handoff_id, type(exc).__name__,
                    )
                    return False
                self._known_tab_ids = {t["targetId"] for t in members}
                if target_id not in self._known_tab_ids:
                    if not switching and self._channel is ch:
                        # Re-selecting the shown tab and it has left: revoke.
                        self._revoke_shown_locked()
                    return False
            if (still_wanted is not None and not still_wanted()) or self._stopped:
                return False
            self._channel = ch
            if switching:
                self._channel_gen += 1
                self._focus_gen += 1
                self._main_frame_id = None
            self._target_id = target_id
            if previous_shown and previous_shown != target_id:
                self._previous_target_id = previous_shown
            committed = True
        finally:
            if not committed and switching:
                # Abandoned, failed or cancelled. Never re-grant input from a
                # membership snapshot taken before these awaits: leave no
                # shown channel and let the tab poll, which re-queries the
                # session's tabs, attach the right one and restart its stream.
                self._announce_stream_gap()
                self._tab_poll_wake.set()
        if not committed:
            return False
        if previous_shown != target_id:
            self._tab_url = url
            self._tab_title = title
        else:
            if url:
                self._tab_url = url
            if title:
                self._tab_title = title
        if self._worker_task is None or self._worker_task.done():
            self._worker_task = asyncio.create_task(self._frame_worker())
        self._broadcast_tab()
        if previous_shown != target_id and previous_shown in self._open_dialogs:
            self._hide_dialog_modal_for(previous_shown)
        record = self._open_dialogs.get(target_id)
        if record is not None:
            self._broadcast_control(json.dumps(record))
        await self._restart_screencast_best_effort_locked()
        return True

    def _set_streaming(self, active: bool) -> None:
        self._streaming = active
        if active:
            self._gap_announced = False

    def _revoke_shown_locked(self) -> None:
        """Withdraw input from the shown tab without awaiting anything.

        Used when the shown tab is found to have left the session. The stream
        flag is cleared so the poll's heal really restarts a stream on the
        next tab (a stale ``_streaming=True`` made every restart a no-op).
        """
        self._channel = None
        self._channel_gen += 1
        self._last_frame = None
        self._reset_editables_for_target()
        self._retire_input_worker()
        self._set_streaming(False)
        self._announce_stream_gap()
        self._tab_poll_wake.set()

    def _announce_stream_gap(self, *, reason: str | None = None) -> None:
        """Tell viewers the picture stopped without a new tab taking over.

        The page starts its no-frames countdown on this: a static page sends
        no frames, so silence alone proves nothing. Normal switches don't
        need it (their `tab` message starts the countdown).
        """
        if not self._stopped and not self._gap_announced:
            # One notice per gap; cleared on restart or the next live frame.
            self._gap_announced = True
            self._gap_epoch += 1
            self._gap_reason = reason
            self._frame_after_gap = False
            # A frame still queued for a slow viewer predates the gap; sending
            # it after this notice would read as "the stream came back".
            for viewer in list(self._viewers):
                viewer.drop_pending_frame()
            payload: dict[str, Any] = {"type": "stream", "active": False}
            if reason is not None:
                payload["reason"] = reason
            self._broadcast_control(json.dumps(payload))

    async def _restart_screencast_best_effort_locked(self) -> None:
        """Start the stream on the shown channel if viewers are waiting.

        A failure is not fatal: the tab poll calls this again, so a transient
        ``startScreencast`` error never leaves viewers without a picture.
        """
        ch = self._channel
        if ch is None or not self._viewers or self._streaming or self._stopped:
            return
        try:
            await self._start_screencast_locked(ch)
        except Exception as exc:  # noqa: BLE001 - retried by the next poll
            logger.debug(
                "live_view(%s): startScreencast failed (%s)",
                self.handoff_id, type(exc).__name__,
            )
            self._announce_stream_gap()

    async def _enable_webauthn_fallback_locked(self, ch: PageChannel) -> None:
        """Suppress invisible native passkey dialogs during remote takeover (#176).

        Installs an unverified virtual CTAP2 authenticator with ``enableUI=False``
        so ``navigator.credentials.get({publicKey})`` rejects immediately with
        ``NotAllowedError`` instead of hanging on an invisible OS passkey sheet,
        allowing sites like Google Sign-In to fall back to password / 2FA.
        Best-effort: silently skipped if the upstream doesn't support WebAuthn.
        """
        if ch in self._webauthn_auth_ids:
            return
        try:
            await ch.send("WebAuthn.enable", {"enableUI": False}, timeout=2.0)
            self._webauthn_auth_ids[ch] = None
            res = await ch.send(
                "WebAuthn.addVirtualAuthenticator",
                {
                    "options": {
                        "protocol": "ctap2",
                        "transport": "internal",
                        "hasResidentKey": True,
                        "hasUserVerification": True,
                        "isUserVerified": False,
                        "automaticPresenceSimulation": True,
                    }
                },
                timeout=2.0,
            )
            if isinstance(res, dict) and isinstance(res.get("authenticatorId"), str):
                self._webauthn_auth_ids[ch] = res["authenticatorId"]
        except Exception:  # noqa: BLE001 - best-effort; never block screencast
            pass

    async def _disable_webauthn_fallback_locked(self, ch: PageChannel) -> None:
        if ch not in self._webauthn_auth_ids:
            return
        auth_id = self._webauthn_auth_ids.pop(ch, None)
        if auth_id:
            with contextlib.suppress(Exception):
                await ch.send(
                    "WebAuthn.removeVirtualAuthenticator",
                    {"authenticatorId": auth_id},
                    timeout=2.0,
                )
        with contextlib.suppress(Exception):
            await ch.send("WebAuthn.disable", {}, timeout=2.0)

    async def _start_screencast_locked(self, ch: PageChannel) -> None:
        with contextlib.suppress(Exception):
            await ch.send("Page.bringToFront", {})
        await ch.send(
            "Page.startScreencast",
            {
                "format": SCREENCAST_FORMAT,
                "quality": SCREENCAST_QUALITY,
                "maxWidth": SCREENCAST_MAX_WIDTH,
                "maxHeight": SCREENCAST_MAX_HEIGHT,
                "everyNthFrame": SCREENCAST_EVERY_NTH_FRAME,
            },
        )
        self._set_streaming(True)
        await self._enable_webauthn_fallback_locked(ch)
        logger.debug("live_view(%s): screencast started", self.handoff_id)
        self._ensure_editables_loop()
        self._editables_wake.set()

    async def _stop_screencast_locked(self, ch: PageChannel) -> None:
        await self._disable_webauthn_fallback_locked(ch)
        if self._streaming:
            self._set_streaming(False)
            with contextlib.suppress(Exception):
                await ch.send("Page.stopScreencast", {}, timeout=3.0)

    async def _stop_locked(self) -> None:
        self._stopped = True
        poll = self._tab_poll_task
        self._tab_poll_task = None
        if poll is not None and not poll.done():
            poll.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await poll
        for task in (self._editables_task, self._action_worker):
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        self._editables_task = None
        self._action_worker = None
        self._current_binding = None
        self._active_input_action = None
        self._bindings.clear()
        for future in self._binding_tap_futures.values():
            if not future.done():
                future.set_result(False)
        self._binding_tap_futures.clear()
        while not self._action_queue.empty():
            with contextlib.suppress(asyncio.QueueEmpty):
                action = self._action_queue.get_nowait()
                if action.completion is not None and not action.completion.done():
                    action.completion.set_result("error")
                self._action_queue.task_done()
        for task in list(self._bg_tasks):
            if not task.done():
                task.cancel()
        if self._bg_tasks:
            with contextlib.suppress(Exception):
                await asyncio.gather(*list(self._bg_tasks), return_exceptions=True)
        self._bg_tasks.clear()
        for v in list(self._viewers):
            await v.stop()
        self._viewers.clear()
        # Forget dialogs BEFORE closing channels so no channel is "demoted"
        # into a watcher during teardown (that would leak it).
        self._open_dialogs.clear()
        await self._close_bg_channels_locked()
        await self._close_channel_locked()
        self._tabs.clear()
        self._known_tab_ids.clear()
        self._followed_ids.clear()
        self._last_tabs_json = None
        self._editables_ctx = None
        self._last_editables_json = None
        self._last_frame_meta_key = None
        worker = self._worker_task
        self._worker_task = None
        if worker is not None and not worker.done():
            self._incoming.put_nowait(None)
            worker.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await worker
        while not self._incoming.empty():
            with contextlib.suppress(asyncio.QueueEmpty):
                self._incoming.get_nowait()
        logger.debug("live_view(%s): stopped", self.handoff_id)

    def _update_cached_tab_meta(self, target_id: str, url: str | None = None, title: str | None = None) -> None:
        if self._list_tabs is None:
            return
        changed = False
        for t in self._tabs:
            if t["targetId"] == target_id:
                if url is not None and t["url"] != url:
                    t["url"] = url
                    changed = True
                if title is not None and t["title"] != title:
                    t["title"] = title
                    changed = True
                break
        if changed:
            self._broadcast_tabs_if_changed()

    def _on_channel_event(
        self, gen: int, ch: PageChannel, event: dict[str, Any],
    ) -> None:
        if self._stopped or gen != self._channel_gen:
            return
        method = event.get("method")
        params = event.get("params") or {}
        if method == "Page.screencastFrame":
            self._incoming.put_nowait((gen, self._focus_gen, self._gap_epoch, ch, params))
            return
        if method == "Page.frameNavigated":
            frame = params.get("frame") if isinstance(params, dict) else None
            if isinstance(frame, dict) and not frame.get("parentId"):
                fid = frame.get("id")
                if isinstance(fid, str) and fid:
                    self._main_frame_id = fid
                self._focus_gen += 1
                self._retire_input_worker()
                new_url = frame.get("url")
                if isinstance(new_url, str) and new_url != self._tab_url:
                    self._tab_url = new_url
                    self._update_cached_tab_meta(self._target_id, url=new_url)
                self._broadcast_tab()  # a reload also retires the old input binding
                # The isolated world died with the old document. Retire any
                # in-flight result too; it must not repopulate this cache.
                self._editables_doc_gen += 1
                self._editables_ctx = None
                if self._last_editables_json is not None:
                    empty = json.dumps({
                        "type": "editables", "targetId": self._target_id,
                        "focusGen": self._focus_gen, "rects": [],
                    })
                    if empty != self._last_editables_json:
                        self._last_editables_json = empty
                        self._broadcast_control(empty)
                self._editables_wake.set()
            return
        if method == "Page.loadEventFired":
            self._editables_doc_gen += 1
            self._editables_ctx = None
            self._editables_wake.set()
            return
        if method == "Page.navigatedWithinDocument":
            fid = params.get("frameId") if isinstance(params, dict) else None
            new_url = params.get("url") if isinstance(params, dict) else None
            if (
                isinstance(new_url, str)
                and new_url != self._tab_url
                and (self._main_frame_id is None or fid == self._main_frame_id)
            ):
                self._tab_url = new_url
                self._broadcast_tab()
                self._update_cached_tab_meta(self._target_id, url=new_url)
            return
        if method == "Target.targetInfoChanged":
            info = params.get("targetInfo") if isinstance(params, dict) else None
            if isinstance(info, dict) and info.get("targetId") == self._target_id:
                new_url = info.get("url")
                new_title = info.get("title")
                changed = False
                if isinstance(new_url, str) and new_url != self._tab_url:
                    self._tab_url = new_url
                    changed = True
                if isinstance(new_title, str) and new_title != self._tab_title:
                    self._tab_title = new_title
                    changed = True
                if changed:
                    self._broadcast_tab()
                    self._update_cached_tab_meta(
                        self._target_id,
                        url=self._tab_url,
                        title=self._tab_title,
                    )
            return
        if method in ("Target.targetDestroyed", "Target.detachedFromTarget"):
            destroyed_tid = params.get("targetId") if isinstance(params, dict) else None
            if (
                method == "Target.detachedFromTarget"
                or not isinstance(destroyed_tid, str)
                or destroyed_tid == self._target_id
            ):
                self._spawn_bg(self._handle_shown_target_gone(gen))
            else:
                self._tab_poll_wake.set()
            return

    async def _frame_worker(self) -> None:
        """Process one screencastFrame at a time: fan out to queues, then ack."""
        try:
            while not self._stopped:
                item = await self._incoming.get()
                if item is None:
                    return
                gen, focus_gen, gap_epoch, ch, params = item
                if (self._stopped or gen != self._channel_gen or focus_gen != self._focus_gen
                        or gap_epoch != self._gap_epoch):
                    # A stale document's queued JPEG is not relabelled as the
                    # new document. Still ack it so the current stream can advance.
                    if not self._stopped and params.get("sessionId") is not None:
                        with contextlib.suppress(Exception):
                            await ch.send("Page.screencastFrameAck", {"sessionId": params["sessionId"]}, timeout=5.0)
                    continue
                data_b64 = params.get("data")
                frame_sid = params.get("sessionId")
                if not isinstance(data_b64, str) or not data_b64:
                    continue
                try:
                    jpeg_bytes = base64.b64decode(data_b64)
                except Exception:  # noqa: BLE001 - drop corrupt frame
                    continue

                raw_meta = params.get("metadata") if isinstance(params.get("metadata"), dict) else {}
                metadata = {
                    "deviceWidth": raw_meta.get("deviceWidth", 0),
                    "deviceHeight": raw_meta.get("deviceHeight", 0),
                    "offsetTop": raw_meta.get("offsetTop", 0),
                    "pageScaleFactor": raw_meta.get("pageScaleFactor", 1),
                    "scrollOffsetX": raw_meta.get("scrollOffsetX", 0),
                    "scrollOffsetY": raw_meta.get("scrollOffsetY", 0),
                    "timestamp": raw_meta.get("timestamp"),
                }
                # Editables are viewport-relative: any scroll/size/scale change
                # invalidates them, so refresh as soon as the frame says so.
                meta_key = (
                    float(metadata["deviceWidth"] or 0),
                    float(metadata["deviceHeight"] or 0),
                    float(metadata["offsetTop"] or 0),
                    float(metadata["pageScaleFactor"] or 1),
                    float(metadata["scrollOffsetX"] or 0),
                    float(metadata["scrollOffsetY"] or 0),
                )
                if meta_key != self._last_frame_meta_key:
                    self._last_frame_meta_key = meta_key
                    self._editables_wake.set()
                self._seq += 1
                header_json = json.dumps({
                    "type": "frame",
                    "seq": self._seq,
                    "metadata": metadata,
                    "targetId": self._target_id,
                    "focusGen": focus_gen,
                })
                self._last_frame = (header_json, jpeg_bytes)
                self._frame_after_gap = True
                self._gap_announced = False  # the next frame clears the page's gap hint

                # Hand frame to every viewer's single-slot send queue FIRST.
                viewers = list(self._viewers)
                for viewer in viewers:
                    viewer.enqueue_frame(header_json, jpeg_bytes)

                logger.debug(
                    "live_view(%s): frame seq=%d viewers=%d bytes=%d",
                    self.handoff_id,
                    self._seq,
                    len(viewers),
                    len(jpeg_bytes),
                )

                # Ack AFTER the frame was handed to the viewers' send queues
                # (natural backpressure: never more than one un-acked frame).
                if frame_sid is not None and not self._stopped and gen == self._channel_gen:
                    with contextlib.suppress(Exception):
                        await ch.send(
                            "Page.screencastFrameAck",
                            {"sessionId": frame_sid},
                            timeout=5.0,
                        )
        except asyncio.CancelledError:
            raise


class LiveViewManager:
    """Tracks active per-handoff ``HandoffLiveView`` instances."""

    def __init__(
        self,
        *,
        open_channel: OpenChannelFn,
        resolve_front_tab: ResolveFrontTabFn,
        list_tabs: ListTabsFn | None = None,
        is_pending: Callable[[str], bool] | None = None,
        scrub_json: Callable[[str, str], str] | None = None,
    ) -> None:
        self._open_channel = open_channel
        self._resolve_front_tab = resolve_front_tab
        self._list_tabs = list_tabs
        self._is_pending = is_pending
        self._scrub_json = scrub_json
        self._views: dict[str, HandoffLiveView] = {}

    def get(self, handoff_id: str) -> HandoffLiveView | None:
        lv = self._views.get(handoff_id)
        if lv is not None and not lv._stopped:
            return lv
        return None

    def watching_handoff_ids(self) -> list[str]:
        return sorted(
            hid for hid, lv in self._views.items() if lv._started and not lv._stopped
        )

    def active_handoff_ids(self) -> list[str]:
        return sorted(hid for hid, lv in self._views.items() if lv.is_active)

    def active_count(self) -> int:
        return sum(1 for lv in self._views.values() if lv.is_active)

    def _get_or_create(self, handoff_id: str, session_id: str) -> HandoffLiveView:
        lv = self._views.get(handoff_id)
        if lv is None or lv._stopped:
            lv = HandoffLiveView(
                handoff_id=handoff_id,
                session_id=session_id,
                open_channel=self._open_channel,
                resolve_front_tab=self._resolve_front_tab,
                list_tabs=self._list_tabs,
                is_pending=(
                    (lambda: self._is_pending(handoff_id)) if self._is_pending is not None else None
                ),
                scrub_json=(
                    (lambda raw: self._scrub_json(handoff_id, raw))
                    if self._scrub_json is not None else None
                ),
            )
            self._views[handoff_id] = lv
        return lv

    async def start(self, handoff_id: str, session_id: str) -> None:
        """Start handoff-owned dialog watchers before the first viewer."""
        lv = self._get_or_create(handoff_id, session_id)
        try:
            await lv.start()
        except BaseException:
            if self._views.get(handoff_id) is lv:
                self._views.pop(handoff_id, None)
                await lv.stop()
            raise

    async def add_viewer(
        self, handoff_id: str, session_id: str, conn: Any,
    ) -> LiveViewViewer:
        lv = self._get_or_create(handoff_id, session_id)
        try:
            return await lv.add_viewer(conn)
        except BaseException:
            if not lv._started and lv.viewer_count == 0 and self._views.get(handoff_id) is lv:
                self._views.pop(handoff_id, None)
                # A cancelled first-connect may already have opened the shown
                # channel or background watcher channels; stop the view so none
                # of them (or their relay listeners) outlive the failed viewer.
                with contextlib.suppress(Exception):
                    await lv.stop()
            raise

    async def remove_viewer(self, handoff_id: str, viewer: LiveViewViewer) -> None:
        lv = self._views.get(handoff_id)
        if lv is None:
            await viewer.stop()
            return
        await lv.remove_viewer(viewer)
        # Channels belong to the pending handoff. Only the screencast stops
        # when its last viewer leaves; a later viewer reuses the same watchers.

    async def stop(self, handoff_id: str) -> None:
        lv = self._views.pop(handoff_id, None)
        if lv is not None:
            await lv.stop()

    async def stop_all(self) -> None:
        views = list(self._views.values())
        self._views.clear()
        for lv in views:
            await lv.stop()
