# Preview recovery boundary prototype

Review on an independent branch. V0.6.0's active coordinator still blocks
automatic failed-deployment replacement. No application, daemon, scheduler
or install manifest invokes this prototype.

- `preview_recovery_boundary.py` opens the pre-provisioned protected fence
  without creating it. A future privileged broker must hold this same inode
  across launch changes, observation and remote outcome classification.
  Service UIDs cannot be granted write access to the lock or its parents.
- The complete startup file set must match an independently pinned manifest.
  Every component is opened without following symlinks. Image directories and
  files cannot be writable. The checks are for Linux; macOS requires a
  separately demonstrated ACL contract. The protected launcher still needs
  to bind the actual executable process to the verified image, including the
  Python environment and frontend assets.
- The prototype binds an exact PR and its head, base and candidate, requires
  an explicit authorization callback, and retains the persistent pending
  row from before the send. Unknown transport outcomes cannot dispatch again.
  A later reconciliation accepts only the actual exact candidate; an old
  or unrelated tip keeps the attempt pending. Reconciliation ends the tick.
- `../macci/preview-recovery-hooks/pre-push` requires a single ordinary
  fast-forward destination, exact advertised old and candidate OIDs and an
  exact remote URL. The GitHub adapter still needs an independently pinned
  hook directory, fixed transport, explicit time bounds and staging
  verification. Never use the candidate checkout's hooks for a service.
  Keep unknown remote results pending until the outcome is proven.

The caller must source the complete manifest and recovery authorization from
protected reviewed state, keep all legitimate writers behind the broker,
and supply the guarded Git sender. Neither the callback interfaces nor this
module expose a host-management endpoint. Do not wire up a live daemon or
enable automatic replacement until the complete privilege, activation and
remote boundaries are reviewed and exercised on both platforms.
