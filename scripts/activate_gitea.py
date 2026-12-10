"""Apply or restore the approved foundation forge configuration on macOS."""

import argparse
from contextlib import closing, ExitStack, contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import plistlib
import pwd
import re
import sqlite3
import stat
import subprocess
import sys
from tempfile import NamedTemporaryFile
import time
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


PACKAGE = Path("/private/etc/basepreview/gitea-cutover")
STATE = Path("/private/var/db/base-maintenance/gitea-cutover")
WEB = Path("/Users/_basepreview/web-app-init-base-env-preview")
OPERATOR = "layho"
HOME = Path("/Users/layho")
MACCI = HOME / ".local/share/macmini-pr-tests"
REPO = "layho/web-app-init-base-env"
ORIGIN = "http://127.0.0.1:3000"
LOCKS = ("worker.lock", "preview-merge.lock", "main-publish.lock", "receipt-delivery.lock")
GUI = ("com.layho.macci", "com.layho.delivery.main-publish",
       "com.layho.delivery.preview-merge", "com.layho.delivery.receipts")
SYSTEM = ("com.layho.basepreview.feedback", "com.layho.basepreview.updater", "com.layho.basepreview.web",
          "com.layho.base-agent.preview-poll", "com.layho.base-agent.project", "com.layho.base-agent.executor.codex")
# Keep the legacy test executor and Main publisher paused through initial verification.
HELD = set(GUI[:2])
WEB_JOB = "com.layho.basepreview.web"
SHA256 = re.compile(r"[a-f0-9]{64}")
SHA = re.compile(r"[a-f0-9]{40}")
FILES = {"preview_env": WEB / ".env", "preview_git": WEB / ".git/config"} | {
    label: HOME / "Library/LaunchAgents" / (label + ".plist") for label in GUI
} | {label: Path("/Library/LaunchDaemons") / (label + ".plist") for label in SYSTEM}


# Run all operations in a user-writable directory as that same user.
REPLACE_CONFIG = """
import os
from pathlib import Path
import subprocess
import sys
from tempfile import NamedTemporaryFile

destination = Path(sys.argv[1])
with NamedTemporaryFile(dir=destination.parent, delete=False) as stream:
    staged = Path(stream.name)
try:
    subprocess.run(("/bin/cp", "-p", str(destination), str(staged)), check=True, timeout=10)
    with staged.open("wb") as stream:
        stream.write(sys.stdin.buffer.read())
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(staged, destination)
    fd = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
finally:
    staged.unlink(missing_ok=True)
"""


class Refused(RuntimeError):
    pass


def runner_roster(rows):
    if not isinstance(rows, list) or not rows:
        raise Refused("approved Actions runner roster is empty or invalid")
    roster = {}
    for row in rows:
        if (not isinstance(row, dict) or type(row.get("id")) is not int or row["id"] <= 0
                or row["id"] in roster or not isinstance(row.get("labels"), list) or not row["labels"]):
            raise Refused("invalid or duplicate Actions runner")
        roster[row["id"]] = row["labels"]
    return roster


def verify_runners(approved, response):
    entries = response.get("runners") if isinstance(response, dict) else None
    if (runner_roster(entries) != runner_roster(approved) or response.get("total_count") != len(entries)
            or any(row.get("status") != "online" or row.get("disabled") is not False for row in entries)):
        raise Refused("approved dedicated repository Actions runners are unavailable")


def digest(data):
    return hashlib.sha256(data).hexdigest()


def private_directory(path):
    info = path.lstat()
    if path.resolve() != path or not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
        raise Refused("private administrator directory required")


def read_file(path, *, private=False):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mode & 0o022
                or private and (info.st_uid != 0 or info.st_mode & 0o077)
                or info.st_size > 2 * 1024 * 1024):
            raise Refused("invalid file ownership or size")
        return stream.read(2 * 1024 * 1024 + 1)


