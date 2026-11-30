# MacCI host maintenance

The foundation application and trusted host services have separate lifecycles. A preview deployment does not replace files in `~/.local/share/macmini-pr-tests`. Use only a pinned reviewed commit and explicitly verified test receipt. V0.6.0 stages `runner.py`, `merge_preview.py`, and `preview_journal.py` as a validated content-addressed generation, then activates that generation with an atomic pointer update. Existing launchd labels, credentials, Docker isolation, and SSH remain separate from Preview application deployment. The installed Main publisher is a consumer that must be quiesced during the first dispatcher migration; do not replace or restart it as part of runtime activation.

Run candidate regression tests only in the isolated MacCI environment, never on the credential-bearing host.
## Trusted runtime installer

`upgrade-runtime.py` in a candidate checkout is source data only. Never execute that copy on the host. `--check` and `--apply` must be invoked through the root-owned fixed installer at `/usr/local/libexec/macmini-pr-tests/runtime-installer.py`; it verifies its own SHA-256 against the separate root-owned read-only pin at `/usr/local/etc/macmini-pr-tests/runtime-installer.sha256` before parsing arguments or reading the candidate checkout. The fixed installer reads candidate blobs from the clean independent checkout provided by `--source` by exact commit SHA, disables Git replace objects and system/global configuration, compiles modules without executing them, and only applies the three modules after independent digests are provided.

Initial provisioning or changing the installer itself is a deliberate administrator operation after independent review of the exact installer bytes. The expected SHA-256 must be copied from the independent review record for the exact candidate; never calculate the expected value from the candidate or installed file. Stage a root-owned copy, compare it with the independently supplied literal digest, then install it and write that same reviewed literal as the pin. A mismatch must stop before replacing the installed pair:

```sh
set -eu
umask 077
# Replace this literal only with the digest independently reviewed for these exact bytes.
REVIEWED_SHA256='<64-lowercase-hex-from-independent-review>'
CANDIDATE='/absolute/path/to/clean-checkout/deploy/macci/upgrade-runtime.py'
STAGE="$(sudo /usr/bin/mktemp -d /private/tmp/macci-installer.XXXXXX)"
case "$REVIEWED_SHA256" in
  *[!0-9a-f]*|'') echo 'Invalid independent digest' >&2; exit 1 ;;
esac
test "${#REVIEWED_SHA256}" -eq 64 || exit 1
sudo install -d -o root -g wheel -m 0755 /usr/local/libexec/macmini-pr-tests /usr/local/etc/macmini-pr-tests
sudo chown root:wheel "$STAGE"
sudo chmod 0700 "$STAGE"
sudo install -o root -g wheel -m 0600 "$CANDIDATE" "$STAGE/runtime-installer.py"
ACTUAL_SHA256="$(sudo /usr/bin/shasum -a 256 "$STAGE/runtime-installer.py" | /usr/bin/awk '{print $1}')"
test "$ACTUAL_SHA256" = "$REVIEWED_SHA256" || { echo 'Candidate digest mismatch; no install performed' >&2; exit 1; }

# For an upgrade, save the existing installer and pin together in a private backup.
BACKUP="/usr/local/etc/macmini-pr-tests/installer-backups/$(/bin/date -u +%Y%m%dT%H%M%SZ)"
sudo install -d -o root -g wheel -m 0700 "$BACKUP"
if sudo test -f /usr/local/libexec/macmini-pr-tests/runtime-installer.py \
   && sudo test -f /usr/local/etc/macmini-pr-tests/runtime-installer.sha256; then
  sudo install -o root -g wheel -m 0400 /usr/local/libexec/macmini-pr-tests/runtime-installer.py "$BACKUP/runtime-installer.py"
  sudo install -o root -g wheel -m 0400 /usr/local/etc/macmini-pr-tests/runtime-installer.sha256 "$BACKUP/runtime-installer.sha256"
elif sudo test -e /usr/local/libexec/macmini-pr-tests/runtime-installer.py \
     || sudo test -e /usr/local/etc/macmini-pr-tests/runtime-installer.sha256; then
  echo 'Incomplete existing installer/pin pair; stop and restore/inspect before provisioning' >&2
  exit 1
fi

sudo install -o root -g wheel -m 0555 "$STAGE/runtime-installer.py" /usr/local/libexec/macmini-pr-tests/runtime-installer.py
printf '%s\n' "$REVIEWED_SHA256" | sudo /usr/bin/tee /usr/local/etc/macmini-pr-tests/runtime-installer.sha256 >/dev/null
sudo chown root:wheel /usr/local/etc/macmini-pr-tests/runtime-installer.sha256
sudo chmod 0444 /usr/local/etc/macmini-pr-tests/runtime-installer.sha256
INSTALLED_SHA256="$(sudo /usr/bin/shasum -a 256 /usr/local/libexec/macmini-pr-tests/runtime-installer.py | /usr/bin/awk '{print $1}')"
PIN_SHA256="$(sudo /bin/cat /usr/local/etc/macmini-pr-tests/runtime-installer.sha256)"
test "$INSTALLED_SHA256" = "$REVIEWED_SHA256"
test "$PIN_SHA256" = "$REVIEWED_SHA256"
sudo rm "$STAGE/runtime-installer.py"
sudo rmdir "$STAGE"
```

