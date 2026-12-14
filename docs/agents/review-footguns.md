# 审查踩坑清单

reviewer 审本仓库的 diff 时逐条对照。每次返工或事故后，把根因追加一条。

## 人审区域

A PR that touches any area below must be flagged in the reviewer's verdict
(`人审区域（门禁 ④）: <area> <files>`) and named in the PR's 概述. This section is
bound to gate ④ of auto-merge to `main`: a hit forbids auto-merge and moves the
PR to `Needs You` for the user to look at before merging.

- **Agent-facing CLI contract**: flags, stdout/stderr split, the error envelope
  and exit codes that agents and `pi-extension/` parse (ADR-0008, ADR-0014,
  ADR-0018 §2) — `src/browserwright/cli.py`, `src/browserwright/errors.py`
  (`exit_code`), `pi-extension/browserwright.ts`.
- **Daemon wire protocols**: the endpoint's `/cdp` `/control` `/exec` surfaces
  and verbs, the executor protocol, the extension ↔ relay messages, the takeover
  page's HTTP/ws wire format — `src/browserwright/daemon/server/listener.py`,
  `facade.py`, `verbs.py`, `exec_relay.py`, `relay.py`, `takeover.py`;
  `src/browserwright/daemon/_rpc.py`; `src/browserwright/_executor/protocol.py`;
  the message handlers in `chrome-extension/background.js`.
- **Extension permissions and store listing**: any change to `permissions`,
  `host_permissions` or other privileged keys triggers a Chrome Web Store
  re-review and changes what the user granted —
  `chrome-extension/manifest.json`, `docs/cws/listing.md`, `docs/cws/privacy-policy.md`.
- **Network security boundary**: the endpoint has no app-layer auth by decision
  (ADR-0011); loopback default bind, `facade_host` / `takeover_host` non-loopback
  opt-in, Origin validation on ws upgrades, and the takeover listener's
  allowed-host / Origin checks are the whole gate —
  `src/browserwright/daemon/config.py`, `src/browserwright/daemon/server/facade.py`,
  `relay.py`, `takeover.py`.
