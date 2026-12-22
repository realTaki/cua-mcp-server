# Optional Keycloak issuer for the device diagnostics CLI

This example targets [Keycloak 26.8.4](https://github.com/keycloak/keycloak/releases/tag/26.8.4).
It adds an issuer profile for the **standalone CLI**, not for native Gemini or
Co-Scientist Workbench. Use a separately administered pilot; the production
Pomerium issuer and existing MCP routes stay as they are. The
[realm import](../config/keycloak/cua-device-realm.json) ships with the realm
and both custom clients disabled. There are no users, passwords, keys, client
secrets, deploy hooks or public listeners in this sample.

## Install only in an approved pilot

1. The owner selects and approves the issuer and the dedicated HTTPS resource.
   The issuer must publish the exact realm URL as its issuer identifier,
   e.g. `https://identity.example.invalid/realms/cua-device`. Set
   `CUA_DEVICE_RESOURCE` for the Keycloak **import process** to the exact HTTPS
   diagnostics endpoint, e.g.
   `https://diagnostics.example.invalid/device-diagnostics/mcp`. Use ordinary
   system TLS trust, distinct issuer/resource origins, a short canonical URL
   for the client ID, and no wildcards. `CUA_DEVICE_ISSUER` in
   [the env example](../.env.example) is a public value for the operator's
   CLI command, not a Keycloak runtime setting.
2. From the operator's approved, stopped staging Keycloak installation, use
   [Keycloak's realm import and environment placeholder support](https://www.keycloak.org/server/importExport).
   Copy just `cua-device-realm.json` into a private import directory; use
   `bin/kc.sh import --dir /path/to/private/import --override false`. Pick a
   fresh pilot realm; don't partial-import into a shared realm or overwrite an
   existing one. Inspect the result before enabling anything. Keep the admin
   console, DCR endpoints and introspection access restricted to their
   approved audiences. Only the resource service needs to reach introspection.
3. Provision approved human identities in the isolated realm using existing
   operator policies (including MFA). Assign the realm role
   `cua-device-operator` only to those users, never by default. Its
   [scope permission](https://www.keycloak.org/docs/latest/server_admin/#_client_scopes)
   gates the one optional scope `repo:read`. The [subject mapper](https://github.com/keycloak/keycloak/blob/26.8.4/services/src/main/java/org/keycloak/protocol/oidc/mappers/SubMapper.java)
   supplies the stable in-realm user ID. Add approved IDs to the resource's
   private `subjects` allowlist; don't use names, emails or a wildcard.
4. The public `cua-diagnostics-cli` has only the device grant, S256 for
   device authorization and redemption, no refresh token, and interactive
   consent. The second client is confidential, with Basic authentication
   and no token grants of its own. Keycloak
   [generates that secret on import](https://github.com/keycloak/keycloak/blob/26.8.4/server-spi-private/src/main/java/org/keycloak/models/utils/RepresentationToModel.java#L590-L609).
   Put it solely in the resource's owner-only `introspection.json` (0400/0600);
   use the approved secret-sharing mechanism. Never put it in the realm
   template, environment example, CLI arguments, screenshots or logs.
5. In the private [resource configuration](oauth-device-compatibility.md#optional-protected-resource-for-device-authorized-repository-checks),
   set both `resource` and `introspection_client_id` to the same exact
   `CUA_DEVICE_RESOURCE`; set `device_client_id` to `cua-diagnostics-cli` and
   `introspection_url` to the pinned issuer URL plus
   `/protocol/openid-connect/token/introspect`. Keep the resource listener
   loopback-only and authorize only the exact route. Before a pilot test,
   deliberately enable the realm and both custom clients in Keycloak admin.
   No other app should be linked to the diagnostic scope.

## Why the introspection client ID is the resource URL

Keycloak [checks that the authenticated introspection client is in the
token's audience](https://github.com/keycloak/keycloak/blob/26.8.4/services/src/main/java/org/keycloak/protocol/oidc/AccessTokenIntrospectionProvider.java#L295-L301).
The CUA verifier accepts only the **singleton** resource URL as `aud`. This
profile uses that URL as the confidential client's ID so one value satisfies
both checks; the public device ID is different and stays bound to `client_id`.
The [audience mapper](https://github.com/keycloak/keycloak/blob/26.8.4/services/src/main/java/org/keycloak/protocol/oidc/mappers/AudienceProtocolMapper.java)
emits the fixed confidential client ID in the access token and introspection,
only when `repo:read` is permitted. Keep Keycloak's introspection audience
check on, and leave default scopes empty so `roles`, `profile`, `email` and
`offline_access` don't expand the audience or scopes. The fixed mapper, not a
caller-supplied `resource` parameter, determines who can receive this audience.
The service form-encodes the ID before Basic authentication as required by
[RFC 6749](https://www.rfc-editor.org/rfc/rfc6749#section-2.3.1);
[Keycloak's authenticator](https://github.com/keycloak/keycloak/blob/26.8.4/services/src/main/java/org/keycloak/authentication/authenticators/client/ClientIdAndSecretAuthenticator.java#L57-L74)
decodes it. Leave the resource's own issuer, audience, scope, expiry and
subject checks intact.

## Pilot acceptance and rollback

At an interactive terminal, using the approved public identifiers:

```sh
python3 scripts/device_mcp.py --issuer "$CUA_DEVICE_ISSUER" \
  --resource "$CUA_DEVICE_RESOURCE" --client-id cua-diagnostics-cli \
  --scope repo:read --device-pkce-s256
```

- Read both public discovery documents and confirm the exact issuer/resource
  binding and RFC 8628 endpoint. Confirm actual device challenge and redemption
  with S256, the pending interval, deny/expire, and rejection of re-use. An
  authorized subject should get exactly the two configured `repo_status` rows
  from the real deployment. A terminal prompt alone is not an acceptance.
- Use separate fixture identities to verify that missing issuer role and
  missing resource allowlist entry each prevent access. Verify anonymous,
  wrong audience, wrong client, alternate scope, revoked and expired
  requests are denied, while the existing Pomerium route behaves as before.
  Record only statuses and redacted resource output, never token bodies,
  introspection bodies, credentials or codes.
- To remove one person's access, remove their resource allowlist entry
  and reload that resource, remove the issuer role and client consent, and
  end the Keycloak realm user session. Confirm introspection is inactive
  and MCP returns 401; for immediate broad rollback, stop the separate resource
  or close its dedicated route, then disable the two clients and realm.
  Keycloak's admin documentation covers
  [user sessions](https://www.keycloak.org/docs/latest/server_admin/#managing-user-sessions).
  Verify cessation without changing the regular gateway.

These are operator-run steps for an approved issuer and staging route. The
repository tests cover JSON/template constraints, the OAuth Basic encoding,
and the resource's response and rejection behavior without running Keycloak.
Only a real pilot import, consent and successful repository check verify this
issuer end to end.
