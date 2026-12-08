# Handoff waits outside the executor, behind a separate takeover listener

Status: accepted and implemented (2026-12-07) by #152 (1.0 slice 2a).

## Context

When a code agent hits an auth wall, 2FA prompt, or captcha, a human must take
over the session's browser tab and hand it back once done. Blocking inside the
session's resident **executor** (`-e 'handoff(...)'`) cannot work:

- The executor is strictly FIFO and enforces a fail-stop **call deadline**
  (default 90 s, ADR-0014). A human login routinely takes 2–15 minutes, which
  would trip `DeadlineExceeded` (exit 7) and kill the executor, discarding
  `state`.
- While blocked inside the executor, the agent could not even read the page
  (`snapshot()`, `page.title()`, `read_markdown()`) or run parallel shell work.
- Exposing the user-facing takeover page on the daemon's main TCP **endpoint**
  (port 19990, ADR-0011) would expose `/cdp`, `/control`, and `/exec` —
  arbitrary code execution — on the same HTTP origin handed to a mobile browser
  over Tailscale Serve.

## Decision

### 1. Asynchronous handoff id + re-runnable `handoff wait` on `/control`

- `handoff(reason, timeout=900)` (inside `-e` code) calls
  `BrowserwrightDaemon.handoff.start` on the control surface and returns
  immediately (≪ 1 s) with `{id, url, expires_at}`. Timeout defaults to 900 s
  (min 1 s, max 3600 s).
