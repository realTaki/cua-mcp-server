#!/bin/bash
# The public ingress uses a dedicated, user-mode Tailscale node managed by cua-mcp-tailscaled.service.
# Forward the HTTPS and OAuth callback listeners to Pomerium. Funnel retains its setup in the node's state.
# Usage: scripts/funnel.sh on | off | status
set -euo pipefail
TS="tailscale --socket=${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/cua-tailscaled.sock"
case "${1:-status}" in
  on)  $TS funnel --bg --https=443  http://127.0.0.1:18443
       $TS funnel --bg --https=8443 http://127.0.0.1:18443 ;;
  off) $TS funnel --https=443 off || true
       $TS funnel --https=8443 off || true ;;
  *)   $TS funnel status ;;
esac
