#!/usr/bin/env python3
"""cua-mcp-gateway: two-layer tool discovery for remote MCP clients, including Claude and Gemini.

Layer 1: ~25 everyday tools listed directly (names unchanged), with input schemas rewritten into
the plain JSON-Schema subset Gemini accepts (no uint formats, no type arrays, no const/oneOf/anyOf,
no free-form maps).
Layer 2: every other cua tool, folded behind two tools from FastMCP's BM25 search transform:
`find_more_tools(query)` and `call_more_tool(name, arguments_json)`.

Backend: the existing mcp-proxy (`cua daemon mcp` over HTTP on 127.0.0.1:18600). This serves
stateless Streamable HTTP. Publish only the native OAuth-protected listener.
"""
import base64, binascii, copy, json, os, shlex, struct, subprocess, sys
from urllib.parse import urlsplit
from dataclasses import replace
from pathlib import Path
from runpy import run_path
from typing import Annotated, Any

from fastmcp import FastMCP, Context
from fastmcp.server.middleware import Middleware
from fastmcp.server.providers.proxy import ProxyClient, ProxyProvider
from fastmcp.server.transforms import Transform
from fastmcp.server.transforms.search import BM25SearchTransform
from fastmcp.tools import Tool
from fastmcp.tools.base import ToolResult
from mcp.types import ImageContent, TextContent

BACKEND = os.environ.get("CUA_GATEWAY_BACKEND", "http://127.0.0.1:18600/mcp")
CUA_FILES = str(Path(__file__).resolve().parents[1] / "scripts" / "cua-files")
SCREENSHOT = "computer_screenshot"
SCREENSHOT_SPACES = tuple(filter(None, os.environ.get("CUA_SPACE_NAMES", "").split(",")))

LAYER1 = [
    # Spaces, shell, files
    "list_spaces", "space_bash", "space_job", "space_write", "upload", "download", "file_link",
    # desktop
    "computer_screenshot", "computer_click", "computer_double_click", "computer_type", "computer_key",
    "computer_hotkey", "computer_scroll", "computer_move_cursor", "computer_drag",
    "computer_get_screen_size", "computer_window_list", "computer_window_focus", "computer_launch",
    "computer_get_accessibility_tree", "computer_accessibility_act",
    "computer_clipboard_get", "computer_clipboard_set",
    # Browser: the desktop URL handler on a configured Space; sandbox tools stay in layer 2.
    "open_url",
]

CATEGORIES = """Categories (search by these words):
- space management: create/add/delete/start/stop/resize spaces, images, prewarm, space_run, space_service, viewer, pip, relay, stream, teleport
- services inside a Space: list_tools, call_tool (MCP services a Space declares)
- more desktop: computer_* beyond the basics (windows, mouse down/up, files, shell, access grants)
- sandbox: sandbox_* (local sandboxes, pools, VNC)
- agent: agent_*, persistent_agent_* (coding agents running in a Space)
- cloud: cloud_* (Spaces in your own AWS/GCP/Modal account, budget, cost)
- volume: volume_* (shared storage volumes, grants, sync)
- thread: thread_* (a Space's message thread, join codes)
- network: network_*, hotspot_*
- notifications: notifications_*, notify_user
- skills: skills_* (recorded demonstrations)
- share: share, share_list, share_stop, share_space, space_shares"""

GEMINI_FORMATS = {"int32", "int64", "float", "double", "enum", "date-time"}
DROP_KEYS = {"additionalProperties", "$schema", "default", "examples", "$defs", "definitions", "$id", "patternProperties"}


