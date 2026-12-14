"""Tool handlers for ``browserwright mcp``.

Every handler is Layer 2 code talking strictly to the global daemon through
existing client modules (``session_create``, ``session_registry``,
``daemon_lifecycle``, ``_executor.client``, ``primitives.handoff``). No handler
opens a raw CDP websocket to Chrome.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
import secrets
import tempfile
from pathlib import Path
from typing import Any, Callable

from .. import daemon_lifecycle as lifecycle
from .. import session_create
from .. import session_registry as reg
from .._executor.client import run_on_executor
from .._executor.protocol import DEFAULT_TIMEOUT_MS, ExecuteResponse, is_valid_env_name
from .._text import PRODUCER_BUDGET, spill_text, truncate_lines
from ..errors import BrowserwrightError, DEFAULT_CALL_TIMEOUT_S, NoSession
from ..primitives.handoff import (
    HandoffRpcError,
    _call_control_rpc,
    call_handoff_cancel,
    call_handoff_wait,
)
from ..repl.markdown import MODES as MARKDOWN_MODES
from ..repl.search import DEFAULT_LIMIT as DEFAULT_SEARCH_LIMIT
from ..repl.search import DEFAULT_SEARCH_URL
from ..session import Session
from ..session_ctx import resolve_session
from .protocol import ToolCallOutcome, error_outcome, ok_outcome

_INLINE_MARKER = "__BW_MCP_JSON__:"
_CHUNKED_MARKER = "__BW_MCP_CHUNKED__:"
_CHUNK_SLICE_CHARS = 7000
# Extra headroom above a Playwright operation timeout so an operation timeout
# surfaces as OperationTimeout (preserving the executor) instead of tripping
# the outer call deadline (ADR-0014).
_DEADLINE_HEADROOM_MS = 10_000


# ---- Argument validation ---------------------------------------------------


def _require_str(args: dict[str, Any], key: str) -> str:
    val = args.get(key)
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f"'{key}' must be a non-empty string")
    return val.strip()


def _optional_str(args: dict[str, Any], key: str) -> str | None:
    val = args.get(key)
    if val is None:
        return None
    if not isinstance(val, str):
        raise ValueError(f"'{key}' must be a string")
    stripped = val.strip()
    return stripped if stripped else None


def _optional_bool(args: dict[str, Any], key: str, default: bool) -> bool:
    val = args.get(key)
    if val is None:
        return default
    if not isinstance(val, bool):
        raise ValueError(f"'{key}' must be a boolean")
    return val


def _optional_int(
    args: dict[str, Any],
    key: str,
    *,
    default: int | None = None,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int | None:
    val = args.get(key)
    if val is None:
        return default
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValueError(f"'{key}' must be an integer")
    if minimum is not None and val < minimum:
        raise ValueError(f"'{key}' must be >= {minimum}")
    if maximum is not None and val > maximum:
        raise ValueError(f"'{key}' must be <= {maximum}")
    return val


def _optional_float(
    args: dict[str, Any],
    key: str,
    *,
    default: float | None = None,
    minimum: float | None = None,
    maximum: float | None = None,
) -> float | None:
    val = args.get(key)
    if val is None:
        return default
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError(f"'{key}' must be a number")
    fval = float(val)
    if minimum is not None and fval < minimum:
        raise ValueError(f"'{key}' must be >= {minimum}")
    if maximum is not None and fval > maximum:
        raise ValueError(f"'{key}' must be <= {maximum}")
    return fval


def _normalize_ref(ref: str) -> str:
    return ref if ref.startswith("aria-ref=") else f"aria-ref={ref}"


def _resolve_target_locator(
    args: dict[str, Any], *, required: bool
) -> tuple[str | None, str | None]:
    ref = _optional_str(args, "ref")
    selector = _optional_str(args, "selector")
    if ref and selector:
        raise ValueError("pass either 'ref' or 'selector', not both")
    if required and not ref and not selector:
        raise ValueError("one of 'ref' or 'selector' is required")
    return (_normalize_ref(ref) if ref else None), selector


def _call_deadline_ms(operation_timeout_ms: int | None) -> int:
    if operation_timeout_ms is None:
        return DEFAULT_TIMEOUT_MS
    return max(DEFAULT_TIMEOUT_MS, operation_timeout_ms + _DEADLINE_HEADROOM_MS)


# ---- Error translation -----------------------------------------------------


def _error_from_exception(exc: BaseException) -> ToolCallOutcome:
    if isinstance(exc, ValueError):
        return error_outcome("InvalidArguments", str(exc))
    if isinstance(exc, BrowserwrightError):
        fix = getattr(exc, "fix", "") or getattr(exc, "default_fix", "")
        return error_outcome(
            type(exc).__name__,
            str(exc),
            fix=fix,
            details={"exit_code": getattr(exc, "exit_code", 1)},
        )
    if isinstance(exc, HandoffRpcError):
        code = "DaemonUnavailable" if exc.unreachable else "HandoffError"
        fix = (
            "ensure browserwright-daemon is running (`browserwright doctor`)"
            if exc.unreachable
            else "check the handoff_id via handoff_status"
        )
        return error_outcome(code, str(exc), fix=fix)
    return error_outcome(type(exc).__name__, str(exc) or repr(exc))


def _error_from_exec_response(resp: ExecuteResponse) -> ToolCallOutcome:
    err = resp.error or {}
    code = str(err.get("type") or "ExecutorError")
    message = str(err.get("msg") or err.get("message") or code)
    fix = str(err.get("fix") or "")
    details: dict[str, Any] = {"exit_code": resp.exit_code}
    if resp.terminal_reason:
        details["terminal_reason"] = resp.terminal_reason
    return error_outcome(code, message, fix=fix, details=details)


# ---- Executor bridge -------------------------------------------------------


_FETCH_CHUNK_CODE = """
import json as _bw_json, os as _bw_os
_a = _bw_json.loads(_bw_os.environ["BW_MCP_ARGS"])
_store = globals().get("__bw_mcp_chunks__", {})
_tid = _a["id"]
_buf = _store.get(_tid)
if _buf is None:
    raise RuntimeError(f"missing MCP transfer buffer: {_tid}")
