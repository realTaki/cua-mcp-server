#!/bin/bash
# Keep the route from the public Funnel ingress to the gateway node active.
# An idle route can briefly return Bad Gateway while Tailscale re-establishes a direct path.
# Resolve the ingress addresses in public DNS and query the OAuth metadata endpoint without signing in.
origin=${CUA_PUBLIC_ORIGIN:?missing deployment origin}
H=${origin#https://}
PORT=443
if [[ $H == *:* ]]; then PORT=${H##*:}; H=${H%:*}; fi
for ip in $(dig +short @1.1.1.1 "$H" A 2>/dev/null | sort -u); do
  curl -s -o /dev/null --max-time 10 --resolve "$H:$PORT:$ip" "$origin/.well-known/oauth-authorization-server" || true
done
