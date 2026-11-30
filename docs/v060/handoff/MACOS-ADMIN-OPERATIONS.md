# macOS Preview migration: reviewed operator commands

Status checked 2026-11-30: `_basepreview` already exists as UID 487 and is not in the `admin` group. Do **not** run `sysadminctl -addUser` again. The four current Preview LaunchDaemons still set `UserName=layho`; DB, web and feedback were running, while updater was not running. The four staged plists under `/Users/layho/Projects/codex-dev/.v060-preview-migration/staged-plists` set `_basepreview` and passed `plutil -lint`. They have not been installed.

These commands are for the owner to run in a local Mac mini Terminal. No password or token belongs in chat. No command changes Main jobs, data or network. Main permission tests are a hard stop gate until the actual Main boundary is identified. The actual Preview service migration is **not** authorized by this preparation sheet alone; use it only at the previously approved Preview maintenance window, after the W07 candidate and account checks are ready.

Main target identification is currently incomplete: the configured default checkout `/Users/layho/Projects/app-init/layho--web-app-init-base-env` does not exist, and the host has no non-Preview base-app LaunchDaemon. The observed PostgreSQL under `layho--macmini-office-app-panel` belongs to a different application and is not accepted as the base app's Main database. Do not substitute that path. Service migration must stop until the owner identifies the actual Main service, checkout and database boundary, or confirms Main is not hosted on this Mac mini.

## 1. Read-only gates and private backup

Run first; do not continue if an assertion fails. Record the output locally with the maintenance record. Keep the same Terminal session for the whole maintenance window so `$backup` remains set.

```sh
set -euo pipefail
test "$(id -u _basepreview)" = 487
id _basepreview
groups="$(id -Gn _basepreview)"
for group in admin sudo wheel; do
  case " $groups " in *" $group "*) echo "STOP: _basepreview is in $group" >&2; exit 1;; esac
done
test ! -e /Users/layho/Projects/app-init/layho--web-app-init-base-env
for role in db web updater feedback; do
  file="/Library/LaunchDaemons/com.layho.basepreview.$role.plist"
  test "$(/usr/libexec/PlistBuddy -c 'Print :UserName' "$file")" = layho
  plutil -lint "$file"
done
```

Separately inspect `sudo -l -U _basepreview`; it must not grant broad or passwordless administrative access. A no-entry exit status may be nonzero, so inspect the diagnostic and distinguish an explicit no-grants response from a query error:

```sh
if sudo -l -U _basepreview; then
  echo 'Review listed sudo rules; stop on broad or passwordless access.'
else
  echo 'Review the diagnostic; continue only if it explicitly confirms no grants.'
fi
```

Before any cutover, independently identify Main service labels, process owner, actual checkout, database process and socket using read-only service/process inspection. Then fill these values from that evidence and run only the read-only denial predicates:

```sh
MAIN_ROOT=/absolute/path/verified/from/Main/service
MAIN_DB_SOCKET=/absolute/socket/directory/verified/from/Main/postgres
test -d "$MAIN_ROOT"
test -d "$MAIN_DB_SOCKET"
sudo -u _basepreview /bin/test ! -w "$MAIN_ROOT"
sudo -u _basepreview /bin/test ! -x "$MAIN_DB_SOCKET"
```

The placeholder paths above are intentionally not runnable. Do not proceed until each maps to the actual Main service for this project. If Main is remote, record that fact and verify no local Main job, credential or mount is present instead.

Create one private backup. It contains Preview launchd configuration only; do not copy or modify Main configuration.

```sh
backup="/var/root/basepreview-migration-$(date -u +%Y%m%dT%H%M%SZ)"
sudo install -d -o root -g wheel -m 0700 "$backup"
for role in db web updater feedback; do
  sudo cp -p "/Library/LaunchDaemons/com.layho.basepreview.$role.plist" "$backup/"
done
sudo sh -c 'cd "$1" && shasum -a 256 *.plist > plist.sha256' sh "$backup"
printf 'Private Preview backup: %s\n' "$backup"
```

Record whether each Preview job is registered and running with `sudo launchctl print system/com.layho.basepreview.<role>`. Preserve those original states. Do not infer that an idle updater is disabled.

## 2. Stage the new account without stopping services

