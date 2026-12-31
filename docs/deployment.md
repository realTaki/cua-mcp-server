# Deploy a CUA MCP gateway

The gateway protects the stateless `/mcp` endpoint and its CUA tool catalog. OAuth clients and a Workbench HTTPS proxy both present an access token issued by this gateway; there is no separate static API key, verifier, or unrestricted GitHub personal-token login. Authorization is pinned to the operator's numeric GitHub user ID.

## Operator setup

The pinned gateway runtime uses FastMCP 4.2.11. Starting `gateway/gateway.py` requires native OAuth configuration and binds to loopback port 18602 by default. A missing or invalid configuration stops startup. Publish the HTTPS ingress only after the local listener challenges anonymous requests.

For a new single gateway, install CUA, mcp-proxy, Tailscale and the registered Spaces first. The included Linux user-unit examples assume `~/.local/bin/cua`, `~/.local/bin/mcp-proxy` and a dedicated Tailscale node. If your binaries live elsewhere, adjust the relevant unit’s `ExecStart` and set `CUA_CLI_PATH` in the private deployment file for remote transfers. Use the permanent checkout, not a temporary clone. For Linux ARM64 with CPython 3.14:

```bash
base="$HOME/.local/share/cua-mcp-server"
install -d -m 700 "$base"
# On a new installation, link once. If the link exists, verify its destination.
test -e "$base/repo" || ln -s "$PWD" "$base/repo"
test "$(readlink -f "$base/repo")" = "$PWD" || exit 1
uv venv --allow-existing --python 3.14 "$base/native-gateway-venv"
uv pip install --python "$base/native-gateway-venv/bin/python" --require-hashes \
    -r gateway/requirements-native-linux-arm64-cp314.lock
```

After provisioning the settings below, link the canonical units with `systemctl --user link "$PWD/systemd/<unit>.service"` and enable the native gateway, daemon, proxy, file service and dedicated tailscaled. The public Funnel route is a separate activation step; verify the protected listener before publishing it.

Save your GitHub OAuth App client secret at `~/.config/cua-mcp-server/github-client-secret` (mode `0600` inside the owner-only `0700` directory). Use a private secret manager or file editor, not a shell argument or tracked file. Create a local `~/.config/cua-mcp-server/native-oauth.json` (0600 inside a 0700 directory) with the public GitHub OAuth App ID, immutable GitHub **user** ID, exact approved client redirects and exact CIMD hosts. The optional `registration_limits` object shown below controls admission of new dynamic client registrations; omitting it uses the shown defaults. Example only:

```json
{"github_client_id":"EXAMPLE","github_owner_id":"123456","client_redirect_uris":["https://mcp.example.net/workbench-key/callback","https://claude.ai/api/mcp/auth_callback"],"cimd_hosts":["claude.ai"],"registration_limits":{"max_clients":12,"max_metadata_bytes":4194304,"max_registrations_per_window":12,"window_seconds":60}}
```

For Gemini Connected Apps, add these six entries to the same `client_redirect_uris` array. Google's [OAuth guide](https://developers.google.com/connected-apps/mcp/oauth#authorization_code_flow_simplified_version) lists all six: a single registration can include production, sandbox and test callbacks together. Leaving out an environment rejects the entire registration.

```json
[
  "https://oauth-redirect.googleusercontent.com/r/*",
  "https://oauth-redirect.googleusercontent.com/a/*",
  "https://oauth-redirect-sandbox.googleusercontent.com/r/*",
  "https://oauth-redirect-sandbox.googleusercontent.com/a/*",
  "https://oauth-redirect-test.googleusercontent.com/r/*",
  "https://oauth-redirect-test.googleusercontent.com/a/*"
]
```

These are the only supported operator wildcard patterns and are off unless configured. Each client must still register concrete URIs and can use only its own registered callbacks; GitHub owner verification and PKCE are unchanged.

Add the verified callback for each other intended client; a fabricated callback will not work. The registered GitHub **upstream** callback is `https://<public-resource-host>/oauth2/callback`. The unit supplies a private 0700 `FASTMCP_HOME` and a 0077 umask. FastMCP persists encrypted client registrations/grants there and derives its keys from the private app secret. Keep the state directory and signing material on restart; changing the secret or deleting that state requires a new authorization.