def checked_file(path, sha, *, private=False):
    data = read_file(path, private=private)
    if digest(data) != sha:
        raise Refused("file differs from the approved SHA-256")
    return data


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def save_state(directory, record):
    with NamedTemporaryFile(dir=directory, delete=False) as stream:
        path = Path(stream.name)
        try:
            stream.write(json.dumps(record, sort_keys=True).encode())
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(path, directory / "state.json")
            sync_dir(directory)
        finally:
            path.unlink(missing_ok=True)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Mac:
    def __init__(self):
        self.uid = pwd.getpwnam(OPERATOR).pw_uid

    def run(self, *argv, cwd=None, user=None, timeout=30, text=True):
        if user is not None:
            argv = ("/usr/bin/sudo", "-n", "-H", "-u", user, "--", *argv)
        return subprocess.run(argv, cwd=cwd, env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
                                                "HOME": str(HOME), "LANG": "C"},
                              stdin=subprocess.DEVNULL, capture_output=True, text=text, timeout=timeout)

    def command(self, *argv, **options):
        result = self.run(*argv, **options)
        if result.returncode:
            raise Refused(f"{Path(argv[0]).name} exited {result.returncode}; inspect the service logs")

    def domain(self, label):
        return f"gui/{self.uid}" if label in GUI else "system"

    def job(self, label):
        result = self.run("/bin/launchctl", "print", f"{self.domain(label)}/{label}")
        if result.returncode == 0:
            pid = re.search(r"^\s*pid = ([1-9][0-9]*)\s*$", result.stdout, re.M)
            return int(pid[1]) if pid else 0
        if "Could not find service" in result.stderr or "Could not find specified service" in result.stderr:
            return None
        raise Refused("could not determine launchd state for " + label)

    def stop(self, label):
        pid = self.job(label)
        if pid is None:
            return
        self.command("/bin/launchctl", "bootout", f"{self.domain(label)}/{label}")
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            gone = not pid or self.run("/bin/ps", "-p", str(pid), "-o", "pid=").returncode == 1
            if self.job(label) is None and gone:
                return
            time.sleep(0.25)
        raise Refused("launchd consumer did not drain: " + label)

    def start(self, label):
        if self.job(label) is None:
            self.command("/bin/launchctl", "bootstrap", self.domain(label), str(FILES[label]))
        if self.job(label) is None:
            raise Refused("launchd did not register " + label)

    @contextmanager
    def macci_idle(self):
        with ExitStack() as stack:
            for name in LOCKS:
                fd = os.open(MACCI / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                stream = stack.enter_context(os.fdopen(fd, "rb"))
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_uid != self.uid or info.st_mode & 0o077:
                    raise Refused("unexpected MacCI lock owner or mode")
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield

    def replace(self, key, data):
        destination = FILES[key]
        argv = ("/usr/bin/python3", "-I", "-c", REPLACE_CONFIG, str(destination))
        if key in {"preview_env", "preview_git"}:
            argv = ("/usr/bin/sudo", "-n", "-H", "-u", "_basepreview", "--", *argv)
        elif key in GUI:
            argv = ("/usr/bin/sudo", "-n", "-H", "-u", OPERATOR, "--", *argv)
        else:
            info = destination.parent.lstat()
            if (destination.parent.resolve() != destination.parent or not stat.S_ISDIR(info.st_mode)
                    or info.st_uid != 0 or info.st_mode & 0o022):
                raise Refused("system service configuration directory must be administrator-controlled")
        # cp -p preserves deployment file ownership, flags and Darwin ACLs.
        result = subprocess.run(argv, input=data, capture_output=True, timeout=30,
                                env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "C"})
        if result.returncode or digest(read_file(destination)) != digest(data):
            raise Refused("could not install the approved configuration for " + key)

    def agent_idle(self, *, allow_pending=False):
        db = Path("/private/var/db/base-agent/state/state.sqlite3")
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=5)) as conn:
            row = conn.execute(
                "SELECT 1 FROM executions e JOIN projects p ON e.project=p.id"
                " WHERE p.repository=? AND (e.state='leased' OR (e.state='pending' AND ?=0)) LIMIT 1",
                (REPO, int(allow_pending)),
            ).fetchone()
        if row:
            raise Refused("foundation Agent tasks have not been drained or reconciled")

    def actions(self, plan, enabled=None):
        raw = read_file(PACKAGE / "gitea-operator-token", private=True).decode("ascii").strip()
        if not re.fullmatch(r"[a-fA-F0-9]{40}", raw):
            raise Refused("dedicated Gitea operator token missing")
        data = json.dumps({"has_actions": enabled}).encode() if enabled is not None else None
        opener = build_opener(ProxyHandler({}), NoRedirect())
        headers = {"Authorization": "token " + raw, "Content-Type": "application/json"}
        endpoint = ORIGIN + "/api/v1/repos/" + REPO

        def api(url, body=None):
            req = Request(url, data=body, headers=headers, method="PATCH" if body else "GET")
            with opener.open(req, timeout=10) as response:
                return json.loads(response.read(1024 * 1024))

        row = api(endpoint)
        if row.get("full_name") != REPO or type(row.get("has_actions")) is not bool:
            raise Refused("Gitea production repository identity could not be verified")
        if enabled is True or enabled is None:
            verify_runners(approved_runners(plan), api(endpoint + "/actions/runners"))
        if enabled is not None and row["has_actions"] != enabled:
            api(endpoint, data)
            if api(endpoint).get("has_actions") is not enabled:
                raise Refused("Gitea Actions state did not change as requested")
        return row["has_actions"]

    def verify_origin(self, plan, *, gitea):
        result = self.run("/usr/bin/git", "-C", str(WEB), "remote", "get-url", "origin", user="_basepreview")
        expected = plan["target"] if gitea else plan["previous_origin"]
        if result.returncode or result.stdout.strip() != expected:
            raise Refused("effective Preview checkout origin differs from expectation")
        # Verification runs in the actual Web account; no credential is printed.
        if gitea:
            self.command("/bin/bash", "--noprofile", "--norc", "-c",
                         'set +x; . ./.env && test "$APP_FORGE_PROVIDER" = gitea && '
                         'test "$APP_FORGE_BASE_URL" = http://127.0.0.1:3000/api/v1 && '
                         'test "$APP_ACTIONS_REPOSITORY" = layho/web-app-init-base-env',
                         cwd=WEB, user="_basepreview")
            remote = self.run("/usr/bin/git", "-C", str(WEB), "-c", "http.proxy=",
                              "-c", "http.followRedirects=false", "ls-remote", "origin",
                              "refs/heads/preview", user="_basepreview")
            if remote.returncode or remote.stdout.split() != [plan["preview_sha"], "refs/heads/preview"]:
                raise Refused("Gitea Preview could not be fetched as the Web account")

    def runtimes(self, plan):
        active = json.loads(read_file(MACCI / "runtime-active.json"))["active"]
        agent = Path("/usr/local/libexec/base-agent/current").resolve().name
        if active != plan["macci_generation"] or agent != plan["agent_generation"]:
            raise Refused("approved runtime generation is not active")
        checked_file(MACCI / "publish_main.py", plan["publisher_sha256"])
        for key in ("runner.py", "merge_preview.py", "preview_journal.py"):
            checked_file(MACCI / "runtime-generations" / active / key, plan["macci_modules"][key])

    def checkout(self, sha):
        result = self.run("/usr/bin/git", "-C", str(WEB), "rev-parse", "HEAD", user="_basepreview")
        if result.returncode or result.stdout.strip() != sha:
            raise Refused("restore the pinned Preview checkout through the trusted updater first")

    def web_health(self, sha):
        opener = build_opener(ProxyHandler({}), NoRedirect())

        def fetch(path):
            with opener.open("http://127.0.0.1:18000" + path, timeout=4) as response:
                return response.read(8192)

        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            try:
                if (json.loads(fetch("/api/health"))["status"] == "ok"
                        and json.loads(fetch("/api/version"))["running_sha"] == sha
                        and fetch("/build-sha.txt").decode().strip() == sha):
                    return
            except (OSError, ValueError, KeyError):
                pass
            time.sleep(1)
        raise Refused("Preview health and exact backend/frontend SHAs were not observed")

    def validate_transfer(self, plan):
        inputs = plan["transfer"]
        checkout = Path(inputs["checkout"])
        python = inputs["python"]
        refs, active, binding, relations = (
            json.loads(checked_file(Path(inputs[key]), inputs[key + "_sha256"]))
            for key in ("refs", "active", "binding", "relations")
        )
        if refs["target"] != ORIGIN + "/" + REPO + ".git" or binding["repository"] != REPO:
            raise Refused("target differs from the formal Gitea repository")
        if refs["refs"]["refs/heads/preview"]["after"] != plan["preview_sha"]:
            raise Refused("transfer Preview SHA differs from the signed configuration")
        if refs["refs"]["refs/heads/main"]["after"] != plan["main_sha"]:
            raise Refused("transfer Main SHA differs from the signed configuration")
        pulls = {str(item["number"]): item["head"]["sha"] for item in active["items"] if item["kind"] == "pull"}
        issues = {str(item["number"]) for item in active["items"] if item["kind"] == "issue"}
        if issues != relations["issues"].keys() or pulls.keys() != relations["pull_issue_refs"].keys():
            raise Refused("task relations do not cover the exact active transfer plan")
        for sha in {plan["preview_sha"], *pulls.values()}:
            if not SHA.fullmatch(sha):
                raise Refused("workflow verification needs an exact source commit")
            base = ("/usr/bin/git", "-C", inputs["source"])
            workflow_path = ".gitea/workflows/delivery-ci.yml"
            paths = self.run(*base, "ls-tree", "-r", "--name-only", sha, "--",
                             ".gitea/workflows", user=OPERATOR)
            workflow = self.run(*base, "show", sha + ":" + workflow_path, user=OPERATOR, text=False)
            if (paths.returncode or paths.stdout.splitlines() != [workflow_path]
                    or workflow.returncode or digest(workflow.stdout) != plan["workflow_sha256"]):
                raise Refused("workflow set is missing or differs from approval at " + sha)
        head = self.run("/usr/bin/git", "-C", str(checkout), "rev-parse", "HEAD", user=OPERATOR)
        if head.returncode or head.stdout.strip() != inputs["checkout_sha"]:
            raise Refused("transfer tooling checkout differs")
        status = self.run("/usr/bin/git", "-C", str(checkout), "status", "--porcelain", "--untracked-files=all",
                          user=OPERATOR)
        if status.returncode or status.stdout:
            raise Refused("transfer tooling checkout must be clean")
        return inputs, checkout, python

    def transfer(self, plan, directory):
        inputs, checkout, python = self.validate_transfer(plan)
        output = Path(inputs["mapping_base"]).with_name(f"mapping-{directory.name}.json")
        self.command(python, "-m", "scripts.forge_cutover", "apply", inputs["source"], inputs["refs"],
                     inputs["refs_sha256"], inputs["token"], inputs["account"], cwd=checkout,
                     user=OPERATOR, timeout=900)
        self.command(python, "-m", "scripts.forge_active_import", inputs["active"], inputs["active_sha256"],
                     inputs["binding"], inputs["token"], str(output), cwd=checkout, user=OPERATOR, timeout=900)
        mapping_bytes = read_file(output)
        mapping = json.loads(mapping_bytes)
        relations = json.loads(checked_file(Path(inputs["relations"]), inputs["relations_sha256"]))
        if (mapping["plan_sha256"] != inputs["active_sha256"] or mapping["source"] != REPO
                or mapping["target"] != REPO or mapping["issues"].keys() != relations["issues"].keys()
                or mapping["pulls"].keys() != relations["pull_issue_refs"].keys()):
            raise Refused("active issue/PR map does not match the approved task relations")
        return {"path": str(output), "sha256": digest(mapping_bytes)}


