# Attached CDP sessions open and own their own tabs

Status: accepted and implemented (2026-12-07) by #150 (1.0 slice 1, breaking).

## Context

In `cdp --attach`, multiple agents (or an agent alongside a user) can attach to
the same running browser — a shared container Chrome, a remote desktop browser,
or a profile managed outside browserwright. Before 1.0, `CdpUpstream` treated
the entire browser instance as the session's workspace regardless of `owner`:

- `CdpUpstream.list_tabs` and `get_targets` returned every page target in the
  browser;
- `CdpUpstream.target_belongs_to_session` returned constant `True`;
- `CdpUpstream.current_page` and client-side `resolve_current_target` fell back
  to `tabs[0]` of the whole browser;
- `CdpUpstream.end_session` was a no-op for attach-owned sessions and left
  every tab the agent opened behind.

As a result, two agents attached to the same Chrome both fell back to `tabs[0]`
and drove the exact same page (often a tab the user already had open), stealing
each other's navigations and leaving orphaned tabs behind when their sessions
ended.

## Decision

1. **Per-session owned-target set on attach-owned `CdpUpstream`.** Ownership is
   a property of an attach-owned adapter (`owns_browser=False`). Each such
   adapter keeps an in-memory `_owned_targets: set[str]`. Create-owned
   (`cdp --create`, `owns_browser=True`) and `extension` sessions are unchanged.
2. **How the set grows and shrinks:**
   - Targets the adapter itself creates (`open_tab`, including the empty-set
     path of `current_page`).
   - Targets downstream CDP clients create through the `/cdp` raw passthrough
     (e.g. Playwright's `context.new_page()`): the facade's raw-CDP bridge
     sniffs `Target.createTarget` requests and their matching responses'
     `result.targetId` without rewriting any frame, and reports them via the
     `Upstream.note_owned_target(target_id)` protocol method. The hot path
     avoids JSON parsing unless a client frame contains `"Target.createTarget"`
     or a create request id is pending.
   - Popups opened from owned tabs (`window.open`, `target="_blank"`),
     transitively: `Target.targetCreated` / `Target.targetInfoChanged` events
     (and `Target.getTargets` enumerations) whose `targetInfo.openerId` is
     already in `_owned_targets` are absorbed into the set.
   - `Target.targetDestroyed` and `close_tab` remove the target id.
3. **Never adopt an unowned tab.** For attach-owned sessions, `list_tabs`,
   `get_targets`, and `target_belongs_to_session` are scoped to
   `_owned_targets`, and `current_page` never returns an unowned target — an
   empty owned set always calls `open_tab("about:blank")` instead of adopting
   `tabs[0]`.
4. **Shared default browser context.** Tabs are still created with plain
   `Target.createTarget` and **no** `browserContextId`. Attached sessions on
   the same browser continue to share cookies, localStorage, and sign-ins, in
   the spirit of [ADR-0005](0005-extension-shares-login-state.md): isolation is
   over *attention* (which tabs belong to this session), not *identity*.
5. **Teardown closes only owned tabs.** `CdpUpstream.end_session` for attach
   closes every live target in `_owned_targets` via `Target.closeTarget`
   (bounded by the caller's deadline), reports them in `closed: [...]`, and
   leaves the external browser, user tabs, and sibling sessions running.
6. **Daemon restart reseeds from `runtime.current_target_id` only.** The owned
   set is in-memory only; no new durable ledger field is added. When an attach
   upstream opens, it reseeds `_owned_targets` from the ledger's existing
   `runtime.current_target_id` if that target is still alive, plus any live
   targets whose `openerId` chain leads back to it.

## Considered options

- **One `BrowserContext` per session (`Target.createBrowserContext`).**
  Rejected: a separate `BrowserContext` isolates cookies and storage, which
  breaks shared sign-ins on an attached browser — the whole reason to attach
  to an already-logged-in browser (same principle as ADR-0005).
- **Persist the owned-target set in the session ledger.**
  Rejected: `ledger.runtime` is a best-effort cache, not an authoritative
  mirror of live browser state (`CONTEXT.md` *ledger* trap; ADR-0009). Keeping
  a durable tab list invites stale-id drift across crashes and external closes.
- **Keep adopting `tabs[0]` (the pre-1.0 behaviour).**
  Rejected: two attached agents on one browser collide on the same tab and
  clobber any pre-existing user tab.

## Consequences

- **1.0 breaking change:** callers that relied on `cdp --attach` silently
  driving an already-open tab on the browser now get a fresh tab owned by the
  session, and `session end` closes the tabs that session opened.
- **Daemon-restart limitation:** tabs opened before a daemon restart other than
  `runtime.current_target_id` and its live `openerId` descendants are no longer
  attributed to the session after restart — they will not appear in `tabs()`
  and will not be closed by `session end`.
- **Uniform verb shape (ADR-0003):** all scoping lives inside `CdpUpstream`
  and the `Upstream` protocol (`note_owned_target`); downstream code and verb
  handlers keep zero backend branches.
- **No tab groups on CDP:** `cdp` sessions still never create or simulate
  Chrome tab groups.
