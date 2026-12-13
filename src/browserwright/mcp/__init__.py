"""Layer 2 stdio MCP server surface for ``browserwright mcp``."""
from __future__ import annotations

import sys
from typing import Sequence

from .handlers import HANDLERS
from .protocol import McpStdioServer, ToolSpec
from .tools import SERVER_INSTRUCTIONS, TOOL_METADATA

MCP_HELP = """Usage:
  browserwright mcp [--daemon-url URL]

Start a zero-dependency stdio MCP (Model Context Protocol) server exposing
browserwright's 22 structured browser tools over newline-delimited JSON-RPC 2.0.

Sessions are explicit (session_id) and managed by the global daemon: they are
not torn down when the MCP process exits, allowing suspend/resume callers such
as cotree to reconnect to the same browser tab group across processes.
"""


def build_server() -> McpStdioServer:
    """Assemble the canonical 22-tool browserwright MCP server."""
    meta_names = [item["name"] for item in TOOL_METADATA]
    if set(meta_names) != set(HANDLERS):
        missing = set(meta_names) - set(HANDLERS)
        extra = set(HANDLERS) - set(meta_names)
        raise RuntimeError(
            f"MCP tool metadata/handler mismatch: missing={sorted(missing)}, extra={sorted(extra)}"
        )
    specs = [
        ToolSpec(
            name=item["name"],
            description=item["description"],
            input_schema=item["inputSchema"],
            output_schema=item["outputSchema"],
            annotations=item.get("annotations") or {},
            handler=HANDLERS[item["name"]],
            long_running=item["name"] == "handoff_wait",
        )
        for item in TOOL_METADATA
    ]
    return McpStdioServer(tools=specs, instructions=SERVER_INSTRUCTIONS)


def run_stdio_server(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for ``browserwright mcp``."""
    args = list(argv or [])
    if args and args[0] in {"-h", "--help"}:
        sys.stdout.write(MCP_HELP)
        return 0
    if args:
        print(f"usage error: unexpected arguments to `browserwright mcp`: {args!r}", file=sys.stderr)
        print(MCP_HELP, file=sys.stderr)
        return 1
    return build_server().serve()