def approved_runners(plan):
    if "actions_runners" in plan:
        return plan["actions_runners"]
    return [{"id": plan.get("actions_runner_id"), "labels": plan.get("actions_runner_labels")}]


def load_plan(approved):
    private_directory(PACKAGE)
    plan = json.loads(checked_file(PACKAGE / "manifest.json", approved, private=True))
    if (plan["schema"] != 1 or plan["target"] != ORIGIN + "/" + REPO + ".git"
            or not SHA.fullmatch(plan["preview_sha"]) or not SHA.fullmatch(plan["main_sha"])
            or not SHA256.fullmatch(plan["workflow_sha256"])):
        raise Refused("invalid production cutover manifest")
    runner_roster(approved_runners(plan))
    files = plan["files"]
    if not {"preview_env", "preview_git", GUI[2]} <= files.keys() or not files.keys() <= FILES.keys():
        raise Refused("manifest does not cover the formal configuration")
    desired = {}
    for key, row in files.items():
        data = checked_file(PACKAGE / (key + ".after"), row["after"], private=True)
        if key in GUI + SYSTEM:
            plist = plistlib.loads(data)
            if plist.get("Label") != key:
                raise Refused("launchd replacement label differs")
            if key == GUI[2]:
                environment = plist.get("EnvironmentVariables", {})
                if (environment.get("MACCI_FORGE_API") != ORIGIN
                        or environment.get("MACCI_ISOLATED_REPO") != REPO
                        or any(name in environment for name in ("MACCI_ISOLATED_PREVIEW", "MACCI_ISOLATED_MAIN"))):
                    raise Refused("Preview coordinator replacement does not bind the production Gitea target")
        if key == "preview_git":
            # Do not accept alternate hosts or ambient URL rewrites in the staged checkout.
            if (ORIGIN + "/" + REPO + ".git").encode() not in data:
                raise Refused("staged Git origin lacks the formal loopback remote")
        desired[key] = data
    return plan, desired


