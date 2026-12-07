# Session Workspace Architecture

This document is the short, load-bearing reference for browserwright's session
workspace model. Read it before changing session routing, backend selection,
tab creation, cdp-surface behavior, or teardown semantics.

## Core Model

A browserwright session is the browser workspace assigned to one code agent. The
session id is the isolation key that travels through the Layer 2 CLI, daemon
the daemon endpoint's three surfaces, and the ledger. A session's backend is chosen at
`browserwright session new` time and is immutable for the life of that session.

There is one global daemon behind one TCP endpoint (default
`http://127.0.0.1:19990`, ADR-0011). The
daemon serves multiple sessions at once and routes each explicit session by
reading the ledger record for that session. Do not reintroduce per-session
daemon names, `BD_NAME`, or backend selection based on client environment once a
session already exists.

The word "workspace" is backend-specific:

| Backend | Session workspace | Isolation boundary | Tab group usage |
|---|---|---|---|
| `extension` | One Chrome tab group inside the user's real Chrome | The set of tabs in that group only | Required: exactly one group per session |
| `cdp` create | One daemon-owned Chrome instance/profile for that session | The browser instance/profile | Never create or simulate tab groups |
| `cdp` attach | The session's owned tabs (opened tabs + transitive popups) in an externally-owned browser, sharing its default context | That session's owned target set (ADR-0017) | Never create or simulate tab groups |

## Executor Ownership

Each session has at most one resident executor process, and that executor is
the session's only Playwright controller. Browser-driving `-e` code, CLI tasks,
inline `run_task()`, and userscript verification must reuse its live
`page`/`context` instead of opening a second cdp-surface connection.
Requests are FIFO; there is no second executor running concurrently inside one
session. Explicit `context.new_page()` remains the intentional way for that one
controller to create another tab.

A daemon replacement is a handoff, not executor teardown. The replacing
process writes a short-lived pid/start-time marker before SIGTERM; graceful
shutdown leaves resident executors alive, and the replacement adopts only
discovery records whose pid fingerprint, socket, and executor id validate.
Their Python `state` survives and Playwright reconnects on the next call. A
real `daemon stop`, request deadline, `reset`, or session end still reaps the
executor deliberately.

Cold binding has one authoritative target: the target resolved and persisted by
the agent/session path. Playwright may need time to materialize its matching
`Page`; wait for that exact mapping and fail with a retryable bind error if it
does not appear. Never use `context.pages[0]` or `context.new_page()` as an
implicit fallback, because that splits the ledger target from the executor's
page and can create duplicate user-visible tabs.

Expect to retry the first bind: on a fresh session the first browser call
frequently returns `PageBindTimeout` (retryable) — retrying the same command
succeeds.

The executor request deadline — the caller's **call deadline**, `-e --timeout`
(default 90s; ADR-0014) — is fail-stop. When it expires, Browserwright
flushes a terminal response, terminates that exact executor instance (including
its Playwright driver), and waits for daemon-confirmed process death before the
CLI returns. The caller sees `DeadlineExceeded` (`scope="call"`, exit code 7);
`terminal_reason="deadline_exceeded"` stays an internal signal that tells the
client to reap the executor. Browser tabs survive, but executor `state` is lost, Python
`finally` blocks are not guaranteed, and webpage side effects are not rolled
back. A Playwright call that runs out of its own timeout raises Playwright's
own `TimeoutError` inside the code (browserwright does not patch Playwright);
uncaught, the executor reports it as `OperationTimeout` (`scope="operation"`,
exit code 8). It is an ordinary request error and does not recycle the
executor. The classification
is by the clock, in `_Worker.submit`: a call that fails once its deadline has
run out is `DeadlineExceeded`, whatever it failed with, so a Playwright timeout
or a relay command that lands at or after the deadline can never surface as
exit 8.

`reset()` is also terminal for its current code request; statements after it do
not run. Both `reset()` and `browserwright session reset <id>` use the same
tab-preserving executor recycle model. The next browser command cold-starts one
fresh executor and rebinds the ledger target.

## Extension Backend

The extension backend connects to the user's real Chrome through the unpacked
extension relay. It simulates a browser-level CDP connection over a shared
browser, so a session's workspace must be represented by a Chrome tab group.

Hard invariants:

- One extension session owns at most one Chrome tab group.
- Every tab opened, attached, discovered, or created for that session must stay
  inside that session's group.