- At most **one pending handoff per session**: calling `handoff(...)` while one
  is already pending returns the existing handoff unchanged (`created=false`)
  without resetting its timer or re-firing creation hooks (such as push
  notifications in #154).
- Waiting and cancelling happen **outside the executor** via standalone CLI
  commands talking directly to `/control` (without `?session=` and without
  auto-starting a daemon):
  - `browserwright handoff wait <id> [--timeout S]` (default & max 100 s per run)
  - `browserwright handoff cancel <id>`
- Handoff state lives in **daemon memory only** (`Daemon.handoffs`). A daemon
  restart forgets all handoffs, turning existing ids into unknown (exit 1).
  Ended handoffs are retained in memory for 1 hour so late `wait` / page loads
  observe their final state, then pruned. Ending a session cancels its pending
  handoff (`cancelled`).

### 2. Per-verb exit codes for `browserwright handoff wait`

Exit codes are scoped per-verb (existing meanings on other verbs do not
constrain `handoff wait`):

| exit | state / condition | output |
|---|---|---|
| **0** | `handed_back` | final URL and title of the shown tab (else the session's front tab), captured before transitioning |
| **75** | `pending` | `"still pending, run the same command again"` (agent re-runs the same `wait` command) |
| **4** | `declined` | user declined the handoff |
| **3** | `expired` or `cancelled` | message explicitly names `expired` or `cancelled` |
| **1** | unknown id or daemon unreachable (or usage error) | error on stderr; daemon is never auto-started |

`browserwright handoff cancel <id>` exits **0** when the handoff is cancelled
or was already ended (printing its state), and **1** on unknown id or
unreachable daemon.

### 3. Separate takeover listener and configuration

The takeover UI runs on a **second, separate** `websockets` HTTP+WebSocket
server (`daemon/server/takeover.py`), started alongside the endpoint by
`run_serve`. It never serves `/cdp`, `/control`, or `/exec`.

Config keys follow the facade's naming and precedence
(`CLI flag > BD_TAKEOVER_* env > config.toml > default`):

| setting | CLI flag | env var | `config.toml` key | default |
|---|---|---|---|---|
| port | `--takeover-port` | `BD_TAKEOVER_PORT` | `takeover_port` | **19991** (`0` = ephemeral; dev install = **21992**) |
| bind host | `--takeover-host` | `BD_TAKEOVER_HOST` | `takeover_host` | `127.0.0.1` (non-loopback opt-in, co-binds loopback) |
| public base URL | `--takeover-public-url` | `BD_TAKEOVER_PUBLIC_URL` | `takeover_public_url` | `http://<host>:<bound port>` |

If the takeover port cannot be bound on startup, the daemon logs an error and
continues serving everything else; `handoff.start` fails with an error naming
the port and fix, and never silently falls back to another port.

### 4. Wire format and security boundary (no app-layer auth)

- **GET-only HTTP + WebSocket actions:** because `websockets` serves GET only,
  all interactive actions travel over `GET /h/<id>/ws`. Text frames are JSON
  control messages (`{"type": "handback"}`, `{"type": "decline"}`, and future
  taps/keys/vault actions in #153/#155/#157 — no POST endpoints). **Binary
  frames are reserved** for #159's live screencast frames.
- **No app-layer authentication (ADR-0011):** the handoff id identifies a
  handoff, never authenticates a user. The network boundary (loopback by
  default, or a private tailnet / Tailscale Serve) is the gate.
- **Anti-DNS-rebinding + anti-CSRF:** the server maintains an **allowed-host
  set** (`127.0.0.1:<port>`, `localhost:<port>`, `[::1]:<port>`, the bound
  host, and `takeover_public_url`'s authority). Every HTTP GET and ws upgrade
  must present a `Host` in that set (else 403). Every ws upgrade carrying an
  `Origin` must have its `host[:port]` in that set (else 403), ignoring scheme
  because TLS-terminating proxies (Tailscale Serve) send `https://` Origin to
  an `http://` listener. Comparing `Origin` host directly to `Host` is
  deliberately avoided because it does not stop DNS rebinding.
- **Central pending gate:** the ws dispatcher rejects every client action
  unless the handoff is `pending`, and closes all sockets of a handoff the
  moment it ends. All later slices (taps, keys, vault) inherit this gate.
- **No payload logging:** the takeover server's `websockets` logger is clamped
  to `>= INFO` so DEBUG frame dumps never log message payloads; control frame
  logging records `type` only.

### 4b. Live screencast view and `Upstream.open_page_channel` (#159, slice 2b)

- **Backend-agnostic page channel (ADR-0003):** `Upstream.open_page_channel(session_id, target_id) -> PageChannel`
  is the single way the takeover subsystem speaks CDP to a session tab
  (`send(method, params)`, `subscribe(callback) -> unsubscribe`, `close()`).
  - `CdpUpstream` opens its own daemon-owned `Target.attachToTarget{flatten:true}`
    session (separate from Playwright's), dispatches frames bearing that
    `sessionId` exclusively to channel subscribers in `_reader_loop` (never
    forwarding them to `Router` or downstream clients), and sends best-effort
    `Page.stopScreencast` + `Target.detachFromTarget` on `close()`.
  - `ExtensionUpstream` maps `target_id` to Chrome `tabId`, routes `send()` via
    `relay.send_cdp(tab_id, ...)`, and subscribes via `relay.add_event_listener`
    filtered to `tabId`. Its live-view `list_tabs` returns every live group
    member from `query_group_tabs`, including unattached tabs. Opening a page
    channel attaches the debugger on demand and revalidates membership afterward.
    A same-tab relay lease holds attachment ownership through that check: a
    rejected channel rolls back only an attachment created by its call, with
    the original connection generation and ghost identity still matching.
    Pre-existing shared attachments are preserved. `scoped_target_infos` /
    facade `get_targets` remain attached-ghost-only.
- **Screencast fan-out & backpressure (`daemon/server/live_view.py`):** one
  `HandoffLiveView` belongs to each pending handoff. Since #153 it enables
  `Page` on session tabs at handoff start, before any viewer, so dialogs opened
  before the phone connects are observed (see 4c). The start verb awaits the
  registry's arming barrier for at most **0.5 s total** before replying. A
  timeout returns anyway, logs a WARNING containing only a count, and leaves
  the retained arming task running; ending the handoff cancels it and reclaims
  its channels. Creation notifications are independent of this barrier.
  The shown tab's screencast
  starts only with ≥ 1 viewer, reusing that tab's watcher channel: it calls
  `Page.bringToFront` (so background tabs produce compositor frames) and
  `Page.startScreencast{format:"jpeg", quality:60, maxWidth:1280, maxHeight:1280, everyNthFrame:1}`.
  It **never** calls any `Emulation.*` method on the remote page. Each
  `Page.screencastFrame` is handed to every viewer's single-slot send queue
  (slow viewers drop older unsent frames rather than buffering) and acked with
  `Page.screencastFrameAck{sessionId}` **after** queue hand-off. The screencast
  stops when the last viewer leaves; Page-enabled channels and the session tab
  poll remain alive until the handoff leaves `pending`.
- **Live-view WebSocket wire contract (reused by #153 / #155):**
  - Before each binary frame, the server sends one text JSON header:
    `{"type":"frame","seq":n,"metadata":{"deviceWidth":…,"deviceHeight":…,"offsetTop":…,"pageScaleFactor":…,"scrollOffsetX":…,"scrollOffsetY":…,"timestamp":…},"targetId":"…"}`,
    immediately followed by a **binary** WebSocket message containing the raw
    JPEG bytes. Binary WebSocket messages are exclusively screencast frames.
  - Whenever the shown tab is attached, switched, or navigates/changes title
    (`Page.frameNavigated` main frame, `Page.navigatedWithinDocument`,
    `Target.targetInfoChanged`), the server sends text JSON
    `{"type":"tab","targetId":"…","url":"…","title":"…"}`; the page updates its
    prominent domain banner from it.
  - While viewers are connected, a visibility probe checks only
    `document.visibilityState` in the shown tab's existing isolated world every
    ~3 s through its page channel, on every backend. A hidden transition sends
    one `{"type":"stream","active":false,"reason":"hidden"}` gap notice and
    tries `Page.bringToFront` once, after fresh session-membership validation.
    The page immediately shows *"No picture from the browser. If this is your
    own Chrome, unlock the Mac / bring Chrome to the front."* (E4). Failed or
    timed-out probes are unknown and do nothing; old-channel/document results
    are discarded. A joining viewer receives the hidden gap, not a cached
    pre-gap picture, even if a later visibility probe already says `visible`.
    Only a frame received after the latest gap clears the hint and gap. Both
    daemon receipt queues and phone image decoding are stamped with a gap epoch;
    an old JPEG's delayed `onload` is not recovery. A `tab: gone` notice also
    advances the phone's gap epoch, so a late decode cannot re-show a dead tab.
  - Waiting for a first frame or a daemon-announced stream gap shows the same
    hint after 5 s; ordinary silence from a static visible page does not.
  - `GET /api/handoffs` reports `active_screencasts`, `active_screencast_ids`,
    and `watching_handoff_ids` alongside pending `handoffs` for diagnostics.
  - Frame payloads and WebSocket message bodies are never logged; DEBUG logging
    on the takeover logger records counts/sequence numbers/types only.

### 5. `HandoffActive` read-allowlist enforced in the executor

- While a session has a pending handoff, mutating browser calls, JavaScript
  evaluation (`evaluate*`, `eval_on_selector*`), routing, raw CDP
  (`new_cdp_session`, `CDPSession.send`), `switch_tab` / `bind_target`, and
  `run_task` raise `HandoffActive` (**exit code 9**), naming the handoff id and
  `browserwright handoff wait <id>` in `[fix]`.
- Enforcement is **default-deny** at class level across every `SyncBase`
  subclass in `playwright.sync_api` (installed as the outermost wrapper in the
  executor) plus the control-connection `CDPSession.send`/`attach`. Only an
  explicit, single-table read allowlist (`url`, `title`, `content`,
  `inner_text`, `screenshot`, `aria_snapshot`, locators, passive waits, …) is
  unblocked; built-in views (`snapshot()`, `read_markdown()`, `tabs()`) run
  with a `ContextVar`-scoped suspension rather than allowlisting `evaluate`.
- The **daemon is the authority**: `exec_relay` stamps every `ExecuteRequest`
  with `handoff = {"id": <id | null>, "gen": <int>}`, where `gen` increments on
  every state transition for that session. The executor stores its guard state
  in plain module globals (so greenlet-run Playwright callbacks cannot bypass
  it) and applies stamps **stickily** (only strictly newer `gen` updates
  state, so requests queued ahead of `handoff()` returning stay guarded).
- Secrecy is a convention, not a hard isolation boundary (Q29): reads stay
  allowed while pending so the agent can observe progress; Browserwright only
  promises that secrets never enter chat, logs, or disk.

### 4c. Interactive takeover page (#153, slice 3)

Everything below rides the same `PageChannel` and the same pending gate; the
page and the daemon never branch on backend (ADR-0003).

- **Tap → click.** The page knows the frame's screencast `metadata`
  (`deviceWidth/deviceHeight`, `offsetTop`, scroll offsets) and the image's
  natural size. A tap at client point P on the displayed (possibly
  CSS-zoomed/panned) image maps to remote CSS pixels through the image's
  *rendered content rect* (letterboxing from `object-fit: contain` is removed
  via `takeover_geom.js`) and sends `{"type":"tap","x","y","targetId","focusGen"}`. The
  daemon dispatches `Input.dispatchMouseEvent` `mouseMoved` →
  `mousePressed` → `mouseReleased` (left, `clickCount:1`) on the shown tab via
  its channel, in a background task so a click that opens `alert()` cannot
  block the WebSocket reader. Taps whose `targetId` is no longer the shown tab
  are ignored. Coordinates must be finite. Both axes use the width-derived
  screen zoom, matching [Chromium DevTools' input mapping](https://github.com/ChromeDevTools/devtools-frontend/blob/main/front_end/panels/screencast/InputModel.ts):
  `x = (clientX - image.left) * deviceWidth / image.width`,
  `y = (clientY - image.top) * deviceWidth / image.width`.
  The JPEG's first row is viewport y=0; `offsetTop` is DevTools' canvas display
  offset, not a remote-input offset. The JPEG may omit browser controls, so
  its content height need not equal `deviceHeight`.
- **Zoom/pan is page-local.** CSS transform on a `touch-action: none`
  container; two-finger pinch scales around the midpoint, one-finger drag pans
  when zoomed, a double-tap toggles 1×/2.5×. Mapping always uses the
  transformed `getBoundingClientRect()`, so taps stay accurate at any
  zoom/pan. The page sets `maximum-scale=1, user-scalable=no` so gestures reach
  our handler. **Never** `Emulation.*` or a remote window resize.
- **Session tab set.** The daemon polls `Upstream.list_tabs(session)` every
  **0.75 s** throughout the pending handoff (plus immediate pokes after taps,
  navigations, and `Target.targetDestroyed`; on raw CDP, channel events for
  target destruction also drive a direct fallback switch). It sends
  `{"type":"tabs","tabs":[{targetId,url,title,shown}]}` on change. A new tab
  (preferring one whose `openerId` is the shown tab) is auto-followed:
  `switch_to(targetId)` restarts the screencast on it. If the shown tab dies,
  the live view switches to its opener, else the previously shown tab, else the
  first live tab; with none left it stops the stream and tells viewers
  (`{"type":"tab","gone":true}`) so the no-frames hint shows instead of
  spinning on a dead channel. Other sessions' tabs never appear (attach =
  owned set incl. popups, ADR-0017; extension = the group).
- **Switch.** `{"type":"switch","targetId"}` verifies the target against the
  session's live tab set before switching (rejects anything else with an
  error). `{"type":"navigate","url"}` normalizes and validates the URL
  (`normalize_navigation_url`): only `http(s)`, bare domains become
  `https://…` (IDNs use non-transitional UTS46/punycode, matching browser URL
  parsing, including `faß.de` → `xn--fa-hia.de`). Schemes are parsed only at
  the start of an address, so `example.com/?next=https://other.example` remains a bare host.
  `javascript:`, `file:`, `chrome:`, `data:`, `about:`, `blob:`, `ftp:`,
  protocol-relative, whitespace/control-character URLs are rejected.
  Navigation itself runs off the reader loop (`Page.navigate`) so a
  `beforeunload` dialog cannot deadlock the socket.
- **Domain display.** The `tab` messages drive a prominent registrable-host bar
  (`host[:port]`, full URL smaller beneath) updated on navigation and switch;
  the notify-modal repeats the domain, since dialogs are the classic
  anti-phishing surface.
- **JS dialogs.** Every session tab has a Page-enabled watcher from handoff
  start, independently of viewers. `Page.javascriptDialogOpening/Closed`
  produces `{"type":"dialog","dialogId","dialogType","message","defaultPrompt","targetId"}` /
  `{"type":"dialog-closed","targetId"}`. Answers must include both identities:
  `{"type":"dialog-answer","targetId","dialogId","accept":bool,"promptText"?}`.
  Stale/mismatched answers are rejected, and the captured dialog owner's
  channel receives `Page.handleJavaScriptDialog` (never the channel that
  happens to be shown after an await). A dialog on a non-shown tab first
  revalidates live session membership, then auto-switches to that tab.
  Switches change only the shown pointer and stream: a per-target cleanup
  registry and **one stable event subscription** retain both channels across
  every stop/start await, including cancellation. On extension the stream is
  per-tab and closing a second channel would stop it; on raw CDP only a session
  enabled when the dialog opened can answer it. Switching away hides its modal
  but keeps its record and channel, and switching back re-shows the same id.
  **Session membership overrides a pending dialog:** if a tab leaves the set,
  close its watcher, drop its record and reject answers (freshly revalidate
  membership before writing). A background dialog's identity is recorded
  before membership queries, then rechecked after every query/switch await;
  closed/replaced dialogs must never be followed or re-shown.
  Answers bypass the view lock so they cannot queue behind a blocked click.
  `Page.enable` does **not** replay existing dialogs in Chromium (PageHandler
  `Enable` vs `DidRunJavaScriptDialog`); see the limitation below.
- **Hand back final tab.** When a live view exists, return the shown tab's
  URL/title, including an auto-followed popup. Without a live view, retain the
  registry's session-front-tab fallback; the ledger anchor is not the user's
  shown-target authority.
- **Playwright auto-dismiss hazard (executor).** Playwright's client
  auto-dismisses a dialog when it sees no `dialog` listener, and its
  subscription update can race a guarded read that pumps events. While the
  handoff guard is armed the executor keeps a no-op `dialog` listener on its
  context and every page (plus a `page` listener for future tabs) and flushes
  the subscription after arming; listeners are removed when the guard lifts.
  `handoff()` arms the guard mid-call, and the executor re-syncs before/after
  every call, so the user's dialog survives agent reads. Removing listeners
  while a dialog is open would itself dismiss it — arm until the handoff ends.
- **Shared-attach observers (F1, advisor-reviewed decision).** Only
  `cdp --attach` executors also register a permanent **context-level** dialog
  listener immediately after connecting, before page binding, and reinstall it
  on reconnect. Playwright's driver sees the shared default context even while
  its Python executor is idle; without that subscription it auto-dismisses
  sibling-session and user-tab dialogs. The handler probes the dialog page's
  exact target id using `Target.getTargetInfo` on an auxiliary page session,
  bounded to 1.5 s (detach bounded separately to 0.5 s), then compares it to
  the daemon's authoritative session-owned target enumeration. Never use
  `Page.getFrameTree` (renderer-blocking during a dialog) or URL matching.
  Unknown/timeout/non-owned → leave the dialog alone. Owned + pending handoff
  or an agent's own dialog handler → leave it to them. Owned and otherwise
  unhandled → dismiss, preserving Playwright's ordinary default (accept for
  `beforeunload`). The session's ledger record already carries backend/owner,
  so no protocol stamp changes are needed. **Create-owned CDP and extension
  behavior is unchanged**: create has its own browser, extension's synthesized
  Playwright targets are already group-scoped, not the shared raw context.
- **Channel dispatch order.** Async `PageChannel` subscribers are drained by a
  per-channel FIFO task with a retained reference (concurrency 1), preserving
  event order and preventing task GC mid-flight. A callback may await channel
  `close()`: it must not cancel its own FIFO drain task before detach is sent.
  Wire close runs in a retained, shielded cleanup task, and the channel is
  removed from the adapter registry only after cleanup. Watcher ownership is
  registered immediately on open, before `Page.enable` or any other await,
  covering first-viewer cancellation during initialization.
- **Logging.** Only message types and counts at DEBUG; tap coordinates, URLs,
  dialog text, prompt answers, and frames never reach the log. Both raw-CDP
  client and extension relay websocket loggers have independent INFO floors,
  so raising application/root logging to DEBUG cannot dump `promptText`.

### 4d. Accepted takeover limitations (readiness revision Q30/Q32)

#### Known limitations on the extension backend (E1–E8)

Accepted for 1.0:

- **E1:** page-opened tabs/windows (`window.open`, `target=_blank`) are not
  tracked by the extension's tab-group binding. CDP create/attach still follow
  their session-owned popups.
- **E2:** popup-type windows cannot join a Chrome tab group.
- **E3:** cross-origin iframe editable-rect hit-testing is unavailable; use the
  keyboard button (child sessions are swallowed by the extension).
- **E4:** `Page.bringToFront` switches the visible tab in the user's Chrome
  (expected and accepted). Locked/asleep/minimized Chrome may emit no frames;
  the takeover page shows the explicit unlock/foreground hint, not a black screen.
- **E5:** no new tabs from the takeover page.
- **E6:** protected pages (`chrome://`, Web Store, other extensions) and tabs
  with DevTools open cannot be attached.
- **E7:** the machine must be awake and the daemon reachable.
- **E8:** extension changes require Chrome Web Store review before release.

#156's E4 probe on Linux Xvfb with a window manager received **46 frames in 7 s
while minimized** and **47 frames in 7 s behind another focused Chrome window**.
It checked actual window state via `chrome.windows.get`, using only the test
harness's CDP attachment to the extension service worker to minimize/restore
and focus its windows. This does not establish Mac lock/sleep behavior, which
cannot be reproduced on Linux. The repeatable probe and measurement artifact
are `tests/daemon/e2e/test_takeover_extension.py` and `_artifacts/extension-e4.json`.
Subsequent visibility measurements reported `visible` while minimized, covered,
and even when Chrome confirmed the session tab was inactive. Thus Linux proves
neither a natural hidden transition nor Mac lock/sleep recovery. The hidden →
visible transition is covered by a fake-channel unit test; the phone's immediate
hint is also checked with an explicitly synthetic incoming hidden notice when
this platform never reports hidden. Mac lock/sleep remains on the real-device
checklist.

All backends: a JavaScript dialog already open **before the handoff starts**
is not replayed or adopted. Chromium's `Page.enable` does not re-emit it, and
only Page sessions enabled when it opened have its response callback. In
practice Playwright's existing handling may already have acted on it.
A brand-new popup's synchronous-on-load alert/confirm/prompt is likewise not guaranteed before its watcher attaches (up to one tab-poll interval): the accepted 1.0 pre-observer limitation.
Dialogs raised after watchers are armed at handoff start, including before the first
viewer connects or while all viewers are disconnected, remain captured and
answerable through their owner channel. Native browser UI other than JS dialogs
(file chooser, permission prompts, HTTP Basic Auth, passkey/WebAuthn, Chrome's
password-save bubble) is not represented in the live view.

### 4e. Phone keyboard input (#155, slice 4)

Everything below rides the same `PageChannel` and the same pending gate; the
page and the daemon never branch on backend (ADR-0003).

- **Editable rects.** A small collector script is evaluated in the shown tab
  through the page channel, in an **isolated world** on the main frame
  (`Page.getFrameTree` → `Page.createIsolatedWorld`, world name
  `browserwright-editables`, then `Runtime.evaluate{returnByValue:true}`), so
  the page's own JavaScript can neither observe nor tamper with it. It returns
  the visible editable elements of the top document — non-hidden/non-button
  `input`, `textarea`,
  `[contenteditable]:not([contenteditable="false"])`, `[role=textbox]` — as
  viewport CSS-pixel rects `{x,y,w,h}` with `type`, `autocomplete`,
  `inputmode`, `enterkeyhint`, `disabled` and `readonly` (including effective
  `:disabled` state inherited from a disabled fieldset and ARIA readonly/disabled).
  Expensive style/layout checks cover the first 500 candidates in DOM order;
  the keyboard button remains available beyond that cap. Same-origin iframes
  are not collected; cross-origin frames are a known limitation (E3) where the
  keyboard button is the fallback.
- **Refresh & wire.** While ≥ 1 viewer is connected the daemon refreshes the
  list: the execution context is dropped and re-created after a main-frame
  `Page.frameNavigated` (retiring in-flight old-document results too); a refresh
  is poked on `Page.loadEventFired`, on every
  `Page.screencastFrame` whose scroll/size/scale metadata changed, and by a
  ~750 ms timer (covers DOM changes). Frame-triggered rescans are coalesced to
  at most one full scan per 250 ms. `{"type":"editables","targetId","focusGen",
  "rects":[...]}` is broadcast only when the list changed (and replayed from
  the cached payload to a joining viewer). A stale-context `Runtime.evaluate`
  error just drops the context; the next tick recreates it.
- **Input binding.** `tab`, `editables`, and each JPEG's `frame` header carry
  `focusGen`, a monotonically increasing generation of the shown
  target/document. It is independent of the executor-guard `gen`. Taps use the
  target/generation of the JPEG actually displayed, never newer rects or tab
  messages. Every accepted tap creates a per-viewer `bindingId` and returns
  `{"type":"binding","requestId","bindingId","targetId","focusGen"}` only
  to its owner connection. The last accepted focus tap wins across viewers;
  inserts and keys require that current token **and** its owner. A focus-tap
  CDP failure invalidates its token. Stale/superseded/failed-focus input is
  rejected with *"Focus moved; tap the field again"*. Retired CDP waits cannot
  hold up a new focus. The Keyboard fallback sends an explicit `bind` queue
  barrier when it has no just-flushed tap; it cannot resurrect a failed click.
- **Dispatch-time membership.** Before sending an insert, each key phase or
  each tap phase, the backend-agnostic input worker rechecks `list_tabs`.
  A result is cached for at most **300 ms measured from query send** (query
  latency counts toward that budget). An already-expired reply cannot authorise
  even its first dispatch and is rejected. Thus a tab that leaves the session's
  group/owned set may still receive
  input within the remaining **≤300 ms** cache window; this bounded window is
  accepted for typing cost. A negative result synchronously revokes the shown
  channel and binding, rejects with the usual tap-again notice, and counts
  already-accepted queued text as undelivered. An unknown/failed query rejects
  input without treating unknown membership as an empty set or destroying tabs
  or watchers. If the failed query belongs to a focus tap, that tap's binding is
  revoked too, and already-accepted text for it remains undelivered. The shared
  membership helper runs directly before each `Input.*` send; the focus watch's
  combined isolated-world check-and-mark can follow it without another await
  between that final authorisation and dispatch.
- **Local ack buffer.** The proxy still focuses synchronously in the gesture,
  but commits/keys remain in memory until the binding acknowledgement and are
  then sent FIFO. A quick Hand back/Decline waits for that local flush. Nothing
  in the buffer is logged or persisted. Superseding a local composition retains
  its old binding identity, so its commit can never borrow the new focus.
- **Proxy input.** One hidden-but-focusable `<input id="proxy-input">` sits on
  the takeover page: `opacity: 0.01`, `font-size: 16px` (iOS must not zoom),
  `pointer-events: none`, `position: fixed` over the mapped field. A tap is
  hit-tested locally against the rects. On a non-disabled/non-readonly hit the
  `pointerup` handler synchronously mirrors the attributes and calls
  `.focus()` **inside the user gesture** (iOS only raises the keyboard then),
  and sends the remote click right there (not through the double-tap delay) so
  the remote field is focused before any keyboard input that follows. The
  `touchend` that trails the gesture is canceled so the synthesized mouse
  events cannot blur the proxy again. A miss stays a plain click; any deferred
  plain tap is flushed before a following editable tap, never sent after it.
  A content-free focus ring marks the mapped field and follows local zoom/pan;
  navigation/blur clears the ring. Ring mapping is the inverse of tap mapping:
  JPEG row zero is remote y=0, both axes scale by rendered width/deviceWidth,
  and `offsetTop` is not subtracted.
  - Attribute mapping: `password` stays password; email / tel / url
    stay themselves; number becomes `type=text` + `inputmode=numeric` unless
    the field declares its own `inputmode`; everything else is `type=text`.
    `autocomplete`, `inputmode` and `enterkeyhint` are mirrored verbatim, so
    `autocomplete=one-time-code` keeps `inputmode=numeric` and iOS offers SMS
    codes.
  - A fixed **keyboard button** focuses the proxy with
    defaults (`type=text`) for canvas editors and cross-origin frames.
- **Text pipeline (IME-safe).** The proxy is kept empty between commits; its
  value is never exposed by the test hook. While a `compositionstart` …
  `compositionend` cycle is active, `input` events are ignored;
  `compositionend` sends `e.data` once and the browser's follow-up `input`
  echo of the same string is de-duped within that event task (never with a
  time window that could discard a new, identical commit). Outside composition,
  `input`/`beforeinput` with `insertText` / `insertReplacementText` sends the
  inserted data and clears the proxy. Paste
  (`clipboardData.getData('text')`) sends the same way and is
  `preventDefault`ed. Each commit travels as
  `{"type":"insert","text","targetId","focusGen","bindingId"}`.
- **Keys.** The proxy's `keydown` sends
  `{"type":"key","key","shift","targetId","focusGen","bindingId"}` for a
  **whitelist of three keys**. Backspace also accepts `beforeinput
  deleteContentBackward` (some soft keyboards swallow the keydown) and de-dupes
  the pair. The daemon rejects anything outside the whitelist and dispatches
  `Input.dispatchKeyEvent`: `rawKeyDown` + `keyUp` with `key`, `code`,
  `windowsVirtualKeyCode` / `nativeVirtualKeyCode` (8 / 13 / 9) and the Shift
  modifier, plus a `char` event with `text="\r"` for Enter so forms submit.
  Inserts and keys share one FIFO worker per live view, so typing order is
  preserved and a send blocked by a JS dialog cannot reorder later input.
- **Hand back / decline drain.** Before either page action ends the handoff,
  input admission is frozen and accepted input is drained for at most 2 s,
  before the final URL/title read and before stopping the worker. On timeout
  the handoff stays pending, the page says *"Still sending input; try again"*,
  and both actions are re-enabled. Admission remains frozen through a
  successful final read so another viewer cannot race in new accepted input.
  Cancel and expiry still stop immediately.
- **Delivery failure.** A failed insert/key is not delivery: the owner sees
  *"Some typed text didn't reach the page; check the field"*. Accepted input
  dropped by a failed/superseded focus also marks undelivered input. The next
  Hand back is refused with *"Some input didn't reach the page — check it,
  then hand back again"*; a second explicit press acknowledges it. A fresh
  successful re-type clears the flag, but already-queued successes do not.
  Decline is never blocked by this warning; the 2 s drain bound still applies.
- **Logging.** The takeover ws handler logs the message **type only**. Typed
  text, key payloads and `Input.insertText` params never reach a log record at
  any level, and nothing is written to disk. The takeover socket, raw-CDP
  upstream, extension relay, and both facade WebSocket legs use dedicated
  loggers clamped to INFO so enabling root DEBUG cannot dump command/event
  bodies. The E2E launches a daemon at root DEBUG (the serve CLI's `-v` flag
  does not do that), commits a whole unique marker, performs a guarded field
  read and a suggestion request echoing it, and scans logs plus state/runtime
  files with `grep -r` before and after session shutdown.

### 4f. Where typed text goes: focus verdict + focus watch (#155 review outcome)

Text goes to whatever the remote page has focused (`Input.insertText`), so
the daemon has to keep that equal to the field the user tapped:

- **After a tap on an editable rect:** Chromium hit-tests the point
  (`DOM.getNodeForLocation`; frames, transforms and shadow DOM included), and
  `FOCUS_VERDICT_FN`, called on that node, compares its field (exact native
  control, label control, editing host, `role=textbox`) with the deepest
  focused element. The verdict is `match`, `mismatch` or `unknown`. Only
  `match` lets text follow. A verified `mismatch` refuses the Keyboard
  fallback until a new tap succeeds. Only `unknown` (for example a
  cross-origin frame) offers the explicit Keyboard fallback (E3).
- **Focus watch (in the editables isolated world):** a verified tap, a plain
  tap or a Keyboard bind captures the focused element. Before every insert
  or key, focus must still be on it. A focus change within 1 s after our own
  input started is followed: phone Tab, and OTP boxes that jump on their own,
  synchronously or via `setTimeout`. Any other change revokes the binding
  ("Focus moved; tap the field again"), and already accepted text counts as
  undelivered. This covers a desktop user pressing Tab and a page moving focus
  later.

**Accepted residual (Q29: a convention, not a guarantee against the page).**
`FOCUS_VERDICT_FN` runs in the page's main world, so a page that wants to
can make its own verdict say `match`. Examples: replacing prototype methods,
or rearranging its DOM during the click (an element that hides on click, a
sub-pixel boundary). A focus change that lands within the 1 s follow window
of our own input is also adopted. **In those cases a page can make the
user's typing land in another field of the same page.** The text never
leaves that page or site, and the user sees it in the live view. Six review
rounds kept finding new layouts of this kind. Rather than keep chasing them,
we stopped here; an oracle reviewed that decision. Vault fills (#157) add
their own guards on top: no fill on an unverified (Keyboard) binding, and a
plaintext confirmation before a password goes into a non-password field.

### 4g. Vault fill on the takeover page via secretary (#157, slice 6)

The takeover page's **Vault** panel searches the local secretary catalog and
fills one field of the currently focused remote field. Everything rides the
same pending gate and the same `PageChannel`; no backend branching (ADR-0003).

- **Catalog only, never values.** `approved-secret list --json` returns
  `{items:[{name,description,fields,created_at}]}`; searching is a
  case-insensitive substring over name + description. The daemon stores only
  the returned field *names* per handoff, to validate a later fill request.
- **Binary resolution.** `approved-secret` is resolved to an absolute path from
  config `secretary_bin` or `BD_SECRETARY_BIN` (strict: an explicit but missing
  path fails closed), else `PATH`, else `~/.local/bin/approved-secret`. The
  last fallback keeps it working under a LaunchAgent/systemd PATH that omits
  `~/.local/bin`. `browserwright-daemon install` stores an absolute path in the
  service argv when one is configured or found (and `install --force` without
  the flag carries it, like the takeover flags); when nothing is found it
  stores nothing and the runtime falls back to `PATH` plus `~/.local/bin`.
  Missing → the Vault panel says
  "secretary (approved-secret) isn't installed or configured on this machine";
  the rest of the page is unaffected.
- **Fixed exec cwd.** Every `exec` runs with cwd = the daemon state dir
  (`BS_HOME`, default `~/.browserwright`). Secretary keys grants by
  (caller, client, repo, item, field), where repo is the caller's cwd git
  origin or `local:<path>`; a fixed directory makes grants reusable regardless
  of how the daemon was started. The child inherits the daemon's HOME /
  XDG_CONFIG_HOME; no new secretary client is registered.
- **Constant argv.** For an item/field/site the argv is exactly
  `<abs approved-secret> exec --reason "browserwright handoff: fill
  <item>.<field> into <domain>" --item "<item>"
  <field>=BROWSERWRIGHT_VAULT_VALUE -- <sys.executable> -I -m
  browserwright.daemon.vault_child`. It never contains the value, a socket
  path, or a per-fill token: secretary notifies the Owner with the full argv
  the first time a given command runs against an item, so an argv that changed
  every fill would ping the phone on every fill. The alias must avoid
  secretary's reserved prefixes (`BW_`, `SECRETARY_`, `SENV_`, `WMILL_`,
  `FNOX_`, `MISE_`, `APPROVED_SECRET_`) and its `PATH`/`HOME`-style reserved
  names.
- **Value channel = stdin + one-shot Unix socket.** The daemon creates a
  private 0700 directory under `XDG_RUNTIME_DIR` (fallback: the state dir) with
  a Unix listener at a random name, and mints a random token. It writes
  `"<socket path>\t<token>\n"` to `approved-secret`'s **stdin** and closes it.
  (Stdin is the only inherited descriptor: the secretary wrapper uses
  `/usr/bin/env -i` and Bun's spawn keeps 0/1/2 only; arbitrary extra fds and
  custom env vars do not reach the child.) `vault_child` reads the injected
  value from `BROWSERWRIGHT_VAULT_VALUE`, connects, sends
  `token + "\n" + value`, and exits. The daemon accepts exactly one connection
  with the matching token, rejects wrong-token and later connections without
  reading further, holds the value in memory, closes and unlinks the listener
  and directory, then inserts through #155's FIFO insert path. On the fill
  deadline the daemon cancels every registered connection task, closes every
  writer, closes the listener, then removes the directory, in that order and
  without waiting for the peer. The connection callback registers its task and
  writer as its first statements, before any await; a callback accepted at the
  deadline sees the closed flag and closes without reading. A timeout (exec's
  ~100 s + slack) therefore cannot be extended by an open client.
- **One exec per tap, no auto-retry.** A fill tap starts exactly one `exec`
  (a running fill blocks a second). States shown on the page: `waiting`
  ("Waiting for your approval in Telegram…"), `pending-approval` on exit 75
  (approve the latest card with a time window, then tap **Retry**; Retry is a
  new user tap and starts a new exec — secretary creates a new card per run,
  so the daemon never loops), `filled`, and `error` naming the exit code.
  stdout/stderr are captured but never parsed, logged, or shown (they may echo
  the value); only the exit code is logged.
- **Binding contract.** A fill carries the requesting viewer's current #155
  `bindingId`/`targetId`/`focusGen`. Stale or non-owned requests are rejected
  *before* any exec/card. The fill waits for that binding's focus tap to
  finish with a `match` verdict; a Keyboard-only binding (no tap coordinates)
  and a mismatch/unknown verdict get no exec and no card, only a note asking
  the user to tap the field. A failed tap rejects without a card. If the
  binding goes stale while exec waits, the value is discarded without
  insertion and the page says "Focus moved while waiting; tap the field and
  fill again". A failed insert sets #155's undelivered flag (the next
  Hand back is refused once with that notice).
- **Final focus proof.** A binding stores the viewport coordinates of its
  accepted tap. Immediately before the FIFO's `Input.insertText`, a vault
  insert re-runs #155's `FOCUS_CHECK_JS` for those coordinates: if focus moved
  to another field (Tab, a page script) while approval was pending, the value
  is discarded and the same "tap the field and fill again" message is shown.
- **Plaintext confirmation.** "Fill password" runs directly only when the
  focused element is `input[type=password]` (checked by reading the `type`
  attribute only, never the value). Any other focused field shows
  "This field will show the password in plain text. Fill anyway?" and
  nothing runs until the user taps **Fill anyway** (the retried `vault-fill`
  carries `confirmPlaintext: true`). Unknown/cross-origin focus is treated as
  a non-password field.
- **No insertion after handoff end.** The FIFO worker checks that the handoff
  is still pending immediately before every insert (typed text and vault
  values), and the transport re-checks at the wire. `PageChannel.send` takes an
  optional `guard`; both adapters call it synchronously as the very last step
  before the socket/relay write, with no await after it, and raise instead of
  writing when it returns False. Inserts pass
  `guard=lambda: handoff is pending and binding is current`. The state-change
  hook freezes input admission, purges queued vault inserts (resolving their
  fill receipt), and only then awaits cancellation of the exec task; the live
  view's stop drains any remaining queue.
- **Metadata echo scrubbing.** A page can copy a field's value into its title
  or URL (hash), and those strings appear in outgoing takeover messages/pages.
  The exact filled values live on the **Handoff record** (daemon memory only,
  dropped when the registry prunes the handoff). One scratch function runs at
  the send boundary on every ws text payload (tab, tabs, state, final,
  editables, dialog, all of them) and every HTTP page (pending list, handoff
  page, ended page, `/api/handoffs`). A field is replaced whole when it
  contains a value raw, after `urllib.parse.unquote`, or after
  `unquote_plus`: a URL becomes its origin plus `/•••`, any other string
  becomes `•••`. Matching therefore covers `encodeURIComponent` and form
  encoding of values containing `/`, `!`, spaces and `+`. A viewer that
  reconnects during hand-back gets the same scrubbed `state`. This does not
  depend on the live view. Typed text is not covered by this scrub (out of
  scope for #157) and has the same page-echo exposure.
- **Endpoints only while pending.** `{"type":"vault-search","query"}` →
  `{"type":"vault-results","items":[…]}` and
  `{"type":"vault-fill","item","field"}` → `{"type":"vault-status","state",…}`
  are ws messages, so they inherit the central pending gate. Ending the
  handoff cancels running search/fill tasks and kills the exact process group
  the daemon started (no later insertion). One fill at a time per handoff.
- **Search pre-fill and field choice.** Opening the panel searches keywords
  derived from the shown tab's domain (registrable label without TLD/`www`;
  e.g. `accounts.google.com` → `google`, `github.com` → `github`); the user can
  edit the query. Items offer their field names; `username` and
  `password` are highlighted. A fill goes into whatever remote
  field the last tap focused — no URL/site check, per spec.
- **Panel text.** The panel shows the current domain prominently and: "Approvals
  aren't tied to this site: an approved item can be filled on any site during
  its approval window." Grants are keyed by item/field/caller, not domain; the
  domain in the reason is text only.
- **Secrecy scope (Q29).** The daemon's memory does see the plaintext (it must
  call `Input.insertText`); the guarantee is that the value never enters the
  chat, any log record, or any file — including the child's stdout/stderr and
  the takeover state/runtime/cache dirs. Logging is message types and exit
  codes only.

## Consequences

- Agents never wedge the executor waiting for a human and never lose `state`
  across long logins.
- Exposing the takeover UI on a tailnet cannot expose `/cdp`, `/control`, or
  `/exec`.
- Every new Playwright API added in an upstream upgrade is blocked by default
  until explicitly classified in `repl/handoff_guard.py`.
- `AuthWall` and `Captcha` `[fix]` lines direct agents straight to `handoff()`.
- Creating a handoff fires at most one Bark push (#154) via the registry's
  `on_created` hook — an idempotent re-`start` of a pending handoff sends
  nothing. The daemon sends it in the background, so `handoff.start` never
  waits on push latency. The Bark endpoint embeds the device key and is never
  logged; a missing endpoint only logs one warning and the handoff proceeds.