def freeze(host, *, reconcile=False):
    with host.macci_idle():
        host.agent_idle(allow_pending=reconcile)
        for label in GUI + SYSTEM:
            host.stop(label)
        if any(host.job(label) is not None for label in GUI + SYSTEM):
            raise Refused("a consumer returned during the cutover")
        host.agent_idle(allow_pending=reconcile)


def restore(host, plan, directory, record):
    if record["phase"] == "draining":
        for label in record["registered"]:
            if label != "com.layho.delivery.main-publish":
                host.start(label)
        record["phase"] = "restored"
        save_state(directory, record)
        return
    freeze(host, reconcile=True)
    host.checkout(plan["preview_sha"])
    backups = {}
    for key, row in plan["files"].items():
        current = digest(read_file(FILES[key]))
        if current not in {row["before"], row["after"]}:
            raise Refused("configuration drift during rollback: " + key)
        if current != row["before"]:
            backups[key] = checked_file(directory / (key + ".before"), row["before"], private=True)
    for key, data in backups.items():
        host.replace(key, data)
    if WEB_JOB in record["registered"]:
        host.verify_origin(plan, gitea=False)
        host.start(WEB_JOB)
        host.web_health(plan["preview_sha"])
    for label in record["registered"]:
        if label not in {WEB_JOB, "com.layho.delivery.main-publish"}:
            host.start(label)
    record["phase"] = "restored"
    save_state(directory, record)


