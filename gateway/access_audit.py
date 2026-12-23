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


_GOOGLE_HOST_CLASSES = {
    "oauth-redirect.googleusercontent.com": "google",
    "oauth-redirect-sandbox.googleusercontent.com": "google_sandbox",
    "oauth-redirect-test.googleusercontent.com": "google_test",
}


def _callback_class(uri):
    host_class = _GOOGLE_HOST_CLASSES.get(uri.host)
    if uri.scheme == "https" and host_class:
        path = uri.path or ""
        kind = "r" if path.startswith("/r/") else "a" if path.startswith("/a/") else "other"
        return f"{host_class}_{kind}"
    if uri.host in {"localhost", "127.0.0.1", "[::1]"}:
        return "loopback"
    return "other_https" if uri.scheme == "https" else "other"


def note_registration(client, *, registered=False, rejection=None):
    """Record only bounded classes; never copy client IDs, URIs or descriptions."""
    event = _event.get()
    if event is None or event["route"] != "register":
        return
    if registered:
        event["registration_profile"] = (
            "public_no_secret" if client.token_endpoint_auth_method == "none"
            and client.client_secret is None else "other")
        return
    uris = client.redirect_uris or []
    if rejection is not None:
        if rejection.error != "invalid_redirect_uri":
            return
        # Identify the actual failing URI selected by the provider, rather
        # than assuming the first callback failed or logging the upstream text.
        desc = rejection.error_description or ""
        for uri in uris:
            if desc == "Register a concrete callback URI." and any(c in str(uri) for c in "*?[]#"):
                kind = "non_concrete"
            elif desc == f"Redirect URI '{uri}' is not allowed.":
                kind = "outside_allowlist"
            elif desc.startswith(f"Redirect URI '{uri}' is not allowed for application_type "):
                kind = "application_type"
            else:
                continue
            event["rejected_callback_class"] = _callback_class(uri)
            event["redirect_reason"] = kind
            return
        event["redirect_reason"] = "missing" if not uris else "unclassified"
        return
    classes = sorted({_callback_class(u) for u in uris})
    event["callback_count"] = len(uris)
    event["callback_classes"] = classes
    event["callback_class"] = "missing" if not uris else "multiple" if len(uris) > 1 else classes[0]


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
