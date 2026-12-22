# CUA MCP Server

CUA MCP Server gives authorized clients such as Claude and the Gemini app access to registered CUA Spaces over the Model Context Protocol (MCP). A client can run a command, work with files, or operate a desktop through the same MCP connection. A separate file service lets operators transfer files directly over HTTPS without passing the file contents through a model.

This repository contains a FastMCP gateway, a file-transfer service, and operator configuration for one deployment pattern. The README examples use placeholders; some checked-in operator configuration is still deployment-specific. Review and replace those values before reuse or public release.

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
- A Funnel ingress, a Pomerium configuration for that ingress, and a GitHub OAuth application. Use your own hostnames, callback URL, allowlist, account paths, and credentials. Keep those deployment values out of a shared source tree.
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

## Operating the gateway

Run these commands only after configuring your own deployment. Turning Funnel off interrupts public access.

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
