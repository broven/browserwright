# 审查踩坑清单

reviewer 审本仓库的 diff 时逐条对照。每次返工或事故后，把根因追加一条。

- teardown 里临时打开的连接（如 `CdpUpstream.end_session` 冷路径的短连接）：清理用的 `try/finally` 必须紧接在成功 `open()` 之后，覆盖后面所有 enumerate / close 以及取消（deadline 到期）路径，不能只包住关 tab 的循环，否则取消时 websocket / reader / heartbeat 泄漏。（#150 审查返工）
