# Get a native FastMCP bearer token in a browser

The existing Key page remains the default until the operator completes
the native issuer cutover. This guide does not apply to the legacy issuer.

Visit the **/workbench-key/** path on the gateway's HTTPS origin and choose
**Sign in**. Authenticate with the gateway's existing identity provider. The
protected MCP service must accept the resulting token and list its general
tools before the page enables **Copy MCP Key**. Paste the copied value (without
the word “Bearer”) into the approved Workbench credential's masked **Value**.
A domain match is not a Workbench-project identity: all approved workloads
using that credential can exercise its access. Avoid two Authorization slots
on the same domain. Replacing a diagnostic credential changes what its
consumers can do; confirm that the same consumers should have general access.

The page uses a public OAuth authorization-code client, S256 PKCE and a fixed
same-origin HTTPS callback. It discovers the issuer from **/mcp** protected
resource metadata and matches the advertised endpoints to this deployment's
registered public client. The FastMCP GitHub-backed issuer and resource are
the same ones used by ordinary CUA OAuth clients. Only transient state, the
PKCE verifier and the public issuer binding are kept in this tab's session
storage while signing in (10-minute limit). The callback URL is scrubbed and
its issuer verified before the browser exchanges the code directly with the
advertised token endpoint. The page server never receives the access token.
Returned refresh tokens are discarded. The access token stays in page
memory for up to five minutes, is never placed in the DOM, and enters the
system clipboard only after a user clicks Copy. Clear the clipboard after
pasting. Closing the page is not revocation: use the issuer's normal session
revocation controls. Expiration is taken from the token response, not a
hard-coded lifetime; a static vault slot cannot refresh itself.

## Install on an existing deployment

Publish **/workbench-key/** through the narrow file-service route on the
same HTTPS origin as the FastMCP **/mcp** resource and issuer. The service
serves fixed assets and public client metadata; it does not sign keys,
exchange tokens or store credentials. Keep callback query strings, headers,
bodies and referrers out of ingress logs. Once the native issuer is ready,
run once as the service owner through the normal deployment workflow:

```sh
python3 scripts/register_workbench_native_key.py --origin https://mcp.example.invalid
```

Use the real gateway HTTPS origin in place of the example. The operator tool
checks the resource, same-origin issuer metadata, native registration and exact
callback. It registers a public client (`token_endpoint_auth_method=none`)
with the existing GitHub authentication scope `read:user` and saves only
the public client ID, issuer, endpoint URLs, scope, resource, and redirect
URI to `~/.config/cua-mcp-server/workbench-key-native-public-client.json`. It
revalidates that owner-only record on subsequent calls without creating another
client. Retain the previous issuer's registration file separately for rollback;
do not copy its client ID into this file. If the issuer or any of its endpoints
changes, preserve the prior record before explicitly enrolling once again.

Other MCP clients can use the native issuer's advertised registration modes.
The key page uses one operator-provisioned dynamic registration, not a new
registration for each sign-in.

For cutover, set `CUA_WORKBENCH_KEY_NATIVE=1` only in the file service's
private environment and restart that service in the coordinated window,
with the native public issuer ready on this same origin and the native
registration present. Old page assets and the old registration are
unchanged. Removing the flag and restarting restores the old page when the
legacy issuer is active. Never enable a native Key page against the old
issuer or rely on an old Key with the new issuer.
