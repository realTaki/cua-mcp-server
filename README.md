# CUA MCP Server

CUA MCP Server gives authorized clients such as Claude and the Gemini app access to registered CUA Spaces over the Model Context Protocol (MCP). A client can run a command, work with files, or operate a desktop through the same MCP connection. A separate file service lets operators transfer files directly over HTTPS without passing the file contents through a model.

This repository contains a FastMCP gateway, a file-transfer service, and operator configuration for one deployment pattern. The checked-in configuration is a template. Put actual deployment values in an owner-only local .env outside the checkout.

Claude, the Gemini app and [Google Labs Co-Scientist Workbench (CSW)](https://labs.google/science/) use the same protected `/mcp` resource. Interactive clients sign in through GitHub. Workbench's managed HTTPS proxy presents a bearer token from the [browser key page](docs/workbench-key-page.md); the CLI can use the same CUA tools for reading, writing and desktop control.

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

- A Linux gateway with systemd user services and private connectivity to each registered Space. Desktop tools require an available desktop; see the example startup drop-in under `systemd/`.
- A GitHub OAuth App, a dedicated Funnel and owner-only deployment settings outside Git. Protect the app secret, native issuer state and Space credentials; preserve issuer state across restarts. See [native gateway setup](gateway/NATIVE-OAUTH.md).
- The recorded native runtime is FastMCP 4.2.11, mcp-proxy 0.15.2, CUA Spaces 0.43.0 (CUA CLI 0.32.0, cua-spacesd 0.20.0). The MCP request-body limit is 16 MiB; the file service enforces its own transfer limits.
- Example connector: `https://mcp.example.net/mcp`. Register `https://mcp.example.net/oauth2/callback` as the **upstream GitHub callback**. The Workbench key page uses the separate downstream redirect `/workbench-key/callback`.

## Connect a client

Use the same HTTPS MCP URL for every client. Discover the native issuer, resource and endpoints from the deployment's OAuth metadata.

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

Clients discover native OAuth authorization code with S256. The gateway does not advertise device authorization.

### Google Labs Co-Scientist Workbench (CSW)

For ordinary Workbench jobs, point the project CLI at **`/mcp`**, the same
gateway and tool catalog used by an authorized OAuth client. It supports
shell, file, and desktop operations on the authorized Spaces. The integration
uses Workbench’s managed HTTPS proxy and a project CLI, not a native Workbench
connector. See the [full-gateway workflow](docs/workbench-general-cua.md).

**Get a bearer token in your browser.** Open `/workbench-key/` on your gateway,
choose **Sign in**, and complete the native GitHub sign-in flow.
Once the protected `/mcp` endpoint accepts your token and returns its general
CUA catalog, choose **Copy MCP Key** and paste it into the intended Workbench
credential's masked **Value**. The page shows the issuer's actual expiration
in UTC. It issues no keys of its own and does not store access or refresh
tokens. A static Workbench slot does not refresh automatically. The normal
OAuth policy still decides which account may use the resource. For operator
setup and privacy details see [the browser key page](docs/workbench-key-page.md). The HTML, CSS, and JavaScript for that page all live in [`web/workbench-key/`](web/workbench-key/).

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

#### Save a workflow

In the intended project, save a workflow in **Settings → Workflows**. Use the project CLI and the exact HTTPS origin from the credential. Example:

```text
Use the saved CUA credential and the project CLI at /mcp. List the registered Spaces,
operate on the named checkout, and report the requested change and its result.
Distinguish cached Git refs from a live GitHub comparison.
```

The [full CLI guide](docs/workbench-general-cua.md) covers files, shell, desktop and tool discovery. Two Workbench projects have used the general gateway for real operations across two hosts, a Lean compilation, and transfers of work to and from GitHub. Other workloads, such as launching an authorized research job, depend on the chosen Space's software and permissions.

## Operating the gateway

On the gateway host, copy the example to a private location before enabling services:

```bash
install -d -m 700 "$HOME/.config/cua-mcp-server"
install -m 600 .env.example "$HOME/.config/cua-mcp-server/.env"
```

Edit the private deployment file as data, and provision the GitHub App ID, secret and native issuer settings as described in [the operator setup](gateway/NATIVE-OAUTH.md). Use the canonical checkout for the service link. On Linux ARM64 with Python 3.14, the [native wheel lock](gateway/requirements-native-linux-arm64-cp314.lock) pins the tested dependencies. The raw stdio bridge is a private backend: publish only the OAuth-protected native listener as the general MCP.

For an existing installation:

```bash
systemctl --user status cua-mcp-native-gateway cua-mcp-proxy cua-mcp-files
tailscale --socket="${XDG_RUNTIME_DIR}/cua-tailscaled.sock" funnel status
```

See the [ingress runbook](docs/native-ingress-cutover.md) for native routing, compatibility exceptions and rollback. Native deployments use port 443. The Space host's desktop service is managed separately.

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

The gateway advertises 25 common tools directly and folds the rest behind two helpers. `find_more_tools(query)` uses BM25 to return up to 12 matching tool schemas. `call_more_tool(name, arguments_json)` invokes a selected tool by exact name. Common tools need no discovery round trip.

In a fixed-catalog benchmark using CUA 0.32.0 and FastMCP 4.2.10, folding reduced the initial MCP `tools/list` payload from **177,581 bytes for 182 tools** to **20,112 bytes for 27 tools** (25 common tools and two helpers), an **88.67% reduction**. The benchmark replayed the same catalog with the same schema cleanup and compact UTF-8 JSON serialization in both variants. In two sample lookups, the discovery round trip and dispatch wrapper together added 15.6–19.2 kB compared with calling a known tool directly. These figures measure JSON payload size, not model token counts or latency; the savings a client sees depend on how it formats and caches tool definitions.

- **Gemini:** The public tool schemas are simplified for Gemini's connector. Some free-form map arguments, such as `list_spaces.labels` and `space_job.env`, are not listed in the direct schemas; use the corresponding upstream tool via `call_more_tool`. If a client caches the tool list, reconnect after changing the schema.
- **Screenshots:** `computer_screenshot` returns a native MCP image block and a separate text/JSON summary. Use a client that renders MCP image blocks if you need to see the screenshot.
- **Transport:** The gateway uses stateless Streamable HTTP and does not issue `Mcp-Session-Id` headers.

The developer check at `gateway/check.py` takes an explicit endpoint, validates the tool list and runs a small set of live checks. Run it only against a deployment you are authorized to use. Check the authorized and unauthorized paths separately when deploying your own instance.

## License

Copyright © 2026 Taki ([@realTaki](https://github.com/realTaki)). Taki's original material in this repository is licensed under the [Creative Commons Attribution 4.0 International license](LICENSE) (SPDX: `CC-BY-4.0`), to the extent Taki holds the applicable rights.

You may share or adapt that material, including for commercial use, if you give appropriate credit, link to the license, and indicate any changes. Third-party components, dependencies, and materials keep their own licenses and notices and are not covered by this grant.
