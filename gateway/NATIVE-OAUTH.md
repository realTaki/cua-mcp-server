# Native GitHub OAuth gateway

The native listener protects the **same** stateless `/mcp` and the same CUA catalog and backend as the existing edge. OAuth clients and a Workbench HTTPS proxy both present an access token issued by this gateway; there is no separate static API key, verifier, or unrestricted GitHub personal-token login. Authorization is pinned to the operator's numeric GitHub user ID.

## Operator setup

Use the separately installed `native-gateway-venv` with `gateway/requirements.txt` (FastMCP 4.2.11). Leave the existing gateway and edge intact until real clients pass the [cutover checklist](../docs/native-ingress-cutover.md). The native unit binds loopback 18602 and starts with `--native-oauth`; missing configuration stops startup. A source update does not install the unit or switch traffic.

Use the existing private GitHub OAuth App secret file and resource origin. Create a local `~/.config/cua-mcp-server/native-oauth.json` (0600 inside a 0700 directory) with the public GitHub OAuth App ID, immutable GitHub **user** ID, exact approved client redirects and exact CIMD hosts. Example only:

```json
{"github_client_id":"EXAMPLE","github_owner_id":"123456","client_redirect_uris":["https://mcp.example.net/workbench-key/callback","https://claude.ai/api/mcp/auth_callback"],"cimd_hosts":["claude.ai"]}
```

For Gemini, the two optional production entries in Google's [Connected Apps authorization code guide](https://developers.google.com/connected-apps/mcp/oauth#authorization_code_flow_simplified_version) are `https://oauth-redirect.googleusercontent.com/r/*` and `https://oauth-redirect.googleusercontent.com/a/*`. Only these two operator patterns are supported. DCR must supply concrete redirects; each registration can subsequently use only its own registered callback, not another project on the same Google origin. Test and sandbox hosts are not enabled by these rules.

Add the verified callback for each other intended client; a fabricated callback will not work. The registered GitHub **upstream** callback is `https://<public-resource-host>/oauth2/callback`. If the old GitHub App callback is on port 8443, that is a different URI: update the existing app in the coordinated cutover or retain the old service. Do not widen client redirects to solve an upstream mismatch. The unit supplies a private 0700 `FASTMCP_HOME` and a 0077 umask. FastMCP persists encrypted client registrations/grants there and derives its keys from the private app secret. Keep the state directory and signing material on restart; changing the secret or deleting that state requires a new authorization.

## Client contract

- Discover the protected resource via `/.well-known/oauth-protected-resource/mcp` and its authorization server via `/.well-known/oauth-authorization-server`. Native endpoints are `/authorize`, `/token`, `/register` and `/revoke`. Use the exact issuer in metadata and the original full resource URL for the S256 code exchange.
- DCR issues public clients (`none`), not a client secret. CIMD supports `none` or `private_key_jwt` for allowed hosts. Credentials, registrations and sessions from the prior issuer are not migrated. Keep that entry available until an actual Gemini connector has reauthorized and used a real tool.
- FastMCP issues access tokens with a configured 30-day lifetime, capped by a shorter non-refreshable upstream token. Normal GitHub OAuth App tokens lack an upstream refresh token, so a downstream refresh token is not advertised as part of every token response. Reauthorize at expiry. When an upstream refresh token does exist, native rotation applies.
- Use `POST /revoke` with the issuing public client ID and its token to remove that access token's native mapping. The same account's other grants and GitHub App authorization remain intact. GitHub upstream invalidation independently denies access.
- The local tests exercise real DCR/token/resource/revocation handlers, a synthetic callback receipt and a mock GitHub API. They cover PKCE, immutable owner ID, authenticated MCP initialization, encrypted persistence after rebuilding the provider, and revocation. Run `python -m unittest discover -s tests -p test_native_oauth.py` in the pinned venv. Real GitHub login, Gemini reconnection, the Workbench Key page and its two Oracle operations are separate live acceptance steps.
