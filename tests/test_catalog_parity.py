"""Compare two authorized workbench_mcp.py list reports without printing tool data.

python3 tests/test_catalog_parity.py --compare BEFORE.json AFTER.json
python3 -m unittest discover -s tests -p test_catalog_parity.py
"""
import ast
import hashlib
import json
from pathlib import Path
import sys
import unittest


def expected_tools():
    # Reading the public contract does not initialize a gateway, provider or Space.
    source = Path(__file__).resolve().parents[1] / "gateway/gateway.py"
    for node in ast.parse(source.read_text()).body:
        if isinstance(node, ast.Assign) and any(
            isinstance(name, ast.Name) and name.id == "LAYER1" for name in node.targets
        ):
            names = ast.literal_eval(node.value) + ["find_more_tools", "call_more_tool"]
            if len(set(names)) == len(names) == 27:
                return set(names)
    raise ValueError("Expected the 25 direct tools and two discovery tools")


def normalized(snapshot):
    if snapshot.get("protocol_version") != "2025-06-18":
        raise ValueError("Unexpected negotiated MCP protocol")
    for method, expected in [
        ("initialize", 200), ("notifications/initialized", 202), ("tools/list", 200)
    ]:
        if snapshot.get("http_status", {}).get(method) != expected:
            raise ValueError("Incomplete handshake or catalog response: " + method)
    tools = snapshot.get("tools")
    if not isinstance(tools, list) or not all(
        isinstance(t, dict) and isinstance(t.get("name"), str) and
        isinstance(t.get("inputSchema"), dict) for t in tools
    ):
        raise ValueError("Missing tool definitions")
    named = {t["name"]: t for t in tools}
    if len(named) != len(tools) or set(named) != expected_tools():
        raise ValueError("Tool names or counts differ from the full folded catalog")
    # JSON encoding preserves boolean vs number, unlike direct Python dict comparison.
    return {n: json.dumps(named[n], sort_keys=True, separators=(",", ":"),
                          ensure_ascii=False, allow_nan=False) for n in sorted(named)}


def compare(before, after):
    left, right = normalized(before), normalized(after)
    def digest(values):
        return hashlib.sha256(("[" + ",".join(values.values()) + "]").encode()).hexdigest()
    return {"tool_count": len(left), "changed_tools": [n for n in left if left[n] != right[n]],
            "before_sha256": digest(left), "after_sha256": digest(right)}


class CatalogParity(unittest.TestCase):
    def setUp(self):
        self.r = {"protocol_version": "2025-06-18", "http_status": {"initialize": 200,
                  "notifications/initialized": 202, "tools/list": 200}, "tools": [
                      {"name": n, "inputSchema": {"type": "object"}}
                      for n in sorted(expected_tools())]}

    def test_accepts_reordered_catalog(self):
        self.assertEqual(compare(self.r, dict(self.r, tools=self.r["tools"][::-1]))["changed_tools"], [])

    def test_checks_definitions_and_extensions(self):
        for field in ["inputSchema", "outputSchema", "annotations", "description", "_meta"]:
            with self.subTest(field=field):
                b = json.loads(json.dumps(self.r)); b["tools"][0][field] = {"key": 1}
                a = json.loads(json.dumps(b)); a["tools"][0][field] = {"key": True}
                self.assertEqual(compare(b, a)["changed_tools"], [b["tools"][0]["name"]])

    def test_rejects_missing_duplicates_and_bad_handshake(self):
        for b in [dict(self.r, tools=self.r["tools"][:-1]),
                  dict(self.r, tools=self.r["tools"] + self.r["tools"][:1]),
                  dict(self.r, http_status={}), dict(self.r, protocol_version=None)]:
            with self.assertRaises(ValueError):
                compare(self.r, b)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--compare"]:
        if len(sys.argv) != 4:
            sys.exit("Expected exactly BEFORE.json and AFTER.json")
        try:
            receipt = compare(*(json.loads(Path(p).read_text()) for p in sys.argv[2:]))
        except (OSError, ValueError, TypeError):
            sys.exit("Invalid comparison input or incomplete full catalog")
        print(json.dumps(receipt, sort_keys=True))
        sys.exit(1 if receipt["changed_tools"] else 0)
    unittest.main()
