"""MCP tool definitions (22 tools) and server instructions for browserwright.

Every schema follows JSON Schema draft 2020-12 with a root ``type: "object"``
(no root-level combinators) so Claude Code MCP Tool Search, Pi codemode,
Magpie run_code, and cotree all consume them cleanly.
"""
from __future__ import annotations

from typing import Any

SERVER_INSTRUCTIONS = (
    "Browserwright drives a real Chrome (extension backend, sharing the user's "
    "signed-in profile inside an isolated tab group) or an isolated/external CDP "
    "browser through one global daemon.\n"
    "Workflow:\n"
    "1. Call session_new(backend='extension', name='<task-label>') first to get "
    "a session_id (or session_list to reuse one). Sessions outlive the MCP "
    "process until session_end or daemon idle pruning.\n"
    "2. Pass session_id explicitly to navigate, snapshot, click, fill, press, "
    "wait_for, eval_js, read_markdown, screenshot, tabs, switch_tab, or execute. "
    "search accepts an optional session_id or runs in its own throwaway session.\n"
    "3. Observe before acting: snapshot returns an AI accessibility tree with "
    "[ref=eN] tokens usable directly as click/fill/press ref='eN'. Re-snapshot "
    "after navigation or DOM mutations.\n"
    "4. Use eval_js for structured page-side DOM extraction; use execute only "
    "when full Python Playwright APIs (network interception, downloads, frames) "
    "are needed.\n"
    "5. On auth walls, 2FA, or captchas, call handoff_start then handoff_wait "
    "(runs outside the executor; read-only views stay available while waiting). "
    "Always finish with session_end when done."
)

_ERROR_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "code": {"type": "string"},
        "message": {"type": "string"},
        "fix": {"type": "string"},
        "details": {"type": "object"},
    },
    "required": ["code", "message"],
}


def _output_schema(properties: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "ok": {"type": "boolean"},
            "error": _ERROR_SCHEMA,
            **properties,
        },
        "required": ["ok"],
    }


_READ_ONLY = {"readOnlyHint": True, "idempotentHint": True, "destructiveHint": False}
_MUTATING = {"readOnlyHint": False, "idempotentHint": False, "destructiveHint": False}
_IDEMPOTENT_MUTATING = {"readOnlyHint": False, "idempotentHint": True, "destructiveHint": False}
_DESTRUCTIVE = {"readOnlyHint": False, "idempotentHint": False, "destructiveHint": True}

_SESSION_ID_PROP: dict[str, Any] = {
    "type": "string",
    "description": "Explicit browserwright session id returned by session_new.",
}
_TIMEOUT_MS_PROP: dict[str, Any] = {
    "type": "integer",
    "minimum": 100,
    "description": "Optional timeout in milliseconds for this operation.",
}
_REF_PROP: dict[str, Any] = {
    "type": "string",
    "description": "Element ref token from the latest snapshot (e.g. 'e12' or 'aria-ref=e12').",
}
_SELECTOR_PROP: dict[str, Any] = {
    "type": "string",
    "description": "Playwright/CSS selector when not targeting by snapshot ref.",
}