The installer and pin are deliberately replaced as a pair, not atomically. Between writes, the old pin rejects the new installer, so it cannot run with a mismatched trust anchor. If either write or the post-install comparison fails, do not run `--check` or `--apply`; restore both files from that private backup and verify the restored installer digest equals the restored pin:

```sh
sudo install -o root -g wheel -m 0555 "$BACKUP/runtime-installer.py" /usr/local/libexec/macmini-pr-tests/runtime-installer.py
sudo install -o root -g wheel -m 0444 "$BACKUP/runtime-installer.sha256" /usr/local/etc/macmini-pr-tests/runtime-installer.sha256
INSTALLED_SHA256="$(sudo /usr/bin/shasum -a 256 /usr/local/libexec/macmini-pr-tests/runtime-installer.py | /usr/bin/awk '{print $1}')"
PIN_SHA256="$(sudo /bin/cat /usr/local/etc/macmini-pr-tests/runtime-installer.sha256)"
test "$INSTALLED_SHA256" = "$PIN_SHA256"
```

Preserve the backup until an independently reviewed follow-up confirms the installation. On first provisioning there is no prior pair; if interrupted, finish only from the same independently reviewed digest or remove the incomplete pair and repeat verified staging.

After provisioning, invoke only the fixed path, as the MacCI user (not with `sudo`):

```sh
/usr/bin/python3 -I /usr/local/libexec/macmini-pr-tests/runtime-installer.py --source <independent-checkout> --sha <reviewed-SHA> --check
/usr/bin/python3 -I /usr/local/libexec/macmini-pr-tests/runtime-installer.py --source <independent-checkout> --sha <reviewed-SHA> --runner-sha256 <independent-runner-digest> --merge-sha256 <independent-merge-digest> --journal-sha256 <independent-journal-digest> --apply
```

The installer takes the existing workload locks, stages and validates reviewed modules in a private content-addressed version directory, and activates the verified generation using one atomic pointer replacement. The original generation remains available. A process pins one generation on its first dispatcher import. LaunchAgent labels and script paths remain the same.

For the first migration only, arrange a maintenance window with all consumers of the old entry scripts quiesced, including the publisher, before installing the dispatcher entry scripts. A process that imported a legacy script before lock acquisition cannot pin a generation retroactively. Subsequent generation activation uses the existing locks. Confirm rollback readiness and validate the fixed installer and the independent pin before the window.

Roll back only with explicit authorization, using `/usr/bin/python3 -I /usr/local/libexec/macmini-pr-tests/runtime-installer.py --rollback <exact-active-generation>`. The fixed installer verifies the active and previous generation contents under the same workload locks before swapping the pointer. Check exact MacCI statuses after activation.

Use a regular standalone clone for the reviewed source. The installer rejects linked worktrees and local Git configuration outside the built-in allowlist, including includes, executable filters, fsmonitor and submodule configuration. Obtain a clean clone with ordinary origin and branch tracking settings if the development checkout requires custom configuration.

## Manual test lock handoff (PR #95)

The web application and trusted host Runner have **separate** deployment lifecycles.
The web handler recognizes `LOCK_HANDOFF_PROTOCOL = 1` in a direct legacy Runner,
or resolves the locally trusted installer's dispatcher and reads the active
content-addressed generation. The stable dispatcher intentionally declares no
protocol: after rollback the active generation may be legacy.

- **Old host Runner:** the handler uses the original CLI arguments and explicitly
  reports `lock_handoff=false`; the old lock-check/spawn race remains possible.
  Never treat an HTTP 202 response as a successful test result.
- **Upgraded host Runner:** the handler resolves the active generation and, only
  when its Runner advertises protocol 1, passes a locked `worker.lock` file
  descriptor using `--lock-fd`. The worker checks inode, device, owner and mode,
  then nonblocking-acquires/confirms the exclusive flock before doing work. The
  host's periodic invocation still acquires its own worker lock normally.