- **Takeover / handoff authorisation and secrets**: who may tap, type, answer a
  dialog or switch tabs on a pending handoff (membership, focus binding, the
  central pending gate), typed text and Bark endpoints never reaching logs, and
  any vault work (#157) — `src/browserwright/daemon/server/takeover.py`,
  `handoff.py`, `live_view.py`, `notify.py`,
  `src/browserwright/daemon/takeover_static/`.
- **Durable session state**: the ledger record shape and its `0600` /
  credential-redaction guarantees (attach URLs can carry tokens) —
  `src/browserwright/session_registry.py`.
- **Default ports**: 19989 relay, 19990 endpoint, 19991 takeover are coexistence
  decisions with playwriter (AGENTS.md "Related projects") —
  `DEFAULT_RELAY_PORT` in `src/browserwright/daemon/server/relay.py`,
  `DEFAULT_FACADE_PORT` / `DEFAULT_TAKEOVER_PORT` in `src/browserwright/daemon/config.py`.
- **Release pipeline and the user's global install**: publishing, trusted
  publishers (pinned to the `release.yml` filename), store credentials, version
  placeholders, and the code that replaces the machine-global daemon —
  `.github/workflows/release.yml`, `scripts/bump-version.sh`,
  `scripts/release-chore.sh`, the `upgrade-global` task in `mise.toml`, the
  `version` lines of `pyproject.toml` / `chrome-extension/manifest.json` /
  `pi-extension/package.json`, `src/browserwright/daemon/launchagent.py`,
  `src/browserwright/daemon/systemd_unit.py`.

## 架构红线

Long-lived invariants of this repo. Think-track wave tickets cite them; the
independent reviewer checks each one in the architecture pass. Specific
regression traps go in the entries below, not here.

- **Layer 2 talks to the daemon, never to the browser.** Code under
  `src/browserwright/` outside `daemon/` must not open a CDP websocket to Chrome;
  raw CDP lives in Layer 1 (`docs/architecture.md` "TL;DR rules").
- **One daemon, one TCP endpoint.** All downstream traffic, local or remote, goes
  through the endpoint's `/cdp` `/control` `/exec` surfaces; no unix sockets, no
  executor direct-connect, no per-session daemon names (`BD_NAME`) (ADR-0011,
  `docs/session-workspaces.md`).
- **Downstream never branches on backend.** Backend differences are absorbed
  inside the daemon and answered in the same shape; the daemon never picks a
  backend — the agent does at `session new`, and it is immutable for the
  session (ADR-0003, ADR-0004).
- **The session is the isolation key, per backend.** extension: exactly one tab
  group per session, bound only by its title `<name>-BW<sid>`; every tab of the
  session stays in that group; a sessionless cdp-surface connection gets its own
  auto group and sees nothing else (ADR-0009, ADR-0010). cdp: never create or
  simulate tab groups. cdp `--attach`: a session never adopts a tab it did not
  open, and ending it never closes the external browser (ADR-0017). The relay
  synthesis layer is extension-only; never route raw-CDP paths through it.
- **Users' daily Chrome is driven only through the extension relay**, never
  `--remote-debugging-port` (ADR-0001). The extension backend shares the user's
  one profile: its isolation is tab membership, never cookies or login state
  (ADR-0005).
- **One session, one resident FIFO executor.** A deadline or reset recycles that
  executor and waits for its confirmed death; it never closes the session's tabs.
  There is one caller deadline propagated end to end (ADR-0014), and recovery has
  one owner — the daemon's per-session state machine behind
  `Daemon.ensure_session_drivable` (ADR-0013).
- **Human handoff waits outside the executor**, and the takeover UI is served by
  a separate listener that never exposes `/cdp`, `/control` or `/exec` (ADR-0018).
- **Development never touches the global daemon, the global binary or the daily
  Chrome**; tests and dev daemons isolate ports, runtime/config/cache dirs and
  the Chrome profile (ADR-0012, `docs/architecture.md`).
- **The tag is the only version source.** `pyproject.toml`, the extension
  manifest and `pi-extension/package.json` stay at `0.0.0` in git; CI stamps them
  from the tag (`RELEASING.md`, `tests/skill/test_release_versioning.py`).

## 踩坑条目

- teardown 里临时打开的连接（如 `CdpUpstream.end_session` 冷路径的短连接）：清理用的 `try/finally` 必须紧接在成功 `open()` 之后，覆盖后面所有 enumerate / close 以及取消（deadline 到期）路径，不能只包住关 tab 的循环，否则取消时 websocket / reader / heartbeat 泄漏。（#150 审查返工）
- E2E / dev daemons must isolate XDG_CACHE_HOME, not just XDG_RUNTIME_DIR: the startup orphan sweep SIGTERMs live Chrome found via SingletonLock in the shared profiles/bs-s* dir. (#152 review rework)
- HandoffActive (and any control exception) must never be classified as 'tab gone' by liveness probes or trigger a rebind; E2E must run several blocked/read calls back to back. (#152 review rework)
- Takeover watcher / shown-channel switches must check who owns the underlying resource: on extension the screencast is per tab (two channels share it), and on raw CDP a pending JS dialog belongs to the session that saw it; fake channels can't prove either lifecycle. (#153 review rework)
- When a PageChannel changes role (watcher ↔ shown screencast), keep cleanup ownership and the event subscription across every await of the switch; regressions must cover cancel during stopScreencast, a dialog closing during the membership query, and a tab with a pending dialog leaving the session. (#153 re-review)
- A takeover live-view switch must invalidate the old shown channel *before* its first await (taps/navigation for a tab being switched away from must not land), re-check the reason for an auto-switch right before committing, announce a dialog exactly once, and treat a failed `startScreencast` as retryable rather than leaving a committed channel without a stream. (#153 final review)
- Watcher-arming retries must not treat `start()` returning as success: confirm the armed instance is still held by the manager (a concurrently failing first viewer can retire it). And a reply that an older executor may interpret must never leave it locked: when a handoff ends during arming, advance the session's stamp generation after replying. (#153 final review)
- An abandoned or failed live-view switch must not "restore" the previous tab from a membership snapshot taken before its awaits; leave no shown channel and let the poll re-query and re-attach. Switch-failure tests must change membership *during* the await (with the background poll disabled) and check that the healed tab actually receives `Page.startScreencast`. (#153 final review)
- A live-view heal must query membership afresh right before attaching and try every member (one unattachable tab must not block a healthy one); and the page must be told when the picture stops without a new tab (`{"type":"stream","active":false}`), because a static page sends no frames and silence alone can't drive the no-frames hint. (#153 final review)
- Put the membership re-check for publishing a shown tab at the *last* await before the switch commits (inside `_attach_target_locked`), not in each caller; a heal must not mark tabs it first sees as known (the next poll must still auto-follow them); ending a live view must not queue behind a poll's slow attach attempts. (#153 final review)
- Keep "is this tab a session member" and "has the poll already considered this tab for auto-follow" as two separate sets: dialogs and input are granted on membership, auto-follow on the other. A same-tab re-select must revoke input when the commit check finds it left; a failed membership query must publish nothing and destroy nothing. (#153 final review)
- E2E daemons must not inherit the user's `XDG_CONFIG_HOME`: it holds the real Bark endpoint (`notifyuser/endpoint`), so every test handoff pushed to the user's phone. (#153 incident)
- Test a same-tab re-select through the phone's public entry (`switch_to_session_tab`), not only the internal attach; after rejecting a tab, check both that it gets no input and that the healed tab really receives `Page.startScreencast`. Withdrawing the shown tab goes through one helper (`_revoke_shown_locked`) that also clears the stream flag. (#153 final review)
- When the shown tab is dead but membership is unknown, keep the other watchers but drop the dead tab's picture and hand-back metadata (tell the page `gone`); gap notices are one per gap. (#153 final review)
- Ids that agents pass back on the command line (handoff ids) must never start with '-' (`secrets.token_urlsafe` can): the CLI parses them as flags. (#153 E2E)
- Checking that sensitive input never reaches logs must cover every resident CDP bridge (the endpoint's websockets server/client log frame bodies at DEBUG) and browser events echoing the value, not only the direct send path. (#155 review rework)
- Input-queue regressions must make the focus-establishing tap fail and the accepted text fail separately, and assert that text never lands in the previously focused field and that undelivered input can't be silently handed back; two viewers on one handoff must not share a focus binding. (#155 re-review)
- A CDP click that succeeds does not prove the field got focus (a page can cancel mousedown): after a tap on an editable, verify remote focus before accepting text. Any failed tap/key/insert revokes the binding, a Keyboard claim can't fall back to "whatever is focused" right after a failed tap, and nothing but the explicit second Hand back clears the lost-input warning. (#155 final review)
- Async sensitive fills must re-check handoff state and the remote field at the FIFO's final send point; secrecy tests must make the page echo the value and capture websocket traffic until the final close frame. (#157 review)
- Guard "still allowed to send" at the transport's last synchronous step (no await after it); scrub secrets at the outgoing-payload boundary from state that outlives the live view, matching after URL-decoding. (#157 re-review)
- A "did the tap focus the field" check must compare the identity of the editable under the point (descending into open shadow roots and same-origin frames) with the deepest focused element, not ancestry (body or a shared host contains everything). A refusal reply may only cancel the request it answers. (#155 final review)
- Page-world-independent scripts we run in a page (focus checks, collectors) must use `Element.prototype` methods/getters (a form control named `getAttribute` shadows the method), must invert a frame's CSS scale when mapping a point into it, and must return a value rather than throw. (#155 final review)
- Prefer judging "did the tap focus the field" from the browser's own focus with a simple, reject-on-doubt rule (exact control for a native-control tap; else the focused editor contains the tapped node) over reconstructing field identity from the hit side; test exhausted nesting, editors inside frames, and fractional (untransformed) frame widths. (#155 final review)
- Never start a second X server (Xvfb/Xephyr) that shares the host's `/tmp/.X11-unix`: one picked display :0 and, on exit, unlinked the host's `X0` socket, so the user's desktop could no longer open X11 windows. Use the existing test display (`:87`). (#156 review incident)
- Let the browser do hit-testing (`DOM.getNodeForLocation`: frames, transforms, shadow DOM) instead of re-implementing geometry in page script, and keep "verifiably focused elsewhere" (mismatch) separate from "can't tell" (unknown): only unknown may offer the explicit Keyboard fallback. Fallback tests must type and assert where the text landed. (#155 final review)
- A focus re-check that runs after our own input must mark "input started" *before* the send: pages move focus inside their input handler (OTP auto-advance), i.e. during `insertText`. Focus-watch E2E needs both a page that advances on its own and a page that moves focus later on a timer started by the page, never one armed before the handoff (it fires before the tap). (#155 final)
- A focus watch must capture *before* judging the tap, combine "still focused?" with "our input starts now" in one step right before the send (no second await that can fail open), and listen for `focusin` in same-origin frames and in every shadow root on the focused chain (a move inside one shadow root never reaches the document). (#155 final bounded pass)
- Gap regressions must control JPEG receipt, decode and viewer join separately; only a frame received after the gap clears the hint — neither `visible` nor an old image's onload counts as recovery. (#156 review)
- When several awaits sit between an authorisation and the send (membership, focus watch), re-check every time-bounded authorisation synchronously right before the send; and a stale reply (attach) must never overwrite or claim a resource the other side announced meanwhile. (#156 bounded verify)
- `asyncio.wait_for(coro)` runs the coroutine as a separate Task, so a check right before it is *not* the last step before the write; await the send inline under `asyncio.timeout(...)`. When redacting a URL that contains a secret, drop the origin too if the secret is in userinfo or host; and scrub every value that leaves the daemon (including `handoff wait`'s final and the next handoff of the same session). (#157 final verify)
- An inline send needs an explicit "no budget left → don't write" check (`asyncio.timeout(0)` only fires at the next await, after the write). Each handoff snapshots the *own* filled values of earlier retained handoffs of its session (owned by it, dropped with it; only own values, so nothing chains) and also reads retained records live; every scrub fast path must consult all of them, not just this handoff's own fills. Scrub everything that can carry an echoed value: the approval reason's domain, `handoff wait`'s reason, the Bark title. (#157 final verify)
- Scrub only fields that can echo a value (reason, title, url, final), never protocol fields (`state`, ids): a vault value equal to an enum turned `pending` into `•••` and broke `handoff wait`'s exit code. A later handoff must keep its own snapshot of earlier values so pruning the source doesn't re-emit them; check every control verb that returns a reason (`list`, idempotent `start`). (#157 final verify)
- Exempt fields from scrubbing by message type, top-level path and a validated value (fixed vocabulary, number, id-shaped), never by bare key name at any depth: an editable's `type` is page data, and a client-echoed `requestId` can carry anything. (#157 final verify)
- Scrub regressions must prove both sides at once: page text is masked *and* a nested trusted routing id (a tab switcher's `targetId`) still completes a real action. (#157 final verify)
- Before publishing an entry point with no app-layer auth (the takeover page on the tailnet), prove the local target's identity and its accepted Host, the *effective* grant (parse the policy, stop on any other grant or autoApprovers entry) and the manual host approval (`approved:manual` + `configured=ready`); an HTTP 200, a policy text match or a successful API write alone is no evidence, and a failed step must never end in "Done". (#158 review)
- User-facing docs must not turn a convention into a promise: "the agent never sees the value" is false while read-only page calls work during a handoff (Q29). Check each sentence against the code path, including what happens while a step is still pending. (#158 review)
- An `approved-secret exec` is not a human approval of *this* action: an approval window lets later calls get the credential without a new card. Anything that must be approved per action (publishing an unauthenticated page, approving a host) stays a manual step, and failure tests must check what permission is left behind, not only the exit code. (#158 re-review)
- After removing a credential call, keep a test double for the credential tool that logs and refuses, so an old or regressed script can't reach the host's real secretary from a test; validate a port as one canonical number before comparing it (`019991` is 19991 to curl). (#158 third review)
- Publishing pre-checks must cover state across invocations: a background serve left from an earlier run (live again as soon as a listener comes up), and a target chosen by an env var that the next shell won't inherit (print the follow-up command with the value pinned, and test by running the printed line). (#158 fourth review)
- websockets `conn.respond()` already sets `Content-Type: text/plain`, and `Headers[...] = ...` *appends*: `pop` the default before setting your own, or every response ships two Content-Types (Chrome takes the last, Safari the first and drops the stylesheet — the handoff page rendered unstyled on iPhone). `tests/daemon/test_single_content_type.py` counts them.
- Cross-process structured payloads from the executor must never assume a loopback URL proves a shared filesystem (SSH port-forwarding breaks it) or rely on the 10,000-char truncated `console` channel for arbitrary payloads; verify shared-FS via a per-call file nonce, fall back to lossless chunked transfer, guard temp-file `unlink` across the entire lifecycle including `run_on_executor` exceptions, and serialize MCP JSON with `allow_nan=False`. (codemode-cotree MCP review)
- `flock` guards an inode, not a path: never place a cross-process lock file inside a directory that another process `rmtree`s — an opener racing before `flock` locks an unlinked inode while a later sweeper creates and locks a new inode at the same path. Keep the lock in a never-deleted sibling directory and verify `fstat(fd).st_ino == stat(path).st_ino` after locking. (#162 review)