_off = int(_a["offset"])
_size = int(_a["size"])
_slice = _buf[_off : _off + _size]
if _off + _size >= len(_buf):
    _store.pop(_tid, None)
print("__BW_MCP_JSON__:" + _bw_json.dumps({"chunk": _slice}, ensure_ascii=False))
"""


def _resolve_bound_session(session_id: str) -> Session:
    rec = resolve_session(session_id)
    return Session(record=rec)


def _extract_marker_line(console: str, marker: str) -> str | None:
    for line in reversed(console.splitlines()):
        if line.startswith(marker):
            return line[len(marker):]
    return None


def _strip_mcp_markers(console: str) -> str:
    if _INLINE_MARKER not in console and _CHUNKED_MARKER not in console:
        return console
    kept = [
        ln
        for ln in console.splitlines()
        if not ln.startswith(_INLINE_MARKER) and not ln.startswith(_CHUNKED_MARKER)
    ]
    return "\n".join(kept) + ("\n" if kept and console.endswith("\n") else "")


def _fetch_chunked_json(
    sess: Session,
    transfer_id: str,
    total: int,
    *,
    timeout_ms: int,
) -> dict[str, Any]:
    """Reassemble a lossless >7.5 KB JSON payload from a remote executor."""
    parts: list[str] = []
    offset = 0
    while offset < total:
        env = {
            "BW_MCP_ARGS": json.dumps(
                {"id": transfer_id, "offset": offset, "size": _CHUNK_SLICE_CHARS}
            )
        }
        resp = run_on_executor(sess, _FETCH_CHUNK_CODE, timeout_ms=timeout_ms, env=env)
        if resp.error is not None:
            err = resp.error
            raise RuntimeError(
                f"chunk transfer failed ({err.get('type')}): {err.get('msg')}"
            )
        raw_marker = _extract_marker_line(resp.console, _INLINE_MARKER)
        if raw_marker is None:
            raise RuntimeError("chunk transfer returned no payload marker")
        piece = json.loads(raw_marker).get("chunk")
        if not isinstance(piece, str) or not piece:
            raise RuntimeError("chunk transfer returned an empty slice")
        parts.append(piece)
        offset += len(piece)
    return json.loads("".join(parts))


def _run_executor_json(
    session_id: str,
    code: str,
    payload: dict[str, Any],
    *,
    timeout_ms: int,
    extra_env: dict[str, str] | None = None,
    with_binary_out: bool = False,
) -> tuple[dict[str, Any] | None, bytes | None, ExecuteResponse | None, ToolCallOutcome | None]:
    """Run an internal helper script on the session's resident executor.

    Returns ``(json_data, binary_bytes, raw_response, error_outcome)``.

    Filesystem sharing is proven empirically via a per-call nonce written to
    the temp file before execution (a loopback URL over SSH port forwarding
    cannot pass this check). When shared, large JSON and binary screenshots
    ride the disk in one roundtrip; otherwise, small payloads return inline
    and large payloads transfer losslessly in slices via executor memory.
    """
    try:
        sess = _resolve_bound_session(session_id)
    except (NoSession, BrowserwrightError, ValueError) as exc:
        return None, None, None, _error_from_exception(exc)

    out_path = ""
    bin_path = ""
    nonce = secrets.token_hex(16)
    try:
        fd, out_path = tempfile.mkstemp(prefix="bw-mcp-out-", suffix=".json")
        try:
            os.write(fd, nonce.encode("ascii"))
        finally:
            os.close(fd)
        if with_binary_out:
            bfd, bin_path = tempfile.mkstemp(prefix="bw-mcp-bin-", suffix=".bin")
            os.close(bfd)

        env: dict[str, str] = dict(extra_env or {})
        env["BW_MCP_ARGS"] = json.dumps(payload, ensure_ascii=False)
        env["BW_MCP_OUT"] = out_path
        env["BW_MCP_NONCE"] = nonce
        env["BW_MCP_BIN"] = bin_path

        resp = run_on_executor(sess, code, timeout_ms=timeout_ms, env=env)
        if resp.error is not None:
            return None, None, resp, _error_from_exec_response(resp)

        data: dict[str, Any] | None = None
        shared_used = False
        raw_out = Path(out_path).read_text(encoding="utf-8")
        if raw_out != nonce and raw_out.strip():
            data = json.loads(raw_out)
            shared_used = True
        else:
            inline_raw = _extract_marker_line(resp.console, _INLINE_MARKER)
            if inline_raw is not None:
                data = json.loads(inline_raw)
            else:
                chunked_raw = _extract_marker_line(resp.console, _CHUNKED_MARKER)
                if chunked_raw is not None:
                    meta = json.loads(chunked_raw)
                    data = _fetch_chunked_json(
                        sess,
                        str(meta["id"]),
                        int(meta["total"]),
                        timeout_ms=timeout_ms,
                    )

        if data is None:
            return (
                None,
                None,
                resp,
                error_outcome(
                    "ExecutorProtocolError",
                    "executor completed without producing a structured result",
                    fix="retry or run session_recover",
                ),
            )

        raw_bytes: bytes | None = None
        if with_binary_out:
            if shared_used and bin_path:
                raw_bytes = Path(bin_path).read_bytes()
            elif isinstance(data.get("_bin_b64"), str):
                raw_bytes = base64.b64decode(data.pop("_bin_b64"))

        return data, raw_bytes, resp, None
    except Exception as exc:  # noqa: BLE001
        return None, None, None, _error_from_exception(exc)
    finally:
        if out_path:
            with contextlib.suppress(OSError):
                Path(out_path).unlink()
        if bin_path:
            with contextlib.suppress(OSError):
                Path(bin_path).unlink()


# Shared snippet appended to internal executor helper scripts.
# Proves shared-FS via nonce match; falls back cleanly to inline or chunked
# transfer when the executor lives on another host or behind an SSH tunnel.
_EMIT_RESULT_SNIPPET = """
import base64 as _bw_b64, json as _bw_json, math as _bw_math, os as _bw_os, secrets as _bw_secrets

