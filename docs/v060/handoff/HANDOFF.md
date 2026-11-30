# V0.6.0 W07 handoff checkpoint

Checkpoint branch: codex/v060-w07-handoff
Checkpoint code HEAD: 0bfd87d01be6bf43d7cb1489482512db99a34544
Runner review anchor: e514053e37a3555a73e72139ccfec6333323aa16
PR #227 remains open at e514053. Keep its review evidence bound to that SHA.

## Local commits and evidence

Six local commits follow the review anchor: 2a5bbba, 599d533, ffa04d1, 468cff6, de529a1 and 0bfd87d. The checkpoint preserves all six.

The last full offline suite ran at de529a1: 1061 Python passed, 3 skipped, 120 subtests, 37 frontend passed, TypeScript and Vite passed. This is not a receipt for 0bfd87d. The changed manage.sh at 0bfd87d passed focused isolated-surface and deployment tests on the ARM64 Linux guest, 18 passed.

## Linux VM

Instance: v060-preview. Lima 2.3.0, VZ, Ubuntu 24.04 ARM64, 2 CPUs, 2 GiB, 20 GiB, plain mode, no host mounts or production credentials. Guest checkout reached 0bfd87d. PostgreSQL and Preview Web were initialized. Observed healthy running SHA was 0bfd87d01be6bf43d7cb1489482512db99a34544. A real systemd restart as guest UID 1000 changed the Web PID and returned healthy. A polkit rule permits only basepreview-web.service restart.

The latest sandboxed limactl list reported Broken because it could not read the host boot session ID. Recheck through an approved host context using LIMA_HOME=/private/tmp/v060-lima-instances. Inspect before relying on current state. Do not delete or recreate the instance.

## macOS Preview account migration

Account _basepreview UID 487 exists and is non-admin. Existing Preview LaunchDaemons still run as layho UID 501. No cutover occurred. Four staged manifests passed plutil. A baseline bundle pins the Preview branch at db19bff. MACOS-MIGRATION.md covers backup, staging and rollback. The user runs administrator commands locally. Do not change current jobs before access checks and the user-run maintenance stage are complete.

## Runner

Independent review candidate remains e514053e37a3555a73e72139ccfec6333323aa16. Installer digest: 242097ea3f697ca5609fd2988a64a635640df1f368b391e9b683ac6ea42d889a. Module pins and process evidence are in RUNNER-REVIEW.md. No independent approval is recorded. Installed Runner remains old. Do not install until independent review approves this exact SHA and the maintenance gate is met.

## Next execution order

1. Recheck independent review on e514053 and retain its exact evidence.
2. If approved, run the local-terminal migration in RUNNER-UPGRADE-ROLLBACK.md, retaining backups and restoring only originally registered schedules.
3. Obtain formal MacCI for e514053 exact head/base/merge.
4. Review this checkpoint diff. Push W07 commits to the original feature branch only after preserving the review anchor. Do not silently change PR #227 or mix evidence.
5. Obtain formal MacCI for the W07 candidate.
6. Deploy the exact bootstrap candidate through the existing Preview updater.
7. Finish macOS account migration and verify denied access to actual Main service, deployment path and production database.
8. Create a root-owned approval for one exact candidate. Complete Preview switch, approved fault rollback, recovery and idempotency evidence.
9. Recheck Linux VM state and continue Linux host testing only if its VZ instance is healthy.
10. Update Issues #199 and #226 and request V0.6.0 Preview human acceptance. Main release requires separate authorization.

## Sensitive material

Do not commit VM images, SSH keys, tokens, passwords, database dumps, credential-bearing env files or raw private runtime logs. Bundles are excluded. Review every staged file before pushing.

## Resume update (2026-11-30)

Checkpoint branch now includes follow-up `70d12cff08dbc0228abdb8ec6d25d875c456ae27`. PR #227 remains unchanged at Runner review anchor `e514053e37a3555a73e72139ccfec6333323aa16`.

W07 review found that approval `host_id` was copied directly from the root approval without checking local host identity. `preview_execute` now requires `/etc/basepreview/host-id`, validates root ownership, protected parent directories, no write bits and a single link, and requires an exact match during normal execution, recovery revalidation and fault verification. Focused `tests/test_v060_w07_preview_transaction.py` ran in an isolated `/tmp` source copy inside the existing Linux VM: 10 passed. The changed helper also read the actual guest identity file as `v060-preview`. No full regression was rerun. This changes W07 only; it does not alter the Runner candidate.

The Linux VM now has root:root `/etc/basepreview/host-id` = `v060-preview`, mode 0444, one link; no deployment approval was installed. The guest remains healthy on `0bfd87d`. GitHub `preview` remains `db19bff`; because the updater only fetches that fixed ref and requires exact fast-forward from the running base, no real candidate switch or fault rollback was attempted. See LINUX-EVIDENCE.md for the precise limitation.

`MACOS-ADMIN-OPERATIONS.md` is the reviewed operator packet. It records current `_basepreview` and LaunchDaemon state, read-only preflight, private backup, account checkout staging, Preview-only database snapshot/restore, exact service cutover checks and rollback. Staged plists remain uninstalled. A new read-only deploy key and local owner execution of administrator steps are still pending.

Second-pass boundary check found the configured default Main checkout absent and no local non-Preview base-app LaunchDaemon. The observed PostgreSQL process is for `layho--macmini-office-app-panel`, a different application; it is not used as evidence for this project's Main database. The MACOS-ADMIN-OPERATIONS.md migration gate now requires the actual Main checkout/service/socket to be identified (or Main confirmed remote) before any permission proof or cutover.
