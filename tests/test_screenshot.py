import asyncio
import base64
import importlib.util
from pathlib import Path
import struct
import unittest
import zlib
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock
from unittest.mock import patch

from fastmcp.server.middleware import MiddlewareContext
from fastmcp.tools.base import ToolResult
from mcp.types import CallToolRequestParams, ImageContent, TextContent


spec = importlib.util.spec_from_file_location(
    "cua_gateway", Path(__file__).resolve().parents[1] / "gateway/gateway.py",
)
gateway = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gateway)


def synthetic_image():
    def chunk(tag, data):
        return struct.pack("!I", len(data)) + tag + data + struct.pack("!I", zlib.crc32(tag + data))
    width, height = 2, 3
    binary = (
        bytes.fromhex("89504e470d0a1a0a")
        + chunk(b"IHDR", struct.pack("!IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(bytes((0, 70, 120, 160, 10, 20, 30)) * height))
        + chunk(b"IEND", b"")
    )
    return ImageContent(type="image", mimeType="image/png", data=base64.b64encode(binary).decode()), len(binary)


class ScreenshotTests(unittest.TestCase):
    def test_native_image_and_metadata_are_separate(self):
        original, size = synthetic_image()
        result = gateway.screenshot_result(ToolResult(content=[original], structured_content={}))
        self.assertEqual([b.type for b in result.content], ["image", "text"])
        self.assertEqual(result.content[0].data, original.data)
        self.assertEqual(result.structured_content["images"], [{
            "mimeType": "image/png", "sizeBytes": size, "width": 2, "height": 3,
        }])
        self.assertNotIn(original.data, repr(result.structured_content))
        self.assertNotIn(original.data, result.content[1].text)

    def test_empty_and_backend_error(self):
        empty = gateway.screenshot_result(ToolResult(content=[], structured_content={}))
        self.assertTrue(empty.is_error)
        self.assertIn("returned no image", empty.content[0].text)
        failed = ToolResult(content=[TextContent(type="text", text="upstream failure")], is_error=True)
        self.assertIs(gateway.screenshot_result(failed), failed)

    def test_file_tool_uses_executable_in_checkout(self):
        helper=Path(gateway.CUA_FILES)
        self.assertEqual(helper,Path(__file__).resolve().parents[1]/"scripts/cua-files")
        self.assertTrue(helper.is_file())
        self.assertTrue(helper.stat().st_mode & 0o111)

    def test_url_dispatch_and_failure_are_distinguished(self):
        async def check():
            for payload,ok in (("CUA_URL_DISPATCH_OK",True),("CUA_URL_DISPATCH_OK\n[exit 0]",True),
                               ("CUA_URL_DISPATCH_OK\n[exit 9]",False),("[exit 9]",False),
                               ('{"stdout":"CUA_URL_DISPATCH_OK","exitCode":0}',True),
                               ('{"stdout":"","exitCode":0}',False),
                               ("opener failed",False)):
                tool=AsyncMock(return_value=ToolResult(content=[TextContent(type="text",text=payload)]))
                ctx=SimpleNamespace(fastmcp=SimpleNamespace(call_tool=tool))
                with patch.dict(os.environ,{"CUA_SPACE_URL_OPENER":"/usr/bin/custom opener"}):
                    if ok:
                        self.assertIn("accepted",await gateway.open_url("worker","https://example.org/test",ctx))
                    else:
                        with self.assertRaisesRegex(ValueError,"did not confirm"):
                            await gateway.open_url("worker","https://example.org/test",ctx)
                sent=tool.await_args.args[1]["command"]
                self.assertIn("'/usr/bin/custom opener'",sent)
                self.assertIn("&&",sent)
        asyncio.run(check())

    def test_alias_and_legacy_argument(self):
        module = gateway.ScreenshotCompatibility()
        forwarded = []
        base = ToolResult(content=[synthetic_image()[0]])

        async def next_tool(ctx):
            forwarded.append(ctx.message.arguments)
            return base

        async def call(name, args):
            msg = CallToolRequestParams(name=name, arguments=args)
            return await module.on_call_tool(MiddlewareContext(message=msg), next_tool)

        async def run():
            await call("computer_screenshot", {"space": "example-worker"})
            await call("computer_screenshot", {"sandbox": "example-gateway"})
            conflict = await call("computer_screenshot", {"space": "example-worker", "sandbox": "example-gateway"})
            self.assertTrue(conflict.is_error)
            self.assertIs(await call("space_bash", {"space": "example-gateway"}), base)

        with patch.object(gateway, "SCREENSHOT_SPACES", ("example-gateway", "example-worker")):
            asyncio.run(run())
        self.assertEqual(forwarded, [
            {"sandbox": "example-worker"}, {"sandbox": "example-gateway"}, {"space": "example-gateway"},
        ])


if __name__ == "__main__":
    unittest.main()