- Probe tabs and real user-work tabs are not separate workspaces; they belong to
  the same group.
- **Sessionless raw CDP clients get an auto group (ADR-0010):** a cdp-surface
  connection without `?session=` still owns exactly one private tab group
  (`<label>-BWauto-<hex>`, `?label=` sets the prefix) and is scoped to it —
  it can only see/operate its own tabs. The group is created on first use and
  torn down when the connection closes (ws heartbeat + a 15-min orphan reaper
  back that up). Never reuse a sessionless connection to reach someone else's
  tabs.
- `runtime.group_id` in the session ledger is durable state, not a cosmetic
  label. It lets the daemon recover the same group after restart — as a
  *candidate*, never as proof.
- A session's group is identified by its **title** — `<name>-BW<sid>`
  (ADR-0009). We write it when the group is created and Chrome restores it
  with the group, which makes it the one anchor that is both ours and survives
  a browser restart. In-process relay state caches the numeric id Chrome
  currently uses; a tab-creation path refreshes from that cache first, then
  falls back to the title lookup.
- There is no second anchor. The numeric groupId is Chrome's handle (recycled
  across restarts, dropped when the group empties) and the ledger no longer
  mirrors it. The visible `-BW` token is what makes a title match structurally
  unable to land on a user-created group.
- **Accepted assumption: titles do not change.** A user who renames the group
  takes it out of the session by that act — we stop finding it and treat it as
  gone, without warning or retry.

The extension backend does not isolate cookies, localStorage, IndexedDB,
extensions, downloads, or the Chrome profile. All extension sessions share the
user's normal Chrome profile. Tab groups isolate only tab membership and the
daemon's session-scoped visibility — for ledger sessions AND auto groups
(ADR-0010) alike.

`--name` is a required human label. For extension sessions it becomes the Chrome
tab group title, but it is not the identity key. Names need not be unique; the
session id and numeric `group_id` are the stable keys.

## CDP Backend

The `cdp` backend talks to a real browser-level CDP endpoint. Its workspace is
the browser instance, not a tab group. Two ways in, distinguished by `owner`:

- **`cdp --create`** (create-owned) — the daemon lazily launches and owns an
  isolated Chrome for the session on the port recorded in the ledger workspace.
  Ending the session tears down that daemon-owned browser.
- **`cdp --attach=<port|url>`** (attach-owned) — the daemon connects to a
  browser someone else owns. See the next section; ending the session must not
  close it.

Hard invariants:

- Do not create Chrome tab groups for `cdp` sessions.
- Do not use the extension tab-group model as a substitute for browser-level
  isolation here.
- Do not make `cdp` session routing depend on the shared extension relay.
- `--name` is only a session label for `cdp`. It is not a Chrome tab group title.

## Attaching An External Browser

`cdp --attach=<port|url>` binds a session to a browser the daemon did not
launch. The endpoint is **per-session**, recorded in that session's ledger
`workspace`:

| what you pass | `workspace` | resolved by |
|---|---|---|
| `--attach=9222` | `{"port": 9222}` | `/json/version` on `127.0.0.1:9222` |
| `--attach=ws://…` / `wss://…` | `{"url": "…"}` | used verbatim — no parsing, no rewriting |
| `--attach=http://…` / `https://…` | `{"url": "…"}` | `/json/version` at that URL |

A `ws(s)://` endpoint is passed to Chrome byte-for-byte on purpose: cloud and
anti-detect browsers embed reusable tokens in the URL, and any normalisation
would invalidate them. That also makes the record credential-bearing — the
ledger is `0600`, and every path that prints an endpoint redacts it.

Such a session is **attach-owned** with **per-session tab ownership**
(ADR-0017):

- A session never adopts a tab it did not open (neither the user's existing
  tabs nor a sibling session's tabs). On first use it opens its own tab via
  `Target.createTarget` in Chrome's default browser context (no
  `browserContextId`), so multiple attached sessions on the same browser keep
  sharing cookies, localStorage, and sign-ins.
- The session's owned-target set lives in memory on its `CdpUpstream` adapter
  and includes: (1) tabs created by the adapter (`open_tab` / `current_page`),
  (2) tabs created by the session's Playwright client through `/cdp`
  (`context.new_page()`, observed via a read-only `Target.createTarget` sniff
  in `facade.py`), and (3) popups opened from owned tabs (`openerId` chain,
  transitively). `list_tabs`, `get_targets`, and `target_belongs_to_session`
  are scoped to this set.
