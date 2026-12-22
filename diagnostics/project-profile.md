## Opt-in research project profile

This is separate from the initial two-host CSW diagnostics profile. Use one
dedicated unit instance, unused loopback port, exact private route, and
different short-lived project credential. It is disabled by default. Adding
the example does not change Pomerium, GitHub OAuth, existing public routes,
or the Test1 credential. Do not copy a live path, token, account, or deployment
value into Git.

Copy `diagnostics/project-topology.example.json` to the owner-only local
`projects/<instance>/topology.json`. Set one fixed registered node and one
private canonical checkout; **omit** `public_github` even if the same user's
GitHub app has access. Pin a reviewed commit. Every source selection gives a
named Git-blob path and explicit line range; the server returns at most 12,000
UTF-8 bytes from the immutable object. Every named artifact is a private
regular file under the dedicated 0700 artifact directory, with an expected
SHA-256 digest. The output contains data, not instructions.

Use `systemd/cua-mcp-project@.service` with a dedicated `runtime.env` that sets
`CUA_PROJECT_PORT` and no credential or production address. All site configuration
is owner-only and separate from source. The project-specific verifier uses
`sha256`, `issued_at`, `expires_at`, and `audience`, the exact configured HTTPS
resource URL. Issue a new random bearer and use the project's native credential
mechanism; the old three-key Test1 verifier is deliberately rejected. Grants
expire at most 15 minutes after issuance. The project unit neither grants GitHub
access nor routes arbitrary shell, file paths, or job control.

| Tool | Contract |
| --- | --- |
| `repo_status {}` | Report only the fixed checkout and cached upstream state. Does not select revisions or publish repo material. |
| `read_project_source {"name":"proof-excerpt"}` | Read the operator-selected range from the pinned commit; return Git blob identity and lines. |
| `read_project_artifact {"name":"audit-receipt"}` | Read a named owner-only artifact only when its exact digest matches. |
| `verify_lean {}` | Explicitly starts the fixed operator runner once per project-unit lifetime; subsequent calls read the same job status. Does not accept arguments, file paths, command lines or client-selected job IDs. Returns the revision, job ID, state and exit code; never forwards the underlying job log. |

**Runner ABI.** Provision a separately reviewed owner/root-owned regular
executable on the configured node (0500 or 0700, no symlink, 128 KiB maximum),
pin its SHA-256 in the private topology, and provision Bubblewrap for isolation.
The backend verifies digest/ownership and opens a per-project lock before
executing the exact file descriptor as
`runner --repo FIXED_PATH --revision FIXED_SHA --artifact-root FIXED_0700_PATH`
with a stripped environment. The operator-owned runner is in the trusted
computing base. Before enabling the route, verify that it uses a commit-pinned
read-only snapshot and cached dependencies, no network/proxy/home credentials,
limited compute, and a separate writable build directory in its sandbox. It
must execute one fixed reviewed Lean validation (not a caller-selected command),
fail nonzero when the audit fails or isolation/cache is unavailable, and write
a private proof receipt bound to the exact commit/toolchain. An acknowledged
job is not success; require final exit 0 plus an artifact readback. The gateway
does not claim to validate the runner's internal isolation merely by seeing
Bubblewrap installed.

Example smoke tests should use a placeholder site and test-only fixtures. For
production, first compare the original Test1 catalog and anonymous rejection,
then verify the new route rejects the old credential and non-allowlisted inputs.
Finally use the real project's authorized Workbench workflow to read a known
excerpt and receipt, start the proof check, and read the genuine terminal status.


## Optional one-candidate submission

Only enable this mode on the project worker colocated with the exact configured
checkout and owner-only artifact directory. A project that uses a separate
worker stays read-only until it has a reviewed local route. Candidate text
never enters native shell commands, native job arguments or service output.

An operator must first run the digest-approved local runner in its actual
isolated service context, read back its strict baseline and copy that
successful report to the private, immutable filename candidate-admission.json
(mode 0400). Add this optional project field, replacing every example value:

    "candidate": {
      "name": "approved-theorem",
      "runner": "/srv/private/approved-project-runner",
      "runner_sha256": "<64 lowercase hex from the reviewed runner>",
      "gate_sha256": "<64 lowercase hex from candidate-admission.json>"
    }

Without a verified gate for the exact project revision, the candidate profile
fails to start. It does not change the older read-only, full MCP or OAuth
routes. The runner must support the fixed --repo, --revision, --artifact-root,
--candidate-sha256 ABI; only the last argument varies and it is a digest of the
previously admitted local proof. The approved runner must read the immutable
candidate-slot/candidate-proof.leanfrag under the exact artifact root. It must
run a fixed operator-selected Lean theorem with a checked proof term in an
independent network namespace, read-only inputs and bounded isolated output.
Never reuse the real repo as the writable proof workspace.

From the authorized project's private Files workspace, form a JSON object
with the fixed name and a Lean proof term starting with by, not a module or
patch that can change the theorem. Feed the payload on stdin without printing
it or placing it in command arguments. For example:

    python3 workbench_mcp.py --endpoint "$WORKBENCH_ENDPOINT" \
      --allowed-origin "$WORKBENCH_ORIGIN" call submit_lean_candidate \
      --allow-tool submit_lean_candidate --arguments-stdin < candidate-arguments.json

The single slot journals the first content digest, accepts identical retries,
and rejects different contents. Follow with the returned digest:

    python3 workbench_mcp.py --endpoint "$WORKBENCH_ENDPOINT" \
      --allowed-origin "$WORKBENCH_ORIGIN" call verify_lean_candidate \
      --allow-tool verify_lean_candidate --arguments-stdin < candidate-verification-arguments.json

The verification JSON input is exactly name and sha256. Poll the same digest
for a receipt. The sanitized receipt binds the immutable candidate and generated
source to the exact Git revision, permitted axioms and isolated result. No
compiler log, credentials, shell command or editable path is returned. The
runner must publish candidate-slot/candidate-result.json once, mode 0400,
with the status schema the gateway checks. A worker restart cannot start the
same candidate again. If it loses the original run or the slot needs another
candidate, the operator reviews the existing evidence and provisions a fresh
isolated slot configuration. Tool calls never push, merge or publish anything.
