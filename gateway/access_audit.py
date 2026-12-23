"""Allowlisted HTTP access events for the existing gateway journal, without request dumps."""
from contextvars import ContextVar
import json
import logging
import time
from uuid import uuid4

# Deliberately independent of FastMCP/Uvicorn verbosity: their raw access logs
# include URLs. One JSON line on stderr goes to the unit's existing journal.
_sink = logging.Logger("cua.http", logging.INFO)
_sink.addHandler(logging.StreamHandler())
_event = ContextVar("cua_http_event", default=None)

_ROUTES = {
    "/mcp": "mcp", "/register": "register", "/authorize": "authorize",
    "/token": "token", "/revoke": "revoke", "/oauth2/callback": "idp_callback",
    "/consent": "consent",
    "/.well-known/oauth-authorization-server": "issuer_metadata",
    "/.well-known/oauth-protected-resource/mcp": "resource_metadata",
    "/.well-known/oauth-protected-resource": "root_resource_probe",
    "/.well-known/oauth-authorization-server/mcp": "resource_issuer_probe",
    "/mcp/.well-known/oauth-authorization-server": "nested_issuer_probe",
}
_METHODS = {"GET", "HEAD", "POST", "DELETE", "OPTIONS", "PUT", "PATCH"}
_ERRORS = ("invalid_redirect_uri", "invalid_client_metadata",
           "invalid_software_statement", "unapproved_software_statement")


def note_registration(client, *, registered=False):
    """Classify the already parsed callback(s); never retain their identifiers."""
    event = _event.get()
    if event is None or event["route"] != "register":
        return
    if registered:
        event["registration_profile"] = (
            "public_no_secret" if client.token_endpoint_auth_method == "none"
            and client.client_secret is None else "other")
        return
    uris = client.redirect_uris
    if not uris:
        kind = "missing"
    elif len(uris) != 1:
        kind = "multiple"
    else:
        uri = uris[0]
        if uri.scheme == "https" and uri.host == "oauth-redirect.googleusercontent.com":
            path = uri.path or ""
            kind = "google_r" if path.startswith("/r/") else "google_a" if path.startswith("/a/") else "google_other"
        elif uri.host in {"localhost", "127.0.0.1", "[::1]"}:
            kind = "loopback"
        else:
            kind = "other_https" if uri.scheme == "https" else "other"
    event["callback_class"] = kind


class AccessAudit:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        route = _ROUTES.get(scope["path"], "other")
        method = scope["method"]
        event = {"event": "cua.http", "id": uuid4().hex, "route": route,
                 "method": method if method in _METHODS else "OTHER", "status": None}
        if route == "register":
            event["callback_class"] = "not_observed"
        ctx = _event.set(event)
        start = time.monotonic_ns()
        prefix = b""

        async def observe(message):
            nonlocal prefix
            if message["type"] == "http.response.start":
                event["status"] = message["status"]
                message = {**message, "headers": [
                    *((k, v) for k, v in message.get("headers", ()) if k.lower() != b"x-cua-request-id"),
                    (b"x-cua-request-id", event["id"].encode("ascii"))]}
            elif message["type"] == "http.response.body" and route == "register" and event["status"] == 400:
                # The pinned SDK serializes RegistrationErrorResponse with 'error'
                # first. Match only a fixed prefix, including for split ASGI chunks;
                # never parse a description or inspect successful/token responses.
                prefix += message.get("body", b"")[:64 - len(prefix)]
                if not message.get("more_body"):
                    event["dcr_error"] = next((e for e in _ERRORS if prefix.startswith(
                        b'{"error":"' + e.encode("ascii") + b'"')), "unclassified")
            await send(message)

        try:
            await self.app(scope, receive, observe)
        finally:
            _event.reset(ctx)
            event["elapsed_ms"] = (time.monotonic_ns() - start) // 1_000_000
            _sink.info(json.dumps(event, separators=(",", ":")))
