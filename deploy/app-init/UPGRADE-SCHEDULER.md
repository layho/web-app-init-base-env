# Independent foundation upgrade scheduler (macOS)

Only install from an exact accepted official main commit, after verifying MacCI tests. Existing MacCI, preview publishing, application updater, tokens and data are not replaced. Uses existing SSH credentials for Git and a dedicated GitHub REST API token for PR operations; no gh login, device code or sudo. Select only the downstream repositories needed, with Pull requests read/write (plus automatic Metadata read). The installer accepts the token through a hidden interactive prompt and stores it in a private owner-only file (0600); it never writes the token into a plist, Git repository or log. Existing token files are reused, not overwritten. The GUI launchd domain already used by MacCI can be addressed from SSH.

Run from the accepted foundation checkout:
```sh
bash deploy/app-init/install-upgrade-scheduler.sh --sha "$(git rev-parse HEAD)" --check-repo OWNER/APP
bash deploy/app-init/install-upgrade-scheduler.sh --sha "$(git rev-parse HEAD)" --check-repo OWNER/APP --apply
```
Use the same Python 3.10+ interpreter selected by the installer when registering applications (or the interpreter recorded in its LaunchAgent ProgramArguments). Do not default back to macOS system python3.

Register explicitly:
```sh
S="$HOME/.local/share/macmini-foundation-upgrades/runtime/upgrade_scheduler.py"
PY="$(/usr/libexec/PlistBuddy -c 'Print :ProgramArguments:0' "$HOME/Library/LaunchAgents/com.layho.foundation-upgrades.plist")"
"$PY" "$S" register --repo layho/macmini-office-app-panel --mode create
"$PY" "$S" register --repo layho/xiongzhan-ti-hunter --mode observe
"$PY" "$S" register --repo layho/xiongzhan-clawer --mode observe
"$PY" "$S" list
"$PY" "$S" tick
```
Panel create mode requires merged, valid provenance and a valid dedicated GitHub PR-write token. Legacy apps without a valid reproducible old source remain observe until their own migration is reviewed and merged. Never invent a base SHA. Registered apps created later by app-init are enrolled automatically only if the scheduler is already installed. Existing manual registrations are not overwritten when rerunning initialization. One job, five-minute interval, no concurrent runs, one open upgrade PR per app. All PRs are draft; testing, review and application deployment remain separate. Failed network calls retry. Conflicts are held until actual app or official main SHA changes (or explicit tick --force). State lives in private ~/.local/share/macmini-foundation-upgrades; logs contain only sanitized outcomes and SHA/PR references. No force push, application main write, live database access, or runtime code hot reload. Check launchctl print gui/$(id -u)/com.layho.foundation-upgrades and scheduler.log for evidence.

## Re-enrollment from app-init

After successful installation or re-verification, `app-init` registers the app in an already installed scheduler using `--mode create --if-absent`. Existing manual registrations (including `observe`) are never overwritten. When the scheduler is missing or registration fails, deployment remains independent and prints a warning. An installed scheduler and active launchd job must be verified separately. Creating a draft PR does not bypass testing, review or release gates.

## Generation-bound app lifecycle interface

New app-init integrations use the separate `lifecycle` command group; they do
not use the legacy repository-only `register` command. The scheduler owns the
generation high-water mark and lifecycle journal in its private runtime
directory. Its registration is for the app's **main** environment because
upgrade pull requests are opened against that repository. The scheduler does
not merge them. The application delivery queue fast-forwards Preview, then
Main, after the exact candidate passes. Agent Service task
admission and execution are fenced independently by that service.

The caller persists a UUID `registration-request-id` before registering and
reuses it after an interrupted or lost response. The scheduler returns the
same service-issued `registration_generation` for a replay. The full identity
is required for all operations:

```sh
S="$HOME/.local/share/macmini-foundation-upgrades/runtime/upgrade_scheduler.py"
PY="$(/usr/libexec/PlistBuddy -c 'Print :ProgramArguments:0' "$HOME/Library/LaunchAgents/com.layho.foundation-upgrades.plist")"
IDENTITY=(--app-id APP_ID --provider gitea --forge-instance http://127.0.0.1:3000/api/v1 --repo OWNER/APP --environment main)
"$PY" "$S" lifecycle register "${IDENTITY[@]}" --registration-request-id REQUEST_UUID --mode create
"$PY" "$S" lifecycle status "${IDENTITY[@]}" --registration-generation GENERATION
"$PY" "$S" lifecycle quiesce "${IDENTITY[@]}" --registration-generation GENERATION --operation-id QUIESCE_UUID
"$PY" "$S" lifecycle drain "${IDENTITY[@]}" --registration-generation GENERATION --operation-id DRAIN_UUID
"$PY" "$S" lifecycle unregister "${IDENTITY[@]}" --registration-generation GENERATION --operation-id UNREGISTER_UUID
"$PY" "$S" lifecycle restore "${IDENTITY[@]}" --registration-generation GENERATION --operation-id RESTORE_UUID
```

`app-id` is lowercase SHA-256 of
`app-init-lifecycle-v1\n<provider>\n<canonical API base>\n<lowercase owner/repository>`.
Canonicalization lowercases scheme and IDNA hostname, removes default HTTP/HTTPS
ports, collapses repeated path separators and removes trailing slash; it
preserves path case and non-default port and rejects userinfo, query, fragment,
percent-encoded path and `..` path segments. Environment is bound in the
identity but excluded from the app-id digest.

The JSON result includes exact identity, registration generation, request and
operation IDs, state, scheduler action/candidate counts and dynamic grant
state. `quiesce` persists the fence before checking activity. A busy action
returns `draining` and `busy` while keeping the fence; polling `drain` reports
`drained` only after the per-app mutation lock is free. `unregister` requires
drained state, revokes only that identity+generation's dynamic auto-merge
grant, and retains a tombstone. Retrying the same operation is idempotent;
restoring is allowed only before terminal removal and only for the same
generation. A new registration after removal receives a strictly higher
service-issued generation. Historical static allowlist entries are protected.
Each lifecycle action has its own caller-persisted UUID. Retry an action with
that same UUID; never reuse one action's UUID for another action. Completed
operation IDs are journaled for replay. Restore records the teardown IDs as
cancelled, preventing an old quiesce retry from fencing the restored app; the
next teardown uses the new per-action UUIDs already persisted by app-init.

All lifecycle commands emit one JSON result. Exit code `0` includes `code=ok`,
`busy`, or `already_applied`; a `busy` quiesce/drain result is a durable
`draining` state and must be polled with the same operation ID. A transient
`registry_busy` error exits `3` and can be retried with the same registration
request ID. Exit `2` means invalid identity or payload, `3` also means a
conflict/stale generation/operation mismatch or cross-action UUID reuse, `4` means
the required quiesce or drain state has not been reached, and `5` means the
private journal or authorization write failed. Error results use `null` for
activity counts that could not be safely observed. A null pending-candidate
count means the persisted status file was unsafe or unreadable; it must not be
interpreted as zero.

These commands do not report or drain Agent tasks. App-init must also complete
the independently owned Agent Service quiesce/drain contract before stopping
services or deleting application resources. Never edit scheduler registry or
auto-merge authorization files directly.


## Panel trusted automatic upgrade (opt-in pilot)

For the explicitly authorized `layho/macmini-office-app-panel`, a registered `create` scheduler also examines its pending `base-upgrade/<official-main-SHA>` PR. It does not auto-merge any other repository, and it does not fast-forward Main by a side path. To promote, the scheduler must verify all of the following at execution time: OWNER-created PR in the app repository, exact current main base and official foundation SHA, matching and safe three-way planned file set (no conflict or manual review), latest trusted `macmini/isolated-tests-v1` success for that exact head/base/merge, and unchanged PR and refs after rechecking. The shared delivery decision then fast-forwards that repository's only published branch to the tested merge. A Gitea application with a delivery coordinator is only queued here; that coordinator fast-forwards Preview and Main. A missing token scope, failed MacCI, stale ref, unexpected file, blocked plan, or API error leaves the draft for manual review. No GitHub Actions or direct application data access is used.

The Panel web deployment remains owned by its existing Mac mini five-minute updater, independent from the upgrade scheduler. GitHub merge alone is **not** proof of a successful rollout; verify application main, running SHA, and website before claiming completion.

### Existing host scheduler must be upgraded separately

After the scheduler changes have passed MacCI, preview acceptance and **official main** publication, use a clean exact-main checkout and the existing dedicated admin account, without sudo:

```bash
SHA="$(git rev-parse HEAD)"
./deploy/app-init/install-upgrade-scheduler.sh --sha "$SHA" --check-repo layho/macmini-office-app-panel
./deploy/app-init/install-upgrade-scheduler.sh --sha "$SHA" --check-repo layho/macmini-office-app-panel --apply --upgrade
```

The upgrade checks SSH and REST access and runs the regression tests, preserves LaunchAgent, token and registry, takes an owner-only backup, and replaces runtime modules while holding the scheduler tick lock. If runtime or launchd configuration is unsafe or altered, the upgrade stops instead of overwriting it. Verify the active on-disk scheduler modules and next read-only status before treating it as active. GitHub merges do not deploy this standalone host runtime automatically.


## Automatic Panel upgrade queue recovery

The approved Panel scheduler handles **one pending foundation-upgrade PR at a time**. A previously generated upgrade need not match the newest official foundation main: the scheduler verifies that the PR's pinned target is either that official SHA or a verified immutable ancestor (GitHub compare merge-base). It then requires the PR's original generator parent, unchanged safe file scope, OWNER author, exact latest MacCI success for the current Panel main and PR head, and fresh unmodified GitHub refs before changing Draft state or merging. On success, the next 5-minute tick plans a new PR for the latest official foundation.

If MacCI fails/is missing, app main moves, the PR has been manually amended, the target diverged, multiple pending PRs exist, or GitHub is unavailable, the scheduler **does not** merge or deploy. It records a non-success status with the PR URL. No token, raw stderr or sensitive business data is logged. A special-case PR requiring review cannot be auto-merged without new verifiable evidence.

The installed Mac mini scheduler uses a **copied runtime**, independent of the GitHub repository. After a reviewed foundation main release, the first host upgrade must be performed using the documented safe installer check and `--apply --upgrade`; do not claim a GitHub merge alone activates these changes. The existing application updater then handles ordinary Panel deployment after any successful PR merge, and actual running SHA still needs to be verified.


## v0.1.31 automatic safe conflict recovery

