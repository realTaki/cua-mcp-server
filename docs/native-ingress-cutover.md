# Switching the public MCP to native FastMCP OAuth

**Operator runbook, not an installer.** The Phoenix public origin and its
`/mcp` URL stay the same. Funnel remains the TLS terminator. The native
gateway owns the **one public issuer** on HTTPS 443. This does not require a
second general gateway in Toronto, an additional reverse proxy, or rewriting
the one-time file server as ASGI. The commands below **change public routing**:
run only in the agreed release window, after the existing repair is accepted.

## What actually moves

| Public path | Destination after switching 443 | Contract |
|---|---|---|
| `/mcp`; discovery, registration, consent, authorize, token, revoke, upstream callback | native FastMCP candidate on Phoenix loopback | One explicit public HTTPS base URL. Main MCP still requires OAuth and the allowed GitHub identity; preserve stateless Streamable HTTP and folded tools. The native **stdio bridge** on 18600 is never a public target. |
| `/f/<ticket>` | existing file listener, 18700 | Same URL, HTTP method, request body and one-time state; existing HEAD, upload/download, expiry and anti-replay behavior. No OAuth redirect here. |
| `/workbench-key/` and its callback/assets | same 18700 listener | Static public OAuth client; keeps the exact browser redirect URI. Its JS and client registration must target the **new** issuer's advertised endpoints and public client ID. This file server is a Python HTTP handler, not an ASGI app. |
| `/workbench-readonly/mcp` (Test1) | existing scoped diagnostics on Phoenix 18611 | Preserve incoming Bearer, challenge, two-tool profile and content length. Reject other routes at that handler. Temporary until its clients move. |
| `/workbench-ten/mcp` | temporary existing loopback Pomerium listener 18443, its **existing exact Ten route**, then Toronto private peer-checked ingress 18614 → project listener 18612 | No new public Toronto listener. The project backend still authorizes the project key. The old listener is used only to reach the existing Toronto hop, not to issue credentials for the new general MCP. |

Before migration the dedicated Funnel has only a root mapping on each of
443 and 8443, both to 18443. The deployed Pomerium unit uses its private
configuration override, which includes both project routes; rendering the
repository's base template alone is **not** a rollback. Keep the private
configuration, database, old gateway, file service, client registration and
old app callback untouched until rollback is no longer needed.

## Prepare, then switch

1. Bring the native **OAuth-enabled** gateway up on a separate, loopback-only
   candidate port. Set its base URL to the real 443 origin, not localhost. Check
   its unauthorized MCP POST returns **401**, the Bearer challenge points to
   the expected resource, and discovery advertises that public issuer. A
   tool listing without authentication is a release stop. Check approved
   GitHub accounts only, S256, issuer persistence across restart, and the
   Workbench public-client binding. Restore the existing MCP request size
   boundary (16 MiB), without applying it to file transfers. Disable or redact
   raw request-target, query, Authorization, body and referrer logging in
   gateway/ingress access and error logs.
