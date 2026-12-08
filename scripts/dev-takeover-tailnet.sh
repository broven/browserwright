#!/usr/bin/env bash
# Expose this machine's DEV takeover listener on the tailnet as a Tailscale
# Service, so a phone on the tailnet can open the takeover page during
# development (#149 readiness-gate revision Q31).
#
# The takeover page has no app-layer auth (ADR-0011) and is
# credential-equivalent (vault fill, typed passwords). So nothing is published
# until each step is proven, in the runbook's order
# (homelab runbooks/tailnet-lan-device.md, Service path):
#   0. the local target is the DEV takeover listener and already accepts the
#      Service's host name (no token needed)
#   1. define the Service                  } card 1: "define"
#   2. grant it to group:admin only         }   (stops on any other grant
#                                                or an autoApprovers entry)
#   3. `tailscale serve --service=...`      (sudo)
#   4. approve THIS host and wait for       card 2: "approve"
#      approved:manual + configured=ready
# Rule 7 of the runbook: no autoApprovers; each host is approved by hand.
#
# Each Telegram card ("Tailscale access token") runs a named phase of
# scripts/dev_takeover_tailnet.py, so the command on the card says what it
# does. Every run makes new cards, so don't loop it.
#
# If this host is still approved from an earlier run, step 3 publishes as soon
# as card 1 is approved; `--remove` revokes the approval so the next run
# starts closed.
#
# Dev only: no homepage card. Production exposure is decided at release time.
#
# Usage:
#   BD_TAKEOVER_PUBLIC_URL must already be set on the dev daemon (see step 0).
#   scripts/dev-takeover-tailnet.sh            # set up (idempotent)
#   scripts/dev-takeover-tailnet.sh --remove   # take the serve down, revoke this host
set -euo pipefail

SVC="svc:browserwright-dev"
PORT="${BROWSERWRIGHT_DEV_TAKEOVER_PORT:-21992}"   # the dev daemon's takeover port (mise dev-link)
GLOBAL_TAKEOVER_PORT=19991                          # the machine-global daemon: never publish it
HERE="$(cd "$(dirname "$0")" && pwd)"
API_PY="$HERE/dev_takeover_tailnet.py"

command -v tailscale >/dev/null || { echo "tailscale not found"; exit 2; }
command -v approved-secret >/dev/null || { echo "approved-secret not found (secretary)"; exit 2; }

self_json=$(tailscale status --self --json)
NODE_ID=$(python3 -I -c 'import json,sys; print(json.load(sys.stdin)["Self"]["ID"])' <<<"$self_json")
SUFFIX=$(python3 -I -c 'import json,sys; print((json.load(sys.stdin).get("MagicDNSSuffix") or "").rstrip("."))' <<<"$self_json")
TAGS=$(python3 -I -c 'import json,sys; print(",".join(json.load(sys.stdin)["Self"].get("Tags") or []))' <<<"$self_json")
[ -n "$NODE_ID" ] || { echo "Can't read this node's ID from tailscale status."; exit 2; }

secret() {  # secret <reason> <phase> [args...]: one Telegram card
  local reason=$1; shift
  approved-secret exec --reason "$reason" \
    --item "Tailscale access token" password=TS_TOKEN \
    -- python3 -I "$API_PY" "$@"
}

if [ "${1:-}" = "--remove" ]; then
  echo "== close: local serve for $SVC (sudo)"
  sudo tailscale serve clear "$SVC"
  echo "== revoke this host's approval (one Telegram card)"
  secret "browserwright dev: revoke ${SVC} on host $(hostname)" revoke "$SVC" "$NODE_ID"
  echo "Closed. The Service definition and grant stay; delete them via the API if unwanted (runbook: 回滚)."
  exit 0
fi

[ -n "$TAGS" ] || { echo "This node has no tag; a Service host must be tagged (runbook prerequisite)."; exit 2; }
[ -n "$SUFFIX" ] || { echo "MagicDNS is off; the Service needs a ts.net name."; exit 2; }
[ "$PORT" != "$GLOBAL_TAKEOVER_PORT" ] || {
  echo "Port $PORT is the machine-global daemon's takeover listener; only a DEV daemon may be published."; exit 2; }
PUBLIC_HOST="browserwright-dev.${SUFFIX}"

echo "== 0) local target: http://127.0.0.1:${PORT} must be the dev takeover listener for ${PUBLIC_HOST}"
code_public=$(curl -sS -o /dev/null -w '%{http_code}' -H "Host: ${PUBLIC_HOST}" "http://127.0.0.1:${PORT}/" || true)
code_other=$(curl -sS -o /dev/null -w '%{http_code}' -H "Host: not-this-host.invalid" "http://127.0.0.1:${PORT}/" || true)
title=$(curl -sS -H "Host: 127.0.0.1:${PORT}" "http://127.0.0.1:${PORT}/" 2>/dev/null | grep -o '<title>Browserwright Handoffs</title>' || true)
if [ -z "$title" ] || [ "$code_other" != "403" ]; then
  echo "Nothing on 127.0.0.1:${PORT} looks like a browserwright takeover listener (index ${title:+ok}${title:-missing}, foreign Host -> ${code_other})."
  echo "Start the dev daemon first (mise run dev-link; browserwright-daemon-dev serve)."; exit 2
fi
if [ "$code_public" != "200" ]; then
  echo "The dev takeover listener refuses Host ${PUBLIC_HOST} (HTTP ${code_public}): its public URL isn't set."
  echo "Restart the dev daemon with BD_TAKEOVER_PUBLIC_URL=https://${PUBLIC_HOST} and run this again."; exit 2
fi

echo "== 1, 2) Service definition and group:admin grant (Telegram card 1 of 2)"
secret "browserwright dev: define ${SVC}, grant group:admin only; next step publishes the dev takeover page" \
  define "$SVC"

echo "== 3) local serve: $SVC -> http://127.0.0.1:${PORT} (sudo)"
# Until step 4 the CLI may say an admin must approve this host. That is expected.
sudo tailscale serve --bg --service="$SVC" --https=443 "http://127.0.0.1:${PORT}"

echo "== 4) approve this host $(hostname) (Telegram card 2 of 2)"
secret "browserwright dev: approve host $(hostname) for ${SVC} (manual, no autoApprovers)" \
  approve "$SVC" "$NODE_ID"

echo
echo "Done. From a tailnet client: https://${PUBLIC_HOST}/"
echo "The first HTTPS request can take 15-35 s while the certificate is issued (runbook pitfall 8)."
