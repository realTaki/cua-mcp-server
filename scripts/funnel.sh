#!/bin/bash
# 公网入口挂在独立的 Tailscale 节点 "cua"（cua-mcp-tailscaled.service，用户态 tailscaled）上：
# 443 是 MCP 入口，8443 是登录回调，都转到本机 Pomerium。Funnel 配置存在该节点的 state 里，重启后自动恢复。
# 用法：scripts/funnel.sh on | off | status
set -euo pipefail
TS="tailscale --socket=${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/cua-tailscaled.sock"
case "${1:-status}" in
  on)  $TS funnel --bg --https=443  http://127.0.0.1:18443
       $TS funnel --bg --https=8443 http://127.0.0.1:18443 ;;
  off) $TS funnel --https=443 off || true
       $TS funnel --https=8443 off || true ;;
  *)   $TS funnel status ;;
esac