The planner will automatically resolve \`deploy/macmini/manage.sh\` only when
the old and new generated scripts both exist, a clean three-way merge succeeds,
the output passes \`bash -n\` **without being executed**, and the application's
original \`LABEL_PREFIX\`, \`PORT\`, \`TRACK_BRANCH\`, and \`EXPECTED_ORIGIN\`
remain unchanged. This is a **strict allowlist**, not an override of all
deployment scripts. SQL migrations, other host scripts, deletions, concurrent
overlapping edits, modified application identity, or invalid shell syntax
remain blocked for review.

A \`blocked\` result is re-evaluated on subsequent scheduler ticks instead of
remaining cached forever. This allows newly reviewed resolution rules to take
effect even when the official and app Git SHAs have not changed. It does not
bypass exact source provenance or commit/MacCI/OWNER gates.

The scheduler is a **separately installed Mac mini runtime**; merging v0.1.31
into the foundation's GitHub main does not update its already-running copy.
Use the existing \`--check-repo ... --apply --upgrade\` process above only
after official foundation main acceptance. Verify the installed runtime and
Panel's newest \`checked_at\`, \`blocked_files\`, \`pr_url\`, and target SHA.
The Panel website should eventually show a real \`base-upgrade/<official-main-SHA>\`
draft PR if and only if **all** planned changes can be resolved safely.

A blocked file list can contain legitimate, app-specific overlap unrelated to
the host script. For these, inspect the real file-specific diff and write a
reviewed, narrow resolver; never add a generic "accept theirs", "accept ours",
or partial provenance update to disguise incomplete upgrades.


## v0.1.32: exact provenance recovery for five Panel false conflicts

The v0.1.29 foundation source had five Python components that its
\`copy_foundation\` initializer omitted from the generated-file list. The
completed Panel initializer had nevertheless copied those files unchanged
into its committed \`main\`. When the newer initializer began managing them,
the three-way planner had \`old=None\`, \`new=foundation file\`, and
\`app=existing file\`, which looked like an overlapping addition.

For a fixed five-path allowlist, the coordinator now reads the **immutable**
old foundation source (already proven to belong to official main first-parent
history), applies only the historical app-init literal substitutions using
the validated Panel parameters, and compares the resulting bytes with the
tracked application \`main\` file. Only exact matches become an old baseline
for ordinary three-way planning. A byte mismatch, absent source blob,
unrecognized file, genuine overlapping edits, or non-regular file remains
blocked. No guessed SHA, force push, or partial provenance metadata is used.

This is a local source-planning fix; the existing Mac mini scheduler copies
its Python modules independently and MUST be upgraded from an accepted
foundation main release before it can apply this behavior. The scheduler
then retries formerly blocked plans rather than permanently caching them.
A successful code PR is **not** proof that the Panel public app has been
upgraded or deployed.


## v0.1.33: two remaining real-world Panel upgrade blockers

After updating the copied Mac mini scheduler runtime to accepted v0.1.32,
the user's live Panel page reported two remaining items:
\`deploy/macmini/manage.sh\` (review) and \`tests/test_auth.py\` (conflict).

For \`manage.sh\`, the earlier identity checker matched both the true,
unindented instance declarations and indented temporary assignments inside
the preview and acceptance conditionals. It now verifies only unindented
instance settings; it **still** rejects duplicated top-level declarations,
changed port/label/origin, a custom branch, invalid Bash and overlapping
three-way edits. The one accepted branch change is the template spelling
`TRACK_BRANCH=main` becoming `TRACK_BRANCH="${TRACK_BRANCH:-main}"` when the
application branch is still exactly `main` and its label, port, and origin
stay unchanged.

For \`tests/test_auth.py\`, the official foundation test source is identical
between Panel's registered old source and the newer target. Only
\`copy_foundation\`'s generated-application test transformations changed.
The already-committed Panel test was explicitly adapted to application
scope. In this narrowly limited case, the coordinator may retain the
Panel-owned test file **without staging any change to that path**, if:
the repo is the approved Office Panel; the immutable old/new official
foundation test blobs are identical; the current app test parses as Python;
and its named project-info test still asserts application scope, the Panel
project identity and the application development loop. Real upstream test
changes, absent assertions, malformed Python or any other app remain
subject to normal conflict handling.

Both changes require a fresh MacCI pass, base preview acceptance and
official main publication before a reviewed Mac mini scheduler runtime
upgrade. The scheduler is a separate installed copy. Only the next
*real host tick* can prove whether the blocked list becomes empty and
an actual Panel base-upgrade PR is created. Do not mark Panel as deployed
on the basis of planning or a PR alone.


## v0.1.34: once-enabled host scheduler runtime auto-updates

Historically the foundation source can release new versions while the Mac mini
scheduler keeps running its *older copied Python modules*, forcing a separate
host installation on every release. An opt-in runtime updater now addresses
this recurring gap. It is **disabled by default** and does not install itself
on merging a GitHub PR.

For the **one-time** opt-in, after v0.1.34 has passed precise MacCI tests,
preview runtime validation, human acceptance and official main publication,
use a clean exact-main checkout on the Mac mini:

```sh
SHA="$(git rev-parse HEAD)"
bash deploy/app-init/install-upgrade-scheduler.sh \
  --sha "$SHA" \
  --check-repo layho/macmini-office-app-panel
bash deploy/app-init/install-upgrade-scheduler.sh \
  --sha "$SHA" \
  --check-repo layho/macmini-office-app-panel \
  --apply --upgrade --enable-auto-runtime