def _bw_clean(_v):
    if isinstance(_v, float):
        return _v if _bw_math.isfinite(_v) else None
    if isinstance(_v, dict):
        return {str(_k): _bw_clean(_val) for _k, _val in _v.items()}
    if isinstance(_v, (list, tuple)):
        return [_bw_clean(_item) for _item in _v]
    return _v

_bw_out = _bw_os.environ.get("BW_MCP_OUT") or ""
_bw_nonce = _bw_os.environ.get("BW_MCP_NONCE") or ""
_bw_shared = False
if _bw_out and _bw_nonce and _bw_os.path.isfile(_bw_out):
    try:
        with open(_bw_out, "r", encoding="utf-8") as _bw_nf:
            _bw_shared = (_bw_nf.read() == _bw_nonce)
    except OSError:
        _bw_shared = False

if _bw_shared:
    _bw_bin = _bw_os.environ.get("BW_MCP_BIN") or ""
    if _bw_bin and "_bw_raw_bytes" in locals() and _bw_raw_bytes is not None:
        with open(_bw_bin, "wb") as _bw_bf:
            _bw_bf.write(_bw_raw_bytes)
    with open(_bw_out, "w", encoding="utf-8") as _bw_f:
        _bw_json.dump(_bw_clean(_bw_res), _bw_f, ensure_ascii=False, allow_nan=False)
else:
    if "_bw_raw_bytes" in locals() and _bw_raw_bytes is not None:
        _bw_res["_bin_b64"] = _bw_b64.b64encode(_bw_raw_bytes).decode("ascii")
    _bw_enc = _bw_json.dumps(_bw_clean(_bw_res), ensure_ascii=False, allow_nan=False)
    if len(_bw_enc) <= 7500:
        print("__BW_MCP_JSON__:" + _bw_enc)
    else:
        _bw_store = globals().setdefault("__bw_mcp_chunks__", {})
        while len(_bw_store) >= 4:
            _bw_store.pop(next(iter(_bw_store)))
        _bw_tid = _bw_secrets.token_hex(8)
        _bw_store[_bw_tid] = _bw_enc
        print("__BW_MCP_CHUNKED__:" + _bw_json.dumps({"id": _bw_tid, "total": len(_bw_enc)}))
"""


# ---- Session lifecycle handlers (5) ----------------------------------------


def handle_session_new(args: dict[str, Any]) -> ToolCallOutcome:
    try:
        backend = _require_str(args, "backend")
        name = _require_str(args, "name")
        create = _optional_bool(args, "create", False)
        attach = _optional_str(args, "attach")
        reuse = _optional_bool(args, "reuse", False)
        human_input = _optional_bool(args, "human_input", True)
        if backend not in ("extension", "cdp"):
            raise ValueError("backend must be 'extension' or 'cdp'")
        made = session_create.new(
            backend=backend,
            create=create,
            attach=attach,
            name=name,
            reuse=reuse,
            human_input=human_input,
        )
    except Exception as exc:  # noqa: BLE001
        return _error_from_exception(exc)

    return ok_outcome({
        "session_id": made.id,
        "backend": backend,
        "name": name,
        "human_input": made.human_input,
        "reused": made.reused,
        "daemon_up": made.daemon.up,
        "daemon_detail": made.daemon.detail,
    })


def handle_session_list(args: dict[str, Any]) -> ToolCallOutcome:
    try:
        rows = [reg.redacted(r) for r in reg.list_all()]
    except Exception as exc:  # noqa: BLE001
        return _error_from_exception(exc)
    return ok_outcome({"sessions": rows})


def handle_session_attach_active(args: dict[str, Any]) -> ToolCallOutcome:
    try:
        sid = _require_str(args, "session_id")
        rec = resolve_session(sid)
        raw = session_create.attach_active(rec, json_out=True)
        payload = json.loads(raw) if raw else {}
    except Exception as exc:  # noqa: BLE001
        return _error_from_exception(exc)
    return ok_outcome({
        "session_id": sid,
        "tab_id": payload.get("tabId"),
        "group_id": payload.get("groupId"),
        "url": str(payload.get("url") or ""),
        "title": str(payload.get("title") or ""),
    })


def handle_session_recover(args: dict[str, Any]) -> ToolCallOutcome:
    try:
        sid = _require_str(args, "session_id")
        resolve_session(sid)
    except Exception as exc:  # noqa: BLE001
        return _error_from_exception(exc)

    steps: list[str] = []
    verdict = lifecycle.diagnose(confirm=True)
    if verdict.healthy:
        steps.append(f"daemon: {verdict.detail}")
    elif verdict.replaceable:
        steps.append(f"daemon: {verdict.detail}; starting the installed one")
        try:
            after = lifecycle.ensure(f"mcp recover session={sid}", wait=20.0)
        except Exception as exc:  # noqa: BLE001
            return ok_outcome({
                "session_id": sid,
                "state": "needs-human",
                "reason": f"daemon could not be started: {exc}",
                "steps": steps,
            })
        if not after.up:
            return ok_outcome({
                "session_id": sid,
                "state": "needs-human",
                "reason": "no daemon answered within 20s after start",
                "steps": steps,
            })
        steps.append("daemon: up")
    else:
        return ok_outcome({
            "session_id": sid,
            "state": "needs-human",
            "reason": verdict.detail,
            "steps": steps,
        })

    proc = lifecycle.run_verb(["recover", "--session", sid], timeout=120.0)
    if proc.missing or proc.timed_out:
        return ok_outcome({
            "session_id": sid,
            "state": "needs-human",
            "reason": f"could not ask the daemon to recover: {proc.stderr}",
            "steps": steps,
        })
    result = proc.json()
    if result is None or proc.returncode not in (0, 4):
        detail = (proc.stderr or proc.stdout or f"daemon recover exited {proc.returncode}").strip()[:400]
        return ok_outcome({
            "session_id": sid,
            "state": "needs-human",
            "reason": detail,
            "steps": steps,
        })
    for st in result.get("steps") or []:
        steps.append(f"{st.get('rung')}: {st.get('detail')}")
    return ok_outcome({
        "session_id": sid,
        "state": str(result.get("state") or "needs-human"),
        "reason": str(result.get("reason") or ""),
        "steps": steps,
    })


def handle_session_end(args: dict[str, Any]) -> ToolCallOutcome:
    try:
        sid = _require_str(args, "session_id")
        rec = resolve_session(sid)
        message = session_create.end(rec)
    except Exception as exc:  # noqa: BLE001
        return _error_from_exception(exc)
    return ok_outcome({"session_id": sid, "message": message})


# ---- Navigation & interaction handlers (6) ---------------------------------


_NAVIGATE_CODE = (
    """