def activate(host, plan, desired, directory):
    host.runtimes(plan)
    host.checkout(plan["preview_sha"])
    host.web_health(plan["preview_sha"])
    host.verify_origin(plan, gitea=False)
    host.actions(plan)
    host.validate_transfer(plan)
    for key, row in plan["files"].items():
        checked_file(FILES[key], row["before"])
    registered = [label for label in GUI + SYSTEM if host.job(label) is not None]
    if WEB_JOB not in registered:
        raise Refused("production Preview Web is not registered")
    directory.mkdir(mode=0o700)
    for key, row in plan["files"].items():
        data = checked_file(FILES[key], row["before"])
        with (directory / (key + ".before")).open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
    record = {"phase": "draining", "registered": registered}
    save_state(directory, record)
    try:
        freeze(host)
        record["phase"] = "before_writers"
        save_state(directory, record)
        host.actions(plan, False)
        record["mapping"] = host.transfer(plan, directory)
        save_state(directory, record)
        for key, data in desired.items():
            checked_file(FILES[key], plan["files"][key]["before"])
            host.replace(key, data)
        host.verify_origin(plan, gitea=True)
        # Web accepts user writes as soon as it binds its socket.
        record["phase"] = "target_writers_possible"
        save_state(directory, record)
        host.start(WEB_JOB)
        host.web_health(plan["preview_sha"])
        host.actions(plan, True)
        for label in registered:
            if label != WEB_JOB and label not in HELD:
                host.start(label)
        host.runtimes(plan)
        host.web_health(plan["preview_sha"])
        record["phase"] = "activated"
        save_state(directory, record)
    except (OSError, KeyError, ValueError, Refused, sqlite3.Error, subprocess.SubprocessError):
        if record["phase"] in {"draining", "before_writers"}:
            restore(host, plan, directory, record)
        else:
            host.actions(plan, False)
            freeze(host, reconcile=True)
        raise


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("check", "apply", "verify", "rollback"))
    parser.add_argument("approved_manifest_sha256")
    parser.add_argument("--reconciled-sha256")
    args = parser.parse_args(argv)
    os.umask(0o077)
    try:
        if sys.platform != "darwin" or os.geteuid() != 0 or not sys.flags.isolated:
            raise Refused("requires an authorized macOS administrator and python -I")
        if not SHA256.fullmatch(args.approved_manifest_sha256):
            raise Refused("independent approved manifest digest required")
        host = Mac()
        plan, desired = load_plan(args.approved_manifest_sha256)
        private_directory(STATE)
        directory = STATE / args.approved_manifest_sha256
        lock = os.open(STATE / "switch.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        with os.fdopen(lock, "r+b") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if args.action == "apply":
                activate(host, plan, desired, directory)
            elif args.action == "rollback":
                private_directory(directory)
                record = json.loads(read_file(directory / "state.json", private=True))
                if record["phase"] not in {"restored", "draining", "before_writers"}:
                    host.actions(plan, False)
                    freeze(host, reconcile=True)
                    if not args.reconciled_sha256 or not SHA256.fullmatch(args.reconciled_sha256):
                        raise Refused("Gitea is paused; independent reconciliation digest required")
                    proof = json.loads(checked_file(directory / "reconciled.json", args.reconciled_sha256,
                                                    private=True))
                    if proof != {"manifest": args.approved_manifest_sha256, "gitea_writes_reconciled": True}:
                        raise Refused("reconciliation does not bind this cutover")
                if record["phase"] != "restored":
                    restore(host, plan, directory, record)
            else:
                host.runtimes(plan)
                host.checkout(plan["preview_sha"])
                host.web_health(plan["preview_sha"])
                host.verify_origin(plan, gitea=args.action == "verify")
                if args.action == "check":
                    host.validate_transfer(plan)
                enabled = host.actions(plan)
                if args.action == "verify" and not enabled:
                    raise Refused("production Gitea Actions is not enabled")
                for key, row in plan["files"].items():
                    checked_file(FILES[key], row["before" if args.action == "check" else "after"])
                if args.action == "verify" and any(host.job(label) is not None for label in HELD):
                    raise Refused("legacy test execution or Main publication was re-enabled")
    except (OSError, TypeError, KeyError, ValueError, Refused, sqlite3.Error, subprocess.SubprocessError) as exc:
        print("Gitea maintenance stopped: " + str(exc), file=sys.stderr)
        return 2
    print(f"Gitea maintenance {args.action} complete")
    return 0


if __name__ == "__main__":
    sys.exit(main())