The destination must not already exist. The baseline bundle is local and pins the current Preview baseline. Do not copy `layho` SSH keys, GitHub tokens, `.env`, virtualenvs or PostgreSQL data into the new home.

```sh
test ! -e /Users/_basepreview/web-app-init-base-env-preview
sudo install -d -o _basepreview -g staff -m 0700 /Users/_basepreview
sudo install -d -o root -g wheel -m 0755 /var/tmp/basepreview-migration-input
sudo install -o root -g wheel -m 0444 \
  /Users/layho/Projects/codex-dev/.v060-preview-migration/macos-preview-baseline.bundle \
  /var/tmp/basepreview-migration-input/baseline.bundle
sudo -u _basepreview -H /usr/bin/git clone --branch preview --single-branch \
  /var/tmp/basepreview-migration-input/baseline.bundle \
  /Users/_basepreview/web-app-init-base-env-preview
sudo -u _basepreview -H /usr/bin/git -C /Users/_basepreview/web-app-init-base-env-preview \
  rev-parse --verify HEAD
sudo -u _basepreview -H /usr/bin/git -C /Users/_basepreview/web-app-init-base-env-preview \
  remote set-url origin git@github.com:layho/web-app-init-base-env.git
```

Expected baseline SHA: `db19bff19307fa763fd50e94b4cedfda7181a141`. Before enabling the updater, provision a **new repository-scoped read-only GitHub deploy key** for `_basepreview` through the owner’s normal credential process and verify `git ls-remote origin refs/heads/preview` returns the expected SHA. Never reuse the shared publishing token or a Main credential. Keep SSH host-key checking enabled; use batch mode only after the host key and read-only identity are installed.

Build a fresh virtualenv and frontend only after the new private database and `.env` point to Preview-only resources. Do not copy the old virtualenv or use the production socket. Keep `.env` and `.base-preview.env` owned by `_basepreview`, mode 0600. Create the admin password hash interactively with the repository’s `scripts/hash_admin_password.py`; do not put plaintext or hash output in shell history, logs, Git or chat. Do not configure a shared GitHub token.

## 2.1. Configure the Preview-to-MacCI read-only evidence channel

Run only after the `_basepreview` checkout exists at the exact configured path, its UID is verified, and the new reviewed Preview deployment code is staged. The channel is separate from the private checkout and database. `_basepreview` owns and writes the channel; MacCI UID 501 receives ACL read/traverse only. The MacCI Runner gets its GitHub credential only from its existing private directory. Preview Web writes short-lived exact `PR/HEAD/base` requests; the next normal MacCI scheduling tick re-reads GitHub and validates the current candidate before running tests. A queued response is not a test receipt.

```sh
set -euo pipefail
EVIDENCE=/Users/Shared/basepreview-macci-evidence
RESULTS=/Users/Shared/basepreview-macci-results
CHECKOUT=/Users/_basepreview/web-app-init-base-env-preview
test "$(id -u _basepreview)" = 487
test "$(id -u layho)" = 501
test -d "$CHECKOUT"
test "$(stat -f '%u' "$CHECKOUT")" = 487
test ! -e "$EVIDENCE"
sudo install -d -o _basepreview -g staff -m 0700 "$EVIDENCE"
sudo chmod +a 'user:layho allow list,search,read,readattr,readextattr,readsecurity,file_inherit,directory_inherit' "$EVIDENCE"
sudo -u _basepreview /bin/mkdir -m 0700 "$EVIDENCE/manual-requests"
test ! -e "$RESULTS"
sudo install -d -o layho -g staff -m 0700 "$RESULTS"
sudo chmod +a 'user:_basepreview allow list,search,read,readattr,readextattr,readsecurity,file_inherit,directory_inherit' "$RESULTS"
sudo -u _basepreview /bin/test -w "$EVIDENCE"
sudo -u layho /bin/test -r "$EVIDENCE"
sudo -u layho /bin/test -x "$EVIDENCE"
sudo -u layho /bin/test ! -w "$EVIDENCE"
sudo -u layho /bin/test -w "$RESULTS"
sudo -u _basepreview /bin/test -r "$RESULTS"
sudo -u _basepreview /bin/test -x "$RESULTS"
sudo -u _basepreview /bin/test ! -w "$RESULTS"
ls -ldeO "$EVIDENCE" "$EVIDENCE/manual-requests"
ls -ldeO "$RESULTS"
```