import json, os
_a = json.loads(os.environ["BW_MCP_ARGS"])
_kw = {}
if _a.get("wait_until") is not None:
    _kw["wait_until"] = _a["wait_until"]
if _a.get("timeout_ms") is not None:
    _kw["timeout"] = _a["timeout_ms"]
_resp = page.goto(_a["url"], **_kw)
_bw_res = {
    "url": page.url,
    "title": page.title(),
    "status": _resp.status if _resp is not None else None,
}
"""
    + _EMIT_RESULT_SNIPPET
)


def handle_navigate(args: dict[str, Any]) -> ToolCallOutcome:
    try:
        sid = _require_str(args, "session_id")
        url = _require_str(args, "url")
        wait_until = _optional_str(args, "wait_until")
        if wait_until is not None and wait_until not in (
            "load", "domcontentloaded", "networkidle", "commit"
        ):
            raise ValueError(f"invalid wait_until: {wait_until!r}")
        timeout_ms = _optional_int(args, "timeout_ms", minimum=100)
    except Exception as exc:  # noqa: BLE001
        return _error_from_exception(exc)

    data, _, _, err = _run_executor_json(
        sid,
        _NAVIGATE_CODE,
        {"url": url, "wait_until": wait_until, "timeout_ms": timeout_ms},
        timeout_ms=_call_deadline_ms(timeout_ms),
    )
    if err is not None:
        return err
    return ok_outcome({"session_id": sid, **(data or {})})


_CLICK_CODE = (
    """
import json, os
_a = json.loads(os.environ["BW_MCP_ARGS"])
_loc = page.locator(_a["target"])
_kw = {}
if _a.get("button") is not None:
    _kw["button"] = _a["button"]
if _a.get("click_count") is not None:
    _kw["click_count"] = _a["click_count"]
if _a.get("timeout_ms") is not None:
    _kw["timeout"] = _a["timeout_ms"]
_loc.click(**_kw)
_bw_res = {"url": page.url, "title": page.title()}
"""
    + _EMIT_RESULT_SNIPPET
)


def handle_click(args: dict[str, Any]) -> ToolCallOutcome:
    try:
        sid = _require_str(args, "session_id")
        ref, selector = _resolve_target_locator(args, required=True)
        button = _optional_str(args, "button")
        if button is not None and button not in ("left", "right", "middle"):
            raise ValueError(f"invalid button: {button!r}")
        click_count = _optional_int(args, "click_count", minimum=1)
        timeout_ms = _optional_int(args, "timeout_ms", minimum=100)
    except Exception as exc:  # noqa: BLE001
        return _error_from_exception(exc)

    data, _, _, err = _run_executor_json(
        sid,
        _CLICK_CODE,
        {
            "target": ref or selector,
            "button": button,
            "click_count": click_count,
            "timeout_ms": timeout_ms,
        },
        timeout_ms=_call_deadline_ms(timeout_ms),
    )
    if err is not None:
        return err
    return ok_outcome({"session_id": sid, **(data or {})})


_FILL_CODE = (
    """
import json, os
_a = json.loads(os.environ["BW_MCP_ARGS"])
_loc = page.locator(_a["target"])
_kw = {}
if _a.get("timeout_ms") is not None:
    _kw["timeout"] = _a["timeout_ms"]
_loc.fill(_a["value"], **_kw)
_bw_res = {"url": page.url, "title": page.title()}
"""
    + _EMIT_RESULT_SNIPPET
)


def handle_fill(args: dict[str, Any]) -> ToolCallOutcome:
    try:
        sid = _require_str(args, "session_id")
        ref, selector = _resolve_target_locator(args, required=True)
        value = args.get("value")
        if not isinstance(value, str):
            raise ValueError("'value' must be a string")
        timeout_ms = _optional_int(args, "timeout_ms", minimum=100)
    except Exception as exc:  # noqa: BLE001
        return _error_from_exception(exc)

    data, _, _, err = _run_executor_json(
        sid,
        _FILL_CODE,
        {"target": ref or selector, "value": value, "timeout_ms": timeout_ms},
        timeout_ms=_call_deadline_ms(timeout_ms),
    )
    if err is not None:
        return err
    return ok_outcome({"session_id": sid, **(data or {})})


_PRESS_CODE = (
    """
import json, os
_a = json.loads(os.environ["BW_MCP_ARGS"])
_kw = {}
if _a.get("timeout_ms") is not None:
    _kw["timeout"] = _a["timeout_ms"]
if _a.get("target"):
    page.locator(_a["target"]).press(_a["key"], **_kw)
else:
    page.keyboard.press(_a["key"])
