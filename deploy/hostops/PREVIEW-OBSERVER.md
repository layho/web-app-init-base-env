# Independent Preview rollback observation

The observer reads the fixed Preview target and exact approval from root-owned
`/etc/basepreview`. It records the checkout commit before the managed service
starts and binds that record to the OS service invocation. It checks the fixed
job, PID, process identity, working directory and owner of loopback port 18000
independently. The HTTP health request checks the verified listener. The
application's version endpoint is excluded from SHA determination.

While the transaction lock is held, the observer corroborates the exact
approval, checkout ref, current hold marker, latest transaction and attempt
times. The ledger is parsed in a child with the designated Preview UID and no
supplementary groups. The privileged parent runs only fixed system utilities and
never imports application code, reads production data, contacts GitHub, or
changes a deployment. The observer writes only its protected state and
publishes evidence with atomic replacement. It rechecks identities before
publication, clears old evidence on start and post-probe failure, and emits
only bounded diagnostic types. MacCI rejects evidence older than 30 seconds
and still requires the actual failure receipt and owner repair review.

The policy is deliberately narrow. Automatic replacement requires a witnessed
candidate launch followed by the restored launch. A build failure before
launch, expired approval, incomplete ledger, unavailable observer or host
reboot without both witnesses leaves repair frozen. Service-authored logs and
the ledger are corroboration for the independently witnessed transition. The
record does not attest the integrity of arbitrary bytes in a live process.
A Preview restart of the same restored commit retains the last distinct launch
in the same boot session. Routine recovery is driven by the scheduler and
reobserved on the next tick.

## Installation contract

This is a first-install operating system change. Stage the exact independently
reviewed script and install it at
`/usr/local/libexec/basepreview/preview-observer.py` with root ownership and
mode `0555`. Verify the reviewed SHA-256 during staging and after install.
Protect every ancestor and remove any write ACL granted to either Preview or
MacCI. The root-owned target and exact deployment approval must identify the
same locally pinned host, dedicated Preview UID and private checkout. The
web account is prohibited from writing the script, its launch definitions,
target or observation directory. Verify these denials under the actual UID.

### Linux systemd

Use the files in `preview-observer-systemd/`.

1. Install `basepreview-observer.conf` under `/etc/tmpfiles.d` and create its
   runtime directory via systemd-tmpfiles. Install the observed oneshot service
   and timer under `/etc/systemd/system`. Use root-owned mode `0644`.
2. Stage `10-observer.conf` under
   `/etc/systemd/system/basepreview-web.service.d`. The existing Web unit keeps
   its dedicated unprivileged `User`, checkout, DB and restart permissions.
   The fixed privileged prestart step seals that invocation's checkout SHA.
3. Run `systemd-analyze verify` and enable the timer after approval. In the
   authorized Preview window, reload systemd and start a fresh Web invocation.
   Verify its UID, PID, fixed port and protected launch witness.
4. Test the timer first against the healthy baseline, which must yield no
   replacement evidence. Capture rollback evidence only against an authorized
   candidate switch and restored state. Use the systemd journal for the
   observer's refusal reason. MacCI reads the protected path under
   `/run/basepreview-observer` and rejects missing or stale evidence.
5. Roll back by disabling the timer, restoring the original Preview unit
   without the drop-in, and restarting only Preview under the original
   dedicated account. Keep observer state protected for diagnostics until it
   is archived or discarded through administrator maintenance.

### macOS launchd

1. Create root:wheel mode `0755` directory
   `/private/etc/basepreview/observer-state`. Install the supplied observer
   LaunchDaemon as root:wheel mode `0644` and validate it with `plutil -lint`.
2. In the authorized Preview migration, back up the existing
   `com.layho.basepreview.web` plist. Stage that exact Web label with working
   directory `/`, no `UserName` or `GroupName`, and arguments
   `/usr/bin/python3 -I /usr/local/libexec/basepreview/preview-observer.py start-macos`.
   The wrapper accepts only `_basepreview` and sets its fixed home, primary
   group and UID before entering the checkout or invoking the existing serve
   command. Use launchd-managed output or root-controlled log destinations.
   A root LaunchDaemon must never open a Preview-writable log path.
3. Verify the new process has the dedicated UID and expected checkout and
   listener. The macOS observer binds the PID and process start to the current
   boot-session UUID. It publishes to the protected observer-state directory.
   Keep the database, updater, Cloudflare and Main jobs outside this change.
4. On failure, unload the observer and restore the previously backed-up Web
   plist. Restore only Preview Web and confirm its pre-window health and SHA.

Both contracts require real host verification and independent security review
before enabling the writer. Systemd capability restrictions are in the unit.
The macOS privileged wrapper and observer need separate review of launchd,
the privilege drop and destination directory ACLs. Never substitute an
application-generated or hand-written observation.