def clean_schema(s: Any) -> Any:
    """Rewrite a JSON schema into the subset Gemini's function declarations accept."""
    if isinstance(s, list):
        return [clean_schema(x) for x in s]
    if not isinstance(s, dict):
        return s
    s = {k: copy.deepcopy(v) for k, v in s.items() if k not in DROP_KEYS}
    nullable = bool(s.pop("nullable", False))
    for k in ("anyOf", "oneOf", "allOf"):
        if k in s:
            variants = s.pop(k)
            non_null = [v for v in variants if not (isinstance(v, dict) and v.get("type") == "null")]
            nullable = nullable or len(non_null) < len(variants)
            base = non_null[0] if non_null else {"type": "string"}
            s = clean_schema({**base, **s})
            nullable = nullable or bool(s.pop("nullable", False))
    if "const" in s:
        s["enum"] = [s.pop("const")]
    t = s.get("type")
    if isinstance(t, list):
        non_null = [x for x in t if x != "null"]
        s["type"] = non_null[0] if non_null else "string"
        nullable = nullable or "null" in t
    if "format" in s and s["format"] not in GEMINI_FORMATS:
        s.pop("format")
    if "properties" in s:
        props = {}
        for name, sub in s["properties"].items():
            sub = clean_schema(sub)
            if sub.get("type") == "object" and not sub.get("properties"):
                continue  # free-form map: Gemini cannot express it, so the optional parameter is left out
            props[name] = sub
        s["properties"] = props
        if "required" in s:
            s["required"] = [r for r in s["required"] if r in props]
            if not s["required"]:
                s.pop("required")
    if "items" in s:
        s["items"] = clean_schema(s["items"])
    if nullable:
        s["nullable"] = True
    return s


