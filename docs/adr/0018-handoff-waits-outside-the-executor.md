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
| **0** | `handed_back` | final URL and title of the session's front tab (read via `Upstream.list_tabs` / `current_page` before transitioning) |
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
