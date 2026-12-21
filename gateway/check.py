#!/usr/bin/env python3
"""Check a cua gateway: tools/list against Gemini's schema subset, plus a few real calls.
Usage: check.py [URL]   (default http://127.0.0.1:18601/mcp)"""
import asyncio, json, sys
from fastmcp import Client

URL = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:18601/mcp"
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


def text(r):
    return " ".join(getattr(c, "text", "") for c in r.content)[:300]


async def main():
    async with Client(URL) as c:
        tools = await c.list_tools()
        size = sum(len(json.dumps(t.model_dump(mode="json"))) for t in tools)
        print(f"layer 1: {len(tools)} tools, {size} bytes")
        bad = {t.name: problems(t.input_schema) for t in tools}
        bad = {k: v for k, v in bad.items() if v}
        print("gemini schema problems:", json.dumps(bad, indent=1) if bad else "none")
        print("names:", ", ".join(t.name for t in tools))
        r = await c.call_tool("space_bash", {"space": "example-worker", "command": "hostname; echo ok"})
        print("space_bash yyz ->", text(r))
        r = await c.call_tool("find_more_tools", {"query": "volume storage"})
        print("find_more_tools ->", text(r)[:200])
        r = await c.call_tool("call_more_tool", {"name": "connect_status", "arguments_json": "{}"})
        print("call_more_tool connect_status ->", text(r)[:200])
        r = await c.call_tool("call_more_tool", {"name": "list_tools", "arguments_json": json.dumps({"space": "example-gateway"})})
        print("call_more_tool list_tools ->", text(r)[:200])

asyncio.run(main())
