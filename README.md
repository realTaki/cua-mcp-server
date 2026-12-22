# CUA MCP Server

CUA MCP Server gives authorized clients such as Claude and the Gemini app access to registered CUA Spaces over the Model Context Protocol (MCP). A client can run a command, work with files, or operate a desktop through the same MCP connection. A separate file service lets operators transfer files directly over HTTPS without passing the file contents through a model.

This repository contains a FastMCP gateway, a file-transfer service, and operator configuration for one deployment pattern. The checked-in configuration is a template. Put actual deployment values in an owner-only local .env outside the checkout.

Supported clients include **Claude**, the **Gemini app**, and **[Google Labs Co-Scientist Workbench (CSW)](https://labs.google/science/)** via the supplied MCP client. CSW has been verified against the initial dedicated two-host `ping` pilot via the managed HTTPS proxy. The scoped backend can also expose `repo_status` for fixed registered checkouts when configured. The regular OAuth gateway remains the entry point for the full CUA tool set.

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

- **Gemini app:** Open Custom Connected Apps in Gemini on the web and enter your deployment's HTTPS MCP URL. After setup, eligible accounts can use the connected app on Gemini web and mobile. See [Google's setup and eligibility requirements](https://support.google.com/gemini/answer/17209137); account and region restrictions apply.
- **Claude:** Add the deployment's HTTPS MCP URL as a custom connector where that feature is available.
- **Other remote MCP clients:** Use the same URL if the client supports Streamable HTTP and the deployment's OAuth flow. Verify authorization, tool discovery, and tool results for the client you intend to use; compatibility is not assumed for every MCP client.

### Google Labs Co-Scientist Workbench (CSW)

Workbench is separate from Gemini Apps. The integration tested here uses a
Python MCP client in a Workbench project, not a native Workbench connector.
Ask the operator for the dedicated HTTPS MCP endpoint and a short-lived
credential scoped to that endpoint. The initial pilot exposes only `ping`.
An operator can configure `repo_status` to inspect approved checkouts. Neither
capability exposes the regular gateway's shell, desktop, or file tools.

1. In Workbench, open **Settings → Credentials → Add credential → Custom**.
   Enter the endpoint's exact host as **Domain** (for example,
   `mcp.example.invalid`, without a scheme or path), choose
   **Authorization: Bearer**, and enter only the credential value. Credential
   injection matches the host; the server, not this setting, limits tool access.
2. Put [`scripts/workbench_mcp.py`](scripts/workbench_mcp.py) in the project
   Files area, or use it directly from a checkout available to the project.
   Adjust the command's script path if you saved it outside `scripts/`.
   Run it through Workbench's managed HTTPS proxy. The proxy adds the
   configured credential for the matching host; the CLI does not read it or
   set the Authorization header. Keep credentials in Workbench Credentials,
   not in scripts, project files, prompts, or logs.
3. Replace the example endpoint and origin with the operator-approved pair.
   Use `list` to discover the tools and their input schemas. For the
   ping-only pilot, `ping` runs only when the complete catalog is exactly
   `ping`. On a repository-enabled endpoint, use a named `call` instead.

```bash
MCP_ENDPOINT='https://mcp.example.invalid/mcp/diagnostics'
MCP_ORIGIN='https://mcp.example.invalid'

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
through the managed proxy. This verifies the scoped pilot during its credential
window, not automatic refresh or access to the full CUA tool catalog.

#### Reuse as a Workbench workflow

If your Workbench build shows **Settings → Workflows → New workflow**, create
one and paste the instructions below. You can also use project-level agent
instructions if available, or paste them into a project chat. Replace the
example endpoint and origin; keep the credential in **Settings → Credentials**.

```text
Use the project copy of scripts/workbench_mcp.py. Set --endpoint to
https://mcp.example.invalid/mcp/diagnostics and --allowed-origin to
https://mcp.example.invalid (replace both examples with the values approved by
my operator). Let Workbench's managed proxy supply the credential.

For an Oracle repository check, run list. If repo_status is present, run
`call repo_status --allow-tool repo_status --arguments '{}'` with a 30-second
client timeout. Report the configured host and repo labels, branch, HEAD, clean
or dirty status, and cached versus fresh remote comparison separately. If the
tool is absent, the grant expired, or a host or remote reports unavailable,
say which evidence is missing. Do not guess from ping or try fallback tools.

For connectivity only, run the CLI's fixed ping when the catalog is exactly
ping, or `call ping --allow-tool ping --arguments '{}'` if explicitly allowed.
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

### Optional diagnostic server for Workbench

The Workbench backend is separate from the standard OAuth gateway and is off by default. It exposes argument-free `ping` and, when configured, argument-free `repo_status` on a dedicated HTTPS route. Checks are limited to fixed registered Spaces and operator-selected repositories. It exposes no general tool router, command input, file operations, or desktop control.

Run [`diagnostics/server.py`](diagnostics/server.py) from this checkout with a dedicated loopback port and two private files outside Git: a mode-`0600` copy of [the topology example](diagnostics/topology.example.json) passed as `--topology`, and a mode-`0400` or `0600` credential-state file passed as `--credential-state`. The topology sets the deployment's exact route, local native MCP URL, and Space-to-alias map. The optional `repositories` map enables `repo_status` for one exact absolute checkout path per selected Space. Its labels are the only repository names returned. If a repository is intentionally public, `public_github` may specify its `owner/repo` slug for a credential-free `main` lookup. The backend never accepts repository paths from Workbench and returns no file names. The credential state contains only the provisioned token's SHA-256 digest and its `issued_at` and `expires_at` Unix timestamps, not the token itself. The relay enforces a maximum lifetime of 15 minutes. Put the bearer value only in the intended client's secure credential store.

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

On first MCP discovery, the gateway is configured to list 25 everyday tools plus two helpers. `find_more_tools(query)` returns schemas for matching tools, and `call_more_tool(name, arguments_json)` invokes the selected tool with a JSON object encoded as a string. For clients that include tool definitions in an agent's model context, this can reduce the upfront token cost: schemas for less common tools are retrieved only as needed.

- **Gemini:** The public tool schemas are simplified for Gemini's connector. Some free-form map arguments, such as `list_spaces.labels` and `space_job.env`, are not listed in the direct schemas; use the corresponding upstream tool via `call_more_tool`. If a client caches the tool list, reconnect after changing the schema.
- **Screenshots:** `computer_screenshot` returns a native MCP image block and a separate text/JSON summary. Use a client that renders MCP image blocks if you need to see the screenshot.
- **Transport:** The gateway uses stateless Streamable HTTP and does not issue `Mcp-Session-Id` headers.

The developer check at `gateway/check.py` validates the tool list and runs a small set of live checks. Run it only against a deployment you are authorized to use. Check the authorized and unauthorized paths separately when deploying your own instance.

## License

Copyright © 2026 Taki ([@realTaki](https://github.com/realTaki)). Taki's original material in this repository is licensed under the [Creative Commons Attribution 4.0 International license](LICENSE) (SPDX: `CC-BY-4.0`), to the extent Taki holds the applicable rights.

You may share or adapt that material, including for commercial use, if you give appropriate credit, link to the license, and indicate any changes. Third-party components, dependencies, and materials keep their own licenses and notices and are not covered by this grant.
