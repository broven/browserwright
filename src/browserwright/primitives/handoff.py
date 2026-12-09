"""User handoff primitive + one-shot control RPC helpers (ADR-0018)."""
from __future__ import annotations

import asyncio
import contextlib
import json
from dataclasses import dataclass
from typing import Any

from ..errors import CDPError


@dataclass
class HandoffResult:
    """Returned immediately by ``handoff(reason, timeout=...)``."""

    id: str
    url: str
    expires_at: float
    timeout_s: float
    state: str
    reason: str
    created: bool = True
    requested_reason: str | None = None
    bark_configured: bool | None = None

    def __repr__(self) -> str:
        header = (
            f"HandoffResult(id={self.id!r}, url={self.url!r}, "
            f"expires_at={self.expires_at:.0f})"
        )
        lines = [header]
        if not self.created:
            note = "Handoff already pending for this session."
            if (
                self.requested_reason
                and self.requested_reason.strip()
                and self.requested_reason.strip() != self.reason
            ):
                note += (
                    f" Existing reason: {self.reason!r} "
                    f"(requested: {self.requested_reason!r})."
                )
            lines.append(note)
        if self.bark_configured is False:
            lines.append(
                "Note: Bark push is not configured — no phone notification was sent "
                "(configure via takeover /settings, ~/.config/notifyuser/endpoint, or BARK_ENDPOINT)."
            )
        lines.append(
            f"Next step: tell the user in one line to open {self.url}, then run:\n"
            f"  browserwright handoff wait {self.id}\n"
            "(re-run the same command if it exits 75)"
        )
        return "\n".join(lines)


def handoff(reason: str, timeout: int | float = 900) -> HandoffResult:
    """Hand the session's browser to the user; returns immediately with a takeover URL — follow up with `browserwright handoff wait <id>`.

    Starts a handoff for the current session on the daemon control surface and
    switches this executor into guarded mode immediately (reads keep working;
    mutating/JS/CDP calls raise ``HandoffActive`` until the user hands back).

    Idempotent while a handoff is already pending for the session: returns the
    existing pending handoff unchanged (``created=False``).

    Args:
      reason: Short human-readable instruction shown on the takeover page
        (e.g. ``"Sign in to Example"`` or ``"Solve the captcha"``).
      timeout: Expiry window in seconds (default 900, min 1, max 3600).
    """
    from ..repl.handoff_guard import apply_stamp, suspend_handoff_guard
    from ..session import current_session

    sess = current_session()
    rec = getattr(sess, "session_record", None)
    sid = rec.get("id") if isinstance(rec, dict) else None

    with suspend_handoff_guard():
        payload = sess.cdp.send(
            "BrowserwrightDaemon.handoff.start",
            reason=reason,
            timeout_s=timeout,
            bsSession=sid,
        )
    if not isinstance(payload, dict) or not payload.get("id") or not payload.get("url"):
        raise CDPError(
            method="BrowserwrightDaemon.handoff.start",
            params={"reason": reason, "timeout_s": timeout},
            cdp_message=f"daemon returned incomplete handoff payload: {payload!r}",
        )

    hid = str(payload["id"])
    gen = payload.get("gen")
    if isinstance(gen, int):
        # `guard_id` is the daemon's current pending id for this session after
        # watcher arming (None if the handoff already ended meanwhile).
        guard_id = payload["guard_id"] if "guard_id" in payload else hid
        apply_stamp(guard_id, gen)

    bark_configured = (
        payload.get("bark_configured")
        if isinstance(payload.get("bark_configured"), bool)
        else None
    )

    return HandoffResult(
        id=hid,
        url=str(payload["url"]),
        expires_at=float(payload.get("expires_at") or 0.0),
        timeout_s=float(payload.get("timeout_s") or timeout),
        state=str(payload.get("state") or "pending"),
        reason=str(payload.get("reason") or reason),
        created=bool(payload.get("created", True)),
        requested_reason=reason,
        bark_configured=bark_configured,
    )


# ---- Direct control-surface one-shot RPC for CLI `handoff wait|cancel` -----


class HandoffRpcError(Exception):
    """Error returned by the daemon control surface for a handoff verb."""

    def __init__(self, message: str, *, code: int | None = None, unreachable: bool = False):
        super().__init__(message)
        self.code = code
        self.unreachable = unreachable


async def _call_control_rpc(
    method: str,
    params: dict[str, Any],
    *,
    client_label: str,
    timeout: float,
) -> dict[str, Any]:
    """One-shot JSON-RPC to ``/control`` without ``?session=``.

    Never auto-starts a daemon (ADR-0018): an unreachable daemon raises
    ``HandoffRpcError(unreachable=True)`` which the CLI maps to exit 1.
    """
    import websockets

    from ..daemon_url import daemon_endpoint

    ep = daemon_endpoint()
    ws_url = ep.ws("/control", client=client_label)
    open_timeout = min(10.0, max(2.0, timeout))
    ws_cm = websockets.connect(
        ws_url,
        compression=None,
        proxy=None,
        open_timeout=open_timeout,
        max_size=16 * 1024 * 1024,
    )
    try:
        ws = await ws_cm.__aenter__()
    except (OSError, asyncio.TimeoutError, websockets.exceptions.WebSocketException) as e:
        raise HandoffRpcError(
            f"daemon unreachable at {ep.url}: {e}", unreachable=True
        ) from e

    try:
        await ws.send(json.dumps({"id": 1, "method": method, "params": params}))
        for _ in range(20):
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=timeout)
            except (asyncio.TimeoutError, websockets.exceptions.WebSocketException, OSError) as e:
                raise HandoffRpcError(
                    f"lost connection to daemon while running {method}: {e}",
                    unreachable=True,
                ) from e
            msg = json.loads(raw)
            if msg.get("id") == 1:
                if "error" in msg:
                    err = msg["error"] or {}
                    raise HandoffRpcError(
                        str(err.get("message") or err),
                        code=err.get("code") if isinstance(err.get("code"), int) else None,
                    )
                result = msg.get("result")
                if not isinstance(result, dict):
                    raise HandoffRpcError(f"{method} returned non-dict result: {result!r}")
                return result
        raise HandoffRpcError(f"{method} received no matching reply")
    finally:
        with contextlib.suppress(Exception):
            await ws_cm.__aexit__(None, None, None)


def call_handoff_wait(handoff_id: str, *, timeout_s: float = 100.0) -> dict[str, Any]:
    """Blocking one-shot ``BrowserwrightDaemon.handoff.wait`` call."""
    # RPC recv timeout strictly exceeds the daemon-side wait budget.
    rpc_timeout = float(timeout_s) + 15.0
    return asyncio.run(
        _call_control_rpc(
            "BrowserwrightDaemon.handoff.wait",
            {"id": handoff_id, "timeout_s": float(timeout_s)},
            client_label="cli-handoff-wait",
            timeout=rpc_timeout,
        )
    )


def call_handoff_cancel(handoff_id: str) -> dict[str, Any]:
    """One-shot ``BrowserwrightDaemon.handoff.cancel`` call."""
    return asyncio.run(
        _call_control_rpc(
            "BrowserwrightDaemon.handoff.cancel",
            {"id": handoff_id},
            client_label="cli-handoff-cancel",
            timeout=15.0,
        )
    )
