"""Tailscale API steps for scripts/dev-takeover-tailnet.sh (dev only).

Runs inside `approved-secret exec`, which puts the token in TS_TOKEN. The
phase is the first argument, so each Telegram card names what it is for:

  define  <svc>            Service definition + a grant for group:admin only.
                           Stops on anything it can't prove is exactly that.
  approve <svc> <node-id>  Approve this host, then wait until the API reports it
                           approved:manual and configured=ready.
  revoke  <svc> <node-id>  Revoke this host's approval.

The token never reaches argv or output: it is checked for a plain token shape
first, and unexpected exceptions print only their type (some echo request
headers). TS_API_BASE overrides the API URL for tests.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

API = os.environ.get("TS_API_BASE", "https://api.tailscale.com/api/v2").rstrip("/")
PORTS = ["tcp:443"]
GRANT = {"src": ["group:admin"], "ip": ["tcp:443"]}  # plus "dst": [svc]
READY_WAIT_S = float(os.environ.get("TS_READY_WAIT_S", "60"))


class Stop(Exception):
    """A check failed: print the message, change nothing more."""


def _token() -> str:
    token = os.environ.get("TS_TOKEN", "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{16,256}", token):
        raise Stop("the Tailscale token from the vault is empty or not a plain token "
                   "(whitespace or other characters); fix the vault item")
    return token


def call(method: str, path: str, body=None, headers=None):
    data = body if isinstance(body, (bytes, type(None))) else json.dumps(body).encode()
    req = urllib.request.Request(API + path, data=data, method=method)
    req.add_header("Authorization", f"Bearer {_token()}")
    if body is not None and not isinstance(body, bytes):
        req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read()


def _json(status: int, out: bytes, what: str):
    if status != 200:
        raise Stop(f"{what} failed: HTTP {status} {out.decode(errors='replace')[:300]}")
    return json.loads(out)


def _mentions(value, svc: str) -> bool:
    return svc in json.dumps(value)


def _grant_state(policy: dict, svc: str) -> str:
    """'absent', 'ok' (exactly our one grant), or raise Stop on any conflict."""
    for approver_key, approvers in (policy.get("autoApprovers") or {}).items():
        if _mentions(approvers, svc):
            raise Stop(f"autoApprovers.{approver_key} names {svc}; hosts must be approved "
                       "by hand (runbook rule 7). Remove it first.")
    ours = [g for g in policy.get("grants") or [] if _mentions(g.get("dst"), svc)]
    if not ours:
        return "absent"
    if ours == [{**GRANT, "dst": [svc]}]:
        return "ok"
    raise Stop(f"the policy already has other grant(s) for {svc}: {json.dumps(ours)}. "
               f"Expected exactly one: {json.dumps({**GRANT, 'dst': [svc]})}. Fix it by hand.")


def define(svc: str) -> None:
    st, _, out = call("GET", f"/tailnet/-/services/{svc}")
    if st == 404:
        st, _, out = call("PUT", f"/tailnet/-/services/{svc}", {"name": svc, "ports": PORTS})
        _json(st, out, "service definition")
        print(f"1) service {svc}: created")
    else:
        info = _json(st, out, "service lookup")
        if sorted(info.get("ports") or []) != PORTS:
            raise Stop(f"service {svc} exists with ports {info.get('ports')}, expected {PORTS}")
        print(f"1) service {svc}: already defined, unchanged")

    st, _, out = call("GET", "/tailnet/-/acl", headers={"Accept": "application/json"})
    state = _grant_state(_json(st, out, "policy read"), svc)
    if state == "ok":
        print("2) grant for group:admin: already present, unchanged")
        return
    # Insert as text into the HuJSON policy so its comments survive.
    st, hdrs, pol = call("GET", "/tailnet/-/acl", headers={"Accept": "application/hujson"})
    if st != 200:
        raise Stop(f"policy read (HuJSON) failed: HTTP {st}")
    etag, text = hdrs.get("ETag"), pol.decode()
    anchor = '"grants": ['
    if text.count(anchor) != 1:
        raise Stop(f'policy has no single `"grants": [` array; add by hand: '
                   f"{json.dumps({**GRANT, 'dst': [svc]})}")
    entry = ("\n\t\t// browserwright dev takeover page (dev only; scripts/dev-takeover-tailnet.sh)\n"
             f"\t\t{json.dumps({**GRANT, 'dst': [svc]})},")
    new = text.replace(anchor, anchor + entry, 1).encode()
    st, _, out = call("POST", "/tailnet/-/acl/validate", new, {"Content-Type": "application/hujson"})
    if st != 200 or b'"message"' in out:
        raise Stop(f"policy validation failed: HTTP {st} {out.decode(errors='replace')[:300]}")
    st, _, out = call("POST", "/tailnet/-/acl", new,
                      {"Content-Type": "application/hujson", "If-Match": etag or ""})
    if st != 200:
        raise Stop(f"policy update failed: HTTP {st} {out.decode(errors='replace')[:300]}")
    # Read back the effective policy: the grant must now be exactly ours.
    st, _, out = call("GET", "/tailnet/-/acl", headers={"Accept": "application/json"})
    if _grant_state(_json(st, out, "policy re-read"), svc) != "ok":
        raise Stop("the grant is not in the effective policy after the update")
    print("2) grant for group:admin: added")


def _host(svc: str, node_id: str):
    st, _, out = call("GET", f"/tailnet/-/services/{svc}/devices")
    hosts = _json(st, out, "host list").get("hosts") or []
    return next((h for h in hosts if h.get("stableNodeID") == node_id), None)


def approve(svc: str, node_id: str) -> None:
    st, _, out = call("POST", f"/tailnet/-/services/{svc}/device/{node_id}/approved",
                      {"approved": True})
    res = _json(st, out, "host approval")
    if not res.get("approved") or res.get("autoApproved"):
        raise Stop(f"unexpected approval result: {res}")
    deadline = time.monotonic() + READY_WAIT_S
    while True:
        host = _host(svc, node_id)
        if host and host.get("approvalLevel") == "approved:manual" and host.get("configured") == "ready":
            print(f"4) host {node_id}: approved:manual, configured=ready")
            return
        if time.monotonic() >= deadline:
            raise Stop(f"host {node_id} is not ready after {READY_WAIT_S:.0f} s: {host}")
        time.sleep(2)


def revoke(svc: str, node_id: str) -> None:
    st, _, out = call("POST", f"/tailnet/-/services/{svc}/device/{node_id}/approved",
                      {"approved": False})
    if st == 404:
        print(f"host {node_id}: no approval for {svc}, nothing to revoke")
        return
    res = _json(st, out, "approval revoke")
    if res.get("approved"):
        raise Stop(f"approval still set after revoke: {res}")
    print(f"host {node_id}: approval for {svc} revoked")


def main(argv: list[str]) -> int:
    phases = {"define": (define, 1), "approve": (approve, 2), "revoke": (revoke, 2)}
    if not argv or argv[0] not in phases or len(argv) - 1 != phases[argv[0]][1]:
        print(__doc__, file=sys.stderr)
        return 2
    fn, _n = phases[argv[0]]
    try:
        _token()
        fn(*argv[1:])
    except Stop as e:
        print(f"stopped: {e}", file=sys.stderr)
        return 1
    except Exception as e:  # never print the message: it can carry request headers
        print(f"stopped: unexpected {type(e).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