Registration admission has two separate limits: at most **12 concurrently retained dynamic client records** (including existing/grandfathered records) and at most **12 admitted registration attempts in a rolling 60-second window**. Omitting registration_limits uses these defaults. Existing records and authorized clients are never removed by installing the revision, and a grandfathered deployment already above the configured count may continue using every existing client while rejecting new registrations. CIMD document-cache entries and the synthetic upstream application ID are not new retained DCR records. The pinned FastMCP encrypted FileTreeStore client metadata collection is counted by regular record files and encrypted bytes only; the byte limit also reserves a conservative serialization budget for in-flight registrations. The count recovers when the number of retained records actually decreases, not merely when the rate window ends. State is owner-only `FASTMCP_HOME/registration-limits.sqlite3` and its exclusive issuer/maintenance lock; an older lifetime quota database requires reviewed migration rather than silent reset.

POST registration attempts are admitted before request-body/schema validation, and direct provider calls use the same rolling ledger. An over-rate request has a structured HTTP 429 and Retry-After. SQLite admission work is serialized off the event loop, with a 250 ms SQLite busy bound and 750 ms queue/operation waits; temporary pre-validation state failure returns HTTP 503. A storage-cap denial uses the SDK's RFC 7591 structured HTTP 400 error. Unexpected registration/storage failures retain an uncertain reservation until safe reconciliation. The next exclusive issuer startup removes only absent ledger entries and protects every retained prior marker, even a byte-identical unused registration; no client record is deleted by startup or normal admission.

### Explicit offline reviewed unused-registration recovery

Never expire, delete or reset registered/authorized/unknown client metadata automatically. A new successfully persisted registration is tracked as unused until its first successful client lookup or use in authorization/token issuance; that first use protects it before the OAuth operation proceeds. Existing, uncertain and already-used records are not eligible. A restart ends the tracked interval: even an unchanged encrypted record could have been used by an older gateway without updating its marker. Existing active grants and clients do not depend on the unused-registration bookkeeping during normal lookup.

If the actual retained limit is reached, reuse an existing authorized client where possible. If additional capacity is needed, stop only the native gateway with separate owner permission, retain private backups of both FastMCP state and the admission ledger, and perform an offline review with the existing pinned gateway Python. Use only the standard loaded systemd user unit for this issuer; never run a manual/parallel gateway against the same state. The tool requires that the last actual systemd main execution (same boot, PID and start timestamp) is the exact guarded invocation under which the records were registered. Missing or cleared stopped-unit identity, a different invocation, a reboot or an unproven interval makes every record ineligible. This intentionally sacrifices some reclaimable capacity rather than risk an authorized client. The command reads record metadata and opaque digests, not client identities or token values:

```sh
base="$HOME/.local/share/cua-mcp-server"
"$base/native-gateway-venv/bin/python" -I gateway/registration_admission.py \
  --state-dir "$HOME/.local/state/cua-mcp-native-oauth"
```

Only with explicit owner approval of a particular listed, demonstrably unused registration, confirmation that the issuer was exclusively operated by that guarded unit without a manual run, rollback or state restore, and acknowledgment that it must re-register, pass `--reclaim <reviewed-opaque-id> --confirm-unused`. The tool requires a stopped known native gateway and exclusive offline guard; it rechecks the service continuity and exact unchanged encrypted record and deletes only that one unused client metadata file, never grant, authorization or token state. Existing/grandfathered, used, uncertain or changed records are protected. If stopped systemd has cleared the execution identity or no eligible unused record exists, owner review is required for any policy change; do not reset accounting, delete active clients or silently raise the owner-approved cap. Restart the native gateway through the normal deployment procedure only after authorization. The rate window is independent of retained capacity; a reclaimed slot does not waive a currently exhausted rate window.

### Rollback and continuity