_bw_res = {"url": page.url, "title": page.title()}
"""
    + _EMIT_RESULT_SNIPPET
)


def handle_press(args: dict[str, Any]) -> ToolCallOutcome:
    try:
        sid = _require_str(args, "session_id")
        key = _require_str(args, "key")
        ref, selector = _resolve_target_locator(args, required=False)
        timeout_ms = _optional_int(args, "timeout_ms", minimum=100)
    except Exception as exc:  # noqa: BLE001
        return _error_from_exception(exc)

    data, _, _, err = _run_executor_json(
        sid,
        _PRESS_CODE,
        {"target": ref or selector, "key": key, "timeout_ms": timeout_ms},
        timeout_ms=_call_deadline_ms(timeout_ms),
    )
    if err is not None:
        return err
    return ok_outcome({"session_id": sid, **(data or {})})


_WAIT_FOR_CODE = (
    """
import json, os
_a = json.loads(os.environ["BW_MCP_ARGS"])
_kw = {}
if _a.get("timeout_ms") is not None:
    _kw["timeout"] = _a["timeout_ms"]
if _a.get("load_state"):
    page.wait_for_load_state(_a["load_state"], **_kw)
if _a.get("url"):
    _pat = _a["url"]
    if "*" not in _pat and not _pat.startswith(("http://", "https://")):
        _pat = "**/*" + _pat + "*"
    page.wait_for_url(_pat, **_kw)
if _a.get("target"):
    page.locator(_a["target"]).wait_for(state=_a.get("state") or "visible", **_kw)
if _a.get("text"):
    page.get_by_text(_a["text"]).first.wait_for(state=_a.get("state") or "visible", **_kw)
_bw_res = {"url": page.url, "title": page.title()}
"""
    + _EMIT_RESULT_SNIPPET
)


def handle_wait_for(args: dict[str, Any]) -> ToolCallOutcome:
    try:
        sid = _require_str(args, "session_id")
        ref, selector = _resolve_target_locator(args, required=False)
        text = _optional_str(args, "text")
        url = _optional_str(args, "url")
        load_state = _optional_str(args, "load_state")
        state = _optional_str(args, "state") or "visible"
        if state not in ("visible", "attached", "hidden", "detached"):
            raise ValueError(f"invalid state: {state!r}")
        if load_state is not None and load_state not in ("load", "domcontentloaded", "networkidle"):
            raise ValueError(f"invalid load_state: {load_state!r}")
        if not any((ref, selector, text, url, load_state)):
            raise ValueError("wait_for requires at least one of ref, selector, text, url, or load_state")
        timeout_ms = _optional_int(args, "timeout_ms", minimum=100)
    except Exception as exc:  # noqa: BLE001
        return _error_from_exception(exc)

    data, _, _, err = _run_executor_json(
        sid,
        _WAIT_FOR_CODE,
        {
            "target": ref or selector,
            "text": text,
            "url": url,
            "state": state,
            "load_state": load_state,
            "timeout_ms": timeout_ms,
        },
        timeout_ms=_call_deadline_ms(timeout_ms),
    )
    if err is not None:
        return err
    return ok_outcome({"session_id": sid, **(data or {})})


_EVAL_JS_CODE = (
    """
import json, os
_a = json.loads(os.environ["BW_MCP_ARGS"])
if _a.get("has_arg"):
    _val = page.evaluate(_a["expression"], _a.get("arg"))
else:
    _val = page.evaluate(_a["expression"])
_bw_res = {"url": page.url, "title": page.title(), "value": _val}
"""
    + _EMIT_RESULT_SNIPPET
)


def handle_eval_js(args: dict[str, Any]) -> ToolCallOutcome:
    try:
        sid = _require_str(args, "session_id")
        expression = _require_str(args, "expression")
        has_arg = "arg" in args
        arg = args.get("arg")
        timeout_ms = _optional_int(args, "timeout_ms", minimum=100)
    except Exception as exc:  # noqa: BLE001
        return _error_from_exception(exc)

    data, _, _, err = _run_executor_json(
        sid,
        _EVAL_JS_CODE,
        {"expression": expression, "has_arg": has_arg, "arg": arg},
        timeout_ms=_call_deadline_ms(timeout_ms),
    )
    if err is not None:
        return err
    return ok_outcome({"session_id": sid, **(data or {})})


# ---- Observation & tabs handlers (5) ---------------------------------------


_SNAPSHOT_CODE = (
    """
import json, os
_a = json.loads(os.environ["BW_MCP_ARGS"])
_full = snapshot(interactive_only=bool(_a["interactive_only"]), max_chars=None)
_bw_res = {"url": page.url, "title": page.title(), "full": _full}
"""
    + _EMIT_RESULT_SNIPPET
)


def handle_snapshot(args: dict[str, Any]) -> ToolCallOutcome:
    try:
        sid = _require_str(args, "session_id")
        interactive_only = _optional_bool(args, "interactive_only", True)
        max_chars = _optional_int(args, "max_chars", default=PRODUCER_BUDGET, minimum=0)
        save_to = _optional_str(args, "save_to")
        timeout_ms = _optional_int(args, "timeout_ms", minimum=100)
    except Exception as exc:  # noqa: BLE001
        return _error_from_exception(exc)

    data, _, _, err = _run_executor_json(
        sid,
        _SNAPSHOT_CODE,
        {"interactive_only": interactive_only},
        timeout_ms=_call_deadline_ms(timeout_ms),
    )
    if err is not None:
        return err

    full = str((data or {}).get("full") or "")
    url = str((data or {}).get("url") or "")
    title = str((data or {}).get("title") or "")

    if save_to is not None:
        try:
            dest = Path(save_to)
            dest.parent.mkdir(parents=True, exist_ok=True)
            encoded = full.encode("utf-8")
            dest.write_bytes(encoded)
        except OSError as exc:
            return error_outcome("FileWriteError", f"could not write save_to={save_to!r}: {exc}")
        return ok_outcome({
            "session_id": sid,
            "url": url,
            "title": title,
            "saved_to": str(dest),
            "bytes": len(encoded),
            "chars": len(full),
            "truncated": False,
        })

    if max_chars is not None and max_chars > 0 and len(full) > max_chars:
        full_path = spill_text(full, prefix="snapshot")
        cut = truncate_lines(full, max_chars)
        return ok_outcome({
            "session_id": sid,
            "url": url,
            "title": title,
            "snapshot": cut,
            "chars": len(full),
            "truncated": True,
            "full_path": full_path,
        })

    return ok_outcome({
        "session_id": sid,
        "url": url,
        "title": title,
        "snapshot": full,
        "chars": len(full),
        "truncated": False,
        "full_path": None,
    })


_READ_MARKDOWN_CODE = (
    """
