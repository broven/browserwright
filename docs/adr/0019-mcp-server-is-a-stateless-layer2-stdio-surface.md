# The MCP server is a stateless, zero-dependency Layer 2 stdio surface

Status: accepted and implemented (2026-12-14).

## Context

Code agents and orchestration hosts (`pi` codemode, Magpie `run_code`, Claude
Code MCP Tool Search / Code Mode, and external suspendable behavior-tree
engines such as `cotree`) increasingly compose multiple MCP servers in a single
JavaScript/TypeScript execution turn. Driving browserwright from those hosts
through shell invocations of `browserwright -s <sid> -e <python>` forced
JS-wrapping-Python-wrapping-JS string templates, brittle stdout JSON markers,
and manual `recover` string-matching.

Three architectural alternatives were weighed:

1. **Embed a behavior-tree engine or host-side Code Mode wrapper inside
   browserwright** (e.g., expose only `search` + `run_code` or build a Python
   site-tree runtime replacing `site-skills`).
2. **Mount an HTTP MCP endpoint inside the Layer 1 daemon** (or couple session
   lifetime to the MCP process so sessions auto-close on EOF).
3. **Import the official Python `mcp` SDK** (bringing in `pydantic`,
   `starlette`, `uvicorn`, `sse-starlette`, and `anyio`).

## Decision

### 1. Pure browser substrate in Layer 2 (`browserwright mcp`, stdio)

- Browserwright exposes a standard **Layer 2** stdio MCP server via
  `browserwright mcp`, talking exclusively to the existing global daemon
  endpoint (respecting `--daemon-url` / `BW_DAEMON_URL`, never opening raw CDP
  sockets, never moving Layer 2 primitives into Layer 1).
- Code Mode (tool search, cross-server JS orchestration) belongs to the host;
  growing behavior trees and site knowledge belong to external engines such as
  `cotree`. Browserwright's MCP surface exposes **only** the browser substrate
  (22 structured tools across session lifecycle, navigation/interaction,
  observation/tabs, human handoff, `execute`, and `search`), deliberately
  omitting `site-skills` / `memory.md` (which remain CLI-compatible) and never
  coupling to any external tree engine's directory layout.

### 2. Typed primitives + `execute` escape hatch

- Routine browser steps (`navigate`, `click`, `fill`, `press`, `wait_for`,
  `eval_js`, `snapshot`, `read_markdown`, `screenshot`, `tabs`, `switch_tab`)
  are first-class typed tools backed by the session's resident executor so JS
  hosts and `cotree` trees operate without nesting Python strings inside JS.
- `execute` stays available as an escape hatch for full Playwright Python APIs
  (network interception, downloads, frames, persistent executor `state`),
  returning JSON-serializable trailing expressions cleanly.
- `handoff_wait`, `handoff_status`, and `handoff_cancel` run directly against
  `/control` outside the executor (ADR-0018), and the stdio server dispatches
  `tools/call` concurrently so a blocking `handoff_wait` never starves
  read-only views (`snapshot`, `read_markdown`) on the same connection.

### 3. Explicit `session_id` and daemon-owned session lifetime

- Every session-scoped browser tool requires an explicit `session_id` (no
  implicit per-process default session and no `BD_SESSION` fallback). `search`
  mirrors `browserwright search` (ADR-0015): it uses an explicit `session_id`
  when supplied (leaving it open) or creates and tears down its own throwaway
  session.
- Exiting `browserwright mcp` (stdin EOF) **never** ends any session. Suspend /
  resume callers such as `cotree` exit their MCP child process on `YIELD` and
  spawn a fresh one on `resume`; keeping session lifetime in the global daemon
  lets them reconnect to the exact live tab group and resident executor.

### 4. Zero new runtime dependencies & ADR-0007 payload budgets

- The stdio transport (`src/browserwright/mcp/protocol.py`) is implemented with
  the Python standard library (~230 lines, newline-delimited JSON-RPC 2.0),
  keeping cold-start fast and avoiding heavy transitive web-framework
  dependencies.
- `snapshot` and `read_markdown` preserve the existing `PRODUCER_BUDGET`
  (8,000-char whole-line truncation with full-text spill path, ADR-0007) and
  add an optional `save_to` path for zero-bloat artifact capture; `screenshot`
  returns an MCP image block by default and omits inline base64 when `save_to`
  is set.

## Consequences

- Any MCP-capable host or external behavior-tree engine can drive browserwright
  with typed arguments and `structuredContent` + `outputSchema` without shell
  quoting or stdout markers.
- Callers are responsible for calling `session_end` (or relying on daemon idle
  pruning) just as with the CLI.
- Streamable HTTP transport is deferred until a concrete non-stdio caller needs
  it; adding it later does not change the 22-tool contract.
