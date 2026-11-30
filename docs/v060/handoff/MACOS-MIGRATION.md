# macOS Preview UID migration

Current root is /Users/layho/web-app-init-base-env-preview. The destination account is _basepreview (proposed UID 487, check availability) with home /Users/_basepreview. The destination checkout is /Users/_basepreview/web-app-init-base-env-preview. The existing Preview-specific labels and loopback port remain unchanged so the existing tunnel route continues to work. No Main path, service or database is in scope.

## Administrator preparation

Run in the Mac mini local terminal. Enter administrator authentication only there. First verify the proposed UID is free.

```sh
dscl . -search /Users UniqueID 487
id _basepreview
```

Proceed only if there is no existing UID 487 or _basepreview record. Take a private, dated backup of the four existing Preview plists.

```sh
sudo -v
backup="/var/root/basepreview-migration-$(date +%Y%m%d-%H%M%S)"
sudo install -d -o root -g wheel -m 0700 "$backup"
for role in db web updater feedback; do
  sudo cp -p "/Library/LaunchDaemons/com.layho.basepreview.$role.plist" "$backup/"
done
sudo /usr/sbin/sysadminctl -addUser _basepreview -roleAccount -UID 487 -GID 20 -shell /usr/bin/false -home /Users/_basepreview -password - interactive
id _basepreview
sudo install -d -o _basepreview -g staff -m 0700 /Users/_basepreview
```

Verify the account has no admin or broad sudo membership. Verify its inability to write the Main checkout or traverse the non-Preview PostgreSQL socket directory using read-only permission checks.

```sh
sudo -l -U _basepreview
sudo -u _basepreview /bin/test ! -w /Users/layho/web-app-init-base-env
sudo -u _basepreview /bin/test ! -x /private/tmp/com.appinit.dfb8175428c0
```

Also identify and verify the actual Main launchd job, process UID and runtime paths. A denial on the checkout alone does not establish service or database isolation. Verify protected approvals are non-writable once installed at /etc/basepreview/deployment.json.

## Staging gate

Create the new Preview checkout at the currently running SHA with a newly authorized repository-specific read-only Git identity. Do not copy the old account's SSH keys or shared GitHub token. Stage a Preview-scoped private configuration and rebuild the virtualenv and frontend at the destination; do not relocate the old virtualenv. Prepare Preview-only data backup using the existing database socket, with output stored in the private backup. The current data directory remains untouched for rollback.

Generate the four destination plists from the verified backup by changing only UserName, HOME, and references to the old Preview checkout. Preserve labels, port and existing Preview socket path. Validate with plutil -lint and inspect the exact diff before installing. The updater and feedback jobs stay paused until web and database health pass. Before moving the socket directory aside, confirm the old Preview database is fully stopped. Do not reassign the old data directory or socket ownership recursively.

## Cutover and rollback

At the approved Preview maintenance window, boot out only system/com.layho.basepreview.{updater,feedback,web,db}, in that order. Take the final consistent Preview database backup before stopping its DB, after pausing Preview writers. Restore to the new private Preview cluster and verify the data and version; never touch the Main database. Preserve the old cluster and socket directory. Install only the reviewed Preview plists, set owner root:wheel and mode 0644, and bootstrap db then web. Verify loopback health, running SHA, public Preview response, and a read-only Main baseline before enabling feedback and updater. Verify the new UID has Preview-only permissions before installing deployment approval.

If any check fails, stop only the new Preview jobs, restore the original four plists from the recorded backup, restore the original Preview-only socket directory if it was moved, and bootstrap the original database and web jobs followed by the previously active tasks. Verify Preview health, old running SHA and public routing. Keep all Main services in their original state.

## Reviewed staged manifests

The sibling staged-plists directory contains the four rendered manifests. Each passed plutil -lint. The rendered changes are restricted to UserName, WorkingDirectory, HOME, Preview-owned script or data paths, Preview log paths, and the updater's existing watch path relocated to the new checkout. Use the staged files only after comparing them against the dated backup, verifying the destination account and retaining a known-good Preview database backup. The staged files have not been installed.

After cutover, run the reviewed sibling script with
`sudo /bin/bash /Users/layho/Projects/codex-dev/.v060-preview-migration/verify-macos-isolation.sh`.
It uses permission predicates rather than attempting writes or service restarts against Main. Independently identify Main's actual service and UID and verify no discretionary sudo, ACL, or service-manager grant applies to the new account. The second observed socket is checked as a protected non-Preview socket, without assuming it is Main's actual database socket.

## Concrete staging commands after UID 487 exists

These commands do not stop existing services. Set backup to the private directory created above. Run the baseline checkout commands only once; an existing destination requires inspection.

```sh
id _basepreview
sudo install -d -o root -g wheel -m 0755 /var/tmp/basepreview-migration-input
sudo install -o root -g wheel -m 0444 /Users/layho/Projects/codex-dev/.v060-preview-migration/macos-preview-baseline.bundle /var/tmp/basepreview-migration-input/baseline.bundle
sudo -u _basepreview -H /usr/bin/git clone --branch preview --single-branch /var/tmp/basepreview-migration-input/baseline.bundle /Users/_basepreview/web-app-init-base-env-preview
sudo -u _basepreview -H /usr/bin/git -C /Users/_basepreview/web-app-init-base-env-preview rev-parse HEAD
sudo -u _basepreview -H /usr/bin/git -C /Users/_basepreview/web-app-init-base-env-preview remote set-url origin git@github.com:layho/web-app-init-base-env.git
sudo /bin/sh -c 'umask 077; exec /opt/homebrew/bin/pg_dump -h /private/tmp/com.layho.basepreview -U app_owner -d postgres -Fc > "$1/preview-baseline.dump"' sh "$backup"
sudo /opt/homebrew/bin/pg_restore -l "$backup/preview-baseline.dump" >/dev/null
```

Expected checkout SHA is db19bff19307fa763fd50e94b4cedfda7181a141. The database dump above is a Preview-only staging snapshot. A final snapshot is required after Preview writers have been paused. The new checkout needs its own approved read-only Git identity, destination virtual environment and private Preview configuration before cutover.