2. Keep the **old** `:8443/oauth2/callback` mapping until legacy flows expire
   or are deliberately retired. Register native `https://<same-host>/oauth2/callback`
   (443, no explicit port) with the GitHub app configured for the new issuer.
   Use the **same GitHub OAuth App**: in [Developer settings → OAuth Apps](https://github.com/settings/developers),
   open this deployment's app, inspect its Authorization callback URLs and,
   if absent, add the exact 443 URL **alongside** the old 8443 URL. Keep
   wildcard matching off for the new URL. GitHub [supports up to ten callback
   URLs per OAuth App](https://docs.github.com/en/apps/oauth-apps/building-oauth-apps/creating-an-oauth-app);
   its [redirect rules](https://docs.github.com/en/apps/oauth-apps/building-oauth-apps/authorizing-oauth-apps#redirect-urls)
   require the port to match even when wildcards are enabled on a public host.
   Both flows can coexist without changing the client ID or secret.
   Existing Pomerium registrations, tokens and refresh sessions do not
   automatically become native registrations or sessions; verify normal
   reconnect for each supported client.
3. Snapshot the dedicated Funnel mapping and confirm it matches the baseline
   above. Stage exceptions while 443's root still goes to the old ingress,
   then replace the root. The existing shell helper targets the old topology;
   do not run its `on` action to deploy the new one.

```bash
set -eu
: "${NATIVE_PORT:?Set to the verified OAuth-enabled loopback candidate port}"
ts=(tailscale "--socket=${XDG_RUNTIME_DIR:?}/cua-tailscaled.sock")
umask 077
backup="$(mktemp "${XDG_RUNTIME_DIR}/cua-funnel-before-native.XXXXXX")"
"${ts[@]}" funnel status --json >"$backup"
old=http://127.0.0.1:18443
files=http://127.0.0.1:18700
f443() { "${ts[@]}" funnel --bg --yes --https=443 "$@"; }
f443 --set-path=/f/ "$files/f/"
f443 --set-path=/workbench-key/ "$files/workbench-key/"
f443 --set-path=/workbench-readonly/ http://127.0.0.1:18611/workbench-readonly/
f443 --set-path=/workbench-ten/ "$old/workbench-ten/"
f443 --set-path=/ "http://127.0.0.1:$NATIVE_PORT"
"${ts[@]}" funnel status
```

Funnel strips the mount prefix before proxying; the destination URLs
**put it back**. The project mounts are directory prefixes, not exact path
matchers; the existing project receiver or legacy Ten route enforces the
exact MCP path. Gate on rejects for adjacent paths (including trailing slash)
and for unauthenticated project MCP POSTs. If the legacy Ten ingress routes
a neighboring path to the general gateway instead of rejecting it, roll
back rather than publishing the new layout.

Funnel's HTTP reverse proxy keeps the external Host for TCP backends and
sets forwarded host/protocol. Pin the public base URL in FastMCP; forwarded
identity headers are not login credentials. Normal end-to-end headers
(`Authorization`, `Accept`, MCP protocol/session headers, `Last-Event-ID`,
`WWW-Authenticate`, `Location`, `Content-Type`) keep their protocol
meaning. No layer should repackage uploads, synthesize a Content-Length or
buffer SSE into JSON. The Go proxy flushes SSE as it arrives. Through the
public URL, verify a real MCP POST negotiated with
`Accept: application/json, text/event-stream` and consume its actual
JSON/SSE response. If the native app offers a timed multi-event fixture,
verify the first event arrives before the last is produced; a single response
does **not** prove long-lived streaming. Stateless mode does not require a
dedicated GET SSE stream.

4. Exercise the existing OAuth clients, Workbench key page round trip, a
   disposable non-sensitive one-use link (first matching operation succeeds,
   second fails), and the two scoped Workbench calls using their existing
   credentials. Include the actual Neon work result. Avoid raw URLs or
   tokens in receipts. Confirm Ten remains Ten and Test1 remains Test1;
   neither credential may authorize the general MCP. Only move these clients
   to the native issuer once their approved access scopes and real work are
   verified. Then retire each compatibility mount.

## Rollback and retirement

For the verified baseline (both original root handlers were 18443), switch
443's root **back first**; the untouched 8443 listener remains available.
Then remove only the four temporary 443 exceptions. Restore the prior browser
public-client binding, key-page release and the GitHub callback if changed;
preserve the old state store. Do not reset the whole Funnel or rerun an
installer. Verify discovery, real client access and file transfer.

```bash
f443 --set-path=/ "$old"
for p in /f/ /workbench-key/ /workbench-readonly/ /workbench-ten/; do
  "${ts[@]}" funnel --yes --https=443 --set-path="$p" off
done
"${ts[@]}" funnel status --json
```

After a successful release and client handover, remove only the two
`/workbench-{readonly,ten}/` compatibility mounts and confirm they no longer
serve their former tools. **Keep** both 18700 mounts. Once the upstream callback
has moved, active flows have drained and the old ingress has no remaining
consumers, remove the old 8443 listener, then retire Pomerium and its
Pomerium-specific keepwarm job. Preserve a private rollback snapshot for
the agreed window. The dedicated Funnel node, native gateway, stdio bridge,
CUA daemons/Spaces and one-time-file state stay in use.

References: [Funnel CLI](https://tailscale.com/kb/1311/tailscale-funnel),
[Tailscale HTTP routing implementation](https://github.com/tailscale/tailscale/blob/main/ipn/ipnlocal/serve.go),
[Go streaming reverse proxy](https://go.dev/src/net/http/httputil/reverseproxy.go).
