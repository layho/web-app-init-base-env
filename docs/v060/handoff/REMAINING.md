# Outstanding V0.6.0 acceptance

- Runner independent review for 66588d506642d9ad346c44a5bc5c0ef4871b596c, real migration, and authoritative MacCI receipt for the exact PR candidate. The current PR status is a failure in test_v060_w02_cryptography_lock.py from the old installed Runner. GitHub CI and isolated tests do not supply that receipt.
- Isolated macOS Preview executor, Preview-only service and database migration, and negative permissions evidence for actual Main services, checkout and database.
- W07 candidate review, push and fresh exact MacCI receipt before Preview bootstrap; normal switch, approved fault rollback, interrupted transaction reconciliation and repeat-operation evidence.
- ARM64 Linux systemd hardware virtualization, independent account, database, unit and approved candidate fixtures. Runtime deployment, health, fault rollback and recovery evidence.
- W11 IDs F11, U09, S10, D10, A12, I12 and R10, previously BLOCKED, must remain pending until each named evidence chain is checked. A11 also needs explicit evidence review. Issue #199 deployment freeze, trustworthy status, diagnostics and actual host acceptance need per-item evidence before closure.
- Public Preview running SHA and final human Preview approval. Main publication remains outside this authorization.

## Resume status (2026-11-30)

- W07 local checkpoint follow-up `70d12cff08dbc0228abdb8ec6d25d875c456ae27` fixes host replay by binding the root approval to a root-owned local `/etc/basepreview/host-id`; focused Linux-VM regression: 10 passed in an isolated `/tmp` source copy. This SHA has not been integrated into PR #227 and has no formal MacCI receipt.
- Linux VZ/systemd guest is healthy at `0bfd87d`; root identity file `v060-preview` is installed. Real candidate switching remains blocked because the official `preview` ref is still `db19bff`, while the guest runs unpromoted `0bfd87d`; the adapter rejects this non-fast-forward/mismatched candidate. No refs were rewritten and no fault or rollback result is claimed.
- macOS operator commands are consolidated in MACOS-ADMIN-OPERATIONS.md. `_basepreview` exists, but services still use UID 501 and staged manifests remain uninstalled. A fresh read-only deploy key and owner-run admin staging are pending.
- The configured local Main checkout does not exist and no non-Preview base-app LaunchDaemon is present; an observed database process belongs to a different application. Identify the real Main boundary or confirm it is remote before claiming the `_basepreview` isolation proof or migrating services.


## Delivery sprint checkpoints

| Area | Verified this sprint | Outstanding acceptance |
| --- | --- | --- |
| Test/merge/freeze (#199) | Reviewed exact receipt checks, Draft restrictions and published-equivalent freeze conditions. | Owner/branch protection evidence and trusted MacCI receipt for the final merge SHA. |
| Runner compatibility | Reviewed 66588d5 against the PR baseline. The legacy CLI is rejected before test status writes. The Ready schedule is independent of acceptance freeze. | Independent approval, four-consumer drain, pin verification, first activation, rollback, and real handoff. |
| Cross-UID testing | Exact Draft matching, durable bounded retry and terminal receipt reconciliation. | Real ACL inheritance, credential isolation, and restarted worker through Preview Web. |
| Observer | Fixed service launch witness, held/checkout/health checks, protected publication and system UI diagnostics. | Independent review of privileged entry and trust boundary, installation, witnessed switch and rollback. Pre-launch failures lack an independent launch witness and stay frozen. |
| Linux | aarch64, active Web and DB, listener PID matching MainPID, protected host ID and UID-owned private PostgreSQL socket. | Install the reviewed observer in the existing guest and run the authorized candidate switch, fault, restart, rollback, and recovery. |
| macOS | Preview UID 487 exists. Current Preview Web and DB still run as layho at db19bff. | Validate non-Preview boundaries, stage the isolated deploy key, verify ACLs, rehearse and take a Preview-only dump, then execute the authorized cutover. |
| Core, events, scheduling, credentials and HostOps | W11 checklist records provenance. | F11, U09, S10, D10, A12, I12, R10 and A11 remain open as listed in the capability matrix. |

Grouped host approvals: independently fixed Runner pin and first migration,
observer helper and OS launch definitions, deploy key registration and macOS
Preview account/ACL migration, Preview-only backup and cutover, and exact
candidate fault injection. Routine test retry, diagnostics and acceptance use
system controls. Main publication remains a separate gate.

## Runner approval and outstanding host gate

Independent review #issuecomment-7276238857 approves only the source of Runner 66588d506642d9ad346c44a5bc5c0ef4871b596c for first migration. The existing root installer and pin both match a6b35d58d8ce914147a581499e23165f03541ca60674abb3703c598386ce8d8c. Local administrator authentication, draining the four consumers and old Preview Web, protected backup, activation and the exact new receipt are pending. Two coordinators have RunAtLoad; verify their pending work before restoring them.

The observer ref reader now traverses checkout metadata via directory descriptors, rejects symlink components and rechecks ref and directory identities. This reduces the path substitution window. A writable checkout remains distinct from an immutable activation image, and an observation does not fence the entire remote push. Those two boundaries still require independent disposition before the root observer is installed or automatic replacement is enabled.


## Independent follow-up after Runner activation

The approved Runner was activated and the old PR #227 HEAD e514053 obtained
a fresh exact MacCI success on the existing Preview base. The unchanged older
receipt does not apply to any new HEAD. The observer remains diagnostics-only
for automated failed-deployment replacement. The coordinator blocks that
path, and Preview reports the hold with a feedback route for controlled
recovery. Protected startup material and a fence extending through the
remote ref update still require separate evidence before automation can be
enabled. The root observer remains subject to independent approval.
