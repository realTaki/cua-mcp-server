# Optional managed Workbench credential

The default diagnostics service uses its original 15-minute credential. The
owner profile is a **separate, opt-in** authentication mode for Workbench's
managed HTTPS proxy. It issues a fresh 256-bit random bearer whose digest
and capability policy are kept on the operator's machines. It needs no OAuth
change and does not create a new public route. The general `/mcp` gateway,
existing user sign-ins, and the original verifier are unchanged.

**The holder is the owner, not a verified Workbench project.** Vault applies
its credential by domain. A project name, HTTP Host header, prompt, or
possession of a workflow file is not a project identity. By default, issue
one credential for a single profile:

| Profile | Exact resource path | Tool limit |
| --- | --- | --- |
| `test1` | `/workbench-readonly/mcp` | `repo_status` on the two configured repositories |
| `ten` | `/workbench-ten/mcp` | `repo_status`, registered source/artifact reads, fixed baseline verification, and the existing candidate submission/verification if configured |

Neither profile accepts caller-selected hosts, repository paths or commands.
Enrollment pins the exact protected topology file by SHA-256, including the
Ten project's revision, permitted selections, and fixed verifier. A changed
topology requires a new review and enrollment. Services retain their
startup snapshot until a controlled restart. The fallback for a missing,
expired, revoked, malformed or mismatched owner grant is denial.

## Operator enrollment

1. Obtain the owner's explicit approval for the exact origin, profile,
   selected targets, and duration. If the same private owner is to use one
   key for both profiles on a single origin, record that extra delegation;
   it allows **every holder of the key** to invoke both fixed profiles. A
   requirement for independent project identities needs distinct credentials
   and suitable routing, not a combined key. Never infer the extra grant.
2. Put the approved grant list in a 0600 JSON file in an existing owner-only
   0700 directory. No value here is a bearer. Replace the illustrated pin
   with the SHA-256 of the exact private topology already approved:

   ```json
   [{"profile":"test1","resource":"https://diagnostics.example.invalid/workbench-readonly/mcp","topology_sha256":"0000000000000000000000000000000000000000000000000000000000000001"}]
   ```

3. Use the gateway runtime's Python to run the operator command **locally**
   on a trusted Linux service host or the owner’s Mac using the same source.
   On macOS the accepted root is the OS-reported per-user temporary directory
   (`getconf DARWIN_USER_TEMP_DIR`, resolved through `realpath`); choose an
   existing 0700 directory inside it. No Oracle copy of the raw value is
   needed if issuance and vault entry both take place on that Mac. The
   handoff file must be a new path
   under its private OS user runtime directory. The command refuses an
   existing record or handoff file and never prints the bearer. Its receipt
   is the non-secret key ID and UTC expiry.

   ```bash
   python3 diagnostics/owner_credential.py issue \
     --grants "$PRIVATE_DIR/grants.json" --state "$PRIVATE_DIR/csw-owner-credential.json" \
     --handoff-file "$XDG_RUNTIME_DIR/csw-owner-vault-handoff" --days 14
   ```

   For an explicitly approved two-profile policy, include a separate grant
   for each exact resource on that origin with its own topology pin, and add
   `--allow-combined-owner-grant`. Two entries without this flag are rejected.
   No generally trusted bearer, legacy digest import, or unattended renewal
   exists. In particular, an expired pilot credential does not become an
   owner credential. Keep the old verifier untouched.

4. Deliver the new value through a verified private handoff to the owner and
   place it once in the product's masked **Settings → Credentials** field,
   in the approved domain's `Authorization: Bearer` slot. The actual secret
   must never go through chat, logs, Git, command-line arguments, synced
   desktop files or project Files. Remove the private handoff file after the
   owner confirms vault storage. Only a trusted identity should be able to
   write grant state; keep that directory separate from all project data.
5. Add both `--owner-credential-state "$PRIVATE_DIR/csw-owner-credential.json"`
   and `--owner-resource "$EXACT_HTTPS_RESOURCE"` on the intended **diagnostics
   instance only**, retaining its existing `--credential-state` and other
   flags. Without both new options, the owner mode cannot be enabled. Keep
   the exact public path mapped to this single loopback instance; exposing
   the same backend under another identity is not an audience boundary.
   For a multi-host deployment, transport only the approved private verifier
   record through the operator's authenticated encrypted channel to a 0600
   file in each enrolled instance's 0700 directory. Validate its state and
   scope on all enrolled instances before enabling ingress. Never copy the
   raw key to another service or log either file.

## Acceptance and rotation

Check anonymous HTTP 401 and denial for the wrong scope or topology, the
true available tool list, and a real project result via the saved
Workbench workflow. For Test1 the expected catalog is **only**
`repo_status`. For Ten accept only enabled tools within the six-tool
maximum: successful source/artifact pins and an actual verified candidate
are separate deliverables. These steps describe an operator-activated
service, not proof that any particular Workbench installation has run it.

Lifetime is **14 days by default; at most 30 days from issue**, checked on
every request. No sliding lease. Revoke immediately on exposure or when
delegation ends. Rotate before expiry using a newly generated key; a
regular rotation necessarily updates the managed vault slot. To revoke
the matching grant, use the non-secret ID from its issuance receipt:

```bash
python3 diagnostics/owner_credential.py revoke \
  --state "$PRIVATE_DIR/csw-owner-credential.json" --key-id "$KEY_ID"
```

For combined/multi-host grants revoke **each enrolled replica**, confirm
the old key no longer authorizes either exact endpoint, then issue a fresh
grant and update the same vault slot. Quarantine an unreachable replica's
ingress before declaring revocation complete. Disabling the owner-mode
flags and restarting the scoped service restores the original behavior.