import json, os
from browserwright.repl.markdown import render_page_markdown
_a = json.loads(os.environ["BW_MCP_ARGS"])
_r = render_page_markdown(page, mode=_a["mode"])
_bw_res = {
    "url": _r.url or page.url,
    "title": _r.title or page.title(),
    "mode_used": _r.mode_used,
    "notes": list(_r.notes),
    "full": _r.markdown,
}
"""
    + _EMIT_RESULT_SNIPPET
)


def handle_read_markdown(args: dict[str, Any]) -> ToolCallOutcome:
    try:
        sid = _require_str(args, "session_id")
        mode = _optional_str(args, "mode") or "auto"
        if mode not in MARKDOWN_MODES:
            raise ValueError(f"mode must be one of {MARKDOWN_MODES!r}, got {mode!r}")
        max_chars = _optional_int(args, "max_chars", default=PRODUCER_BUDGET, minimum=0)
        save_to = _optional_str(args, "save_to")
        timeout_ms = _optional_int(args, "timeout_ms", minimum=100)
    except Exception as exc:  # noqa: BLE001
        return _error_from_exception(exc)

    data, _, _, err = _run_executor_json(
        sid,
        _READ_MARKDOWN_CODE,
        {"mode": mode},
        timeout_ms=_call_deadline_ms(timeout_ms),
    )
    if err is not None:
        return err

    full = str((data or {}).get("full") or "")
    url = str((data or {}).get("url") or "")
    title = str((data or {}).get("title") or "")
    mode_used = str((data or {}).get("mode_used") or mode)
    notes = list((data or {}).get("notes") or [])

    if save_to is not None:
        try:
            dest = Path(save_to)
            dest.parent.mkdir(parents=True, exist_ok=True)
            encoded = full.encode("utf-8")
            dest.write_bytes(encoded)
        except OSError as exc:
            return error_outcome("FileWriteError", f"could not write save_to={save_to!r}: {exc}")
        return ok_outcome({
            "session_id": sid,
            "url": url,
            "title": title,
            "mode_used": mode_used,
            "notes": notes,
            "saved_to": str(dest),
            "bytes": len(encoded),
            "chars": len(full),
            "truncated": False,
        })

    if max_chars is not None and max_chars > 0 and len(full) > max_chars:
        full_path = spill_text(full, prefix="markdown")
        cut = truncate_lines(full, max_chars)
        return ok_outcome({
            "session_id": sid,
            "url": url,
            "title": title,
            "mode_used": mode_used,
            "notes": notes,
            "markdown": cut,
            "chars": len(full),
            "truncated": True,
            "full_path": full_path,
        })

    return ok_outcome({
        "session_id": sid,
        "url": url,
        "title": title,
        "mode_used": mode_used,
        "notes": notes,
        "markdown": full,
        "chars": len(full),
        "truncated": False,
        "full_path": None,
    })


_SCREENSHOT_CODE = (
    """
import io, json, os
from browserwright.repl.handoff_guard import suspend_handoff_guard
_a = json.loads(os.environ["BW_MCP_ARGS"])
_kw = {"type": _a["format"]}
if _a["format"] == "jpeg" and _a.get("quality") is not None:
    _kw["quality"] = _a["quality"]
if _a.get("timeout_ms") is not None:
    _kw["timeout"] = _a["timeout_ms"]
with suspend_handoff_guard():
    if _a.get("target"):
        _bw_raw_bytes = page.locator(_a["target"]).screenshot(**_kw)
    else:
        _kw["full_page"] = bool(_a["full_page"])
        _bw_raw_bytes = page.screenshot(**_kw)
    _url = page.url
    _title = page.title()
_w, _h = None, None
try:
    from PIL import Image
    with Image.open(io.BytesIO(_bw_raw_bytes)) as _im:
        _w, _h = _im.size
except Exception:
    pass
_bw_res = {
    "url": _url,
    "title": _title,
    "mime_type": "image/jpeg" if _a["format"] == "jpeg" else "image/png",
    "bytes": len(_bw_raw_bytes),
    "width": _w,
    "height": _h,
}
"""
    + _EMIT_RESULT_SNIPPET
)


def handle_screenshot(args: dict[str, Any]) -> ToolCallOutcome:
    try:
        sid = _require_str(args, "session_id")
        full_page = _optional_bool(args, "full_page", False)
        ref, selector = _resolve_target_locator(args, required=False)
        fmt = _optional_str(args, "format") or "png"
        if fmt not in ("png", "jpeg"):
            raise ValueError(f"format must be 'png' or 'jpeg', got {fmt!r}")
        quality = _optional_int(args, "quality", minimum=0, maximum=100)
        save_to = _optional_str(args, "save_to")
        timeout_ms = _optional_int(args, "timeout_ms", minimum=100)
    except Exception as exc:  # noqa: BLE001
        return _error_from_exception(exc)

    data, raw_bytes, _, err = _run_executor_json(
        sid,
        _SCREENSHOT_CODE,
        {
            "full_page": full_page,
            "target": ref or selector,
            "format": fmt,
            "quality": quality,
            "timeout_ms": timeout_ms,
        },
        timeout_ms=_call_deadline_ms(timeout_ms),
        with_binary_out=True,
    )
    if err is not None:
        return err

    meta = {"session_id": sid, **(data or {})}
    image_bytes = raw_bytes or b""

    if save_to is not None:
        try:
            dest = Path(save_to)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(image_bytes)
        except OSError as exc:
            return error_outcome("FileWriteError", f"could not write save_to={save_to!r}: {exc}")
        meta["saved_to"] = str(dest)
        return ok_outcome(meta)

    image_block = {
        "type": "image",
        "data": base64.b64encode(image_bytes).decode("ascii"),
        "mimeType": str(meta.get("mime_type") or "image/png"),
    }
    return ok_outcome(meta, extra_content=[image_block])


_TABS_CODE = (
    """