```

This preserves the existing user LaunchAgent, registry, dedicated GitHub token
and all application files. The opt-in writes two private 0600 controls:
\`runtime-installed-sha\` and \`runtime-auto-update.enabled\` in the existing
0700 scheduler root. The installer refuses unsafe existing controls.

Once opted in, a scheduled tick runs a bounded updater *before* acquiring its
own tick lock. It fetches the current official foundation main SHA. When that
SHA is already installed, it still installs a newer tested preview that
contains the installed runtime and has an exact-candidate receipt. A preview
equal to main, a preview without that receipt, or a preview that does not
contain the installed runtime does not install. After that preview is
installed, a later tick does not put the older main back. A new main that the
installed runtime does not already contain still requires an exact matching
closed, owner-authored and owner-closed \`[BASE-ACCEPTANCE <SHA>]\` issue whose
\`[BASE_ACCEPTANCE]\` JSON identifies the same immutable tested merge and
valid original test/tree SHAs. It then obtains a fresh main checkout and runs
the existing reviewed installer with \`--apply --upgrade\`. That installer
re-verifies the exact current official main, GitHub SSH/REST access, and
regression tests, holds the existing tick lock, backs up the old host runtime
and updates only the approved scheduler modules. Failures do not merge app PRs
or change an unaccepted runtime; the normal app upgrade tick continues.

A one-time enabling action is intentional: it gives the administrator control
over whether a Mac mini will execute future accepted official main code. The
feature does not bypass review, grant additional token permissions, publish
Panel main, or certify the public running application SHA. If the configured
token cannot read the private foundation acceptance issues, the updater must
remain blocked instead of weakening the acceptance check.

This opt-in mechanism is additive; existing registrations and the original
five-minute app PR scan remain unchanged. Never manually edit the controls to
fake a successful update. A fresh acceptance release and observed host runtime
SHA are required to verify an actual self-update.


## Plan conflicts

A blocked plan is classified before it is recorded.

- `deploy/macmini/manage.sh` auto-merges in two cases. The label, port, and
  origin lines are unchanged and the only line that differs is the exact
  spelling `TRACK_BRANCH=main` to `TRACK_BRANCH="${TRACK_BRANCH:-main}"`.
  A script that is still the old template plus that app's own label, port,
  and origin also receives the new template with those three lines kept,
  unless the template edit splits a continued command or a here-document,
  moves a command into or out of a group or conditional, or one of those three
  lines itself continues a command.
  Either safe merge is not a repair issue. Any other live edit of that file
  opens or reuses one foundation `preview-demand` issue with reason
  `host_script_conflict`. The upgrade continues after that fix reaches
  official main. The issue is closed when a later recomputed plan no longer
  has that fingerprint. The close replaces the conflict marker, so the same
  files can open one new issue if the conflict returns. Deleting the file
  does not open an issue. Switching to observe, or replacing a stale upgrade
  candidate, does not close the issue; the next recomputed plan reuses it or
  closes it. A truncated conflict list does not close the current issue,
  and it keeps that issue's identity so the next plan can reuse or close it.
  An exact-candidate head does not retire that issue or replace its identity.
  While that identity is stored, a terminal exact-candidate failure does not
  open a second repair issue.
- A migration, deletion, or protected application config stays `blocked`.
  The status reason is one of `host_change_authorization_required`,
  `deletion_authorization_required`, `app_config_authorization_required`,
  `manual_review_required`, or `conflict_list_truncated`. No issue is opened
  and the file is not overwritten. `repair_owner` is `operator`.
  `conflict_list_truncated` means classification stopped after 500 paths, so
  a later unseen path might be a migration or deletion.
- The status file stores at most 100 paths, and fewer when that would encode
  past 32KiB. When a host, migration, deletion, or protected-config path is
  past that prefix, the stored list keeps that path. A complete list of ordinary
  conflicts still opens one issue when it has more than 100 paths; the issue
  body lists every path.
- A managed path longer than 180 characters cannot be shown. It makes the
  classified list incomplete, so no repair issue is opened. When that path is
  a host script, migration, deletion, or protected config, the status reason
  is that authorization. A path containing a control character, DEL, a
  Unicode line separator, `upgrade-conflict:`, or `upgrade-failure-head:` is
  not stored or shown and does not open a repair issue. A deletion,
  migration, or protected config in the same list still records that
  authorization and omits the illegal path. A classified `manage.sh` conflict
  in the same list still opens one repair task and omits the illegal path.
  An ordinary conflict mixed only with such a path stays
  `conflict_unclassified` and does not open an issue.
- An ordinary conflict on a public managed file opens or reuses one
  `preview-demand` issue in the foundation repository. An application-owned
  path or `app/verify.py` opens that one issue in the application repository.
  The marker is one whole line, `upgrade-conflict:` plus a fingerprint of the
  repository and the classified paths. A path that merely contains that text
  does not count. A second tick for the same fingerprint does not create
  another issue. Two failed reads or creates stop with `repair_attempt_limit`.
  A person closing the issue while the conflict remains stops with
  `repair_closed_unresolved`. A scheduler close is not that stop: the marker
  is retired, and a later return of the same files opens one new issue.
- The scheduler still re-plans on the next tick. When the tested fix reaches
  official foundation main, or the application fix reaches application main,
  the plan no longer reports the conflict and the normal draft path continues.
  An open upgrade PR recorded as `upgrade_pending` drops a conflict fingerprint.
  An exact-candidate failure repair stays linked across that state.
  Business files outside the managed planner and other applications are not
  changed. The status file keeps `last_success_at` across these writes.
