# MacCI Preview continuous delivery

Owner directive 2026-12-01: Preview is a continuously updated acceptance environment. A ready same-repository PR authored by the repository Owner advances automatically after the trusted MacCI receipt matches its exact head, current base and merge SHA. No separate approval or acceptance freeze is required. An explicit exact-head owner revocation still stops integration. Historical Draft PRs remain held until development is complete; do not automatically release obsolete work.

The installed runner invokes the installed coordinator immediately after a successful test. The coordinator verifies both parents, rechecks the candidate and receipt, and pushes the exact tested merge commit without force. The coordinator then appends to the existing macOS Preview updater WatchPaths signal; the updater retains its normal deployment checks, rollback and scheduled fallback. A successful signal is not deployment evidence. Confirm update_ok and public running SHA. If the signal is unavailable, the existing scheduled updater remains available. New bases require fresh exact tests. Main publication still requires user acceptance of the actual running candidate.

Use the fixed trusted runtime installer described in [UPGRADE.md](UPGRADE.md) to activate the reviewed runtime; repository merge alone does not update installed host services. Retain existing credentials, journal reconciliation and branch protections. Dry-run never pushes or signals. The existing LaunchAgent is a fallback; do not interrupt running work. Never execute candidate modules with host credentials or use force push.

For a dedicated macOS `_basepreview` Web identity, pre-provision the regular
`merge-request` marker in the administrator-pinned Preview evidence directory.
Give the MacCI reader only the directory traversal and file access it needs.
Add that fixed path to `WatchPaths` on the existing Preview coordinator job.
A Web request only writes a wake to that marker. The existing coordinator
still rechecks the exact candidate, owner authorization and formal MacCI
receipt. Keep the job's existing runtime, lock and sole ownership of pushing
Preview. A submitted wake is separate from observed coordinator execution.

With a managed Foundation route, project branches under `agent/` still require
an exact registration and durable scoped receipt. Ordinary branches from the
repository owner retain their existing manual and automatic formal test path.
Both lanes share the existing Preview lock and wake the same coordinator
after success. Application repositories and isolated MacCI keep their existing
managed-only behavior.

Once the administrator-pinned Preview target is present, the Foundation worker
retains the isolated container's tested frontend under the MacCI-owned results
directory. The manifest binds Head, Base, Merge and Tree and hashes every
file. The dedicated Web updater verifies and stages it before the worktree
switch. A missing or changed artifact blocks an update. A changed native
dependency lock requires its own approved environment; the dedicated Web
account does not build or run candidate tests with its Controller credentials.
