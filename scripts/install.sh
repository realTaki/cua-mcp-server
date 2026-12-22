#!/bin/bash
# Install the gateway services on the designated host. Safe to rerun after supplying the OAuth credential files.
# If absent, the script creates the environment file and the cookie and shared secrets.
set -euo pipefail
R=$(cd "$(dirname "$0")/.." && pwd)
C=$HOME/.config/cua-mcp-server
install -d -m 700 "$C"
/usr/bin/python3 -I "$R/scripts/deploy.py" check
for f in cookie-secret shared-secret; do
  [ -s "$C/$f" ] || (umask 077; head -c 32 /dev/urandom | base64 | tr -d "\n" > "$C/$f")
done
[ -s "$C/pomerium.env" ] || (umask 077; printf 'IDP_CLIENT_ID=%s\n' "$(cat "$C/github-client-id")" > "$C/pomerium.env")
BASE=$HOME/.local/share/cua-mcp-server
install -d -m 700 "$BASE"
ln -sfnT "$R" "$BASE/repo"
V=$BASE/gateway-venv
[ -x "$V/bin/python" ] || uv venv -q --python 3.14 "$V"
VIRTUAL_ENV="$V" uv pip install -q -r "$R/gateway/requirements.txt"
for u in cua-mcp-tailscaled cua-mcp-daemon cua-mcp-proxy cua-mcp-gateway cua-mcp-pomerium cua-mcp-files cua-mcp-keepwarm; do
  systemctl --user link "$R/systemd/$u.service" >/dev/null
done
systemctl --user link "$R/systemd/cua-mcp-keepwarm.timer" >/dev/null
mkdir -p "$HOME/.config/systemd/user/cua-spacesd-host.service.d" "$HOME/bin"
ln -sf "$R/systemd/cua-spacesd-host.service.d/wait-display.conf" "$HOME/.config/systemd/user/cua-spacesd-host.service.d/wait-display.conf"
ln -sf "$R/scripts/cua-files" "$HOME/bin/cua-files"
systemctl --user daemon-reload
systemctl --user enable --now cua-mcp-tailscaled cua-mcp-daemon cua-mcp-proxy cua-mcp-gateway cua-mcp-pomerium cua-mcp-files cua-mcp-keepwarm.timer
systemctl --user --no-pager status cua-mcp-tailscaled cua-mcp-daemon cua-mcp-proxy cua-mcp-gateway cua-mcp-pomerium cua-mcp-files | grep -E "●|Active:"
