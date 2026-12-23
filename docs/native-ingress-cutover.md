# Deploy or migrate the native HTTPS ingress

The public service has one origin and one OAuth-protected MCP resource. On the gateway host, run the [native gateway](../gateway/NATIVE-OAUTH.md) bound to loopback with the real HTTPS base URL. Keep the CUA daemon and stdio proxy on the private network. Register the upstream GitHub callback at the ordinary HTTPS origin, not on a separate public port.

| HTTPS path | Local recipient | Verification |
|---|---|---|
| `/mcp`, OAuth discovery, registration, authorize, token, revoke, GitHub callback | Native FastMCP listener | Metadata names the public issuer, unauthorized MCP POST gets a Bearer challenge, authorized clients can operate on the intended Space. |
| `/workbench-key/` | File service, preserving path | The [key page](workbench-native-key-page.md) checks its registered public client and the general MCP catalog before enabling Copy. |
| `/f/` | File service, preserving path | The authorized operator's transfer uses the correct method and bytes once; a second use fails. |

## Configure Funnel

Inspect and save the dedicated node's current Funnel configuration in a private operator directory first. These example commands change the public origin; substitute your verified, authenticated loopback listener. Set the narrow mounts **before** switching the root. The target paths restore the prefix stripped by Funnel. Never point the public root at the raw stdio bridge or an unauthenticated gateway.

```bash
set -eu
: "${NATIVE_PORT:?Set to the verified OAuth-enabled loopback port}"
ts=(tailscale "--socket=${XDG_RUNTIME_DIR:?}/cua-tailscaled.sock")
f443() { "${ts[@]}" funnel --bg --yes --https=443 "$@"; }
f443 --set-path=/f/ http://127.0.0.1:18700/f/
f443 --set-path=/workbench-key/ http://127.0.0.1:18700/workbench-key/
f443 --set-path=/ "http://127.0.0.1:$NATIVE_PORT"
"${ts[@]}" funnel status
```

## Accept and roll back

Read the public resource and authorization-server metadata. Verify issuer, redirect binding, authenticated catalog and an actual allowed task per client through the new origin. Verify file transfer and browser-key registration. Do not log authorization headers, callback URLs, token payloads or file tickets. A successful handshake alone does not establish end-to-end access.

For an existing installation, keep its prior issuer state, registrations and entry until its clients accept the new path. Track compatibility mounts in the private operator inventory, not in the shared server source. Restore the old root and its exact known paths from the recorded mapping if necessary; do not reset unrelated routes. Retire obsolete ingress only when its real consumers have migrated.
