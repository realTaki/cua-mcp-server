# CUA MCP Server

CUA MCP Server gives authorized clients such as Claude and the Gemini app access to registered CUA Spaces over the Model Context Protocol (MCP). A client can run a command, work with files, or operate a desktop through the same MCP connection. A separate file service lets operators transfer files directly over HTTPS without passing the file contents through a model.

This repository contains a FastMCP gateway, a file-transfer service, and operator configuration for one deployment pattern. The checked-in configuration is a template. Put actual deployment values in an owner-only local .env outside the checkout.

Supported clients include **Claude**, the **Gemini app**, and **[Google Labs Co-Scientist Workbench (CSW)](https://labs.google/science/)** via the supplied Python MCP CLI. Workbench’s managed HTTPS proxy supplies the saved credential. The first end-to-end Workbench check was a two-host `ping`; the deployed diagnostics backend has also returned live repository reports for two configured checkouts. The regular OAuth gateway remains the entry point for the full CUA tool set.

## Architecture

```text
Authorized MCP client
    │ HTTPS /mcp
    ▼
Tailscale Funnel  →  Pomerium  →  FastMCP gateway
                                      │
                                      ▼
                                 mcp-proxy
                                      │ stdio
                                      ▼
                                 CUA daemon  →  CUA Spaces on a private tailnet

Direct HTTPS file transfer
    │ /f/ URL minted by an authorized operator
    ▼
Tailscale Funnel  →  Pomerium  →  file-transfer service
```

Funnel terminates HTTPS. Pomerium handles MCP OAuth and the upstream GitHub sign-in and evaluates the deployment's access policy. The gateway adapts the tools exposed by the CUA daemon, and `mcp-proxy` bridges the daemon's stdio transport. The Spaces hosts are registered over the private tailnet, not exposed individually through Funnel.

The file route does not require an interactive GitHub sign-in. The scoped, short-lived URL is the credential for that one transfer. It does not grant access to MCP, a Space, or arbitrary files.

## Deployment assumptions

- A Linux gateway host running systemd user services, with a tailnet connection to each registered Space. For desktop tools, each Space needs an available desktop; see the example startup drop-in under `systemd/`.
- A Funnel ingress, a GitHub OAuth application, and a local deployment settings file. Copy [.env.example](.env.example) to the user configuration directory shown below and fill in your own HTTPS origins, permitted GitHub account, registered Spaces, and authorized file root. Keep actual values, generated configuration, and credentials out of Git.
- Protect signing material, OAuth credentials, Space registration tokens, and the persistent Pomerium data store. The state store contains sensitive authentication data; retaining it across normal restarts preserves sessions and registrations. Session lifetime is a deployment policy, not a recommended universal default.
- The reference configuration uses a 16 MiB MCP request-body limit and a separate request-read timeout for larger transfers. Those settings are separate from the file service's upload and download limits.

| Component | Version recorded for this deployment pattern |
| --- | --- |
| CUA Spaces | 0.43.0 (CUA CLI 0.32.0, cua-spacesd 0.20.0) |
| mcp-proxy | 0.15.2 |
| Pomerium | 0.34.4 |
| FastMCP | 4.2.10 |

Replace the placeholders in the gateway URL and OAuth callback before registering a connector. For example, if you retain the reference port layout:

```text
Connector: https://mcp.example.net/mcp
OAuth callback: https://mcp.example.net:8443/oauth2/callback
```

## Connect a client

Use the same HTTPS MCP URL for every client (for example,
`https://mcp.example.net/mcp`). The deployment may use the reference
Pomerium ingress or the native FastMCP GitHub OAuth provider. Discover the
active issuer and endpoints from the MCP resource; endpoint paths and client
registrations are provider-specific.

| Client | Connection and acceptance |
| --- | --- |
| **Claude** | Add the MCP URL as a [custom connector](https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp). Use its published client identity (CIMD) where the issuer permits it, or dynamic client registration (DCR). After sign-in, ask it to list the configured Spaces. |
| **Gemini Apps** | In the web app, add a custom connected app with the MCP URL. [Google's developer guide](https://developers.google.com/connected-apps/mcp/oauth) calls for a registration endpoint and S256 PKCE. Existing accounts linked manually do not demonstrate fresh DCR. FastMCP 4.2.11 issues public DCR clients without secrets; a connector that insists on a client secret needs a compatible issuer. Verify fresh DCR on the next new account, not by unlinking a working connection. |
| **Google Labs CSW** | Keep the existing saved credential slot, managed HTTPS proxy and project CLI. Run the actual project workflow using that credential, for example a two-repository status report. The CLI is not a native Workbench connector; see [setup below](#google-labs-co-scientist-workbench-csw). |
| **Other MCP clients** | Use Streamable HTTP with the same resource URL. Dynamic public clients use the authorization-code flow with S256. CIMD with `private_key_jwt` is distinct from shared client-secret authentication. |

**Changing OAuth providers:** the MCP URL and tool catalog can stay the same
while the issuer's stored client IDs and grants change. Reconnect an affected
interactive client once with the active issuer. If Workbench's saved Bearer
stops working after the switch, get a token from the active provider and update
the **Value** in the same credential slot. Keep the workflow and project files.
Retain working connections; a successful `ping` alone does not verify access
to a Space.

**Check the catalog across a cutover:** securely capture the authorized
`list` report from [the project CLI](scripts/workbench_mcp.py) before and
after. Run `python3 tests/test_catalog_parity.py --compare before.json after.json`.
It checks the negotiated protocol, handshake, and full definitions (including
schemas and annotations) of the 25 direct tools and both discovery tools.
Keep raw reports private. The comparison prints only counts, changed public
tool names and digests.

The regular OAuth gateway uses browser authorization. It does not offer the
RFC 8628 device grant. See [OAuth compatibility and device authorization](docs/oauth-device-compatibility.md)
for the metadata check, the [headless CLI](scripts/device_mcp.py), and the
[opt-in resource verifier](diagnostics/device_resource.py) for two fixed repository reports. The guide covers
operator prerequisites for a separate device-enabled issuer, including the optional
`--device-pkce-s256` profile for device endpoints that enforce S256.

### Google Labs Co-Scientist Workbench (CSW)

For ordinary Workbench jobs, point the project CLI at **`/mcp`**, the same
gateway and tool catalog used by an authorized OAuth client. It supports
shell, file, and desktop operations on the authorized Spaces. The integration
uses Workbench’s managed HTTPS proxy and a project CLI, not a native Workbench
connector. See the [full-gateway workflow](docs/workbench-general-cua.md).
The optional legacy Test1 and pinned Lean profiles below serve different,
narrower purposes; neither is required to use the ordinary gateway.

**Get a bearer token in your browser.** Open `/workbench-key/` on your gateway,
choose **Sign in**, and complete the existing Pomerium identity-provider flow.
Once the protected `/mcp` endpoint accepts your token and returns its general
CUA catalog, choose **Copy MCP Key** and paste it into the intended Workbench
credential's masked **Value**. The page shows the issuer's actual expiration
in UTC. It issues no keys of its own and does not store access or refresh
tokens. A static Workbench slot does not refresh automatically. The normal
OAuth policy still decides which account may use the resource. For operator
setup and privacy details see [the browser key page](docs/workbench-key-page.md).

1. In Workbench, open **Settings → Credentials**. Update the intended existing
   host slot, or choose **Add credential → Custom** if there is none.
   Enter the endpoint's exact host as **Domain** (for example,
   `mcp.example.invalid`, without a scheme or path), choose
   **Authorization: Bearer**, and enter only the credential value. Credential
   injection matches the host, not the path. Set up a separate approved
   hostname for the project grant when both credentials must be active in
   Workbench. If the operator intentionally shares one hostname, use one
   matching active credential at a time and verify the intended profile
   before any tool call. The server limits tool access.
2. Put [`scripts/workbench_mcp.py`](scripts/workbench_mcp.py) in the project
   Files area, or use it directly from a checkout available to the project.
   Adjust the command's script path if you saved it outside `scripts/`.
   Run it through Workbench's managed HTTPS proxy. The proxy adds the
   configured credential for the matching host; the CLI does not read it or
   set the Authorization header. Keep credentials in Workbench Credentials,
   not in scripts, project files, prompts, or logs.
3. Replace the example endpoint and origin with the operator-approved pair.
   Use `list` to discover the current tool names and input schemas. The
   CLI invokes only a specifically allowed name; read its schema before
   passing input.

**Existing scoped deployments only:** The [scoped owner credential](docs/workbench-owner-credential.md)
and [macOS handoff](docs/workbench-macos-handoff.md) are for deliberately limited
diagnostic or research profiles, not for normal gateway sign-in. The scoped
owner key has a 14-day default and 30-day maximum; the separate legacy grant
defaults to 15 minutes. The [scoped workflow recipes](docs/workbench-workflows.md)
remain available for the fixed repository report and pinned Lean verifier.

#### Test1 diagnostics

The fixed `ping` command requires a catalog containing only `ping`.
For a repository-enabled diagnostics route, use a named `call` instead.

```bash
MCP_ENDPOINT='https://diagnostics.example.invalid/workbench-readonly/mcp'
MCP_ORIGIN='https://diagnostics.example.invalid'

python3 scripts/workbench_mcp.py --endpoint "$MCP_ENDPOINT" --allowed-origin "$MCP_ORIGIN" list
python3 scripts/workbench_mcp.py --endpoint "$MCP_ENDPOINT" --allowed-origin "$MCP_ORIGIN" ping
```

For an operator-approved repository check, `list` must include `repo_status`.
Call it by exact name with no arguments. It reports each configured repository's
branch, full revision, clean flag, tracked and untracked counts, and cached
`origin/main` where available. Only an explicitly configured public GitHub
repository can supply an anonymous fresh remote comparison. A null value means
unknown, not equal. This tool cannot browse files, take a path or command, or
write to Git.

```bash
python3 scripts/workbench_mcp.py --endpoint "$MCP_ENDPOINT" --allowed-origin "$MCP_ORIGIN" --timeout 30 \
  call repo_status --allow-tool repo_status --arguments '{}'
```

The pilot verified `initialize` (HTTP 200), `notifications/initialized` (202),
`tools/list` (200, only `ping`), and `ping` (200, both configured Spaces healthy)
through the managed proxy with a prototype client. The packaged CLI implements
that same sequence. A separate `repo_status` workflow was saved and read back.
In a live backend check, both fixed checkouts returned `state: ok`, branch,
full revision and clean status, plus a fresh GitHub comparison. One matched
GitHub; the other was clean at a different revision. This verifies the
deployed backend. A complete Workbench repository run additionally requires a
saved Neon result from the project using the managed credential; the
two-host `ping` receipt is not that result.

#### Separate project profile

An operator can set up [the opt-in project profile](diagnostics/project-profile.md)
for one private checkout at a reviewed revision. Ask for the dedicated endpoint
and its own permission grant. The default project profile exposes four tools:
`repo_status`, `read_project_source`, `read_project_artifact`, and
`verify_lean`. Named excerpts and receipts are operator-selected. A runner's
real path and expected digest belong in the operator's protected configuration;
the documented example contains only placeholders.

In the authorized project, first list the catalog and verify that it matches
the grant. The following commands use a fictional endpoint and artifact
names; use the names present in your project's tool schemas.

```bash
MCP_ENDPOINT='https://project.example.invalid/workbench-project/mcp'
MCP_ORIGIN='https://project.example.invalid'
project_mcp() {
  python3 scripts/workbench_mcp.py --endpoint "$MCP_ENDPOINT" --allowed-origin "$MCP_ORIGIN" --timeout 30 "$@"
}
project_mcp list
project_mcp call repo_status --allow-tool repo_status --arguments '{}'
project_mcp call read_project_source --allow-tool read_project_source --arguments '{"name":"proof-excerpt"}'
project_mcp call read_project_artifact --allow-tool read_project_artifact --arguments '{"name":"audit-receipt"}'
```

With the operator's explicit approval for this project's proof check, run
`project_mcp call verify_lean --allow-tool verify_lean --arguments '{}'`.
The first call starts a fixed runner; subsequent calls read its status for
that project instance. A returned job ID is a start receipt. Accept the check
only after terminal state `exited`, exit code 0, and readback of the approved
receipt for that revision. Preserve responses inside the authorized project.

#### Owner-only candidate submission and verification

The project can optionally add `submit_lean_candidate` and
`verify_lean_candidate`. They are available only on the project worker that
holds the pinned checkout and owner-only artifact directory. Before enabling
the slot, the operator must run the reviewed runner in its actual isolated
service context and pin the successful admission receipt for the exact
revision. Admission includes strict Lean checks and evidence of a separate
network namespace with only loopback and checked mount restrictions.
The runner, repository path, admission receipt, and grant are private
operator configuration. See the [candidate slot prerequisites](diagnostics/project-profile.md#optional-one-candidate-submission).

Use the same `project_mcp` helper and confirm both names are listed. Save only
the proof term, using the fixed name from the project's tool schema. For
example, an isolated test slot configured for a trivial reflexivity theorem
could use this private `candidate-arguments.json`:

```json
{"name":"example-theorem","proof":"by\n  rfl"}
```

Submit via stdin so the proof is not part of the process arguments or shell
history:

```bash
project_mcp call submit_lean_candidate --allow-tool submit_lean_candidate \
  --arguments-stdin < candidate-arguments.json
```

The accepted response includes `revision` and the proof's `sha256`. The
one-candidate slot accepts an identical retry, not replacement text. Create
`candidate-verification-arguments.json` with exactly two fields: the same
`name` and the actual `sha256` returned by submission. Then call:

```bash
project_mcp call verify_lean_candidate --allow-tool verify_lean_candidate \
  --arguments-stdin < candidate-verification-arguments.json
```

Poll the verification command with the same digest. Report verified only when a
terminal `verified` receipt binds the candidate, generated source digest and
expected revision, and confirms strict checking, network isolation and the
allowed axiom policy. A submission acknowledgment or a `running` result
is not a proof. Keep both JSON files and the receipt inside the authorized
private project. This profile does not change the ordinary OAuth or Test1
route and does not push or merge changes.

#### Reuse as a Workbench workflow

If **Settings → Workflows** is available, save one workflow in the intended
project. Otherwise use project agent instructions when offered, or paste
the same prompt into the project's chat. Keep the credential in **Settings →
Credentials** and replace the endpoint and exact origin in the prompt.

```text
Use the project copy of scripts/workbench_mcp.py with the project's
operator-approved endpoint and exact HTTPS origin. Let Workbench's managed
proxy supply the matching credential. Run list and compare the reported
catalog with the approved profile.

For Test1 connectivity, use the fixed ping only if the catalog is exactly
ping and the task is a connectivity check. For a repository task, select
repo_status only if present, and label cached and fresh remote facts separately.

In an approved project profile, read only the named excerpt or receipt needed
for the task. Start verify_lean only when the operator authorizes this specific
project and validation. Record the exact revision and terminal result, then
read the named receipt before reporting a successful proof check.

If the operator explicitly authorized a candidate assignment and both
candidate tools appear, submit only the fixed theorem's proof term as JSON
on stdin. Verify exactly the returned revision and candidate digest, and
report only the terminal receipt fields produced by the tool; accepted or
running is progress, not proof verification. Keep source and receipts in the
private project. If an expected tool or grant is absent, report the missing
step.
```

## Operating the gateway

On the gateway host, copy the example to a private location before enabling services:

```bash
install -d -m 700 "$HOME/.config/cua-mcp-server"
install -m 600 .env.example "$HOME/.config/cua-mcp-server/.env"
```

Edit the local .env and provision the OAuth client ID and secret files separately. The service renders the checked-in Pomerium template into a mode-0600 local configuration file. The file-transfer and gateway services read the same deployment settings. The deployment file is treated as data, not sourced as shell code. Turning Funnel off interrupts public access.

```bash
scripts/install.sh           # Link and start the required systemd user services.
scripts/funnel.sh status    # Show the current public ingress state.
scripts/funnel.sh on        # Enable the configured public ingress.
scripts/funnel.sh off       # Disable public ingress.
systemctl --user restart cua-mcp-pomerium
journalctl --user -u cua-mcp-pomerium -f
```

The installation script is designed to be rerunnable. On hosts that need to run services before users sign in, enable systemd user lingering. The Space host's desktop service is managed separately from the gateway services.

To register another Space, set up direct sharing on that host, then enroll it on the gateway with an authorized registration token. Replace the shell variables below with values for your deployment and provide the token through a protected mechanism:

```bash
cua host setup --direct "${SPACE_ADDRESS}:3211" --share desktop
CUA_ENV_TOKEN="$SPACE_TOKEN" cua spaces add "${SPACE_ADDRESS}:3211" --name "$SPACE_NAME"
systemctl --user restart cua-mcp-proxy
```

If the daemon is already available locally, Claude can connect over stdio without the public ingress: `claude mcp add cua -- cua daemon mcp`.

### Retire the legacy Test1 compatibility route

Retire **only** `/workbench-readonly/mcp` and its dedicated
`cua-mcp-diagnostics.service` after the authorized Workbench projects have
migrated. A browser sign-in, a key copied to the clipboard, a green health
check, and a local catalog are not full Workbench acceptance.

1. **Prove the replacement from Workbench.** Using the intended saved host
   credential at `/mcp`, verify both authorized Spaces. Record the real
   requested outcome on each, including a reversible file operation and the
   applicable desktop operation. Mark repository comparisons as live or
   cached. Record project, result and time; omit keys and screen contents.
   Confirm which saved workflows still point at the old URL and migrate or
   retire those consumers explicitly. Do not silently repoint a narrow
   workflow to a more powerful credential.
2. **Protect what remains.** The pinned Lean route `/workbench-ten/mcp`, its
   private ingress and project worker serve project-source, artifact and
   candidate-verification operations. They use the same Python server module
   but a different unit and scope. Keep them until that project separately
   accepts an equivalent replacement. Keep the OAuth `/mcp` route, browser
   key page, `/f/` file service, gateway, native proxy and identity provider.
3. **Make one reversible ingress change.** Record the live private route
   configuration checksum and dedicated unit's active/enabled state. Preserve
   a mode-0600 rollback copy. Remove just the exact old Test1 route from the
   live route list. Do not regenerate the full private file from the public
   example: it does not include deployment-specific project routes. Verify
   that a request to the retired path cannot reach *any* MCP backend, including
   through a catch-all. If it can, use an explicit exact-path deny or tombstone.
   Test `/mcp`, discovery, the key page, and the separate project path before
   stopping the dedicated unit. After ingress withdrawal is verified, stop
   and disable only `cua-mcp-diagnostics.service` if it has no other consumer.
4. **Rollback or finish.** On regression, restore just the previous Test1
   rule and unit state, preserving concurrent unrelated changes. Re-run the
   old and new path checks. Restoring a route cannot reconstruct a Workbench
   vault value that has been overwritten: agree on the client rollback path
   before replacement. Once accepted, revoke the superseded credential through
   its original administrative mechanism. Never restore an expired or revoked
   credential as part of route rollback.

### Optional diagnostic server for Workbench

The **optional Test1 diagnostics backend** is separate from the standard OAuth gateway and is off by default. It exposes argument-free `ping` and, when configured, argument-free `repo_status` on a dedicated HTTPS route. Checks are limited to fixed registered Spaces and operator-selected repositories. It exposes no general tool router, command input, file operations, or desktop control.

Run [`diagnostics/server.py`](diagnostics/server.py) from this checkout with a dedicated loopback port and two private files outside Git: a mode-`0600` copy of [the topology example](diagnostics/topology.example.json) passed as `--topology`, and a mode-`0400` or `0600` credential-state file passed as `--credential-state`. The topology sets the deployment's exact route, local native MCP URL, and Space-to-alias map. The optional `repositories` map enables `repo_status` for one exact absolute checkout path per selected Space. Its labels are the only repository names returned. If a repository is intentionally public, `public_github` may specify its `owner/repo` slug for a credential-free `main` lookup. The backend never accepts repository paths from Workbench and returns no file names. The credential state contains only the provisioned token's SHA-256 digest and its `issued_at` and `expires_at` Unix timestamps, not the token itself. The relay enforces a maximum initial lifetime of 15 minutes. Put the bearer value only in the intended client's secure credential store. For the fixed two-repository Test1 route only, the owner may explicitly authorize a renewal of its previously enrolled, still-retained, unrevoked credential. Preserve the original issuance and expiry fields, add an operator-controlled `renewal` object (`profile: "test1"`, `authorized_at`, `expires_at`), and limit the renewal to 30 days. Set `CUA_DIAGNOSTICS_TEST1_RENEWAL=1` in that instance's private EnvironmentFile and keep the file in a private persistent directory. Do not renew revoked or unknown credentials. There is no client-accessible refresh operation, automatic renewal, or renewal on the project/Ten route. Removing the active verifier immediately revokes access.

The optional [systemd unit](systemd/cua-mcp-diagnostics.service) uses the installer's canonical-checkout link and reads `CUA_DIAGNOSTICS_PORT` and `CUA_DIAGNOSTICS_CREDENTIAL_STATE` from an operator-owned `diagnostics.env` in the private config directory. The regular installer does not enable this unit.

Route exactly that path from the TLS ingress to this loopback service, without changing the normal MCP route or its OAuth. Check for HTTP `401` without a credential and a catalog limited to `ping` and, if configured, `repo_status` after authentication. Do not expose this relay as a substitute for the full CUA gateway.

## Transfer files without passing them through the model

From an authorized gateway session, mint a URL with the `file_link(op, space, path, ttl_seconds, overwrite)` MCP tool or the corresponding `cua-files` command. Put an absolute path inside the operator-configured transfer root in `FILE_PATH`.

```bash
cua-files mint upload --space "$SPACE_NAME" --path "$FILE_PATH" --ttl 600
cua-files mint download --space "$SPACE_NAME" --path "$FILE_PATH"
```

The response includes `url`, `expires_at`, and a ready-to-use curl command. Use the URL as a bearer credential: do not paste it into shared logs, tickets, or chat transcripts. For a download, save the file using the response's curl example; for an upload, use its upload form. Get a new URL after a failed transfer if the first URL has already been consumed.

- A URL is scoped to one operation, one registered Space, and one permitted absolute path. The default lifetime is 10 minutes, the maximum is one hour, and only a hash of the token is stored.
- The service limits downloads to 1 GiB and uploads to 250 MiB. Uploads do not replace existing files unless you explicitly pass `--overwrite`.
- Transfers are limited to regular files inside the allowed roots. The service rejects arbitrary symlinks. Any deployment-specific alias must be explicitly configured and satisfy the ownership checks.
- The file service records status and byte counts. The supplied proxy log-field configuration omits the request path, query string, referrer, and headers; verify the full logging path for your own deployment.

## MCP tools and compatibility

Common tools appear directly in the client's tool list. They include `list_spaces`, `space_bash`, `space_job`, `space_write`, `upload`, `download`, `file_link`, the `computer_*` desktop tools, and `open_url(space, url)`. The latter opens a tab in the Space's shared browser instead of using the sandbox browser launcher.

The gateway advertises 25 common tools directly and folds the rest behind two helpers. `find_more_tools(query)` uses BM25 to return up to 12 matching tool schemas. `call_more_tool(name, arguments_json)` invokes a selected tool by exact name. Common tools need no discovery round trip.

In a fixed-catalog benchmark using CUA 0.32.0 and FastMCP 4.2.10, folding reduced the initial MCP `tools/list` payload from **177,581 bytes for 182 tools** to **20,112 bytes for 27 tools** (25 common tools and two helpers), an **88.67% reduction**. The benchmark replayed the same catalog with the same schema cleanup and compact UTF-8 JSON serialization in both variants. In two sample lookups, the discovery round trip and dispatch wrapper together added 15.6–19.2 kB compared with calling a known tool directly. These figures measure JSON payload size, not model token counts or latency; the savings a client sees depend on how it formats and caches tool definitions.

- **Gemini:** The public tool schemas are simplified for Gemini's connector. Some free-form map arguments, such as `list_spaces.labels` and `space_job.env`, are not listed in the direct schemas; use the corresponding upstream tool via `call_more_tool`. If a client caches the tool list, reconnect after changing the schema.
- **Screenshots:** `computer_screenshot` returns a native MCP image block and a separate text/JSON summary. Use a client that renders MCP image blocks if you need to see the screenshot.
- **Transport:** The gateway uses stateless Streamable HTTP and does not issue `Mcp-Session-Id` headers.

The developer check at `gateway/check.py` validates the tool list and runs a small set of live checks. Run it only against a deployment you are authorized to use. Check the authorized and unauthorized paths separately when deploying your own instance.

## License

Copyright © 2026 Taki ([@realTaki](https://github.com/realTaki)). Taki's original material in this repository is licensed under the [Creative Commons Attribution 4.0 International license](LICENSE) (SPDX: `CC-BY-4.0`), to the extent Taki holds the applicable rights.

You may share or adapt that material, including for commercial use, if you give appropriate credit, link to the license, and indicate any changes. Third-party components, dependencies, and materials keep their own licenses and notices and are not covered by this grant.
