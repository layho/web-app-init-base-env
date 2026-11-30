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
