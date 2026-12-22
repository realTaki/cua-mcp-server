# Workbench owner handoff on macOS

The owner can save the scoped credential without typing a command or revealing
it to an assistant. This helper uses the same official fresh issuer as the
[owner enrollment procedure](workbench-owner-credential.md). It does not
accept an existing secret, authenticate to a machine, modify a service, or
claim that a masked field was saved without the owner's confirmation.

**Operator preparation.** On the owner's Mac, use a trusted copy of this
release and Python 3.9+ accessible as `/usr/bin/python3`. Put a Finder alias to
`scripts/Workbench Credential.command` on the desktop; do not copy the launcher
away from its adjacent Python script. The helper is source, not a notarized app.
Use a normal owner-reviewed launch if macOS requests confirmation.
Create `~/.config/cua-mcp/csw-owner-enrollment` locally with mode 0700 and
owner-only 0600 files `grants.json` (see the linked operator procedure) and
`settings.json`, for example `{"days":14,"combined":false}`. The grants contain
the exact approved origin, fixed resources and topology pins. Use a combined
policy only with the owner's explicit approval. Actual settings, protected
records and tokens never belong in this repository.

**One owner action sequence.** Open the signed-in Workbench on this same Mac
and its masked Bearer credential field for the approved domain. Pause
clipboard-history apps and screen sharing. Double-click the launcher, review
the listed resources and expiry, then paste once and save in Workbench.
After the site confirms, click **Saved** on the local dialog. The value is
created on the Mac; no model receives it. The official issuer briefly uses
a 0600 file under the 0700 macOS user runtime directory; the wrapper removes
that temporary directory on completion/cancellation. Its pasteboard item uses
Apple's [currentHostOnly](https://developer.apple.com/documentation/appkit/nspasteboard/contentsoptions/currenthostonly)
setting (not Universal Clipboard), clears after up to 90 seconds or dialog
completion if unchanged, and can be read by trusted local clipboard clients.
An abnormal termination may require manual clearance of the clipboard and
private temporary handoff. This is not an OS password-manager integration.

**Delivery to the operator.** The sole installable output is
`csw-owner-credential.json` inside the protected settings directory. It is the
issuer's complete scoped verifier (digest, validity, key ID, topology and
audience), not the bearer and not merely a bare digest. Only the authorized
operator should transfer that record using existing authenticated management
access, stage it 0600 under an owner-only 0700 state directory on each
approved host, then activate/verify as in the linked procedure. Neither the
record nor its digest belongs in chat or public source. The helper performs
no SSH, enrollment HTTP, deployment, or browser automation. An existing
record, even a `.pending` record left after interruption, blocks a second
issuance. Reconcile pending delivery through the original operator before
retrying. UI acknowledgment, operator installation, and a real Workbench
task are three distinct receipts.
