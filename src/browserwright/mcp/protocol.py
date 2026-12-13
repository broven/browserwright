"""Zero-dependency MCP stdio (JSON-RPC 2.0) server transport.

Speaks newline-delimited UTF-8 JSON-RPC 2.0 over stdin/stdout (MCP spec
2024-11-05 / 2025-03-26 / 2025-06-18).

Design invariants:
- The raw stdout stream is owned exclusively by this transport and written
  under a lock using strict RFC 8259 JSON (``allow_nan=False``). While tool
  handlers run, process ``sys.stdout`` is redirected to ``sys.stderr`` so
  stray prints from Layer 2 helpers can never corrupt JSON-RPC framing.
- Normal ``tools/call`` requests dispatch on a thread pool, while long-wait
  tools (``long_running=True``, e.g. ``handoff_wait``) run on dedicated
  threads so even many concurrent waits can never saturate the pool and
  starve ``snapshot``, ``click``, ``handoff_status``, or ``handoff_cancel``.
"""
from __future__ import annotations

import json
import math
import sys
import threading
import traceback
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable, TextIO

from ..version import __version__

SUPPORTED_PROTOCOL_VERSIONS = (
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
)
DEFAULT_PROTOCOL_VERSION = SUPPORTED_PROTOCOL_VERSIONS[0]

# Standard JSON-RPC 2.0 error codes.
ERR_PARSE = -32700
ERR_INVALID_REQUEST = -32600
ERR_METHOD_NOT_FOUND = -32601
ERR_INVALID_PARAMS = -32602
ERR_INTERNAL = -32603


