#!/usr/bin/env bash
# Expose this machine's DEV takeover listener on the tailnet as a Tailscale
# Service, so a phone on the tailnet can open the takeover page during
# development (#149 readiness-gate revision Q31).
#
# Follows homelab runbooks/tailnet-lan-device.md, Service path:
#   1. define the Service via the API        (needs the Tailscale token)
#   2. grant it to group:admin only           (needs the Tailscale token)
#   3. `tailscale serve --service=...` here   (needs root on this machine)
#   4. approve THIS host for the Service      (needs the Tailscale token)
# Rule 7 of that runbook: no autoApprovers. The takeover page is
# credential-equivalent (vault fill, typed passwords), so each host is
# approved by hand.
#
# Steps 1, 2 and 4 run inside ONE `approved-secret exec`, which means ONE
# Telegram approval card ("Tailscale access token"). Every run of this script
# makes a new card, so don't loop it. Step 3 runs under sudo.
#
# The tailnet policy is HuJSON with comments. This script never round-trips it
# through JSON (that would drop the comments). It inserts one grant entry as
# text, validates it with /acl/validate, and posts with If-Match.
#
# Dev only: no homepage card. Production exposure is decided at release time.
#
# Usage:
#   scripts/dev-takeover-tailnet.sh            # set up (idempotent)
#   scripts/dev-takeover-tailnet.sh --remove   # take the local serve down
set -euo pipefail

SVC="svc:browserwright-dev"
PORT="${BROWSERWRIGHT_DEV_TAKEOVER_PORT:-21992}"   # the dev daemon's takeover port (mise dev-link)

if [ "${1:-}" = "--remove" ]; then
  sudo tailscale serve clear "$SVC"
  echo "Local serve for $SVC removed. The Service definition and grant stay;"
  echo "delete them by hand via the API if you no longer want them (runbook: 回滚)."
  exit 0
fi

command -v approved-secret >/dev/null || { echo "approved-secret not found (secretary)"; exit 2; }
curl -fsS -o /dev/null "http://127.0.0.1:${PORT}/" \
  || { echo "No dev takeover listener on 127.0.0.1:${PORT}. Start the dev daemon first (mise run dev-link; browserwright-daemon-dev serve)."; exit 2; }

NODE_ID=$(tailscale status --self --json | python3 -c 'import json,sys; print(json.load(sys.stdin)["Self"]["ID"])')
TAGS=$(tailscale status --self --json | python3 -c 'import json,sys; print(",".join(json.load(sys.stdin)["Self"].get("Tags") or []))')
[ -n "$TAGS" ] || { echo "This node has no tag; a Service host must be tagged (runbook prerequisite)."; exit 2; }

echo "== 3) local serve: $SVC -> http://127.0.0.1:${PORT} (sudo)"
# The CLI may say 'approval from an admin is required'. That's expected until step 4.
sudo tailscale serve --bg --service="$SVC" --https=443 "http://127.0.0.1:${PORT}" || true

echo "== 1, 2, 4) Service definition, grant, host approval (one Telegram card)"
approved-secret exec \
  --reason "browserwright dev: define ${SVC}, grant group:admin, approve host $(hostname) (homelab runbook tailnet-lan-device)" \
  --item "Tailscale access token" password=TS_TOKEN \
  -- python3 -I - "$SVC" "$NODE_ID" <<'PY'
import json, os, sys, urllib.request, urllib.error

svc, node_id = sys.argv[1], sys.argv[2]
token = os.environ["TS_TOKEN"]
API = "https://api.tailscale.com/api/v2"

def call(method, path, body=None, headers=None):
    data = body if isinstance(body, (bytes, type(None))) else json.dumps(body).encode()
    req = urllib.request.Request(API + path, data=data, method=method)
    req.add_header("Authorization", f"Bearer {token}")
    if body is not None and not isinstance(body, bytes):
        req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read()

# 1) Service definition (idempotent PUT)
st, _, out = call("PUT", f"/tailnet/-/services/{svc}", {"name": svc, "ports": ["tcp:443"]})
print("1) service definition:", st)
if st >= 300:
    print(out.decode(errors="replace")[:500]); sys.exit(1)

# 2) Grant to group:admin only: text insert into the HuJSON policy.
st, hdrs, pol = call("GET", "/tailnet/-/acl", headers={"Accept": "application/hujson"})
if st != 200:
    print("2) GET acl failed:", st); sys.exit(1)
etag = hdrs.get("ETag")
text = pol.decode()
if f'"{svc}"' in text:
    print("2) grant: already present, unchanged")
else:
    anchor = '"grants": ['
    if anchor not in text:
        print('2) policy has no `"grants": [` array; add the grant by hand:')
        print(f'   {{ "src": ["group:admin"], "dst": ["{svc}"], "ip": ["tcp:443"] }}')
        sys.exit(1)
    entry = (f'\n\t\t// browserwright dev takeover page (dev only; scripts/dev-takeover-tailnet.sh)\n'
             f'\t\t{{"src": ["group:admin"], "dst": ["{svc}"], "ip": ["tcp:443"]}},')
    new = text.replace(anchor, anchor + entry, 1)
    st, _, out = call("POST", "/tailnet/-/acl/validate", new.encode(),
                      {"Content-Type": "application/hujson"})
    if st != 200 or (out.strip() not in (b"", b"{}") and b'"message"' in out):
        print("2) validate failed:", st, out.decode(errors="replace")[:500]); sys.exit(1)
    st, _, out = call("POST", "/tailnet/-/acl", new.encode(),
                      {"Content-Type": "application/hujson", "If-Match": etag})
    print("2) grant added:", st)
    if st >= 300:
        print(out.decode(errors="replace")[:500]); sys.exit(1)

# 4) Approve THIS host (per device; never autoApprovers)
st, _, out = call("POST", f"/tailnet/-/services/{svc}/device/{node_id}/approved", {"approved": True})
print("4) host approval:", st, out.decode(errors="replace")[:200])
if st >= 300:
    sys.exit(1)
st, _, out = call("GET", f"/tailnet/-/services/{svc}/devices")
print("   hosts:", out.decode(errors="replace")[:400])
PY

echo
echo "Done. From a tailnet client:  https://browserwright-dev.<tailnet>.ts.net/"
echo "The first HTTPS request can take 15-35 s while the certificate is issued (runbook pitfall 8)."
echo "Set the daemon's public URL so push links point there:"
echo "  BD_TAKEOVER_PUBLIC_URL=https://browserwright-dev.<tailnet>.ts.net"