Create the non-secret target contract from the already root-controlled host ID. Do not install it until its checkout/evidence paths and both UIDs have been verified:

```sh
TARGET_TMP="$(/usr/bin/mktemp /private/tmp/basepreview-macci-target.XXXXXX)"
SERVICE_UID="$(id -u _basepreview)"
READER_UID="$(id -u layho)"
export SERVICE_UID READER_UID
python3 - "$TARGET_TMP" <<'PY'
import json, os, sys
payload = {
    "schema": 1,
    "repository": "layho/web-app-init-base-env",
    "environment": "preview",
    "host_id": open("/etc/basepreview/host-id", encoding="ascii").read().strip(),
    "service_uid": int(os.environ["SERVICE_UID"]),
    "reader_uid": int(os.environ["READER_UID"]),
    "checkout": "/Users/_basepreview/web-app-init-base-env-preview",
    "evidence_dir": "/Users/Shared/basepreview-macci-evidence",
    "result_dir": "/Users/Shared/basepreview-macci-results",
}
with open(sys.argv[1], "w", encoding="ascii") as out:
    json.dump(payload, out, sort_keys=True, separators=(",", ":"))
    out.write("\n")
PY
sudo install -d -o root -g wheel -m 0755 /etc/basepreview
test ! -e /etc/basepreview/macci-target.json
sudo install -o root -g wheel -m 0444 "$TARGET_TMP" /etc/basepreview/macci-target.json
rm "$TARGET_TMP"
sudo stat -f '%N %Su:%Sg %Lp %l' /etc/basepreview/macci-target.json
sudo shasum -a 256 /etc/basepreview/macci-target.json
```

The root-owned contract binds repository, `preview`, host ID, service UID 487, MacCI reader UID 501, checkout, evidence path and result path. Both MacCI receipt consumers reject missing/malformed contracts, another owner, symlinks, wrong UIDs, and evidence whose file owner is not UID 487. They do not fall back to `/Users/layho/web-app-init-base-env-preview`. The evidence ACL has no write/delete rights for `layho`; the separate result ACL gives `_basepreview` read/traverse only. MacCI writes one-shot `started` markers to the result channel before running; an exact duplicate queues once while pending, and a fresh authorized click creates a new request if the prior one was already claimed or the process stopped. Do not put a token, private key, database URL or other credential in the target file or either channel.

Preview Web manual test calls create an owner-only request under `manual-requests`; requests expire after 15 minutes and duplicate exact requests coalesce. MacCI claims each request once in its own private state, verifies the exact live PR/head/base/merge, then invokes the existing isolated test path. The worker reconciles the authoritative receipt before retrying an interrupted claim. Requests cannot select a repository, command, branch or credential.

## 3. Preview-only database and manifest preparation

At the approved cutover window, stop only the Preview updater and feedback jobs, wait for their processes to exit, then stop Preview web to drain HTTP writers. This is a brief public Preview outage; Main web, Main data, Cloudflare Tunnel and other apps remain outside the operation. Take the final consistent **Preview-only** dump while the old Preview database remains healthy:

```sh
sudo launchctl bootout system/com.layho.basepreview.updater
sudo launchctl bootout system/com.layho.basepreview.feedback
sudo launchctl bootout system/com.layho.basepreview.web
sudo sh -c 'umask 077; exec /opt/homebrew/bin/pg_dump -h /private/tmp/com.layho.basepreview -U app_owner -d postgres -Fc > "$1/preview-final.dump"' sh "$backup"
sudo /opt/homebrew/bin/pg_restore -l "$backup/preview-final.dump" >/dev/null
sudo launchctl bootout system/com.layho.basepreview.db
sudo mv /private/tmp/com.layho.basepreview "$backup/old-socket-dir"
sudo install -d -o _basepreview -g staff -m 0700 /private/tmp/com.layho.basepreview
test ! -e /Users/_basepreview/web-app-init-base-env-preview/.postgres
sudo -u _basepreview /opt/homebrew/bin/initdb --username=app_owner \
  --auth-local=trust --auth-host=reject \
  --pgdata=/Users/_basepreview/web-app-init-base-env-preview/.postgres
```

The old Preview data directory remains untouched for rollback. The new local socket directory is private to `_basepreview`; the PostgreSQL plist binds only that socket and disables TCP. Keep the dump root-private and never copy it to Git or chat.

