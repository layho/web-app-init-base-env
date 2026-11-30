# Preview recovery boundary

Development and review on an independent branch. The active V0.6.0 runtime
continues to block automatic failed-deployment replacement.

- In this branch, the merge coordinator requires a durable journal before
  ordinary fast-forward pushes. It generates a fixed hook in its private bare
  repository, rejects mismatched receiver-advertised old OIDs, and relies on
  Git's normal remote comparison for updates that race the advertisement.
  Transport ambiguity leaves the attempt pending. Later ticks stop until the
  exact remote candidate is observed. The trusted pre-push hook can prove a
  particular attempt was refused locally through a private nonce-bound file
  beside the journal. It can be reconciled even when the coordinator exits
  before recording the refusal. Missing or incomplete proof after a crash
  still requires remote reconciliation. Remote stderr is never used as proof.
  A reconciliation tick does no new work.
  The operations page exposes the exact attempt and the task-board escalation.
- The exact deployment entry joins the protected Linux fence when the fixed
  `/etc/basepreview/recovery` directory has been installed. Its root-owned
  `transaction.lock` is mode 0640 with a dedicated `basepreview-fence` group
  for read-only lock descriptors. The lock cannot be created or repaired by
  the caller. A provisioning error blocks the transaction before its existing
  deployment ledger is touched. The exact updater inherits the file descriptor
  so the lock remains held if its supervising Python process exits while the
  updater runs. Existing sites without the directory keep
  their existing local deployment fence.
- The isolated broker verifies the complete startup image against an
  independently pinned manifest. It opens every component without following
  symlinks and rejects writable files or directories. It binds the exact PR,
  head, base and candidate before recording the attempt. A protected launcher
  must still bind the actual service process to the verified image, including
  its Python environment and frontend assets. macOS requires demonstrated
  ACL protection.

The automatic repair path remains disabled until a reviewed transport connects
the broker to the coordinator, all service writers and the observer use the
same protected fence, and the trusted launcher uses the immutable image.
A local broker test or an ordinary successful Preview push does not establish
any of those host properties.

## Linux integrated candidate

The opt-in recovery lane requires the existing exact Owner reviews, formal
test and deployment receipts, a frozen Preview, an independent current
rollback observation and a short-lived root broker grant. The Unix socket
exchanges the exact host/operation/PR/head/base/merge/restored tuple with
kernel UID checks. The coordinator receives the same locked file description
and passes it to Git. The periodic observer and exact updater participate
when the protected Linux directory is provisioned. Definitive local refusal
and an exact Git rejection both close the exact pending attempt. Missing
confirmation continues to block coordinator dispatch.

The activation verifier checks a protected launch record and complete
immutable image, then matches kernel UID, cwd, executable inode, start ticks
and fixed service invocation. Deployment still needs a reviewed launcher
that writes the protected record and actually starts the application from
the protected slot with reviewed imports and assets.

The installed coordinator CLI has no automatic-recovery switch. The
recovery lane is exposed only to the isolated integration harness while
the launch, transport and operator prerequisites are reviewed.

A Linux maintenance can provision one root-owned recovery directory and
one protected transaction inode. Its `coordinator-state` child belongs to
the exact root-configured MacCI UID, with no group/other write access.
That UID persists and syncs a marker before Git may send. The observer
and approved updater fail closed if the marker is present. The coordinator
checks both legacy journal modes, blocks conflicting attempts and managed
orphan rows, and clears a marker only on the exact recorded terminal
outcome. After any failed sync, treat the attempt as unresolved. The
same coordinator lock is inherited by Git even for ordinary pushes.
The short broker grant is start permission, never revocation of a file
descriptor already transferred.

The selected-application launch adapter must provision an actual immutable
release and bind the fixed preview service to the protected launcher from
this candidate. Review the OS interpreter/runtime integrity, the actual
application packages and startup config, and remove the legacy direct
service restart grants before attempting activation. macOS has the connected
stream peer credential primitive but still needs reviewed socket framing,
ACL checks and launch integration. See [the maintenance window](PREVIEW-MAINTENANCE.md).