- **Daemon restart limitation:** the owned-target set is in memory only (no new
  durable ledger field). After a daemon restart, re-opening the upstream
  reseeds the set from the ledger's `runtime.current_target_id` if that target
  is still alive, plus any live targets whose `openerId` chain leads back to
  it. Other tabs the session opened before the daemon restarted are no longer
  attributed to it — they will not appear in `tabs()` and will not be closed
  on `session end`.
- Ending the session reaps the executor, closes **only** this session's owned
  tabs (`Target.closeTarget`), and closes the daemon's own websocket, leaving
  the external browser, user tabs, and sibling sessions running.

Hard invariants:

- Do not create Chrome tab groups for `cdp` sessions, and never pass a
  `browserContextId` to isolate cookies on `cdp --attach`.
- Never adopt an unowned tab on `cdp --attach` (`current_page` and
  `resolve_current_target` must open a fresh tab when the owned set is empty).
- The unified tab-lifecycle verbs (`openBackgroundTab` / `closeTab` /
  `recoverSession` / `attachActiveTab` / userscript) run their **raw
  browser-level CDP** implementation (`Target.createTarget` / `closeTarget`,
  etc.). `cdp` is not the extension relay; never route it through the
  relay-callback synthesis. The discriminator is `Router._raw_cdp_backend`
  ("backend is not `extension`"), never a name check.
