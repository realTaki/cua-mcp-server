#!/bin/bash
# 用 Tailscale Funnel 把 Pomerium 开到公网：443 是 MCP 入口，8443 是登录回调。
# 用法：scripts/funnel.sh on | off | status
set -euo pipefail
case "${1:-status}" in
  on)  sudo tailscale funnel --bg --https=443  http://127.0.0.1:18443
       sudo tailscale funnel --bg --https=8443 http://127.0.0.1:18443 ;;
  off) sudo tailscale funnel --https=443 off || true
       sudo tailscale funnel --https=8443 off || true ;;
  *)   sudo tailscale funnel status ;;
esac
