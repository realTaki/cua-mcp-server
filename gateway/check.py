#!/usr/bin/env python3
"""Check a cua gateway: tools/list against Gemini's schema subset, plus a few real calls.
Usage: check.py <authorized MCP URL>"""
import asyncio, json, os, sys
from fastmcp import Client

if len(sys.argv) != 2:
    raise SystemExit("Usage: check.py <authorized MCP URL>")
URL = sys.argv[1]
OK_KEYS = {"type", "format", "description", "nullable", "enum", "properties", "required", "items",
           "minItems", "maxItems", "minimum", "maximum", "minLength", "maxLength", "pattern", "title",
           "propertyOrdering"}
OK_TYPES = {"string", "integer", "number", "boolean", "array", "object"}
OK_FORMATS = {"int32", "int64", "float", "double", "enum", "date-time"}


def problems(s, path="$"):
    out = []
    if not isinstance(s, dict):
        return [f"{path}: not an object"]
    for k in s:
        if k not in OK_KEYS:
            out.append(f"{path}: keyword {k!r}")
    t = s.get("type")
    if t not in OK_TYPES:
        out.append(f"{path}: type {t!r}")
    if "format" in s and s["format"] not in OK_FORMATS:
        out.append(f"{path}: format {s['format']!r}")
    if t == "object" and path != "$" and not s.get("properties"):
        out.append(f"{path}: object without properties")
    for name, sub in (s.get("properties") or {}).items():
        out += problems(sub, f"{path}.{name}")
    if "items" in s:
        out += problems(s["items"], f"{path}[]")
    if t == "array" and "items" not in s:
        out.append(f"{path}: array without items")
    return out


class CheckFailed(Exception):
    pass


async def main():
    # Invoke this only through an already-authorized MCP client/endpoint.
    async with Client(URL, timeout=45) as client:
        tools = await client.list_tools()
        names = {tool.name for tool in tools}
        expected = {"file_link", "space_bash", "find_more_tools", "call_more_tool"}
        bad = {tool.name: errors for tool in tools if (errors := problems(tool.input_schema))}
        if not expected <= names or bad:
            raise CheckFailed(f"catalog validation failed: missing={sorted(expected - names)}, schema_errors={bad}")
        print(f"tools/list: {len(tools)} tools; validated schema")
        for space in filter(None, os.environ.get("CUA_SPACE_NAMES", "").split(",")):
            result = await client.call_tool("space_bash", {"space": space, "command": "hostname", "timeout": 15})
            text = " ".join(getattr(item, "text", "") for item in result.content)
            if space not in text.split():
                # Some backends put their stdout in a JSON object.
                try:
                    found = json.loads(text)
                except (TypeError, ValueError):
                    found = {}
                if not isinstance(found, dict) or str(found.get("stdout", "")).strip() != space:
                    raise CheckFailed(f"space_bash did not verify {space}")
            print(f"space_bash: {space} ok")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as exc:
        # Do not print raw backend errors, content or URLs with credentials.
        if isinstance(exc, CheckFailed):
            print(str(exc), file=sys.stderr)
        else:
            print(f"gateway check failed ({type(exc).__name__})", file=sys.stderr)
        sys.exit(1)
