# MacCI host maintenance

The foundation application and trusted host services have separate lifecycles. A preview deployment does not replace files in ~/.local/share/macmini-pr-tests. Use only a pinned reviewed commit and explicitly verified test receipt. This revision keeps existing launchd labels, token, Docker isolation and SSH. V0.5.0 updates runner.py, merge_preview.py and the independently reviewed preview_journal.py dependency. The installed main publisher is compatible with the updated coordinator helpers; do not replace or restart the publisher for this fix.

Run candidate regression tests only in the isolated MacCI environment, never on the credential-bearing host.
## Trusted runtime installer

`upgrade-runtime.py` in a candidate checkout is source data only. Never execute that copy on the host. `--check` and `--apply` must be invoked through the root-owned fixed installer at `/usr/local/libexec/macmini-pr-tests/runtime-installer.py`; it verifies its own SHA-256 against the separate root-owned read-only pin at `/usr/local/etc/macmini-pr-tests/runtime-installer.sha256` before parsing arguments or reading the candidate checkout. The fixed installer reads candidate blobs from the clean independent checkout provided by `--source` by exact commit SHA, disables Git replace objects and system/global configuration, compiles modules without executing them, and only applies the three modules after independent digests are provided.

Initial provisioning or changing the installer itself is a deliberate administrator operation after independent review of the exact installer bytes. For a reviewed commit, install the file and its separately recorded digest with root ownership and no write bits:

```sh
sudo install -d -o root -g wheel -m 0755 /usr/local/libexec/macmini-pr-tests /usr/local/etc/macmini-pr-tests
sudo install -o root -g wheel -m 0555 deploy/macci/upgrade-runtime.py /usr/local/libexec/macmini-pr-tests/runtime-installer.py
shasum -a 256 /usr/local/libexec/macmini-pr-tests/runtime-installer.py | awk '{print $1}' > /tmp/runtime-installer.sha256
sudo install -o root -g wheel -m 0444 /tmp/runtime-installer.sha256 /usr/local/etc/macmini-pr-tests/runtime-installer.sha256
rm -f /tmp/runtime-installer.sha256
```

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
The web handler recognizes the installed Runner's `LOCK_HANDOFF_PROTOCOL = 1`
declaration only in a locally trusted, owner-controlled runner file.

- **Old host Runner:** the handler uses the original CLI arguments and explicitly
  reports `lock_handoff=false`; the old lock-check/spawn race remains possible.
  Never treat an HTTP 202 response as a successful test result.
- **Upgraded host Runner:** the handler passes a locked `worker.lock` file
  descriptor to the worker using `--lock-fd`. The worker checks the inode,
  device, owner and file mode before adopting it. The host's periodic invocation
  still acquires its own worker lock normally.
- **Upgrade order:** Prefer the published, MacCI-tested SHA for routine maintenance. For a Runner bootstrap repair that blocks MacCI itself, obtain explicit owner authorization and independent review of the exact installer and all three runtime module digests. Apply from the clean independent checkout pinned to that reviewed SHA, then run formal MacCI before Preview promotion. The runtime bootstrap grants no deployment or release authorization. Do not run any candidate checkout installer or candidate tests on the host. Human functional acceptance may follow publication; host authorization remains separate.
- **Host acceptance:** confirm the installed
  `~/.local/share/macmini-pr-tests/runner.py` advertises protocol 1; trigger
  a manual test only against a newly eligible exact SHA/base/merge, confirm
  `lock_handoff=true`, and inspect its actual MacCI success/failure status.
  A launch response by itself is not proof that tests ran.

Never erase the current worker lock file to work around contention, reuse a
stale commit status, or release another candidate while preview is frozen.


V0.5.0 requires independent review and re-pinning of the fixed installer before using the three-module upgrade path. The journal dependency is installed first; rollback removes it if it did not previously exist. This does not initialize an active managed queue or activate MACCI_MANAGED_QUEUE. Existing launchd configuration and credentials remain unchanged. Do not execute the candidate installer directly or self-approve the new pin.

## First dispatcher migration window

Keep the reviewed installer and all three module pins tied to the exact approved candidate. The window applies to the MacCI worker, Preview merge coordinator and other local scripts importing its modules, including the Main publisher. The receipt-delivery job shares the installer lock set. Suspend scheduled invocations and drain running consumers only after separate operator approval. The Main web service, production database and Cloudflare configuration are outside this window.

Before applying, record installed module digests and LaunchAgent state, and save verified private copies of the fixed installer, its pin, and the current runtime scripts. Confirm the new bootstrap preserves the legacy module bytes as a complete generation. Verify the staging and rollback plan against the approved candidate before replacing the root pin.

During the window, run the fixed installer check and apply, verify the resulting active and predecessor generations, and check that the unchanged entry paths load the expected modules. If activation cannot be verified, keep consumers quiesced and use the exact-generation rollback. If bootstrap itself is unusable, restore the verified legacy scripts and fixed installer pair before restoring scheduling. Resume only the jobs that were previously enabled, then obtain a fresh MacCI receipt bound to the candidate's head, base and merge. Never resume a stalled merge or publication as part of an installation test.