def screenshot_image_info(image: ImageContent) -> dict[str, Any]:
    info = {"mimeType": image.mime_type,
            "sizeBytes": len(image.data) * 3 // 4 - image.data[-2:].count("=")}
    if image.mime_type == "image/png":
        try:
            header = base64.b64decode(image.data[:32], validate=True)
        except (ValueError, binascii.Error):
            header = b""
        if len(header) == 24 and header.startswith(bytes.fromhex("89504e470d0a1a0a0000000d49484452")):
            info["width"], info["height"] = struct.unpack("!II", header[16:24])
    return info


def screenshot_result(result: ToolResult) -> ToolResult:
    if result.is_error:
        return result
    images = [item for item in result.content if isinstance(item, ImageContent) and item.data]
    if not images:
        return ToolResult(content=[TextContent(type="text", text="The screenshot provider returned no image.")],
                          is_error=True)
    summary = [screenshot_image_info(image) for image in images]
    text = "Screenshot image attached."
    if len(summary) == 1 and "width" in summary[0]:
        text = f"Screenshot attached ({summary[0]['width']} × {summary[0]['height']})."
    # Keep native image blocks first; do not copy image bytes into text or JSON.
    return ToolResult(content=[*images, TextContent(type="text", text=text)],
                      structured_content={"status": "image_attached", "message": text, "images": summary},
                      meta=result.meta)


class ScreenshotCompatibility(Middleware):
    async def on_call_tool(self, context, call_next):
        message = context.message
        if message.name != SCREENSHOT:
            return await call_next(context)
        args = dict(message.arguments or {})
        if "space" in args:
            space = args.pop("space")
            if space not in SCREENSHOT_SPACES or args.get("sandbox") not in (None, space):
                text = "Use a registered Space name and do not give conflicting space and sandbox arguments."
                return ToolResult(content=[TextContent(type="text", text=text)], is_error=True)
            args["sandbox"] = space
            context = replace(context, message=message.model_copy(update={"arguments": args}))
        return screenshot_result(await call_next(context))


class GeminiSafeSchemas(Transform):
    """Advertise layer-1 tools with cleaned input schemas. Calls still go to the real tool."""

    async def list_tools(self, tools):
        out = []
        for t in tools:
            parameters = clean_schema(t.parameters)
            if t.name == SCREENSHOT:
                parameters.setdefault("properties", {})["space"] = {
                    "type": "string", "enum": list(SCREENSHOT_SPACES),
                    "description": "Registered Space name; an alias for sandbox",
                }
            out.append(t.model_copy(update={"parameters": parameters}))
        return out


class TwoLayers(BM25SearchTransform):
    def _make_search_tool(self) -> Tool:
        t = super()._make_search_tool()
        return t.model_copy(update={"description": (
            "Find more cua tools that are not listed directly. Returns matching tool names, descriptions "
            "and input schemas; then run one with call_more_tool.\n\n" + CATEGORIES)})

    def _make_call_tool(self) -> Tool:
        transform = self

        async def call_more_tool(
            name: Annotated[str, "Exact tool name returned by find_more_tools"],
            arguments_json: Annotated[str, "The tool's arguments as a JSON object string, e.g. {\"space\": \"example-gateway\"}"] = "{}",
            ctx: Context = None,  # type: ignore[assignment]
        ) -> ToolResult:
            """Run a tool found with find_more_tools. Arguments go in as a JSON object string."""
            if name in {transform._call_tool_name, transform._search_tool_name}:
                raise ValueError(f"{name!r} cannot be called through call_more_tool")
            if not any(t.name == name for t in await transform.get_tool_catalog(ctx)):
                raise ValueError(f"Unknown tool: {name!r}; use find_more_tools first")
            try:
                args = json.loads(arguments_json or "{}")
            except json.JSONDecodeError as e:
                raise ValueError(f"arguments_json is not valid JSON: {e}")
            if not isinstance(args, dict):
                raise ValueError("arguments_json must be a JSON object")
            return await ctx.fastmcp.call_tool(name, args)

        return Tool.from_function(fn=call_more_tool, name=self._call_tool_name)


def file_link(
    op: Annotated[str, "upload or download"],
    space: Annotated[str, "A configured Space name"],
    path: Annotated[str, "Canonical absolute ordinary-file path below its configured transfer root"],
    ttl_seconds: Annotated[int, "How long the link stays valid, 30 to 3600"] = 600,
    overwrite: Annotated[bool, "Upload only: replace an existing file"] = False,
) -> str:
    """Get a one-time link to upload a file to, or download a file from, a path on a Space.

    The link works once, expires (10 min by default), and is bound to that one path. Use curl with it:
    upload `curl -fsS --upload-file ./FILE URL`, download `curl -fsS -o ./FILE URL`. Uploads are limited
    to 250 MiB; downloads are limited to 1 GiB. Symlinks are not followed. Treat the URL as a
    bearer credential. The file never passes through the model."""
    if op not in ("upload", "download"):
        raise ValueError("op must be upload or download")
    if space not in SCREENSHOT_SPACES:
        raise ValueError("space must be a configured Space name")
    cmd = [CUA_FILES, "mint", op, "--space", space, "--path", path, "--ttl", str(int(ttl_seconds))]
    if overwrite:
        cmd.append("--overwrite")
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
    except (OSError, subprocess.TimeoutExpired):
        raise ValueError("file link service unavailable") from None
    if r.returncode:
        # Only forward deliberately non-sensitive CLI hints. Never echo raw tool output.
        hint = (r.stderr or "").strip()
        safe_hints = {
            "path must name a file below the configured transfer root", "path must use canonical workspace components",
            "target must be an ordinary permitted file, not a symlink or directory",
            "target must be an ordinary file", "target is outside the allowed file boundary or invalid",
            "file not found", "file already exists", "file already exists (use --overwrite to replace it)",
            "download exceeds the 1 GiB limit", "transfer exceeds the size limit",
            "remote transfer timed out", "remote transfer failed",
            "file operation unavailable or path rejected",
        }
        raise ValueError(hint if hint in safe_hints else "file link could not be created")
    return r.stdout


async def open_url(
    space: Annotated[str, "A configured Space name"],
    url: Annotated[str, "http:// or https:// address to open"],
    ctx: Context = None,  # type: ignore[assignment]
) -> str:
    """Ask the selected Space's desktop URL handler to open an HTTP(S) address."""
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or any(ord(c) < 32 or ord(c) == 127 for c in url):
        raise ValueError("Use an absolute HTTP or HTTPS address")
    opener = os.environ.get("CUA_SPACE_URL_OPENER")
    if opener and not os.path.isabs(opener):
        raise ValueError("The Space URL opener must be an absolute executable path")
    marker = "CUA_URL_DISPATCH_OK"
    target = shlex.quote(url)
    invoke = (f"{shlex.quote(opener)} {target}" if opener else
              f"if command -v gio >/dev/null; then gio open {target}; else xdg-open {target}; fi")
    cmd = f"{{ {invoke}; }} >/dev/null 2>&1 && printf '%s\\n' {marker}"
    result = await ctx.fastmcp.call_tool("space_bash", {"space": space, "command": cmd, "timeout": 15})
    def succeeded(block):
        text = getattr(block, "text", "").strip()
        if text == marker or text.splitlines() == [marker, "[exit 0]"]:
            return True
        try:
            data = json.loads(text)
        except (TypeError, ValueError):
            return False
        return (isinstance(data, dict) and isinstance(data.get("stdout"), str) and data["stdout"].strip() == marker
                and data.get("exit_code", data.get("exitCode", 0)) == 0)
    if result.is_error or not any(succeeded(block) for block in result.content):
        raise ValueError("The Space desktop did not confirm URL dispatch")
    return "Desktop URL handler accepted the request."



AUDIT = run_path(str(Path(__file__).resolve().with_name("access_audit.py")))


class HTTPGateway(FastMCP):
    def http_app(self, *args, **kwargs):
        app = super().http_app(*args, **kwargs)
        if self.auth is not None:
            app.add_middleware(self.auth.registration_admission_middleware, provider=self.auth)
        # Observe responses from host, size and OAuth guards too.
        app.add_middleware(AUDIT["AccessAudit"])
        return app


def create_gateway():
    # Isolated Python (-I) does not add the checkout to the import path.
    if os.environ.get("CUA_GATEWAY_AUTH_MODE", "native-github") != "native-github":
        raise ValueError("This server supports only native GitHub OAuth")
    auth = run_path(str(Path(__file__).resolve().with_name("native_oauth.py")))["create_native_auth"](
        registration_observer=AUDIT["note_registration"])
    server = HTTPGateway("cua", auth=auth, instructions=(
        "Everyday tools are listed directly; find_more_tools/call_more_tool reach the rest. "
        "To move a file between your own computer and a Space without it passing through the model, "
        "call file_link and curl the returned URL."))
    server.add_provider(ProxyProvider(lambda: ProxyClient(BACKEND, forward_incoming_headers=False), cache_ttl=300))
    server.tool(annotations={"readOnlyHint": False, "destructiveHint": False})(file_link)
    server.tool(annotations={"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True})(open_url)
    server.add_transform(TwoLayers(max_results=12, always_visible=LAYER1,
                                  search_tool_name="find_more_tools", call_tool_name="call_more_tool"))
    server.add_transform(GeminiSafeSchemas())
    server.add_middleware(ScreenshotCompatibility())
    return server


if __name__ == "__main__":
    if sys.argv[1:] not in ([], ["--native-oauth"]):
        raise SystemExit("Usage: gateway.py")
    from mcp.server.transport_security import RequestBodyLimitMiddleware
    from starlette.middleware import Middleware as ASGIMiddleware
    mcp = create_gateway()
    origin = os.environ["CUA_PUBLIC_ORIGIN"]
    mcp.run(transport="http", host="127.0.0.1", port=int(os.environ.get("CUA_GATEWAY_PORT", "18602")),
            path="/mcp", show_banner=False, stateless_http=True,
            host_origin_protection=True, allowed_hosts=[urlsplit(origin).netloc],
            allowed_origins=[origin], middleware=[ASGIMiddleware(RequestBodyLimitMiddleware, max_body_size=16 * 1024 * 1024)],
            uvicorn_config={"access_log": False, "proxy_headers": False})
