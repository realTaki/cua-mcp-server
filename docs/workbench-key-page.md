# Get a CUA MCP bearer token in a browser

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
same-origin HTTPS callback. The resource is the same exact **/mcp** URL used
by ordinary CUA OAuth clients. Only transient state and the PKCE verifier
are kept in this tab's session storage while signing in (10-minute limit).
The callback URL is scrubbed before processing. The browser exchanges the
code directly with Pomerium; the page server never receives the access
token. Returned refresh tokens are discarded. The access token stays in page
memory for up to five minutes, is never placed in the DOM, and enters the
system clipboard only after a user clicks Copy. Clear the clipboard after
pasting. Closing the page is not revocation: use the issuer's normal session
revocation controls. Expiration is taken from the token response, not a
hard-coded lifetime; a static vault slot cannot refresh itself.

## Install on an existing deployment

The reference Pomerium template sends only **/workbench-key/** to the existing
loopback file service, which serves a fixed page, assets, and public client
metadata. It has no key-signing, token-exchange, or credential-storage API.
The existing MCP route and identity policy stay unchanged. Keep request paths,
queries, headers, bodies and referrers out of ingress logs (as in the template).
Install the updated repository and file service. Run once as the service owner:

```sh
python3 scripts/register_workbench_key.py --origin https://mcp.example.invalid
```

Use the real gateway HTTPS origin in place of the example. The operator tool
checks the same-origin issuer and the exact callback, registers a public
client (`token_endpoint_auth_method=none`) and saves only the public client
ID, resource and redirect URI in an owner-only deployment file outside Git.
Running it again validates the saved binding rather than creating a new client.
The login exchanges no access or refresh token with the page backend.
