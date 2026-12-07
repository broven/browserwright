# 审查踩坑清单

reviewer 审本仓库的 diff 时逐条对照。每次返工或事故后，把根因追加一条。

- teardown 里临时打开的连接（如 `CdpUpstream.end_session` 冷路径的短连接）：清理用的 `try/finally` 必须紧接在成功 `open()` 之后，覆盖后面所有 enumerate / close 以及取消（deadline 到期）路径，不能只包住关 tab 的循环，否则取消时 websocket / reader / heartbeat 泄漏。（#150 审查返工）
- E2E / dev daemons must isolate XDG_CACHE_HOME, not just XDG_RUNTIME_DIR: the startup orphan sweep SIGTERMs live Chrome found via SingletonLock in the shared profiles/bs-s* dir. (#152 review rework)
- HandoffActive (and any control exception) must never be classified as 'tab gone' by liveness probes or trigger a rebind; E2E must run several blocked/read calls back to back. (#152 review rework)
- Takeover watcher / shown-channel switches must check who owns the underlying resource: on extension the screencast is per tab (two channels share it), and on raw CDP a pending JS dialog belongs to the session that saw it; fake channels can't prove either lifecycle. (#153 review rework)
- When a PageChannel changes role (watcher ↔ shown screencast), keep cleanup ownership and the event subscription across every await of the switch; regressions must cover cancel during stopScreencast, a dialog closing during the membership query, and a tab with a pending dialog leaving the session. (#153 re-review)
- A takeover live-view switch must invalidate the old shown channel *before* its first await (taps/navigation for a tab being switched away from must not land), re-check the reason for an auto-switch right before committing, announce a dialog exactly once, and treat a failed `startScreencast` as retryable rather than leaving a committed channel without a stream. (#153 final review)
- Watcher-arming retries must not treat `start()` returning as success: confirm the armed instance is still held by the manager (a concurrently failing first viewer can retire it). And a reply that an older executor may interpret must never leave it locked: when a handoff ends during arming, advance the session's stamp generation after replying. (#153 final review)
