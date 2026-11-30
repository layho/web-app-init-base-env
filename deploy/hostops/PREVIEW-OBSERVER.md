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
and still requires the actual failure receipt and owner repair review. The Web UI
labels the status as a recent diagnostic snapshot and displays its sample time.
If the observer is killed during a probe, the previous snapshot may remain
visible until expiry.

## Evidence and recovery in V0.6.0

Automatic replacement after a failed deployment is disabled. A startup
witness records a ref from a Preview-writable checkout. An observer snapshot
and a Preview-owned lock also cannot protect the interval up to the remote ref
update. This remains true when the observation is fresh and the repair review
is valid. The coordinator emits `automatic_deployment_replacement_disabled`
without preparing or pushing a replacement based on that evidence.

The Preview deploy-status UI shows the hold and directs the operator to the
existing feedback channel. Attach the failed candidate SHA, restored runtime
SHA, health and rollback evidence. The Owner can investigate and, when
independently warranted, use the existing exact rejection and repair-review
workflow. The workflow still requires owner review, the actual GitHub
candidate, an exact formal MacCI receipt and branch protection. It does not
synthesize acceptance or use the restored release's rejection button to
reject another SHA. If the Owner cannot establish those facts, leave the
candidate frozen.

Enabling automatic replacement would require an independently verified,
immutable activation image used by the service itself and a protected
transaction fence honored by deployment, observation and the coordinator.
It would also need a remote update precondition for the exact expected
Preview tip. The current anchored ref reads, short-lived observations and
non-force pushes do not establish those properties together.

## Installation contract

This is a first-install operating system change. Stage the exact independently
reviewed script and install it at
`/etc/basepreview/observer/preview-observer.py` on Linux or
`/private/etc/basepreview/observer/preview-observer.py` on macOS with root ownership and
mode `0555`. Verify the reviewed SHA-256 during staging and after install.
Protect every ancestor and remove any write ACL granted to either Preview or
MacCI. The root-owned target and exact deployment approval must identify the
same locally pinned host, dedicated Preview UID and private checkout. The
web account is prohibited from writing the script, its launch definitions,
target or observation directory. Verify these denials under the actual UID.
Review actual ACLs on every ancestor, the interpreter, launch definitions and
logging destinations before activation. This contract uses a dedicated
configuration tree and requires no ownership changes in Homebrew directories.

### Linux systemd

Use the files in `preview-observer-systemd/`.

1. Install `basepreview-observer.conf` under `/etc/tmpfiles.d` and create its
   runtime directory via systemd-tmpfiles. Install the observed oneshot service
   and timer under `/etc/systemd/system`. Use root-owned mode `0644`.
2. Stage `10-observer.conf` under
   `/etc/systemd/system/basepreview-web.service.d`. The existing Web unit keeps
   its dedicated unprivileged `User`, checkout, DB and restart permissions.
   The fixed privileged prestart step seals that invocation's checkout SHA.
   The `+` prefix makes it run outside the Web unit's per-process sandbox.
   Review the composed unit before activation, including inherited environment,
   environment files, working directory, explicit root/Preview identities and
   capability behavior. Both units remove loader and interpreter overrides
   with `UnsetEnvironment=` before exec. A Python check rejects leftover
   loader variables as defense in depth after exec. Inspect the final composed
   list for resets and inspect the manager environment by variable name only.
   Verify root ownership, modes and ACLs of the fragment, all drop-ins,
   environment files, interpreter and loader configuration. Do not use any
   Preview-writable environment file in the Web unit that inherits this
   privileged prestart. Python isolated mode is independent of the loader.
   The entry moves to `/` and reads only the pinned contract and invocation ID.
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
   `/usr/bin/python3 -I /private/etc/basepreview/observer/preview-observer.py start-macos`.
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