def _sanitize_json(value: Any) -> Any:
    """Replace non-finite floats (NaN/Infinity) so output is strict RFC 8259 JSON."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {str(k): _sanitize_json(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_json(v) for v in value]
    if isinstance(value, tuple):
        return [_sanitize_json(v) for v in value]
    return value


@dataclass(frozen=True, slots=True)
class ToolCallOutcome:
    """Normalized MCP ``tools/call`` result returned by a handler."""

    structured: dict[str, Any]
    is_error: bool = False
    extra_content: list[dict[str, Any]] = field(default_factory=list)

    def to_mcp_result(self) -> dict[str, Any]:
        clean = _sanitize_json(self.structured)
        text_block = {
            "type": "text",
            "text": json.dumps(
                clean, ensure_ascii=False, allow_nan=False, default=str
            ),
        }
        content = [text_block, *self.extra_content]
        out: dict[str, Any] = {
            "content": content,
            "structuredContent": clean,
        }
        if self.is_error:
            out["isError"] = True
        return out


@dataclass(frozen=True, slots=True)
class ToolSpec:
    """One MCP tool registration: metadata + handler callable."""

    name: str
    description: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]
    handler: Callable[[dict[str, Any]], ToolCallOutcome]
    annotations: dict[str, Any] = field(default_factory=dict)
    long_running: bool = False

    def to_list_entry(self) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.input_schema,
            "outputSchema": self.output_schema,
        }
        if self.annotations:
            entry["annotations"] = dict(self.annotations)
        return entry


def ok_outcome(
    payload: dict[str, Any],
    *,
    extra_content: list[dict[str, Any]] | None = None,
) -> ToolCallOutcome:
    """Build a successful tool outcome with ``ok: True``."""
    data = {"ok": True, **payload}
    return ToolCallOutcome(
        structured=data,
        is_error=False,
        extra_content=list(extra_content or []),
    )


def error_outcome(
    code: str,
    message: str,
    *,
    fix: str = "",
    details: dict[str, Any] | None = None,
) -> ToolCallOutcome:
    """Build an error tool outcome carrying ``code``, ``message``, and ``fix``."""
    err: dict[str, Any] = {"code": code, "message": message}
    if fix:
        err["fix"] = fix
    if details:
        err["details"] = details
    return ToolCallOutcome(
        structured={"ok": False, "error": err},
        is_error=True,
    )


class McpStdioServer:
    """Line-delimited JSON-RPC 2.0 MCP server over text streams."""

    def __init__(
        self,
        *,
        tools: list[ToolSpec],
        instructions: str,
        server_name: str = "browserwright",
        server_version: str = __version__,
        max_workers: int = 8,
    ) -> None:
        self._server_name = server_name
        self._server_version = server_version
        self._instructions = instructions
        self._max_workers = max_workers
        self._tools_list = list(tools)
        self._tools_by_name = {spec.name: spec for spec in tools}
        self._write_lock = threading.Lock()
        self._threads_lock = threading.Lock()

    def list_tools(self) -> list[dict[str, Any]]:
        return [spec.to_list_entry() for spec in self._tools_list]

    def _write_json(self, out: TextIO, payload: dict[str, Any]) -> None:
        line = (
            json.dumps(
                _sanitize_json(payload),
                ensure_ascii=False,
                allow_nan=False,
                separators=(",", ":"),
            )
            + "\n"
        )
        with self._write_lock:
            out.write(line)
            out.flush()

    def _reply_result(self, out: TextIO, req_id: Any, result: dict[str, Any]) -> None:
        self._write_json(out, {"jsonrpc": "2.0", "id": req_id, "result": result})

    def _reply_error(
        self,
        out: TextIO,
        req_id: Any,
        code: int,
        message: str,
        *,
        data: Any = None,
    ) -> None:
        err: dict[str, Any] = {"code": code, "message": message}
        if data is not None:
            err["data"] = data
        self._write_json(out, {"jsonrpc": "2.0", "id": req_id, "error": err})

    def _handle_initialize(self, params: dict[str, Any]) -> dict[str, Any]:
        requested = params.get("protocolVersion")
        if isinstance(requested, str) and requested in SUPPORTED_PROTOCOL_VERSIONS:
            protocol_version = requested
        else:
            protocol_version = DEFAULT_PROTOCOL_VERSION
        return {
            "protocolVersion": protocol_version,
            "capabilities": {
                "tools": {"listChanged": False},
            },
            "serverInfo": {
                "name": self._server_name,
                "version": self._server_version,
            },
            "instructions": self._instructions,
        }

    def _run_tool_call(
        self,
        out: TextIO,
        req_id: Any,
        spec: ToolSpec,
        arguments: dict[str, Any],
    ) -> None:
        try:
            outcome = spec.handler(arguments)
        except Exception as exc:  # noqa: BLE001 - never drop a JSON-RPC reply
            tb = traceback.format_exc()
            sys.stderr.write(f"[browserwright mcp] tool {spec.name} crashed:\n{tb}\n")
            sys.stderr.flush()
            outcome = error_outcome(
                type(exc).__name__,
                str(exc) or repr(exc),
                fix="check browserwright doctor or retry with valid arguments",
            )
        self._reply_result(out, req_id, outcome.to_mcp_result())

    def _dispatch_message(
        self,
        msg: Any,
        out: TextIO,
        pool: ThreadPoolExecutor,
        futures: set[Future[Any]],
        dedicated_threads: set[threading.Thread],
    ) -> None:
        if not isinstance(msg, dict):
            self._reply_error(out, None, ERR_INVALID_REQUEST, "request must be a JSON object")
            return

        method = msg.get("method")
        has_id = "id" in msg
        req_id = msg.get("id")
        params = msg.get("params")

        if not isinstance(method, str) or not method:
            if has_id:
                self._reply_error(out, req_id, ERR_INVALID_REQUEST, "missing method")
            return

        # Notifications carry no id and must never receive a response.
        if not has_id:
            return

        if params is None:
            params_dict: dict[str, Any] = {}
        elif isinstance(params, dict):
            params_dict = params
        else:
            self._reply_error(out, req_id, ERR_INVALID_PARAMS, "params must be an object")
            return

        if method == "initialize":
            self._reply_result(out, req_id, self._handle_initialize(params_dict))
            return

        if method == "ping":
            self._reply_result(out, req_id, {})
            return

        if method == "tools/list":
            self._reply_result(out, req_id, {"tools": self.list_tools()})
            return

        if method == "tools/call":
            tool_name = params_dict.get("name")
            if not isinstance(tool_name, str) or not tool_name:
                self._reply_error(out, req_id, ERR_INVALID_PARAMS, "tools/call requires string params.name")
                return
            spec = self._tools_by_name.get(tool_name)
            if spec is None:
                self._reply_error(out, req_id, ERR_INVALID_PARAMS, f"unknown tool: {tool_name}")
                return
            raw_args = params_dict.get("arguments")
            if raw_args is None:
                arguments: dict[str, Any] = {}
            elif isinstance(raw_args, dict):
                arguments = raw_args
            else:
                self._reply_error(out, req_id, ERR_INVALID_PARAMS, "tools/call params.arguments must be an object")
                return

            if spec.long_running:
                # Dedicated thread so blocking waits (e.g. handoff_wait) never
                # consume worker-pool slots needed by reads/cancels.
                def _runner() -> None:
                    try:
                        self._run_tool_call(out, req_id, spec, arguments)
                    finally:
                        with self._threads_lock:
                            dedicated_threads.discard(threading.current_thread())

                t = threading.Thread(
                    target=_runner,
                    name=f"bw-mcp-wait-{req_id}",
                    daemon=True,
                )
                with self._threads_lock:
                    dedicated_threads.add(t)
                t.start()
                return

            fut = pool.submit(self._run_tool_call, out, req_id, spec, arguments)
            futures.add(fut)
            fut.add_done_callback(futures.discard)
            return

        self._reply_error(out, req_id, ERR_METHOD_NOT_FOUND, f"method not found: {method}")

    def serve(
        self,
        *,
        stdin: TextIO | None = None,
        stdout: TextIO | None = None,
        redirect_sys_stdout: bool = True,
    ) -> int:
        """Read newline-delimited JSON-RPC requests until stdin EOF."""
        in_stream = stdin if stdin is not None else sys.stdin
        out_stream = stdout if stdout is not None else sys.stdout

        prev_stdout = sys.stdout
        if redirect_sys_stdout:
            # Keep stdout strictly reserved for JSON-RPC frames while tools run.
            sys.stdout = sys.stderr

        futures: set[Future[Any]] = set()
        dedicated_threads: set[threading.Thread] = set()
        try:
            with ThreadPoolExecutor(
                max_workers=self._max_workers,
                thread_name_prefix="bw-mcp",
            ) as pool:
                for raw_line in in_stream:
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        msg = json.loads(line)
                    except json.JSONDecodeError as exc:
                        self._reply_error(
                            out_stream,
                            None,
                            ERR_PARSE,
                            f"invalid JSON: {exc.msg}",
                        )
                        continue
                    self._dispatch_message(
                        msg, out_stream, pool, futures, dedicated_threads
                    )
            while True:
                with self._threads_lock:
                    remaining = list(dedicated_threads)
                if not remaining:
                    break
                for t in remaining:
                    t.join()
        finally:
            if redirect_sys_stdout:
                sys.stdout = prev_stdout
        return 0
