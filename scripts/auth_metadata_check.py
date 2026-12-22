#!/usr/bin/env python3
"""Offline CUA MCP authorization metadata preflight. No network or secrets."""

import argparse
import json
from pathlib import Path
from urllib.parse import urlsplit

DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
PROFILES = ("gemini-dcr", "browser-cimd", "device")
MAX_INPUT = 65536


def https_origin(value):
    """Accept a narrow deployment URL profile, not arbitrary URI syntax."""
    if not isinstance(value, str) or not value.isascii():
        return None
    if any(ord(char) <= 32 or ord(char) == 127 for char in value) or "\\" in value:
        return None
    try:
        parsed = urlsplit(value)
        port = parsed.port or 443
    except ValueError:
        return None
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or "?" in value
            or "#" in value or parsed.port == 0):
        return None
    return ("https", parsed.hostname.lower(), port)


def has(data, key, value):
    values = data.get(key)
    return isinstance(values, list) and value in values


def evaluate(profile, expected_resource, expected_issuer, prm, asm):
    """Return constant error labels only; passed means metadata, not tool access."""
    if profile not in PROFILES:
        raise ValueError("invalid_profile")
    if not isinstance(prm, dict) or not isinstance(asm, dict):
        return ["invalid_metadata_object"]
    failures = []
    origin = https_origin(expected_issuer)
    resource_origin = https_origin(expected_resource)
    if resource_origin is None or expected_resource != prm.get("resource"):
        failures.append("resource_not_exact")
    if (origin is None or asm.get("issuer") != expected_issuer
            or not has(prm, "authorization_servers", expected_issuer)):
        failures.append("issuer_not_bound_to_resource")

    def endpoint(name):
        candidate = asm.get(name)
        if origin is None or https_origin(candidate) != origin:
            failures.append(name + "_missing_or_outside_expected_issuer_origin")
        # Endpoints must target an explicit URL at the checked origin. Advertise a
        # clearly separate device endpoint instead of aliasing the token endpoint.
        return candidate

    token_url = endpoint("token_endpoint")
    if profile in ("gemini-dcr", "browser-cimd"):
        endpoint("authorization_endpoint")
        if not has(asm, "grant_types_supported", "authorization_code"):
            failures.append("authorization_code_not_advertised")
        if not has(asm, "response_types_supported", "code"):
            failures.append("code_response_not_advertised")
        if not has(asm, "code_challenge_methods_supported", "S256"):
            failures.append("s256_not_advertised")
        if profile == "gemini-dcr":
            endpoint("registration_endpoint")
        elif asm.get("client_id_metadata_document_supported") is not True:
            failures.append("cimd_not_advertised")
    else:
        device_url = endpoint("device_authorization_endpoint")
        if device_url and device_url == token_url:
            failures.append("device_authorization_aliases_token_endpoint")
        if not has(asm, "grant_types_supported", DEVICE_GRANT):
            failures.append("device_grant_not_advertised")
    return failures


def load_object(path):
    with Path(path).open("rb") as src:
        data = src.read(MAX_INPUT + 1)
    if len(data) > MAX_INPUT:
        raise ValueError("metadata_too_large")
    return json.loads(data)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", required=True, choices=PROFILES)
    parser.add_argument("--resource", required=True)
    parser.add_argument("--issuer", required=True)
    parser.add_argument("--resource-metadata", required=True)
    parser.add_argument("--issuer-metadata", required=True)
    args = parser.parse_args(argv)
    try:
        prm = load_object(args.resource_metadata)
        asm = load_object(args.issuer_metadata)
    except (OSError, ValueError):
        print(json.dumps({"ok": False, "errors": ["invalid_metadata_input"]}))
        return 2
    errors = evaluate(args.profile, args.resource, args.issuer, prm, asm)
    print(json.dumps({"ok": not errors, "profile": args.profile, "errors": errors}))
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