- **Upgrade order:** Prefer the published, MacCI-tested SHA for routine maintenance. For a Runner bootstrap repair that blocks MacCI itself, obtain explicit owner authorization and independent review of the exact installer and all three runtime module digests. Apply from the clean independent checkout pinned to that reviewed SHA, then run formal MacCI before Preview promotion. The runtime bootstrap grants no deployment or release authorization. Do not run any candidate checkout installer or candidate tests on the host. Human functional acceptance may follow publication; host authorization remains separate.
- **Host acceptance:** confirm the active generation recorded in
  `~/.local/share/macmini-pr-tests/runtime-active.json` resolves to a Runner
  advertising protocol 1 (the `runner.py` entry is a neutral dispatcher); trigger
  a manual test only against a newly eligible exact SHA/base/merge, confirm
  `lock_handoff=true`, then verify rollback to a legacy generation reports
  `lock_handoff=false`. Inspect its actual MacCI success/failure status.
  A launch response by itself is not proof that tests ran.

Never erase the current worker lock file to work around contention, reuse a
stale commit status, or release another candidate while preview is frozen.


Generation rollback switches the active pointer to the exact previous validated
generation under the workload locks. It does not delete the newer generation or
remove `preview_journal.py`; both generations remain available for audit and a
later explicitly authorized activation. Installer/pin recovery is a separate
paired-file restore from the protected backup described above. This does not
initialize an active managed queue or activate `MACCI_MANAGED_QUEUE`. Existing
launchd configuration and credentials remain unchanged. Do not execute the
candidate installer directly or self-approve a new pin.

### First migration from Preview Web db19bff

The deployed Web at `db19bff19307fa763fd50e94b4cedfda7181a141` only reads the entry
script. Against the neutral dispatcher it falls back to spawning
`--repo layho/web-app-init-base-env --pr N --force` without a lock descriptor.
The reviewed transition Runner rejects that exact legacy invocation before
reading credentials, delivering receipts, or touching the worker lock. The old
Web can still display HTTP 202 for the rejected child; the UI has no way to know
the child exit status. During the transition use the PR's existing ready/draft
control and task status in the system to schedule formal MacCI. The normal
LaunchAgent resolves and rechecks HEAD/base/merge. For the one-time maintenance
verification, a trusted targeted worker invocation also accepts
`--repo layho/web-app-init-base-env --pr N --force --candidate HEAD BASE MERGE`
and rejects any ref movement. This path is also independent of the Web process.

1. Record the active runtime, protected installer/pin backup, Preview Web SHA,
   registered job state, and all four MacCI schedules. During the reviewed
   window disable and drain those schedules (worker, Preview merge, Main publish
   coordinator, receipt delivery), stop only Preview Web to drain manual
   requests, and confirm no consumer or child is still using the old layout.
   Keep Main application services running.
2. Activate the approved generation while consumers are stopped. Resume the
   MacCI worker and receipt delivery and restore Preview Web. Keep Preview merge
   and Main publishing at their authorized maintenance state until transition
   checks pass. Capture a scheduled or exact-target MacCI receipt for the
   approved candidate. An old Web launch response does not count.
3. Promote the exact integrated candidate through the ordinary reviewed Preview
   chain. With the new Web on the same UID, verify a real manual request reports
   `lock_handoff=true` and produces the matching terminal status. Test the
   dedicated UID queue separately after migration. Restore remaining schedules
   to their recorded state under the release gates.
4. If rolling back, drain consumers again, switch to the verified predecessor
   and recheck its capability. A predecessor lacking the transition guard also
   restores its legacy CLI behavior. If that predecessor still uses a dispatcher
   with the old Web, keep the old Web stopped while reverting the transition or
   restoring the compatible reviewed Web/runtime pair. Do not infer support
   from the dispatcher or from HTTP 202.


## Recovery candidate with a fourth reviewed blob

The next recovery integration candidate adds `preview_recovery_ipc.py` to
the content-addressed MacCI generation. The updated fixed installer reads
four immutable, exact Git blobs and requires the independently reviewed
`--ipc-sha256` in addition to the existing three pins. The dispatcher
helper format stays the same. Review and pin the installer revision
separately before using it. Activation retains original three-module
generations and supports pointer rollback with the candidate installer.
Use the existing workload drain and lock sequence. The already approved
active generation must not be reinstalled for this change.

Before provisioning a host-wide dispatch marker, drain and reconcile
both `preview-integration.sqlite3` and `integration-queue.sqlite3`. A
missing or conflicting exact receipt stays blocked. Never remove a marker,
change a journal, switch queue mode or revert to a generation unaware of
the barrier while a remote attempt may still be outstanding. The root
observer and immutable launcher have their own reviewed installation
contract. This change does not permit automatically installing either.
