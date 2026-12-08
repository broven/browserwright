#!/usr/bin/env bash
# Expose this machine's DEV takeover listener on the tailnet as a Tailscale
# Service, so a phone on the tailnet can open the takeover page during
# development (#149 readiness-gate revision Q31).
#
# The takeover page has no app-layer auth (ADR-0011) and is
# credential-equivalent (vault fill, typed passwords). Who may reach it is
# decided by the tailnet policy and the per-host approval, and this script
# deliberately does NOT write either: no token can prove "group:admin only"
# against legacy ACLs and autoApprovers, and an approval window in secretary
# would let a second API call approve a host without a human looking. So the
# two decisions stay with you in the admin console (homelab
# runbooks/tailnet-lan-device.md, Service path):
#
#   1. Services page: define svc:browserwright-dev, port tcp:443   (you, once)
#   2. Policy: exactly this grant, and nothing else that reaches the Service
#      (no wider grant, no legacy ACL, no autoApprovers entry):     (you, once)
#        {"src": ["group:admin"], "dst": ["svc:browserwright-dev"], "ip": ["tcp:443"]}
#   3. this script: prove the local target, then `tailscale serve`  (sudo)
#   4. Services page: approve THIS host by hand                     (you)
#
# Step 3 checks, on the response to the Service's own host name, that
# 127.0.0.1:$PORT is a browserwright takeover listener (title), that it is not
# the machine-global daemon's port, and that it refuses a foreign Host (403).
# Until you approve the host in step 4 nobody can reach the Service.
#
# Dev only: no homepage card. Production exposure is decided at release time.
#
# Usage:
#   scripts/dev-takeover-tailnet.sh            # step 3 (idempotent)
#   scripts/dev-takeover-tailnet.sh --remove   # take this host's serve down
set -euo pipefail

SVC="svc:browserwright-dev"
PORT="${BROWSERWRIGHT_DEV_TAKEOVER_PORT:-21992}"   # the dev daemon's takeover port (mise dev-link)
GLOBAL_TAKEOVER_PORT=19991                          # the machine-global daemon: never publish it

usage() { sed -n '/^# Usage:/,/^set -euo/p' "$0" | sed '$d; s/^# \{0,1\}//'; }

case "$#:${1:-}" in
  0:) mode=setup ;;
  1:--remove) mode=remove ;;
  1:-h|1:--help) usage; exit 0 ;;
  *) usage >&2; exit 2 ;;
esac

command -v tailscale >/dev/null || { echo "tailscale not found"; exit 2; }

if [ "$mode" = remove ]; then
  sudo tailscale serve clear "$SVC"
  echo "This host no longer serves $SVC. To stop it for good, also revoke this host on the"
  echo "Service's page in the admin console (and remove the grant if you no longer want it)."
  exit 0
fi

self_json=$(tailscale status --self --json)
SUFFIX=$(python3 -I -c 'import json,sys; print((json.load(sys.stdin).get("MagicDNSSuffix") or "").rstrip("."))' <<<"$self_json")
TAGS=$(python3 -I -c 'import json,sys; print(",".join(json.load(sys.stdin)["Self"].get("Tags") or []))' <<<"$self_json")
[ -n "$TAGS" ] || { echo "This node has no tag; a Service host must be tagged (runbook prerequisite)."; exit 2; }
[ -n "$SUFFIX" ] || { echo "MagicDNS is off; the Service needs a ts.net name."; exit 2; }
[ "$PORT" != "$GLOBAL_TAKEOVER_PORT" ] || {
  echo "Port $PORT is the machine-global daemon's takeover listener; only a DEV daemon may be published."; exit 2; }
PUBLIC_HOST="browserwright-dev.${SUFFIX}"

echo "== local target: http://127.0.0.1:${PORT} as ${PUBLIC_HOST}"
body=$(mktemp)
trap 'rm -f "$body"' EXIT
# The phone's requests arrive with the Service's host name: judge that response.
code_public=$(curl -sS -o "$body" -w '%{http_code}' -H "Host: ${PUBLIC_HOST}" "http://127.0.0.1:${PORT}/" || true)
code_other=$(curl -sS -o /dev/null -w '%{http_code}' -H "Host: not-this-host.invalid" "http://127.0.0.1:${PORT}/" || true)
if [ "$code_public" = "403" ] && [ "$code_other" = "403" ]; then
  echo "The takeover listener on ${PORT} refuses Host ${PUBLIC_HOST}: its public URL isn't set."
  echo "Restart the dev daemon with BD_TAKEOVER_PUBLIC_URL=https://${PUBLIC_HOST} and run this again."; exit 2
fi
if [ "$code_public" != "200" ] || ! grep -q '<title>Browserwright Handoffs</title>' "$body" \
   || [ "$code_other" != "403" ]; then
  echo "127.0.0.1:${PORT} doesn't answer as a browserwright takeover listener for ${PUBLIC_HOST}"
  echo "(HTTP ${code_public} for it, ${code_other} for a foreign Host). Start the dev daemon first:"
  echo "  mise run dev-link; BD_TAKEOVER_PUBLIC_URL=https://${PUBLIC_HOST} browserwright-daemon-dev serve"
  exit 2
fi

echo "== serve: $SVC -> http://127.0.0.1:${PORT} (sudo)"
# Until the host is approved the CLI may say an admin must approve it. That is expected.
sudo tailscale serve --bg --service="$SVC" --https=443 "http://127.0.0.1:${PORT}"

cat <<EOF

This host now offers $SVC. Nobody can reach it until you, in the admin console:
  - check the policy has exactly this grant for it and nothing wider (no legacy ACL,
    no autoApprovers entry):
      {"src": ["group:admin"], "dst": ["$SVC"], "ip": ["tcp:443"]}
  - approve this host ($(hostname)) on the Service's page.
Then open https://${PUBLIC_HOST}/ from a tailnet client (the first HTTPS request can
take 15-35 s while the certificate is issued; runbook pitfall 8).
EOF
