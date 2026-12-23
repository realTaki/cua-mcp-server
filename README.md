# CUA MCP Server

CUA MCP Server gives authorized clients such as Claude and the Gemini app access to registered CUA Spaces over the Model Context Protocol (MCP). A client can run a command, work with files, or operate a desktop through the same MCP connection. A separate file service lets operators transfer files directly over HTTPS without passing the file contents through a model.

This repository contains a FastMCP gateway, a file-transfer service, and operator configuration for one deployment pattern. The checked-in configuration is a template. Put actual deployment values in an owner-only local .env outside the checkout.

Claude, the Gemini app and [Google Labs Co-Scientist Workbench (CSW)](https://labs.google/science/) use the same protected `/mcp` resource. Interactive clients sign in through GitHub. Workbench's managed HTTPS proxy presents a bearer token from the [browser key page](docs/workbench.md); the CLI can use the same CUA tools for reading, writing and desktop control.

## Architecture

```text
MCP client → HTTPS /mcp → Tailscale Funnel → FastMCP (native GitHub OAuth)
                                               ↓
                                      mcp-proxy → CUA daemon → registered Spaces
Browser    → HTTPS /workbench-key/ → Funnel → key-page assets on the file service
Transfer   → HTTPS /f/<ticket>     → Funnel → one-time file service
```

Funnel terminates TLS; FastMCP authenticates the user and checks the allowed GitHub account. The daemon and the Spaces stay private. A file ticket grants access to one transfer, not to the general gateway.

## Deployment assumptions

- A Linux gateway with systemd user services and private connectivity to each registered Space. Desktop tools require an available desktop. The example [X11 startup drop-in](systemd/cua-spacesd-host.service.d/wait-display.conf) uses the session’s `DISPLAY` and `XAUTHORITY`; for a desktop service without a session environment, set `CUA_DESKTOP_DISPLAY` and `CUA_DESKTOP_XAUTHORITY` in a local drop-in.
- A GitHub OAuth App, a dedicated Funnel and owner-only deployment settings outside Git. Protect the app secret, native issuer state and Space credentials; preserve issuer state across restarts. See [native gateway setup](docs/deployment.md).
- The tested native runtime is FastMCP 4.2.11, mcp-proxy 0.15.2, CUA Spaces 0.43.0 (CUA CLI 0.32.0, cua-spacesd 0.20.0). The MCP request-body limit is 16 MiB; the file service enforces its own transfer limits.
- Example connector: `https://mcp.example.net/mcp`. Register `https://mcp.example.net/oauth2/callback` as the **upstream GitHub callback**. The Workbench key page uses the separate downstream redirect `/workbench-key/callback`.

## Connect a client

Use the same HTTPS MCP URL for every client. Discover the native issuer, resource and endpoints from the deployment's OAuth metadata.

| Client | Connection and acceptance |
| --- | --- |
| **Claude** | Add the MCP URL as a [custom connector](https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp). Use its published client identity (CIMD) where the issuer permits it, or dynamic client registration (DCR). After sign-in, ask it to list the configured Spaces. |
| **Gemini Apps** | In the web app, add a custom connected app with the MCP URL. [Google's developer guide](https://developers.google.com/connected-apps/mcp/oauth) calls for a registration endpoint and S256 PKCE. The native issuer registers public DCR clients without secrets. A connector that requires a confidential client and secret needs a compatible registration method. |
| **Google Labs CSW** | Keep the existing saved credential slot, managed HTTPS proxy and project CLI. Run the actual project workflow using that credential, for example a two-repository status report. The CLI is not a native Workbench connector; see [setup below](#google-labs-co-scientist-workbench-csw). |
| **Other MCP clients** | Use Streamable HTTP with the same resource URL. Dynamic public clients use the authorization-code flow with S256. CIMD with `private_key_jwt` is distinct from shared client-secret authentication. |

**Compare tool catalogs after a gateway update:** securely capture the authorized
`list` report from [the project CLI](scripts/workbench_mcp.py) before and
after. Run `python3 tests/test_catalog_parity.py --compare before.json after.json`.
It checks the negotiated protocol, handshake, and full definitions (including
schemas and annotations) of the 25 direct tools and both discovery tools.
Keep raw reports private. The comparison prints only counts, changed public
tool names and digests.

Clients discover native OAuth authorization code with S256. The gateway does not advertise device authorization.

### Google Labs Co-Scientist Workbench (CSW)

Open your gateway’s `/workbench-key/`, sign in with GitHub, and copy the bearer token into **Workbench → Settings → Credentials** for the gateway hostname. Add the [project CLI](scripts/workbench_mcp.py) and save a workflow that calls the regular `/mcp` endpoint. The Workbench proxy adds the credential; the CLI does not read it. See [Workbench setup, CLI commands and an example workflow](docs/workbench.md).

## Operating the gateway

On the gateway host, copy the example to a private location before enabling services:

```bash
install -d -m 700 "$HOME/.config/cua-mcp-server"
install -m 600 .env.example "$HOME/.config/cua-mcp-server/.env"
```

Edit the private deployment file as data. Save the GitHub App client secret at `~/.config/cua-mcp-server/github-client-secret` (0600, parent 0700); provision the client ID and native issuer settings in [the operator setup](docs/deployment.md). Use the canonical checkout for the service link. On Linux ARM64 with Python 3.14, the [native wheel lock](gateway/requirements-native-linux-arm64-cp314.lock) pins the tested dependencies. The raw stdio bridge is a private backend: publish only the OAuth-protected native listener as the general MCP.

For an existing installation:

```bash
systemctl --user status cua-mcp-native-gateway cua-mcp-proxy cua-mcp-files
tailscale --socket="${XDG_RUNTIME_DIR}/cua-tailscaled.sock" funnel status
```

See the [HTTPS ingress guide](docs/deployment.md) for the three public route mappings and verification. The gateway uses port 443. The Space host's desktop service is managed separately.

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
./scripts/cua-files mint upload --space "$SPACE_NAME" --path "$FILE_PATH" --ttl 600
./scripts/cua-files mint download --space "$SPACE_NAME" --path "$FILE_PATH"
```

The response includes `url`, `expires_at`, and a ready-to-use curl command. Use the URL as a bearer credential: do not paste it into shared logs, tickets, or chat transcripts. For a download, save the file using the response's curl example; for an upload, use its upload form. Get a new URL after a failed transfer if the first URL has already been consumed.

- A URL is scoped to one operation, one registered Space, and one permitted absolute path. The default lifetime is 10 minutes, the maximum is one hour, and only a hash of the token is stored.
- The service limits downloads to 1 GiB and uploads to 250 MiB. Uploads do not replace existing files unless you explicitly pass `--overwrite`.
- Transfers are limited to regular files inside the allowed roots. The service rejects arbitrary symlinks. Any deployment-specific alias must be explicitly configured and satisfy the ownership checks.
- The file service records status and byte counts. Configure your own reverse proxies and access logs to omit ticket paths, query strings, referrers, and authorization headers.

## MCP tools and compatibility

Common tools appear directly in the client's tool list. They include `list_spaces`, `space_bash`, `space_job`, `space_write`, `upload`, `download`, `file_link`, the `computer_*` desktop tools, and `open_url(space, url)`. The latter asks the Space's desktop URL handler to open the address and reports whether the handler accepted it. Configure an alternate executable with `CUA_SPACE_URL_OPENER` if needed. A visible tab is a separate desktop observation.

The gateway advertises 25 common tools directly and folds the rest behind two helpers. `find_more_tools(query)` uses BM25 to return up to 12 matching tool schemas. `call_more_tool(name, arguments_json)` invokes a selected tool by exact name. Common tools need no discovery round trip.

In a fixed-catalog benchmark using CUA 0.32.0 and FastMCP 4.2.10, folding reduced the initial MCP `tools/list` payload from **177,581 bytes for 182 tools** to **20,112 bytes for 27 tools** (25 common tools and two helpers), an **88.67% reduction**. The benchmark replayed the same catalog with the same schema cleanup and compact UTF-8 JSON serialization in both variants. In two sample lookups, the discovery round trip and dispatch wrapper together added 15.6–19.2 kB compared with calling a known tool directly. These figures measure JSON payload size, not model token counts or latency; the savings a client sees depend on how it formats and caches tool definitions.

- **Gemini:** The public tool schemas are simplified for Gemini's connector. Some free-form map arguments, such as `list_spaces.labels` and `space_job.env`, are not listed in the direct schemas; use the corresponding upstream tool via `call_more_tool`. If a client caches the tool list, reconnect after changing the schema.
- **Screenshots:** `computer_screenshot` returns a native MCP image block and a separate text/JSON summary. Use a client that renders MCP image blocks if you need to see the screenshot.
- **Transport:** The gateway uses stateless Streamable HTTP and does not issue `Mcp-Session-Id` headers.

To check the integration, use an authorized client to list tools and Spaces, then perform the intended operation. Repository tests and [deployment checks](docs/deployment.md) cover different parts of this path.

## License

Copyright © 2026 Taki ([@realTaki](https://github.com/realTaki)). Taki's original material in this repository is licensed under the [Creative Commons Attribution 4.0 International license](LICENSE) (SPDX: `CC-BY-4.0`), to the extent Taki holds the applicable rights.

You may share or adapt that material, including for commercial use, if you give appropriate credit, link to the license, and indicate any changes. Third-party components, dependencies, and materials keep their own licenses and notices and are not covered by this grant.
