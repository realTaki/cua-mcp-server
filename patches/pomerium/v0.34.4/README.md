# GitHub-backed MCP refresh on Pomerium v0.34.4

This downstream patch keeps a GitHub-backed MCP client on the session that authorized it. With stock v0.34.4 a successful interactive connection can turn into a 401 after refresh: the [MCP token handler](https://github.com/pomerium/pomerium/blob/4fc81521538c079c42246436413e435b6c8a55c4/internal/mcp/handler_token.go) rebuilds an upstream token from a refresh token alone, while the [GitHub provider](https://github.com/pomerium/pomerium/blob/4fc81521538c079c42246436413e435b6c8a55c4/pkg/identity/oauth/github/github.go) does not exchange it for a new GitHub access token.

A successful GitHub authorization-code exchange binds the MCP refresh record to that exact local session. Refresh checks the original session, provider, user and expiration, revalidates the user through the GitHub provider with the session's existing credential, and checks the session version again before issuing the MCP access token. The expiration is not extended. The MCP grant rotates without copying the GitHub credential into it. Non-GitHub providers keep their existing flow.

**Client transition:** An old grant without that binding, a deleted/expired/disabled session, a revoked GitHub authorization, or an identity mismatch requires interactive sign-in. There is no migration that revives those grants. A rollback to stock v0.34.4 also requires a new sign-in for grants created with this patch: they intentionally have no upstream refresh token.

## Apply and test

Use an isolated, clean checkout of [the official release](https://github.com/pomerium/pomerium/releases/tag/v0.34.4), not a running installation. Set `PATCH` to the absolute path of the adjacent `github-bound-refresh.patch`, then in that upstream checkout:

```sh
set -eu
test "$(git rev-parse HEAD)" = 4fc81521538c079c42246436413e435b6c8a55c4
test -z "$(git status --porcelain)"
printf '%s  %s\n' c3220f6a29ac00fb7fe7f512697d8854a6e7218ae77f700ab04981c5eacd11d8 "$PATCH" | sha256sum -c -
git apply --check --whitespace=error "$PATCH"
git apply "$PATCH"
go test -count=1 ./internal/mcp ./pkg/identity/oauth/github
```

The pinned upstream toolchain is Go 1.27.5. The generated protobuf file is included. The targeted test, `TestBoundGitHubRefresh`, uses the official GitHub provider, a loopback HTTP fixture, and the in-memory databroker; it needs no GitHub account or live MCP client. It covers successive rotations, both local and upstream revocation, expiry, disabled refresh, missing legacy binding, and identity changes. The two complete upstream packages reported 513 passing test/subtest events, zero failed and zero skipped on Linux arm64.

## Build a candidate (does not install it)

Use Node 24.23.0 from upstream's `.tool-versions`. The upstream build fetches its pinned Envoy and builds the UI; a standalone Go compile is not equivalent.

```sh
make build VERSION=v0.34.4 GITCOMMIT=4fc815215 \
  BUILDMETA=local.github-refresh.c3220f6a POMERIUM_OFFICIAL_BUILD=0
sha256sum bin/pomerium
bin/pomerium --version
```

This is a downstream build, not an official Pomerium binary. Keep the existing executable, configuration and databroker intact until a separately approved rollout. Validate the candidate in isolation before selecting it for a service. The upstream files in the patch are subject to [Pomerium's Apache-2.0 license](https://github.com/pomerium/pomerium/blob/4fc81521538c079c42246436413e435b6c8a55c4/LICENSE).
