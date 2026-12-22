import contextlib
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest

from scripts.auth_metadata_check import DEVICE_GRANT, evaluate, https_origin, main

RESOURCE = "https://mcp.example.invalid/mcp"
ISSUER = "https://mcp.example.invalid"
DEVICE_ISSUER = "https://device-id.example.invalid"


def prm(issuer=ISSUER):
    return {"resource": RESOURCE, "authorization_servers": [issuer]}


def browser_asm():
    # Public documentation and observed metadata fields, synthetic hostname.
    return {
        "issuer": ISSUER,
        "authorization_endpoint": ISSUER + "/authorize",
        "token_endpoint": ISSUER + "/token",
        "registration_endpoint": ISSUER + "/register",
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "response_types_supported": ["code"],
        "code_challenge_methods_supported": ["S256"],
        "client_id_metadata_document_supported": True,
    }


def device_asm():
    return {
        "issuer": DEVICE_ISSUER,
        "token_endpoint": DEVICE_ISSUER + "/token",
        "device_authorization_endpoint": DEVICE_ISSUER + "/device-authorize",
        "grant_types_supported": [DEVICE_GRANT],
    }


class AuthMetadata(unittest.TestCase):
    def test_pomerium_registration_metadata_passes(self):
        self.assertEqual(evaluate("gemini-dcr", RESOURCE, ISSUER, prm(), browser_asm()), [])

    def test_pomerium_cimd_metadata_passes(self):
        self.assertEqual(evaluate("browser-cimd", RESOURCE, ISSUER, prm(), browser_asm()), [])

    def test_pomerium_does_not_advertise_device(self):
        errors = evaluate("device", RESOURCE, ISSUER, prm(), browser_asm())
        self.assertIn("device_grant_not_advertised", errors)
        self.assertIn("device_authorization_endpoint_missing_or_outside_expected_issuer_origin", errors)

    def test_independent_device_issuer_passes(self):
        self.assertEqual(evaluate("device", RESOURCE, DEVICE_ISSUER,
                                 prm(DEVICE_ISSUER), device_asm()), [])

    def test_prm_rejects_wrong_resource_path(self):
        errors = evaluate("gemini-dcr", RESOURCE + "/other", ISSUER, prm(), browser_asm())
        self.assertIn("resource_not_exact", errors)

    def test_issuer_unlinked_from_protected_resource_is_rejected(self):
        errors = evaluate("device", RESOURCE, DEVICE_ISSUER, prm(), device_asm())
        self.assertIn("issuer_not_bound_to_resource", errors)

    def test_headless_mode_not_advertised_by_uri_only(self):
        doc = device_asm()
        doc["grant_types_supported"] = ["authorization_code"]
        errors = evaluate("device", RESOURCE, DEVICE_ISSUER, prm(DEVICE_ISSUER), doc)
        self.assertIn("device_grant_not_advertised", errors)

    def test_dcr_switch_absent_rejects_only_dcr(self):
        doc = browser_asm()
        del doc["registration_endpoint"]
        self.assertEqual(evaluate("browser-cimd", RESOURCE, ISSUER, prm(), doc), [])
        self.assertIn("registration_endpoint_missing_or_outside_expected_issuer_origin",
                      evaluate("gemini-dcr", RESOURCE, ISSUER, prm(), doc))

    def test_cross_origin_or_credentialed_registration_rejected(self):
        for url in ("https://different.example.invalid/register",
                    "http://mcp.example.invalid/register",
                    "https://someone@mcp.example.invalid/register",
                    "https://mcp.example.invalid/register?detail=placeholder"):
            with self.subTest(url=url):
                doc = browser_asm()
                doc["registration_endpoint"] = url
                self.assertIn("registration_endpoint_missing_or_outside_expected_issuer_origin",
                              evaluate("gemini-dcr", RESOURCE, ISSUER, prm(), doc))

    def test_cimd_does_not_equal_dcr_and_requires_s256(self):
        doc = browser_asm()
        doc["client_id_metadata_document_supported"] = "true"
        doc["code_challenge_methods_supported"] = ["plain"]
        cimd = evaluate("browser-cimd", RESOURCE, ISSUER, prm(), doc)
        self.assertIn("cimd_not_advertised", cimd)
        self.assertIn("s256_not_advertised", cimd)
        self.assertIn("s256_not_advertised", evaluate("gemini-dcr", RESOURCE, ISSUER, prm(), doc))

    def test_device_authorization_endpoint_must_not_be_token_endpoint(self):
        doc = device_asm()
        doc["device_authorization_endpoint"] = doc["token_endpoint"]
        errors = evaluate("device", RESOURCE, DEVICE_ISSUER, prm(DEVICE_ISSUER), doc)
        self.assertIn("device_authorization_aliases_token_endpoint", errors)

    def test_invalid_metadata_and_url_inputs(self):
        self.assertEqual(evaluate("device", RESOURCE, ISSUER, [], {}), ["invalid_metadata_object"])
        for value in ("https://", "https://mcp.example.invalid:bad", "https://mcp.example.invalid:0",
                      "https://mcp.example.invalid/\n", "https://mcp.example.invalid/a#fragment", {}):
            self.assertIsNone(https_origin(value))

    def test_cli_never_echoes_metadata_fields(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            r, a = root / "prm.json", root / "asm.json"
            r.write_text(json.dumps(prm()))
            doc = browser_asm()
            doc["ignored_data"] = "not-output-example"
            a.write_text(json.dumps(doc))
            args = ["--profile", "gemini-dcr", "--resource", RESOURCE, "--issuer",
                    ISSUER, "--resource-metadata", str(r), "--issuer-metadata", str(a)]
            with contextlib.redirect_stdout(StringIO()) as out:
                self.assertEqual(main(args), 0)
            self.assertNotIn("not-output-example", out.getvalue())
            self.assertNotIn(ISSUER, out.getvalue())
            a.write_bytes(b"x" * 65537)
            with contextlib.redirect_stdout(StringIO()) as out:
                self.assertEqual(main(args), 2)
            self.assertEqual(json.loads(out.getvalue())["errors"], ["invalid_metadata_input"])


if __name__ == "__main__":
    unittest.main()