TOOL_METADATA: list[dict[str, Any]] = [
    # ---- Session lifecycle (5) ---------------------------------------------
    {
        "name": "session_new",
        "description": (
            "Create (or reuse) a browserwright browser session and return its "
            "session_id. Use backend='extension' for the user's real Chrome "
            "(isolated tab group), or backend='cdp' with create=true (isolated "
            "Chrome) or attach='<port|url>' (external CDP browser). Sessions "
            "persist across MCP restarts until session_end."
        ),
        "annotations": _MUTATING,
        "inputSchema": {
            "type": "object",
            "properties": {
                "backend": {
                    "type": "string",
                    "enum": ["extension", "cdp"],
                    "description": "Browser backend: 'extension' (real Chrome) or 'cdp'.",
                },
                "name": {
                    "type": "string",
                    "description": "Short human label (shown as the Chrome tab group title on extension).",
                },
                "create": {
                    "type": "boolean",
                    "description": "For backend='cdp': launch a new isolated daemon-owned Chrome.",
                },
                "attach": {
                    "type": "string",
                    "description": "For backend='cdp': attach to an external Chrome port or ws/http(s) URL.",
                },
                "reuse": {
                    "type": "boolean",
                    "description": "Reuse the latest healthy/recoverable session matching backend, name, and human_input.",
                },
                "human_input": {
                    "type": "boolean",
                    "description": (
                        "Use simulated human-like pointer/keyboard input (default true). "
                        "Set false for fast native input on local/internal pages."
                    ),
                },
            },
            "required": ["backend", "name"],
        },
        "outputSchema": _output_schema({
            "session_id": {"type": "string"},
            "backend": {"type": "string"},
            "name": {"type": "string"},
            "human_input": {"type": "boolean"},
            "reused": {"type": "boolean"},
            "daemon_up": {"type": "boolean"},
            "daemon_detail": {"type": "string"},
        }),
    },
    {
        "name": "session_list",
        "description": (
            "List active browserwright sessions from the ledger (credentials "
            "redacted), including id, backend, owner, name, and recovery state."
        ),
        "annotations": _READ_ONLY,
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
        "outputSchema": _output_schema({
            "sessions": {
                "type": "array",
                "items": {"type": "object"},
            },
        }),
    },
    {
        "name": "session_attach_active",
        "description": (
            "Adopt the Chrome tab the user currently has focused into this "
            "extension session's tab group and bind it as the active page."
        ),
        "annotations": _MUTATING,
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": _SESSION_ID_PROP,
            },
            "required": ["session_id"],
        },
        "outputSchema": _output_schema({
            "session_id": {"type": "string"},
            "tab_id": {"type": "integer"},
            "group_id": {"type": "integer"},
            "url": {"type": "string"},
            "title": {"type": "string"},
        }),
    },
    {
        "name": "session_recover",
        "description": (
            "Diagnose and recover a broken browserwright session (daemon, "
            "extension relay, tab group, and executor). Returns state='healthy' "
            "when ready to retry, or state='needs-human' with diagnostic steps."
        ),
        "annotations": _IDEMPOTENT_MUTATING,
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": _SESSION_ID_PROP,
            },
            "required": ["session_id"],
        },
        "outputSchema": _output_schema({
            "session_id": {"type": "string"},
            "state": {"type": "string"},
            "reason": {"type": "string"},
            "steps": {"type": "array", "items": {"type": "string"}},
        }),
    },
    {
        "name": "session_end",
        "description": (
            "Tear down a browserwright session: reap its executor, close its "
            "tab group (extension) or owned Chrome (cdp --create), and remove "
            "its ledger entry. Never closes externally attached browsers."
        ),
        "annotations": _DESTRUCTIVE,
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": _SESSION_ID_PROP,
            },
            "required": ["session_id"],
        },
        "outputSchema": _output_schema({
            "session_id": {"type": "string"},
            "message": {"type": "string"},
        }),
    },

    # ---- Navigation & interaction (6) --------------------------------------
    {
        "name": "navigate",
        "description": (
            "Navigate the session's current tab to a URL and return the final "
            "URL, title, and HTTP status code."
        ),
        "annotations": _MUTATING,
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": _SESSION_ID_PROP,
                "url": {"type": "string", "description": "Destination http(s) URL."},
                "wait_until": {
                    "type": "string",
                    "enum": ["load", "domcontentloaded", "networkidle", "commit"],
                    "description": "Playwright navigation wait condition (default: 'load').",
                },
                "timeout_ms": _TIMEOUT_MS_PROP,
            },
            "required": ["session_id", "url"],
        },
        "outputSchema": _output_schema({
            "session_id": {"type": "string"},
            "url": {"type": "string"},
            "title": {"type": "string"},
            "status": {"type": ["integer", "null"]},
        }),
    },
    {
        "name": "click",
        "description": (
            "Click an element on the session's current page by snapshot ref "
            "(preferred, e.g. ref='e12') or Playwright/CSS selector."
        ),
        "annotations": _MUTATING,
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": _SESSION_ID_PROP,
                "ref": _REF_PROP,
                "selector": _SELECTOR_PROP,
                "button": {
                    "type": "string",
                    "enum": ["left", "right", "middle"],
                    "description": "Mouse button (default: 'left').",
                },
                "click_count": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Number of clicks (e.g. 2 for double-click).",
                },
                "timeout_ms": _TIMEOUT_MS_PROP,
            },
            "required": ["session_id"],
        },
        "outputSchema": _output_schema({
            "session_id": {"type": "string"},
            "url": {"type": "string"},
            "title": {"type": "string"},
        }),
    },
    {
        "name": "fill",
        "description": (
            "Fill text into an input, textarea, or contenteditable element by "
            "snapshot ref (e.g. ref='e5') or Playwright/CSS selector."
        ),
        "annotations": _MUTATING,
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": _SESSION_ID_PROP,
                "value": {"type": "string", "description": "Text value to fill."},
                "ref": _REF_PROP,
                "selector": _SELECTOR_PROP,
                "timeout_ms": _TIMEOUT_MS_PROP,
            },
            "required": ["session_id", "value"],
        },
        "outputSchema": _output_schema({
            "session_id": {"type": "string"},
            "url": {"type": "string"},
            "title": {"type": "string"},
        }),
    },
    {
        "name": "press",
        "description": (
            "Send a keyboard key (e.g. 'Enter', 'Escape', 'Control+a') to a "
            "targeted element (ref/selector) or the focused page element."
        ),
        "annotations": _MUTATING,
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": _SESSION_ID_PROP,
                "key": {"type": "string", "description": "Playwright key name (e.g. 'Enter', 'Tab', 'ArrowDown')."},
                "ref": _REF_PROP,
                "selector": _SELECTOR_PROP,
                "timeout_ms": _TIMEOUT_MS_PROP,
            },
            "required": ["session_id", "key"],
        },
        "outputSchema": _output_schema({
            "session_id": {"type": "string"},
            "url": {"type": "string"},
            "title": {"type": "string"},
        }),
    },
    {
        "name": "wait_for",
        "description": (
            "Wait for an element (ref/selector), visible text, URL substring/pattern, "
            "or page load_state on the session's current tab."
        ),
        "annotations": _MUTATING,
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": _SESSION_ID_PROP,
                "ref": _REF_PROP,
                "selector": _SELECTOR_PROP,
                "text": {"type": "string", "description": "Wait until visible text appears on the page."},
                "url": {"type": "string", "description": "Wait until page URL matches this glob/substring."},
                "state": {
                    "type": "string",
                    "enum": ["visible", "attached", "hidden", "detached"],
                    "description": "Target element state for ref/selector/text waits (default: 'visible').",
                },
                "load_state": {
                    "type": "string",
                    "enum": ["load", "domcontentloaded", "networkidle"],
                    "description": "Wait for a page load state.",
                },
                "timeout_ms": _TIMEOUT_MS_PROP,
            },
            "required": ["session_id"],
        },
        "outputSchema": _output_schema({
            "session_id": {"type": "string"},
            "url": {"type": "string"},
            "title": {"type": "string"},
        }),
    },
    {
        "name": "eval_js",
        "description": (
            "Evaluate JavaScript inside the session's current page via "
            "Playwright page.evaluate and return the JSON-serializable result. "
            "Accepts expressions ('document.title') or functions ('() => ...', "
            "'(arg) => ...')."
        ),
        "annotations": _MUTATING,
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": _SESSION_ID_PROP,
                "expression": {
                    "type": "string",
                    "description": "JavaScript expression or arrow/function body evaluated in page context.",
                },
                "arg": {
                    "description": "Optional JSON-serializable argument passed to a function expression.",
                },
                "timeout_ms": _TIMEOUT_MS_PROP,
            },
            "required": ["session_id", "expression"],
        },
        "outputSchema": _output_schema({
            "session_id": {"type": "string"},
            "url": {"type": "string"},
            "title": {"type": "string"},
            "value": {},
        }),
    },

    # ---- Observation & tabs (5) --------------------------------------------
    {
        "name": "snapshot",
        "description": (
            "Capture the read-only AI accessibility tree of the current page "
            "with [ref=eN] tokens for click/fill/press. Caps output at 8000 "
            "chars by default (spilling full text to disk with full_path), or "
            "writes directly to save_to for zero-bloat artifact capture."
        ),
        "annotations": _READ_ONLY,
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": _SESSION_ID_PROP,
                "interactive_only": {
                    "type": "boolean",
                    "description": "Keep only actionable/named nodes and their ancestors (default: true).",
                },
                "max_chars": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "Whole-line character cap (default: 8000; 0 disables truncation).",
                },
                "save_to": {
                    "type": "string",
                    "description": "Optional file path to write the full snapshot instead of returning body text.",
                },
                "timeout_ms": _TIMEOUT_MS_PROP,
            },
            "required": ["session_id"],
        },
        "outputSchema": _output_schema({
            "session_id": {"type": "string"},
            "url": {"type": "string"},
            "title": {"type": "string"},
            "snapshot": {"type": "string"},
            "chars": {"type": "integer"},
            "truncated": {"type": "boolean"},
            "full_path": {"type": ["string", "null"]},
            "saved_to": {"type": "string"},
            "bytes": {"type": "integer"},
        }),
    },
    {
        "name": "read_markdown",
        "description": (
            "Render the session's current HTML page as Markdown (read-only, "
            "never navigates, absolute links, shadow DOM flattened). Caps at "
            "8000 chars by default with full_path spill, or writes directly to "
            "save_to."
        ),
        "annotations": _READ_ONLY,
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": _SESSION_ID_PROP,
                "mode": {
                    "type": "string",
                    "enum": ["auto", "article", "full"],
                    "description": "Extraction mode: 'auto' (default), 'article', or 'full'.",
                },
                "max_chars": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "Whole-line character cap (default: 8000; 0 disables truncation).",
                },
                "save_to": {
                    "type": "string",
                    "description": "Optional file path to write the full Markdown instead of returning body text.",
                },
                "timeout_ms": _TIMEOUT_MS_PROP,
            },
            "required": ["session_id"],
        },
        "outputSchema": _output_schema({
            "session_id": {"type": "string"},
            "url": {"type": "string"},
            "title": {"type": "string"},
            "mode_used": {"type": "string"},
            "notes": {"type": "array", "items": {"type": "string"}},
            "markdown": {"type": "string"},
            "chars": {"type": "integer"},
            "truncated": {"type": "boolean"},
            "full_path": {"type": ["string", "null"]},
            "saved_to": {"type": "string"},
            "bytes": {"type": "integer"},
        }),
    },
    {
        "name": "screenshot",
        "description": (
            "Capture a screenshot of the session's current page or element. "
            "Returns an MCP image content block by default; pass save_to to "
            "write to disk and return only lightweight metadata."
        ),
        "annotations": _READ_ONLY,
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": _SESSION_ID_PROP,
                "full_page": {
                    "type": "boolean",
                    "description": "Capture the full scrollable page (default: false).",
                },
                "ref": _REF_PROP,
                "selector": _SELECTOR_PROP,
                "format": {
                    "type": "string",
                    "enum": ["png", "jpeg"],
                    "description": "Image format (default: 'png').",
                },
                "quality": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 100,
                    "description": "JPEG quality 0-100 (ignored for png).",
                },
                "save_to": {
                    "type": "string",
                    "description": "Optional file path to save the image and omit inline base64.",
                },
                "timeout_ms": _TIMEOUT_MS_PROP,
            },
            "required": ["session_id"],
        },
        "outputSchema": _output_schema({
            "session_id": {"type": "string"},
            "url": {"type": "string"},
            "title": {"type": "string"},
            "mime_type": {"type": "string"},
            "bytes": {"type": "integer"},
            "width": {"type": ["integer", "null"]},
            "height": {"type": ["integer", "null"]},
            "saved_to": {"type": "string"},
        }),
    },
    {
        "name": "tabs",
        "description": (
            "List the open tabs belonging to this session (targetId, url, "
            "title, current)."
        ),
        "annotations": _READ_ONLY,
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": _SESSION_ID_PROP,
                "timeout_ms": _TIMEOUT_MS_PROP,
            },
            "required": ["session_id"],
        },
        "outputSchema": _output_schema({
            "session_id": {"type": "string"},
            "tabs": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "targetId": {"type": "string"},
                        "url": {"type": "string"},
                        "title": {"type": "string"},
                        "current": {"type": "boolean"},
                    },
                },
            },
        }),
    },
    {
        "name": "switch_tab",
        "description": (
            "Switch the session's active tab by exact targetId (from tabs) or "
            "unique URL substring without stealing desktop focus."
        ),
        "annotations": _MUTATING,
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": _SESSION_ID_PROP,
                "target": {
                    "type": "string",
                    "description": "Exact targetId from tabs() or a unique URL substring.",
                },
                "timeout_ms": _TIMEOUT_MS_PROP,
            },
            "required": ["session_id", "target"],
        },
        "outputSchema": _output_schema({
            "session_id": {"type": "string"},
            "target_id": {"type": "string"},
            "url": {"type": "string"},
            "title": {"type": "string"},
        }),
    },

    # ---- Human handoff (4) -------------------------------------------------
    {
        "name": "handoff_start",
        "description": (
            "Pause mutating browser actions on a session and create a human "
            "takeover link (with Bark push if configured) for login, 2FA, or "
            "captcha. Returns immediately; follow up with handoff_wait."
        ),
        "annotations": _MUTATING,
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": _SESSION_ID_PROP,
                "reason": {
                    "type": "string",
                    "description": "Short instruction shown on the takeover page (e.g. 'Solve captcha').",
                },
                "timeout_s": {
                    "type": "number",
                    "minimum": 1,
                    "maximum": 3600,
                    "description": "Expiry window in seconds (default: 900).",
                },
            },
            "required": ["session_id", "reason"],
        },
        "outputSchema": _output_schema({
            "session_id": {"type": "string"},
            "id": {"type": "string"},
            "url": {"type": "string"},
            "expires_at": {"type": "number"},
            "timeout_s": {"type": "number"},
            "state": {"type": "string"},
            "reason": {"type": "string"},
            "created": {"type": "boolean"},
            "bark_configured": {"type": ["boolean", "null"]},
        }),
    },
    {
        "name": "handoff_wait",
        "description": (
            "Wait outside the executor for a pending human handoff to finish. "
            "Returns state ('handed_back', 'pending', 'declined', 'expired', "
            "'cancelled') and final tab URL/title when handed back."
        ),
        "annotations": _READ_ONLY,
        "inputSchema": {
            "type": "object",
            "properties": {
                "handoff_id": {
                    "type": "string",
                    "description": "Handoff id returned by handoff_start.",
                },
                "timeout_s": {
                    "type": "number",
                    "minimum": 0,
                    "maximum": 100,
                    "description": "Wait budget in seconds (0-100, default: 100). Re-call if still pending.",
                },
            },
            "required": ["handoff_id"],
        },
        "outputSchema": _output_schema({
            "id": {"type": "string"},
            "state": {"type": "string"},
            "reason": {"type": "string"},
            "expires_at": {"type": "number"},
            "final": {"type": "object"},
        }),
    },
    {
        "name": "handoff_status",
        "description": (
            "Inspect one handoff by handoff_id (non-blocking) or list all "
            "currently pending handoffs when handoff_id is omitted."
        ),
        "annotations": _READ_ONLY,
        "inputSchema": {
            "type": "object",
            "properties": {
                "handoff_id": {
                    "type": "string",
                    "description": "Optional handoff id to query; omit to list all pending handoffs.",
                },
            },
        },
        "outputSchema": _output_schema({
            "id": {"type": "string"},
            "state": {"type": "string"},
            "reason": {"type": "string"},
            "expires_at": {"type": "number"},
            "final": {"type": "object"},
            "handoffs": {"type": "array", "items": {"type": "object"}},
        }),
    },
    {
        "name": "handoff_cancel",
        "description": (
            "Cancel a pending human handoff and lift the session's mutating "
            "guard. Safe to call on an already-ended handoff."
        ),
        "annotations": _IDEMPOTENT_MUTATING,
        "inputSchema": {
            "type": "object",
            "properties": {
                "handoff_id": {
                    "type": "string",
                    "description": "Handoff id to cancel.",
                },
            },
            "required": ["handoff_id"],
        },
        "outputSchema": _output_schema({
            "id": {"type": "string"},
            "state": {"type": "string"},
        }),
    },

    # ---- Extensions (2) ----------------------------------------------------
    {
        "name": "execute",
        "description": (
            "Advanced escape hatch: run Python Playwright code inside the "
            "session's resident executor with live page, context, snapshot(), "
            "read_markdown(), tabs(), switch_tab(), handoff(), and persistent "
            "state dict. Trailing expressions return JSON-serialized value when "
            "possible plus repr in return_value."
        ),
        "annotations": _MUTATING,
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": _SESSION_ID_PROP,
                "code": {
                    "type": "string",
                    "description": "Python code executed in the session's resident Playwright executor.",
                },
                "timeout_s": {
                    "type": "number",
                    "minimum": 0.1,
                    "description": "Call deadline in seconds (default: 90). Expiry recycles the executor.",
                },
                "env_names": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional env var names to forward from the MCP server process environment.",
                },
            },
            "required": ["session_id", "code"],
        },
        "outputSchema": _output_schema({
            "session_id": {"type": "string"},
            "console": {"type": "string"},
            "value": {},
            "return_value": {"type": ["string", "null"]},
            "warnings": {"type": "array", "items": {"type": "string"}},
            "truncated": {"type": "boolean"},
        }),
    },
    {
        "name": "search",
        "description": (
            "Run a web search in a real browser and return ranked links, "
            "snippets, answer box, and knowledge graph. Uses an existing "
            "session_id when provided, otherwise creates and tears down a "
            "throwaway session."
        ),
        "annotations": _READ_ONLY,
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query string."},
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Maximum number of organic results (default: 10).",
                },
                "session_id": {
                    "type": "string",
                    "description": "Optional existing session_id to search in (kept open afterwards).",
                },
                "backend": {
                    "type": "string",
                    "enum": ["extension", "cdp"],
                    "description": "Backend for throwaway session when session_id is omitted (default: 'extension').",
                },
                "create": {
                    "type": "boolean",
                    "description": "For throwaway backend='cdp': launch an isolated Chrome.",
                },
                "attach": {
                    "type": "string",
                    "description": "For throwaway backend='cdp': attach to an external CDP port or URL.",
                },
                "search_url": {
                    "type": "string",
                    "description": "Optional results URL template containing '{query}' (default: Google).",
                },
                "name": {
                    "type": "string",
                    "description": "Label for the throwaway session (default: 'search').",
                },
                "timeout_s": {
                    "type": "number",
                    "minimum": 1,
                    "description": "Call deadline in seconds (default: 90).",
                },
            },
            "required": ["query"],
        },
        "outputSchema": _output_schema({
            "query": {"type": "string"},
            "url": {"type": "string"},
            "noMatch": {"type": "boolean"},
            "results": {"type": "array", "items": {"type": "object"}},
            "answerBox": {"type": ["object", "null"]},
            "knowledgeGraph": {"type": ["object", "null"]},
            "peopleAlsoAsk": {"type": "array", "items": {"type": "string"}},
            "relatedSearches": {"type": "array", "items": {"type": "string"}},
        }),
    },
]