Stop the known native unit while the guarded revision is still available. Before starting any older/unguarded code, restoring state, or otherwise breaking the tracked interval, run the same offline command with `--protect-all`. Verify `protected_all: true`; this only protects markers and permanently invalidates the maintenance epoch, never removes client metadata, grants or tokens. Then roll back the code/configuration as needed (omit `registration_limits` from a configuration used by the old base), preserving the actual OAuth state and signing material. If the ledger is unavailable/corrupt, do **not** reclaim or reset it: leave client state intact, save the unusable ledger privately, and obtain owner review before any future maintenance. Older code may be restored for service continuity without using the admission ledger; a subsequent guarded startup treats all existing metadata as protected. Do not restore an older admission ledger as if it were authoritative. An interrupted/accidental rollback also cannot make old markers eligible after the next guarded startup; a missing/mismatched last invocation fails closed before that startup. No implicit service stop/start is performed by the maintenance command.

## Publish one HTTPS origin

| HTTPS path | Local recipient | Verification |
|---|---|---|
| `/mcp`, OAuth discovery, registration, authorize, token, revoke, GitHub callback | Native FastMCP listener | Metadata names the public issuer, unauthorized MCP POST gets a Bearer challenge, authorized clients can operate on the intended Space. |
| `/workbench-key/` | File service, preserving path | The [key page](workbench.md) checks its registered public client and the general MCP catalog before enabling Copy. |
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

## Verify the public service

Read both public metadata documents and verify the issuer and callback against the registered GitHub App. Check that an anonymous MCP POST gets a Bearer challenge, then use an authorized client to list its catalog and perform a task on the intended Space. Verify the browser key page and a one-time file transfer. Keep authorization headers, callback queries, token values, and file-transfer tickets out of logs.

For connection failures, inspect the existing systemd journal: `journalctl --user -u cua-mcp-native-gateway.service --since "10 minutes ago" -o cat`. Native HTTP events (`cua.http`) record the logical route, method, status, elapsed milliseconds and a locally generated ID (also in `X-CUA-Request-ID`). Registration records the number and distinct **categories** of the submitted callbacks, the rejected category/reason when the provider identifies it, and the public-client result or a fixed OAuth error code. The categories distinguish Google's production, sandbox and test origins without enabling any new origin. `not_observed` means registration metadata did not reach the provider; it does not mean the client sent no callback. No event in a given interval means no matching request was observed by this process, not proof of a client-side failure. Raw Uvicorn access logs stay off; query strings, identities, headers, tokens, callback identifiers and error descriptions are not written by this audit.

Before changing a live deployment, save the current configuration privately. Restore only the intended mappings if rollback is necessary.

## Register the browser key page

Once HTTPS is available, run the following from the permanent checkout as the service owner, replacing the example host:

```sh
python3 scripts/register_workbench_key.py --origin https://mcp.example.invalid
```

This checks the protected resource, same-origin endpoints, and exact callback, then provisions a public OAuth client (PKCE S256, scope `read:user`, no client secret). It stores the public binding at `~/.config/cua-mcp-server/workbench-key-native-public-client.json` with owner-only permissions. Subsequent runs verify and reuse that registration. The page exchanges the code in the browser, never issues tokens itself, and discards any refresh token. [Workbench setup and workflow](workbench.md).

## Client contract

- Discover the protected resource via `/.well-known/oauth-protected-resource/mcp` and its authorization server via `/.well-known/oauth-authorization-server`. Native endpoints are `/authorize`, `/token`, `/register` and `/revoke`. Use the exact issuer in metadata and the original full resource URL for the S256 code exchange.
- DCR issues public clients (`none`), not a client secret. CIMD supports `none` or `private_key_jwt` for allowed hosts. Register each client at the issuer reported by the protected resource.
- FastMCP issues access tokens with a configured 30-day lifetime, capped by a shorter non-refreshable upstream token. Normal GitHub OAuth App tokens lack an upstream refresh token, so a downstream refresh token is not advertised as part of every token response. Reauthorize at expiry. When an upstream refresh token does exist, native rotation applies.
- Use `POST /revoke` with the issuing public client ID and its token to remove that access token's native mapping. The same account's other grants and GitHub App authorization remain intact. GitHub upstream invalidation independently denies access.
- The local tests exercise real DCR/token/resource/revocation handlers, a synthetic callback receipt and a mock GitHub API. They cover PKCE, immutable owner ID, authenticated MCP initialization, encrypted persistence after rebuilding the provider, and revocation. Run `python -m unittest discover -s tests -p test_native_oauth.py` in the pinned venv. For a live deployment, also confirm that the intended client signs in and performs its requested operation.
