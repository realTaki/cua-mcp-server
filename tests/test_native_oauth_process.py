"""Native GitHub DCR across fresh interpreters; no account or network required."""
import asyncio
import os
from pathlib import Path
import runpy
import secrets
import subprocess
import sys
import tempfile
import unittest


async def worker(phase):
    from fastmcp import settings
    from mcp.server.auth.provider import RegistrationError
    from mcp.shared.auth import OAuthClientInformationFull

    provider_class = runpy.run_path(
        str(Path(__file__).resolve().parents[1] / "gateway" / "native_oauth.py")
    )["OwnerGitHubProvider"]
    if Path(settings.home).resolve() != Path(os.environ["FASTMCP_HOME"]).resolve():
        raise RuntimeError("Test requires a disposable FastMCP home")
    provider = provider_class(
        owner_id="42", cimd_hosts=[],
        client_id="offline-fixture", client_secret=os.environ["FIXTURE_CLIENT_SECRET"],
        base_url="https://mcp.example.invalid",
        cache_ttl_seconds=None,
        fastmcp_access_token_expiry_seconds=2592000,
        registration_limits={"max_clients": 1},
    )
    case = unittest.TestCase()
    redirect = "http://localhost:9999/callback"
    if phase == "write":
        await provider.register_client(OAuthClientInformationFull(
            client_id="fixture-client", redirect_uris=[redirect], scope="read:user",
        ))
    else:
        saved = await provider.get_client("fixture-client")
        if phase == "rotated":
            case.assertIsNone(saved)
        else:
            case.assertIsNotNone(saved)
            case.assertEqual(saved.client_id, "fixture-client")
            case.assertEqual(saved.scope, "read:user")
            case.assertEqual([str(uri) for uri in saved.redirect_uris], [redirect])
            if phase == "limit":
                with case.assertRaises(RegistrationError):
                    await provider.register_client(OAuthClientInformationFull(
                        client_id="excess-client", redirect_uris=[redirect], scope="read:user",
                    ))
                case.assertIsNone(await provider.get_client("excess-client"))


class RestartContract(unittest.TestCase):
    def test_fresh_process_persistence_and_limit(self):
        with tempfile.TemporaryDirectory(prefix="fastmcp-fixture-") as td:
            env = {"PATH": os.defpath, "FASTMCP_HOME": td,
                   "FIXTURE_CLIENT_SECRET": secrets.token_urlsafe(48)}
            for phase in ("write", "restart", "limit", "rotated"):
                with self.subTest(phase=phase):
                    if phase == "rotated":
                        env["FIXTURE_CLIENT_SECRET"] = secrets.token_urlsafe(48)
                    subprocess.run([sys.executable, __file__, "--worker", phase],
                                   env=env, check=True, timeout=30)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--worker":
        asyncio.run(worker(sys.argv[2]))
    else:
        unittest.main()