import json, os
_bw_res = {"tabs": tabs()}
"""
    + _EMIT_RESULT_SNIPPET
)


def handle_tabs(args: dict[str, Any]) -> ToolCallOutcome:
    try:
        sid = _require_str(args, "session_id")
        timeout_ms = _optional_int(args, "timeout_ms", minimum=100)
    except Exception as exc:  # noqa: BLE001
        return _error_from_exception(exc)

    data, _, _, err = _run_executor_json(
        sid,
        _TABS_CODE,
        {},
        timeout_ms=_call_deadline_ms(timeout_ms),
    )
    if err is not None:
        return err
    return ok_outcome({"session_id": sid, "tabs": list((data or {}).get("tabs") or [])})


_SWITCH_TAB_CODE = (
    """
import json, os
from browserwright.repl.handoff_guard import check_guard
from browserwright.session import current_session
from browserwright.session_runtime import bind_target
_a = json.loads(os.environ["BW_MCP_ARGS"])
_target = _a["target"]
check_guard("switch_tab")
_open = tabs()
_exact = [t for t in _open if t.get("targetId") == _target]
if _exact:
    _bound = bind_target(current_session(), _target)
else:
    _bound = switch_tab(_target)
_bw_res = {
    "target_id": str(_bound.get("targetId") or ""),
    "url": page.url,
    "title": page.title(),
}
"""
    + _EMIT_RESULT_SNIPPET
)


def handle_switch_tab(args: dict[str, Any]) -> ToolCallOutcome:
    try:
        sid = _require_str(args, "session_id")
        target = _require_str(args, "target")
        timeout_ms = _optional_int(args, "timeout_ms", minimum=100)
    except Exception as exc:  # noqa: BLE001
        return _error_from_exception(exc)

    data, _, _, err = _run_executor_json(
        sid,
        _SWITCH_TAB_CODE,
        {"target": target},
        timeout_ms=_call_deadline_ms(timeout_ms),
    )
    if err is not None:
        return err
    return ok_outcome({"session_id": sid, **(data or {})})


# ---- Handoff handlers (4) --------------------------------------------------


_HANDOFF_START_CODE = (
    """
import json, os
_a = json.loads(os.environ["BW_MCP_ARGS"])
_h = handoff(_a["reason"], timeout=_a["timeout_s"])
_bw_res = {
    "id": _h.id,
    "url": _h.url,
    "expires_at": _h.expires_at,
    "timeout_s": _h.timeout_s,
    "state": _h.state,
    "reason": _h.reason,
    "created": _h.created,
    "bark_configured": _h.bark_configured,
}
"""
    + _EMIT_RESULT_SNIPPET
)


def handle_handoff_start(args: dict[str, Any]) -> ToolCallOutcome:
    try:
        sid = _require_str(args, "session_id")
        reason = _require_str(args, "reason")
        timeout_s = _optional_float(args, "timeout_s", default=900.0, minimum=1.0, maximum=3600.0)
    except Exception as exc:  # noqa: BLE001
        return _error_from_exception(exc)

    data, _, _, err = _run_executor_json(
        sid,
        _HANDOFF_START_CODE,
        {"reason": reason, "timeout_s": timeout_s},
        timeout_ms=DEFAULT_TIMEOUT_MS,
    )
    if err is not None:
        return err
    return ok_outcome({"session_id": sid, **(data or {})})


def handle_handoff_wait(args: dict[str, Any]) -> ToolCallOutcome:
    try:
        hid = _require_str(args, "handoff_id")
        timeout_s = _optional_float(args, "timeout_s", default=100.0, minimum=0.0, maximum=100.0)
        assert timeout_s is not None
        res = call_handoff_wait(hid, timeout_s=timeout_s)
    except Exception as exc:  # noqa: BLE001
        return _error_from_exception(exc)
    return ok_outcome(res)


def handle_handoff_status(args: dict[str, Any]) -> ToolCallOutcome:
    try:
        hid = _optional_str(args, "handoff_id")
        if hid is not None:
            res = call_handoff_wait(hid, timeout_s=0.0)
            return ok_outcome(res)
        res = asyncio.run(
            _call_control_rpc(
                "BrowserwrightDaemon.handoff.list",
                {},
                client_label="mcp-handoff-status",
                timeout=15.0,
            )
        )
        return ok_outcome({"handoffs": list(res.get("handoffs") or [])})
    except Exception as exc:  # noqa: BLE001
        return _error_from_exception(exc)


def handle_handoff_cancel(args: dict[str, Any]) -> ToolCallOutcome:
    try:
        hid = _require_str(args, "handoff_id")
        res = call_handoff_cancel(hid)
    except Exception as exc:  # noqa: BLE001
        return _error_from_exception(exc)
    return ok_outcome(res)


# ---- Extension handlers (2) ------------------------------------------------


_EXECUTE_WRAPPER_CODE = (
    """
import ast as _bw_ast, json as _bw_json, os as _bw_os
_bw_args = _bw_json.loads(_bw_os.environ["BW_MCP_ARGS"])
_bw_src = _bw_args["code"]
_bw_tree = _bw_ast.parse(_bw_src, "<mcp-execute>", "exec")
_bw_has_val = False
_bw_val = None
if _bw_tree.body and isinstance(_bw_tree.body[-1], _bw_ast.Expr):
    _bw_last = _bw_tree.body.pop()
    if _bw_tree.body:
        exec(compile(_bw_tree, "<mcp-execute>", "exec"), globals())
    _bw_val = eval(compile(_bw_ast.Expression(_bw_last.value), "<mcp-execute>", "eval"), globals())
    _bw_has_val = True