- Ending an attach-owned session must close only its own targets and must not
  close the external browser. Browser safety holds through one data dependency
  inside `CdpUpstream`: `_launch_browser` is the only writer of `browser_pid`,
  it runs only when `owns_browser` (the ledger's `owner == "create"`) is true,
  and every kill path is gated on `browser_pid is not None`.

### Driving N external profiles

One daemon, N sessions — each with its own endpoint and its own
`UpstreamContext`:

```bash
# profiles: "ws://127.0.0.1:8080/api/profiles/<id>/cdp" per anti-detect profile
i=0
for ws in "${PROFILE_WS_URLS[@]}"; do
  sid=$(browserwright session new --backend=cdp --attach="$ws" --name="profile-$((++i))")
  browserwright -s "$sid" -e '...'
done
```

The shared backend the daemon was started with is irrelevant here: a `cdp`
session routes to its own context regardless, so the ordinary
extension-backed daemon hosts these alongside the user's real Chrome.

> **This replaced an N-isolated-daemons fleet.** Until #38 the endpoint came
> from the process-global `BD_CDP_WS` / `BD_CDP_URL`, so one daemon could reach
> exactly one external browser, and N profiles meant N daemons each with its own
> `XDG_RUNTIME_DIR`, `--facade-port` (its endpoint) and endpoint variable. If you find that
> recipe anywhere, it is stale — those variables are no longer read at all.

This is the substrate for the probe→site-memory→batch pattern: an Opus probe
session `remember()`s a playbook on one profile; Sonnet batch sessions
`load_site_skill()` and replay it on their own profile.

## Routing And Facade

Layer 2 calls and daemon IPC carry `session_id`. The daemon resolves the
session record, reads its immutable backend, and chooses the correct upstream
context:

- `extension` sessions use the shared daemon context.
- `cdp` sessions use a per-session `UpstreamContext`, created lazily from the
  ledger record.

The endpoint's **cdp surface** (what the retired term *facade* named) has
backend-specific behavior:

- For `cdp`, it is a byte-for-byte browser-level CDP
  passthrough to the session's real Chrome / external CDP endpoint.
- For `extension`, it is a synthesis layer over the extension relay. It
  maps browser-level CDP concepts onto the session's tab group and must refresh
  group state before creating targets.

The extension synthesis exists only because the extension relay is not a native
browser-level CDP server. Do not copy that synthesis into `cdp` paths.

## Teardown

Ending a session follows ownership:

- Extension sessions close the session's agent-owned tabs/group but leave the
  user's real Chrome running.
- `cdp` create-owned sessions close the daemon-owned Chrome.
- `cdp` attach sessions close only the tabs owned by that session (tabs it
  opened plus their transitive popups, bounded by the teardown deadline) and
  leave the external browser, user tabs, and sibling sessions running
  (ADR-0017).

Executor cleanup is separate from browser ownership and may run for any session.

There is one teardown entry point, `Daemon.end_workspace`, used by `endSession`
and auto-prune alike. It calls the session's adapter (`Upstream.end_session`),
which applies the rules above; a per-session (`cdp`) context then closes its
own connection within the same deadline and is dropped. No caller outside the
adapters branches on backend or owner to decide what teardown does.

`endSession` is an **initiate-then-join** verb (issue #32), not a synchronous
request/response verb: its worst case (serial tab closes over a cold extension
reconnect window) outlives any caller's timeout, so the daemon returns at the
**initiate boundary** — after the bounded fast phase (clients revoked,
executor reaped and confirmed dead, phase `terminating`) — and the workspace
teardown keeps running as a daemon-side task under the same per-session lock,
bounded at **60s** (ADR-0009). The callers above it are sized to strictly
exceed that (daemon CLI 70s, Layer 2 80s) so none of them can time out while
the teardown is still running — the original symptom this contract fixed. The caller **joins** by re-issuing `endSession`, which
blocks until the teardown finishes and returns the final result; the CLI
(`session end`) does initiate → progress-printed join → final result, and
`browserwright-daemon ps` exposes the per-session phase so a slow teardown is
distinguishable from a hung daemon.

The atomicity #33 bought is preserved: the `terminating` phase + a pending
marker are published before the lock is released, so a queued/retried
`ensureExecutor` is refused from the initiate moment, never between reap and
tombstone. A failed/partial teardown flips the phase back to `active` and
installs no tombstone, so `endSession` retries resume (extension retry anchors
are written before the first destructive browser write).

**Daemon-death recovery (issues #40 and ADR-0013):** the daemon supervises the executor, so
all of the above assumes a reachable daemon. When the daemon is unreachable,
`session end`/`session reset` fall back to a daemon-independent local reap:
Layer 2 reads the executor's on-disk discovery record (pid + start-time
fingerprint — the same graded TERM→KILL discipline as the daemon's startup
orphan sweep) and reaps the executor itself. `session end` then force-drops
the ledger entry when the executor is provably gone (reaped locally, dead, or
absent) instead of keeping it "for retry" forever — a retry against an
unreachable daemon can never succeed, and the orphan otherwise blocks the
next bind with a CDP attach conflict. The workspace is NOT torn down on this
path (no daemon to close tabs/Chrome), which the CLI's success message says
explicitly. When the daemon IS up, its teardown stays authoritative and the
#32 retry/join semantics are unchanged. On boot, a daemon adopts a live,
fingerprint-verified executor record rather than reaping it; later
`kill-executor`/`endSession` can still terminate that adopted process without a
`Popen` handle using the same fingerprint guard.

## Common Mistakes To Avoid

- Treating tab groups as the universal session workspace. They are extension
  only.
- Creating a second extension tab group when Playwright cold-starts after an
  agent-path probe.
- Assuming extension tab groups isolate login/storage. They do not.
- Using `--name` as a durable identity key. Use `session_id`; use numeric
  `group_id` for extension group recovery.
- Letting a stale cdp-surface-cached group id decide where to create a tab. Refresh
  from relay memory and ledger before tab creation.
- Closing an attached browser on `session end`.

## Related Files

- `src/browserwright/session_create.py` creates ledger records and preserves
  backend-specific ownership rules.
- `src/browserwright/session_registry.py` stores immutable session backend
  metadata and runtime state.
- `src/browserwright/session_runtime.py` persists current target and extension
  `group_id` runtime data.
- `src/browserwright/daemon/server/daemon.py` routes sessions to the shared
  context or per-session `cdp` contexts, and owns the one teardown entry point.
- `src/browserwright/daemon/server/upstream_context.py` builds a context from a
  ledger record (the only backend → adapter map) and holds the backend-agnostic
  lazy-open / close etiquette.
- `src/browserwright/daemon/server/upstream.py` declares the `Upstream`
  protocol and implements `CdpUpstream`, including the create-owned Chrome
  launch/kill.
- `src/browserwright/daemon/server/facade.py` is the endpoint server: it routes
  `/cdp`, `/control` and `/exec` clients.
- `src/browserwright/daemon/server/facade_extension.py` implements the
  extension-only Playwright synthesis layer.
- `src/browserwright/daemon/server/extension_upstream.py` and
  `src/browserwright/daemon/server/relay.py` own extension tab/group state,
  and the adapter owns the relay's hello/closed/Target lifecycle events.
