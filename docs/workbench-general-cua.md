# Use the full CUA gateway from a Workbench project

Use the regular, OAuth-protected /mcp resource for the intended account and registered Spaces.

## Connect and discover

Save the bearer token from the native key page in Workbench Credentials. The managed HTTPS proxy injects it at the configured host. The CLI performs MCP calls without reading the token. Keep credentials out of commands, workflows and prompts.

Use the project copy of [workbench_mcp.py](../scripts/workbench_mcp.py). Set the two nonsecret variables to the approved URL and its origin. With a shell that supports POSIX functions:

```sh
cua() { python3 scripts/workbench_mcp.py --endpoint "$MCP_ENDPOINT" --allowed-origin "$MCP_ORIGIN" "$@"; }
cua list
cua call list_spaces --allow-tool list_spaces --arguments '{}'
```

Select the exact Space names returned by the server. For example, to identify the revision in an authorized checkout, substitute the actual registered Space and authorized absolute path:

```sh
cua call space_bash --allow-tool space_bash --arguments '{"space":"REGISTERED_SPACE","command":"git -C /path/to/approved/checkout rev-parse HEAD","timeout":15}'
```

Use the listed input schema rather than inferring parameter names. The standard catalog exposes common tools directly; the [gateway](../gateway/gateway.py) folds less-frequent tools behind two helpers:

* **File:** For an approved file change, use the listed `space_write` schema, then verify the intended path and output. For direct binary transfer, `file_link` accepts `op`, `space` and canonical `path` inside the configured transfer root, plus optional `ttl_seconds` and `overwrite`. Its result is a one-time bearer URL: keep it private.
* **Desktop:** `open_url` accepts `{"space":"REGISTERED_SPACE","url":"https://example.org/"}`. For an owner-requested visual task, `computer_screenshot` accepts `{"space":"REGISTERED_SPACE"}`. Images are MCP content blocks; avoid printing their base64 bytes in a chat or command transcript. Prefer text-only desktop metadata when sufficient.
* **Discovery:** `find_more_tools` accepts `{"query":"specific capability"}`. For a selected folded tool, `call_more_tool` expects the exact returned name and **a string containing one JSON object**, not a nested object: `{"name":"EXACT_NAME","arguments_json":"{}"}`. Fill that object using the returned tool schema. Consider both the wrapper and the inner action when checking the user's request.

## Workflow to save

```text
Use the project's workbench_mcp.py and the operator-approved full CUA endpoint.
List the tools and Spaces. Select only the named target machines and the
operations needed for my request. For a repository job, report the branch,
full commit, and worktree state for each requested checkout, distinguishing
local tracking refs from a fresh remote comparison. For a file or desktop
job, do the requested change and report the resulting path or visible state.
Use directly listed tools first. Discover a folded tool only if needed.
Keep file-transfer links, private screen contents, and credentials out of the
report. Report the actual outcome from the target Space.
```

A saved workflow documents the procedure. The acceptance result is an actual requested operation completed on the named Space, with its returned state or artifact. A catalog, handshake, or permission error is not that result.