Compare the four staged plists with the backed-up originals before installing them; stop if any label, port, service action or non-Preview path differs:

```sh
for role in db web updater feedback; do
  diff -u "$backup/com.layho.basepreview.$role.plist" \
    "/Users/layho/Projects/codex-dev/.v060-preview-migration/staged-plists/com.layho.basepreview.$role.plist"
  plutil -lint "/Users/layho/Projects/codex-dev/.v060-preview-migration/staged-plists/com.layho.basepreview.$role.plist"
done
```

Install the reviewed Preview DB plist and start only that DB. Wait until the exact private socket accepts connections, then restore the archive:

```sh
for role in db web updater feedback; do
  sudo install -o root -g wheel -m 0644 \
    "/Users/layho/Projects/codex-dev/.v060-preview-migration/staged-plists/com.layho.basepreview.$role.plist" \
    "/Library/LaunchDaemons/com.layho.basepreview.$role.plist"
done
sudo launchctl bootstrap system /Library/LaunchDaemons/com.layho.basepreview.db.plist
until sudo -u _basepreview /opt/homebrew/bin/pg_isready \
    -h /private/tmp/com.layho.basepreview -U app_owner -d postgres; do sleep 1; done
sudo -u _basepreview /opt/homebrew/bin/pg_restore --exit-on-error --no-owner \
  --role=app_owner -h /private/tmp/com.layho.basepreview -U app_owner \
  -d postgres "$backup/preview-final.dump"
```

Before `prepare`, create a new private `.env` by copying only the existing Preview values below. The key-count gate requires exactly one of each key and excludes all GitHub tokens:

```sh
oldroot=/Users/layho/web-app-init-base-env-preview
newroot=/Users/_basepreview/web-app-init-base-env-preview
test -f "$oldroot/.env" && test ! -L "$oldroot/.env"
test "$(stat -f '%Lp' "$oldroot/.env")" = 600 || test "$(stat -f '%Lp' "$oldroot/.env")" = 400
sudo awk -F= '
  /^(DATABASE_URL|APP_ADMIN_USERNAME|APP_ADMIN_PASSWORD_HASH|APP_PUBLIC_ORIGIN|APP_COOKIE_SECURE|APP_ALLOW_LOCAL_DEV)=/ { count[$1]++; print }
  END { split("DATABASE_URL APP_ADMIN_USERNAME APP_ADMIN_PASSWORD_HASH APP_PUBLIC_ORIGIN APP_COOKIE_SECURE APP_ALLOW_LOCAL_DEV", keys, " "); for (i in keys) if (count[keys[i]] != 1) exit 1 }
' "$oldroot/.env" | sudo tee "$newroot/.env" >/dev/null
sudo chown _basepreview:staff "$newroot/.env"
sudo chmod 0600 "$newroot/.env"
sudo -u _basepreview /bin/bash -c 'set -a; source "$1/.env"; test "$DATABASE_URL" = "postgresql+psycopg://app_owner@/postgres?host=%2Fprivate%2Ftmp%2Fcom.layho.basepreview"; test "$APP_PUBLIC_ORIGIN" = "https://base.layho.com"; test "$APP_COOKIE_SECURE" = true; test "$APP_ALLOW_LOCAL_DEV" = false; test -n "$APP_ADMIN_PASSWORD_HASH"' sh "$newroot"
printf 'BASE_PREVIEW_PORT=18000\n' | sudo tee "$newroot/.base-preview.env" >/dev/null
sudo chown _basepreview:staff "$newroot/.base-preview.env"
sudo chmod 0600 "$newroot/.base-preview.env"
sudo -u _basepreview -H /bin/bash "$newroot/deploy/macmini/manage.sh" prepare
sudo launchctl bootstrap system /Library/LaunchDaemons/com.layho.basepreview.web.plist
```

The hash and database archive stay private. `prepare` can modify only the new Preview database and checkout. Do not copy or recursively chown either user’s home or any Main database path.

The install above is permitted only after the staged plist diff and `plutil -lint` checks pass. Expected changes are limited to `UserName`, `HOME`, `WorkingDirectory`, Preview checkout/data paths and Preview log paths. Preserve labels, loopback port, socket path and schedules. No other LaunchDaemon may be installed or changed.

