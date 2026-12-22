# OAuth client compatibility and the separate device grant

Scope: authorized CUA diagnostics and desktop clients. This is an integration
contract and offline preflight. It does not enable a new login path, deploy an
issuer, or modify gateway authorization.

## Native Gemini Apps and Claude

Gemini Apps' [custom app support guide](https://support.google.com/gemini/answer/17209137?hl=en)
uses the server's Dynamic Client Registration (DCR) if advertised. Its optional
advanced client ID and secret are for servers where DCR is unavailable. Gemini
Enterprise and Co-Scientist Workbench are different clients; do not reuse this
claim for either. The [MCP authorization spec](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization)
requires protected resource discovery for HTTP OAuth and describes client
registration alternatives. An available register endpoint only proves that
clients can begin registration; it does not log in a user or grant access.

The public CUA MCP template enables
[`mcp_dynamic_client_registration`](https://github.com/realTaki/cua-mcp-server/blob/3335252484cc620c320cab45d608075604b4d6d6/config/pomerium.yaml#L47-L53).
[Pomerium 0.34.4 publishes DCR and CIMD metadata](https://github.com/pomerium/pomerium/blob/v0.34.4/internal/mcp/handler_metadata.go#L160-L177)
and checks Client ID Metadata Document (CIMD) origins against its independent
domain allowlist. DCR and CIMD are distinct. Do not add arbitrary Google
domains merely for DCR; use the documented DCR flow first and only consider a
specific CIMD host if a supported client actually uses it. In this deployment
profile, no public or current host configuration needs to change for DCR.
A successful browser authorization by a supported user and an authenticated,
read-only `tools/list` constitute separate acceptance evidence. Neither follows
from a metadata check. Keep request body logging off during authorization tests.

Given protected resource metadata (PRM) and authorization server metadata (AS)
already obtained from their official endpoints, run the offline checker:

```sh
python3 scripts/auth_metadata_check.py --profile gemini-dcr \
  --resource https://mcp.example.invalid/mcp \
  --issuer https://mcp.example.invalid \
  --resource-metadata protected-resource.json --issuer-metadata authorization-server.json
```

Use `browser-cimd` or `device` for the other checks. Supply only public metadata
documents, not tokens or authorization exchanges. The checker prints only
status labels and enforces this deployment's expected exact resource, issuer,
and same-origin endpoints (intentionally narrower than generic OAuth). The
device profile may use a different issuer origin from the resource; most
deployment checks should specifically pin the intended approved issuer.

## RFC 8628 headless device authorization

The [device grant](https://www.rfc-editor.org/rfc/rfc8628.html#section-3) is a
client capability, not a way to make an MCP client support OAuth or a custom
connector. No direct evidence shows that Gemini Apps or Co-Scientist Workbench
starts device authorization; Workbench's managed Bearer diagnostics can remain
separate. Keep its permission scope restricted.

Pomerium 0.34.4's MCP [token handler](https://github.com/pomerium/pomerium/blob/v0.34.4/internal/mcp/handler_token.go#L143-L154)
accepts only authorization code and refresh token grants. Its [MCP router](https://github.com/pomerium/pomerium/blob/v0.34.4/internal/mcp/handler.go#L21-L38)
has no device authorization endpoint. Switching or enabling device login on an
upstream identity provider does not add the grant to Pomerium's downstream
authorization server.

If an approved CLI actually needs headless enrollment, use a standards-capable
issuer as a separate trust boundary. Keep the existing public `/mcp` OAuth
route, GitHub owner policy, and bearer audience intact. Start with a separate,
explicitly scoped diagnostics resource, not shell/files/desktop. Resource
discovery must name the approved issuer; the issuer advertises a TLS-only
`device_authorization_endpoint` plus the RFC 8628 grant on its token endpoint.
Do not route that issuer's token to Pomerium's current endpoint or pass it
through to an upstream daemon. Use the issuer's supported token validation
path at the new resource and map the approved stable human identity to the
operator allowlist and a dedicated audience/scope. No token grants while the
user is pending, denied, expired or unauthenticated. No wildcard users,
origins, or access to the regular gateway.

The client has to initiate device authorization itself, display the
human verification URI/code, and follow the issuer's interval. Your
users complete sign-in in their own browser on the approved verification
host. Store credentials only via the client's normal secure mechanism; never
print client/device credentials, tokens, authorization payloads, or codes
into logs or collect them from chat. Use short deployment-defined expiry,
rate limiting, and explicit user confirmation; keep cookie and consent
policies on the provider's established path. Do not implement a new token
issuer or cryptographic protocol in the CUA gateway.

## Optional device-code CLI for a separately provisioned diagnostics resource

This repository also includes a Python standard-library [headless
client](../scripts/device_mcp.py). It implements the **client half** of RFC
8628. The ordinary Pomerium gateway does not issue device codes. Use this
client only when the operator has provided a dedicated HTTPS MCP resource, an
approved device-enabled issuer, a public client ID (not a secret), and its
single diagnostic scope. Workbench keeps using its existing
managed-proxy client; this is not a native connector or a new Workbench
credential setting.

From the checkout, at an interactive terminal:

```sh
python3 scripts/device_mcp.py \
  --resource "$DIAGNOSTICS_RESOURCE" --issuer "$DEVICE_ISSUER" \
  --client-id "$PUBLIC_CLIENT_ID" --scope "$DIAGNOSTIC_SCOPE"
```

All four values identify public configuration. The CLI obtains protected
resource metadata (RFC 9728), verifies the configured resource and issuer,
and discovers the device and token endpoints from RFC 8414 metadata, with
an OIDC discovery fallback on HTTP 404. Use the operator's exact HTTPS
issuer identifier; realm/path components are significant. This first version
requires same-origin issuer endpoints and an HTTPS verification URL without a
query or fragment. If the issuer uses a separate trusted web origin for human
verification, the operator must supply it using `--verification-origin`.
The device and token requests both include the exact resource indicator.
Configure the issuer to support the chosen client, scope and audience; the
resource still has to validate the token.

Open the **verification URI** from the terminal in your usual browser.
Compare the human code and approve this specific login. Only the approved
browser and terminal should see the user code. The CLI polls at the issuer's
interval (default five seconds), slows down when asked, backs off on network
timeouts, and stops on denial, expiry or other terminal errors. A run lasts
at most 30 minutes. It keeps the access token in memory for that one check;
it never takes a token as a CLI argument, persists a refresh token, or installs
a background service. The standalone transport uses system TLS trust, direct
HTTPS, no redirects, and no ambient proxy or cookie credentials.

After consent, the CLI initializes an MCP Streamable HTTP session, discovers
the catalog, and calls only a zero-argument `repo_status` on the exact
resource URL. This dedicated resource must advertise only `repo_status`. The
default success condition is **two distinct available repository rows**;
choose `--expect-count N` if the operator has provisioned a different number.
JSON on stdout contains the branch (null for detached HEAD), full revision,
clean flag, and separate `public_remote_main` (fresh) and `cached_origin_main`
(cached) comparisons. A null comparison is unknown, not equality; a
nonzero process exit is not a valid business receipt. The CLI neither
opens a login route on this server nor proves that Gemini or Workbench
initiates this grant.

The client and protocol fixtures can be reviewed without contacting an issuer:

```sh
python3 -m unittest discover -s tests -p test_device_mcp.py
```

### Keycloak operator compatibility note (26.8.4)

A resource and an issuer are different services. A Keycloak installation is
not part of this repository. The [26.8.4 release](https://github.com/keycloak/keycloak/releases/tag/26.8.4)
provides a concrete reference for checking a separately provisioned issuer:

- [Realm discovery](https://github.com/keycloak/keycloak/blob/26.8.4/services/src/main/java/org/keycloak/protocol/oidc/OIDCWellKnownProvider.java)
  advertises the device endpoint when the server feature is enabled. The
  [device endpoint](https://github.com/keycloak/keycloak/blob/26.8.4/services/src/main/java/org/keycloak/protocol/oidc/grants/device/endpoints/DeviceEndpoint.java)
  independently checks whether *this client* may use the device grant.
  Discovery alone does not show client approval.
- The same endpoint publishes a bare verification URI and a separate
  code-bearing complete URI. This CLI deliberately displays the bare URI plus
  the human code, ignores the complete URI, and never places a code in a
  displayed URL. An alternate verification origin must be operator-pinned.
- The device request checks the OIDC client's PKCE policy and the
  [token grant](https://github.com/keycloak/keycloak/blob/26.8.4/services/src/main/java/org/keycloak/protocol/oidc/grants/device/DeviceGrantType.java)
  validates the verifier if required. For a public client configured to
  require S256 on its **device grant**, append `--device-pkce-s256` to the
  command above. The CLI sends a fresh challenge and `code_challenge_method=S256`
  on the device request, then the same flow's in-memory verifier on each token
  poll. It never retries without PKCE after rejection. This is an issuer
  extension to RFC 8628, independent of browser PKCE; leave the flag off for
  baseline device-only issuers. Confirm support for the device grant itself
  rather than inferring it from authorization-code metadata. Fixtures cover
  the [RFC 7636 Appendix B vector](https://www.rfc-editor.org/rfc/rfc7636#appendix-B).
  Real-issuer acceptance still requires an approved user and a scoped resource.
- A [disabled-by-default realm import and pilot runbook](keycloak-device-profile.md)
  cover the public device client, private introspection client, role/subject,
  and their shared, exact resource audience on Keycloak 26.8.4.
- Supply exactly the diagnostic scope for the dedicated public client.
  The CLI sends the resource indicator at both steps. The issuer must actually
  issue an access token for that audience and the resource must enforce it;
  a successful device prompt or metadata listing does not verify that binding.
  In particular, an upstream GitHub sign-in or GitHub API access token does
  not by itself authorize an independent MCP resource. Accept the client as
  integrated only when its token returns the two fixed repository rows and a
  token for a different audience is rejected by that resource.

## Optional protected resource for device-authorized repository checks

The [resource server](../diagnostics/device_resource.py) implements the resource
half of this integration, not the issuer. It is off by default: installing the
repository neither creates an issuer nor starts a listener. If an operator opts
in, start it separately with the gateway's pinned Python environment:

```sh
python diagnostics/device_resource.py --config "$PRIVATE_DIR/device-resource.json" \
  --secret-file "$PRIVATE_DIR/introspection.json" --topology "$PRIVATE_DIR/device-topology.json" \
  --port "$UNUSED_LOOPBACK_PORT"
```

Each JSON file must be owner/root-owned, 0400 or 0600; keep their directory
owner-only. Example policy (substitute private settings outside Git):

```json
{
  "resource": "https://diagnostics.example.invalid/device-diagnostics/mcp",
  "issuer": "https://identity.example.invalid/realms/demo",
  "introspection_url": "https://identity.example.invalid/realms/demo/protocol/openid-connect/token/introspect",
  "introspection_client_id": "diagnostic-verifier",
  "device_client_id": "public-cli",
  "subjects": ["REPLACE_WITH_APPROVED_STABLE_SUBJECT"]
}
```

The secret file contains just the introspection client's `client_secret`
value under a JSON key of that name. The secret must use URL-unreserved
characters. The confidential client ID uses URL-unreserved characters or
the exact configured resource URL, for issuers that require the introspection
client ID itself to appear in the token's audience.
Use a dedicated topology in the existing diagnostics format with its exact
`path` set to `/device-diagnostics/mcp` and exactly two registered repository
targets. No caller selects a host, path or shell command. The listener binds
only to loopback. Separately configure HTTPS ingress for the exact resource
and its path-qualified [RFC 9728](https://www.rfc-editor.org/rfc/rfc9728)
metadata only after normal operator approval.

Each request verifies token activity using the configured
[RFC 7662](https://www.rfc-editor.org/rfc/rfc7662) issuer introspection
endpoint, over TLS with no ambient proxy, redirects, or token cache. Configure
the issuer to return the exact `iss`, single resource `aud`, allowed `sub`,
device `client_id`, `scope=repo:read`, `token_type=Bearer`, and future
integer `exp`. Supplied `nbf` and `iat` must also be valid. Other provider
profiles may omit appropriate-but-optional RFC fields; this deployment
intentionally requires them. Reject all other scopes rather than accepting
a token intended for broader operations. The only MCP tool is zero-argument
`repo_status`. Revocation takes effect when the issuer's introspection starts
reporting the token inactive; stop the separate listener or close its route
to disable the profile. The regular OAuth gateway and Workbench credentials
are independent.

Offline tests use the real FastMCP HTTP app, synthetic issuer responses and
two fixture repositories. They cover discovery, anonymous 401, authenticated
catalog/call, identity and scope checks, provider failure, and revocation.
A production sign-in, issuer policy, and live repository read require separate
operator configuration and evidence.

## Non-production acceptance gates

1. The old route still rejects anonymous requests, serves its original PRM,
   and previously authorized users can finish the existing browser OAuth and
   list tools. New audience tokens do not authorize the regular MCP route.
2. A client with an authorized pilot registration on the new issuer can obtain
   a device authorization challenge, receives `authorization_pending`
   before the owner's approval, and respects the initial interval and
   `slow_down` backoff. The client stops on `expired_token`, `access_denied`
   or any unexpected terminal error. Pull no tokens in these negative cases.
3. Verify endpoint-specific behavior with the issuer's own synthetic users:
   an approved identity can complete a grant once; an unapproved identity
   and a mismatched client cannot; expired or already-consumed authorization
   is rejected. Test two concurrent polls after approval for single redemption.
4. The new scoped resource rejects anonymous, expired, revoked, wrong-issuer,
   wrong-audience and wrong-scope tokens and exposes only its intended read-only
   catalog after valid authorization. Verify logs have no secrets and an
   explicit stop/revocation procedure. Reuse normal HTTPS and provider audit
   controls instead of copying credentials into the app. This gate requires an
   actual approved pilot issuer; the offline tests do not satisfy it.

The metadata preflight tests exercise discovery documents only: Pomerium DCR/CIMD positive, Pomerium device
negative, synthetic isolated issuer positive, issuer/resource/endpoint and
PKCE negative controls, and non-echoing CLI. No network, account, configuration,
or live endpoint writes occur during these tests.
