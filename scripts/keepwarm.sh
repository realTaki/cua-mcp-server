#!/bin/bash
# Keep the route from the public Funnel ingress to the gateway node active.
# An idle route can briefly return Bad Gateway while Tailscale re-establishes a direct path.
# Resolve the ingress addresses in public DNS and query the OAuth metadata endpoint without signing in.
H=mcp.example.net
for ip in $(dig +short @1.1.1.1 "$H" A 2>/dev/null | sort -u); do
  curl -s -o /dev/null --max-time 10 --resolve "$H:443:$ip" "https://$H/.well-known/oauth-authorization-server" || true
done
