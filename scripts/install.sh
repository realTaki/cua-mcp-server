#!/bin/bash
# 在 example-gateway 上把服务装好（可重复执行）。先要有 ~/.config/cua-mcp-server/ 里的
#   github-client-id、github-client-secret；pomerium.env、cookie/shared secret 缺了会自动生成。
set -euo pipefail
R=$(cd "$(dirname "$0")/.." && pwd)
C=$HOME/.config/cua-mcp-server
install -d -m 700 "$C"
for f in cookie-secret shared-secret; do
  [ -s "$C/$f" ] || (umask 077; head -c 32 /dev/urandom | base64 | tr -d "\n" > "$C/$f")
done
[ -s "$C/pomerium.env" ] || (umask 077; printf 'IDP_CLIENT_ID=%s\n' "$(cat "$C/github-client-id")" > "$C/pomerium.env")
for u in cua-mcp-tailscaled cua-mcp-daemon cua-mcp-proxy cua-mcp-pomerium; do
  systemctl --user link "$R/systemd/$u.service" >/dev/null
done
systemctl --user daemon-reload
systemctl --user enable --now cua-mcp-tailscaled cua-mcp-daemon cua-mcp-proxy cua-mcp-pomerium
systemctl --user --no-pager status cua-mcp-tailscaled cua-mcp-daemon cua-mcp-proxy cua-mcp-pomerium | grep -E "●|Active:"