Create `/etc/basepreview/host-id` as a root-owned, read-only, single-link file containing the fixed local Preview identity (suggested value `macmini-basepreview-01`). The later deployment approval must use this exact ID and an exact authorized candidate. Keep `/etc/basepreview/deployment.json` absent until the reviewed W07 candidate is eligible for deployment.

```sh
test ! -e /etc/basepreview/deployment.json
test ! -e /etc/basepreview/host-id
sudo install -d -o root -g wheel -m 0755 /etc/basepreview
printf '%s\n' macmini-basepreview-01 | sudo tee /etc/basepreview/host-id >/dev/null
sudo chown root:wheel /etc/basepreview/host-id
sudo chmod 0444 /etc/basepreview/host-id
```

## 4. Cutover, isolation proof and rollback

At cutover, stop only `system/com.layho.basepreview.updater`, `feedback`, `web`, and `db`, after recording original state and pausing Preview writers. Install the reviewed plists. Start only Preview DB, verify its private socket and restored schema, then start Preview web. Before enabling feedback/updater, verify:

- the Web process UID is 487, checkout is `/Users/_basepreview/web-app-init-base-env-preview`, listener remains loopback port 18000, `/api/health` is healthy, and `/api/version` reports the exact running SHA;
- `_basepreview` cannot write the Main checkout, traverse the observed Main database socket, use sudo, or alter `/etc/basepreview/host-id`;
- Main service labels, process IDs, owners, checkout and database remain at their recorded read-only baseline;
- the public Preview route works and the Preview database contains the expected Preview data.

Read-only verification commands:

```sh
sudo -u _basepreview /bin/test ! -w "$MAIN_ROOT"
sudo -u _basepreview /bin/test ! -x "$MAIN_DB_SOCKET"
sudo -u _basepreview /bin/test ! -w /etc/basepreview/host-id
sudo -l -U _basepreview
curl --noproxy '*' -fsS http://127.0.0.1:18000/api/version
curl --noproxy '*' -fsS http://127.0.0.1:18000/api/health
curl --noproxy '*' -fsS https://base.layho.com/api/health
```

After all isolation checks pass, restore the recorded scheduling state. The current snapshot had feedback registered and updater registered but idle:

```sh
sudo launchctl bootstrap system /Library/LaunchDaemons/com.layho.basepreview.feedback.plist
sudo launchctl bootstrap system /Library/LaunchDaemons/com.layho.basepreview.updater.plist
```

If any check fails, keep updater/feedback paused and restore the Preview baseline only:

```sh
if sudo launchctl print system/com.layho.basepreview.web >/dev/null 2>&1; then
  sudo launchctl bootout system/com.layho.basepreview.web
fi
if sudo launchctl print system/com.layho.basepreview.db >/dev/null 2>&1; then
  sudo launchctl bootout system/com.layho.basepreview.db
fi
# Preserve the new socket directory; never recursively change its ownership.
if test -d /private/tmp/com.layho.basepreview; then
  test ! -e "$backup/new-socket-dir"
  sudo mv /private/tmp/com.layho.basepreview "$backup/new-socket-dir"
fi
for role in db web updater feedback; do
  sudo install -o root -g wheel -m 0644 "$backup/com.layho.basepreview.$role.plist" \
    "/Library/LaunchDaemons/com.layho.basepreview.$role.plist"
done
sudo launchctl bootstrap system /Library/LaunchDaemons/com.layho.basepreview.db.plist
sudo launchctl bootstrap system /Library/LaunchDaemons/com.layho.basepreview.web.plist
```

The old DB plist recreates its original Preview socket directory; its original data directory was never moved. Verify the old Preview SHA and health. Restore updater/feedback only if they were registered and enabled before the window. Remove the W07 approval file if one was installed. Do not change Main services, Main data, network settings or unrelated schedules during rollback.

## Remaining staging prerequisites

- Owner must stage a new read-only GitHub deploy key for `_basepreview` without sharing credentials in chat.
- Owner must run the read-only permission/ACL checks above and resolve any unexpected access before cutover.
- A private Preview database dump/restore rehearsal and final backup are not yet recorded.
- The W07 code candidate must enter the supported Preview update chain before service migration or deployment approval; do not rewrite local Git refs to simulate promotion.

### Read-only deploy key setup

Do not copy `~layho/.ssh` or any shared key/token. After the dedicated account and checkout are ready, generate a repository-specific key as `_basepreview`; the private key stays in that account's `.ssh` directory and must never enter the checkout, logs, or chat:

```sh
sudo -u _basepreview -H /usr/bin/install -d -m 0700 /Users/_basepreview/.ssh
sudo -u _basepreview -H /usr/bin/ssh-keygen -t ed25519 -N '' \
  -C 'base-preview-readonly-deploy-key' \
  -f /Users/_basepreview/.ssh/base-preview-readonly
sudo -u _basepreview -H /bin/cat /Users/_basepreview/.ssh/base-preview-readonly.pub
```

An authorized repository administrator adds only the `.pub` output in GitHub: `layho/web-app-init-base-env` → **Settings** → **Deploy keys** → **Add deploy key**. Leave **Allow write access** unchecked. Then verify as `_basepreview` with `ssh -T -i /Users/_basepreview/.ssh/base-preview-readonly git@github.com` and an `ls-remote` limited to `refs/heads/preview`. Do not use this identity to push or to access another repository. If the public key is not yet created, there is no public key value to submit; generate it locally only after the owner has staged the destination account and checkout.

## Read-only topology snapshot (2026-11-30)

The local foundation Main checkout `/Users/layho/Projects/app-init/layho--web-app-init-base-env` is absent. The read-only LaunchDaemon inventory contains the four `com.layho.basepreview.{db,web,updater,feedback}` plists and no foundation Main service; the four Preview plists are `root:wheel` mode `0644`, but each `UserName` is still `layho` (UID 501). `db` and `web` are running; `updater` and `feedback` are stopped. The Preview web process uses `/Users/layho/web-app-init-base-env-preview`, listens on loopback port 18000, and its database uses `/Users/layho/web-app-init-base-env-preview/.postgres` with socket `/private/tmp/com.layho.basepreview`.

The separate `/Users/layho/Projects/app-init/layho--macmini-office-app-panel` checkout has its own Web process on loopback port 25936 and PostgreSQL data/socket under that app's directory and `/private/tmp/com.appinit.dfb8175428c0`. This is a different application and is not evidence of the foundation Main service or database boundary. Do not use its paths as a proxy for Main isolation.

The local `cloudflared` process is running with a token-file argument; there is no local ingress YAML to inspect. A read-only public probe returned `/api/health = {"status":"ok"}` and `/api/version = {"version":"0.5.0","running_sha":"db19bff19307fa763fd50e94b4cedfda7181a141"}`, matching the local Preview baseline. This establishes the observed public response SHA and its consistency with Preview; it does not locate a remote Main deployment. No Main service, database, or network setting was changed.

## MacCI rollback evidence and retry behavior

The local root-owned `/etc/basepreview/host-id` must match the pinned MacCI target.
A copy from a different host fails closed even if the path and UIDs are identical.

The operations journal feeds historical deployment receipts. The frozen Preview
repair path additionally requires a fresh protected
`/etc/basepreview/macci-rollback-observation.json` from an independent host
observer. The observer contract binds the same local host, service UID, checkout
and fixed Preview web job to a durable transaction, the exact failed and held
SHA, the restored checkout and running SHA, and a healthy active service. The
transaction must match the journal attempt times. MacCI accepts observations up
to 30 seconds old and rechecks them before accepting the repair authorization.
The owner repair review and exact MacCI test gates still apply.

The observer installation contract is described in
[Preview observer](../../../deploy/hostops/PREVIEW-OBSERVER.md).
Automatic replacement of a failed deployment stays disabled in V0.6.0,
even with a fresh observation. Use the Preview deploy-status feedback
instruction and the existing exact Owner rejection and repair-review workflow
when the failure and repair have been independently established.
Operators can follow the existing task status and failure report in the system.
Never generate an observation from the updater's own TSV or use a shell-written
status as repair authorization.

Preview's existing manual test action shows the queue response and its 15-minute
expiry. A Draft request applies only to its exact PR, HEAD and base. MacCI also
resolves and checks the ordered merge parents before claiming the request.
After an interrupted claim, MacCI reconciles the latest trusted exact GitHub
status under the worker lock. If there is no new terminal receipt and the
request remains valid, MacCI restarts the isolated test once. After expiry or
a second interruption, use the same manual test action for a fresh request.
The Web prunes old requests when enqueueing and MacCI prunes expired marker
files. A started marker never counts as a receipt.