else:
    exec(compile(_bw_tree, "<mcp-execute>", "exec"), globals())

_bw_ret_repr = repr(_bw_val) if _bw_has_val else None
_bw_json_val = None
if _bw_has_val:
    try:
        _bw_json.dumps(_bw_val, ensure_ascii=False, allow_nan=False)
        _bw_json_val = _bw_val
    except (TypeError, ValueError):
        _bw_json_val = None

_bw_res = {
    "value": _bw_json_val,
    "return_value": _bw_ret_repr,
}
"""
    + _EMIT_RESULT_SNIPPET
)


def _resolve_forwarded_env(raw_names: Any) -> dict[str, str]:
    if raw_names is None:
        return {}
    if not isinstance(raw_names, list) or not all(isinstance(x, str) for x in raw_names):
        raise ValueError("'env_names' must be a list of environment variable names")
    out: dict[str, str] = {}
    for name in raw_names:
        if not is_valid_env_name(name):
            raise ValueError(f"invalid env var name: {name!r}")
        if name not in os.environ:
            raise ValueError(f"requested env var is not set: {name!r}")
        out[name] = os.environ[name]
    return out


def handle_execute(args: dict[str, Any]) -> ToolCallOutcome:
    try:
        sid = _require_str(args, "session_id")
        code = args.get("code")
        if not isinstance(code, str) or not code.strip():
            raise ValueError("'code' must be a non-empty string")
        timeout_s = _optional_float(args, "timeout_s", default=float(DEFAULT_CALL_TIMEOUT_S), minimum=0.1)
        assert timeout_s is not None
        extra_env = _resolve_forwarded_env(args.get("env_names"))
    except Exception as exc:  # noqa: BLE001
        return _error_from_exception(exc)

    data, _, resp, err = _run_executor_json(
        sid,
        _EXECUTE_WRAPPER_CODE,
        {"code": code},
        timeout_ms=max(100, int(timeout_s * 1000)),
        extra_env=extra_env,
    )
    if err is not None:
        return err

    console = _strip_mcp_markers(resp.console) if resp is not None else ""
    return ok_outcome({
        "session_id": sid,
        "console": console,
        "value": (data or {}).get("value"),
        "return_value": (data or {}).get("return_value"),
        "warnings": list(resp.warnings) if resp is not None else [],
        "truncated": bool(resp.truncated) if resp is not None else False,
    })


_SEARCH_CODE = (
    """
import json, os
from browserwright.repl.search import search_page
_a = json.loads(os.environ["BW_MCP_ARGS"])
_bw_res = search_page(
    page,
    _a["query"],
    limit=int(_a["limit"]),
    search_url=_a["search_url"],
)
"""
    + _EMIT_RESULT_SNIPPET
)


def handle_search(args: dict[str, Any]) -> ToolCallOutcome:
    try:
        query = _require_str(args, "query")
        limit = _optional_int(args, "limit", default=DEFAULT_SEARCH_LIMIT, minimum=1)
        assert limit is not None
        search_url = _optional_str(args, "search_url") or DEFAULT_SEARCH_URL
        if "{query}" not in search_url:
            raise ValueError("'search_url' must contain '{query}'")
        timeout_s = _optional_float(args, "timeout_s", default=float(DEFAULT_CALL_TIMEOUT_S), minimum=1.0)
        assert timeout_s is not None
        explicit_sid = _optional_str(args, "session_id")
        backend = _optional_str(args, "backend") or "extension"
        create = _optional_bool(args, "create", False)
        attach = _optional_str(args, "attach")
        name = _optional_str(args, "name") or "search"
        if explicit_sid is None:
            if attach is not None:
                backend = "cdp"
            elif backend == "cdp" and not create:
                create = True
            if backend not in ("extension", "cdp"):
                raise ValueError("backend must be 'extension' or 'cdp'")
    except Exception as exc:  # noqa: BLE001
        return _error_from_exception(exc)

    throwaway_rec: dict[str, Any] | None = None
    sid = explicit_sid
    try:
        if sid is None:
            made = session_create.new(
                backend=backend,
                create=create,
                attach=attach,
                name=name,
                reuse=False,
            )
            sid = made.id
            throwaway_rec = reg.get(sid)

        data, _, _, err = _run_executor_json(
            sid,
            _SEARCH_CODE,
            {"query": query, "limit": limit, "search_url": search_url},
            timeout_ms=max(1000, int(timeout_s * 1000)),
        )
        if err is not None:
            return err
        return ok_outcome(data or {})
    except Exception as exc:  # noqa: BLE001
        return _error_from_exception(exc)
    finally:
        if throwaway_rec is not None:
            with contextlib.suppress(Exception):
                session_create.end(throwaway_rec)


HANDLERS: dict[str, Callable[[dict[str, Any]], ToolCallOutcome]] = {
    "session_new": handle_session_new,
    "session_list": handle_session_list,
    "session_attach_active": handle_session_attach_active,
    "session_recover": handle_session_recover,
    "session_end": handle_session_end,
    "navigate": handle_navigate,
    "click": handle_click,
    "fill": handle_fill,
    "press": handle_press,
    "wait_for": handle_wait_for,
    "eval_js": handle_eval_js,
    "snapshot": handle_snapshot,
    "read_markdown": handle_read_markdown,
    "screenshot": handle_screenshot,
    "tabs": handle_tabs,
    "switch_tab": handle_switch_tab,
    "handoff_start": handle_handoff_start,
    "handoff_wait": handle_handoff_wait,
    "handoff_status": handle_handoff_status,
    "handoff_cancel": handle_handoff_cancel,
    "execute": handle_execute,
    "search": handle_search,
}
