"""Preview launch witness and read-only rollback observer.

Install independently of the Preview checkout. See PREVIEW-OBSERVER.md.
"""

import argparse
from contextlib import ExitStack, contextmanager
import fcntl
import hashlib
from datetime import datetime, timezone
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import pwd
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time

from app.platform_adapter import process_identity, run as adapter_run


CONFIG = Path("/private/etc/basepreview" if sys.platform == "darwin" else "/etc/basepreview")
STATE = CONFIG / "observer-state" if sys.platform == "darwin" else Path("/run/basepreview-observer")
REPO = "layho/web-app-init-base-env"
UNIT = "system/com.layho.basepreview.web" if sys.platform == "darwin" else "basepreview-web.service"
CLEAN_ENV = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LC_ALL": "C"}
SHA = re.compile(r"[0-9a-f]{40}\Z")
INVOCATION = re.compile(r"[0-9a-f]{32}\Z")
FAILURES = {"update_test_build_failed", "update_restart_failed", "update_dependencies_failed"}


def protected_directory(path):
    for part in (path, *path.parents):
        info = part.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise PermissionError("unprotected observer directory")


def read(path, owner, limit, *, protected=False, tail=False, dir_fd=None):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != owner or info.st_nlink != 1
                or info.st_mode & (0o222 if protected else 0o022)):
            raise PermissionError("untrusted observer input")
        if info.st_size > limit and not tail:
            raise ValueError("oversized observer input")
        if tail and info.st_size > limit:
            os.lseek(fd, info.st_size - limit, os.SEEK_SET)
        return os.read(fd, limit if tail else limit + 1)
    finally:
        os.close(fd)


def load_target():
    protected_directory(CONFIG)
    target = json.loads(read(CONFIG / "macci-target.json", 0, 4096, protected=True))
    host = read(CONFIG / "host-id", 0, 97, protected=True).decode("ascii").strip()
    if (type(target["schema"]) is not int or target["schema"] != 1
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}", host)
            or target["host_id"] != host or target["repository"] != REPO
            or target["environment"] != "preview" or type(target["service_uid"]) is not int
            or target["service_uid"] <= 0 or target["service_uid"] == target["reader_uid"]):
        raise ValueError("invalid local Preview target")
    root = Path(target["checkout"])
    if (not root.is_absolute() or root.resolve(strict=True) != root
            or root.name != "web-app-init-base-env-preview" or root.stat().st_uid != target["service_uid"]):
        raise ValueError("invalid Preview checkout")
    return target


@contextmanager
def checkout_directory(path, owner, *, parent=None):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY, dir_fd=parent)
    try:
        info = os.fstat(fd)
        if info.st_uid != owner or info.st_mode & 0o022:
            raise PermissionError("unexpected Preview checkout directory identity")
        yield fd
        current = os.stat(path, dir_fd=parent, follow_symlinks=False)
        if ((current.st_dev, current.st_ino) != (info.st_dev, info.st_ino)
                or current.st_uid != owner or current.st_mode & 0o022):
            raise PermissionError("Preview checkout directory changed")
    finally:
        os.close(fd)


def checkout_sha(root, uid):
    # Never follow a component of .git metadata or invoke checkout Git config.
    with checkout_directory(root, uid) as checkout, checkout_directory(".git", uid, parent=checkout) as git:
        def branch_sha():
            try:
                with ExitStack() as stack:
                    refs = stack.enter_context(checkout_directory("refs", uid, parent=git))
                    heads = stack.enter_context(checkout_directory("heads", uid, parent=refs))
                    return read("preview", uid, 41, dir_fd=heads).decode("ascii").strip()
            except FileNotFoundError:
                packed = read("packed-refs", uid, 1024 * 1024, dir_fd=git).decode("ascii")
                matches = re.findall(r"^([0-9a-f]{40}) refs/heads/preview$", packed, re.MULTILINE)
                return matches[0] if len(matches) == 1 else ""

        expected_head = b"ref: refs/heads/preview"
        if read("HEAD", uid, 96, dir_fd=git).strip() != expected_head:
            raise ValueError("checkout is not on Preview")
        sha = branch_sha()
        if (not SHA.fullmatch(sha) or branch_sha() != sha
                or read("HEAD", uid, 96, dir_fd=git).strip() != expected_head):
            raise ValueError("invalid or changed Preview checkout SHA")
        return sha


def atomic_write(path, value, mode):
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".observer-")
    try:
        with os.fdopen(fd, "w", encoding="ascii") as stream:
            json.dump(value, stream, sort_keys=True)
            stream.write("\n")
            os.fchmod(stream.fileno(), mode)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(name).unlink(missing_ok=True)


def record_start(target, invocation, now):
    if not INVOCATION.fullmatch(invocation):
        raise ValueError("missing systemd invocation identity")
    protected_directory(STATE)
    (STATE / "macci-rollback-observation.json").unlink(missing_ok=True)
    path = STATE / "launch.json"
    sha = checkout_sha(Path(target["checkout"]), target["service_uid"])
    scope = {key: target[key] for key in ("host_id", "checkout", "service_uid")}
    current = {"invocation": invocation, "sha": sha, "at": now}
    previous = None
    try:
        old = json.loads(read(path, 0, 4096, protected=True))
        if old["scope"] == scope:
            previous = old["previous"] if old["current"]["sha"] == sha else old["current"]
    except FileNotFoundError:
        pass
    if checkout_sha(Path(target["checkout"]), target["service_uid"]) != sha:
        raise ValueError("Preview ref changed while recording launch")
    atomic_write(path, {"scope": scope, "current": current, "previous": previous}, 0o400)


def systemd_identity(target):
    raw = subprocess.check_output(
        ["/usr/bin/systemctl", "show", UNIT, "--no-pager",
         "-p", "ActiveState", "-p", "WorkingDirectory", "-p", "MainPID", "-p", "InvocationID"],
        timeout=3, text=True, env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
    )
    result = dict(line.split("=", 1) for line in raw.splitlines())
    pid = int(result["MainPID"])
    if (result["ActiveState"] != "active" or result["WorkingDirectory"] != target["checkout"]
            or pid <= 1 or not INVOCATION.fullmatch(result["InvocationID"])):
        raise ValueError("Preview service inactive or misbound")
    proc = Path(f"/proc/{pid}")
    process_status = (proc / "status").read_text()
    uid = target["service_uid"]
    if (not re.search(rf"^Uid:\s+{uid}\s+{uid}\s+{uid}\s+{uid}$", process_status, re.MULTILINE)
            or str((proc / "cwd").resolve(strict=True)) != target["checkout"]):
        raise ValueError("Preview PID identity mismatch")
    listening = subprocess.check_output(
        ["/usr/bin/ss", "-H", "-ltnp", "sport = :18000"], timeout=3, text=True,
        env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
    ).splitlines()
    if (len(listening) != 1 or listening[0].split()[3] != "127.0.0.1:18000"
            or re.findall(r"pid=(\d+),", listening[0]) != [str(pid)]):
        raise ValueError("Preview listener is not owned by the service")
    # /proc stat field 22 is the kernel start time, even if the PID is reused.
    start_ticks = (proc / "stat").read_text().rsplit(")", 1)[1].split()[19]
    return pid, result["InvocationID"], start_ticks


def macos_process(pid):
    # BSD-safe ps through the platform adapter: GNU width specifiers such as
    # 'user:32=' fail on macOS ps and are rejected by the adapter up front.
    uid, started = process_identity(pid)
    session = adapter_run(
        ["/usr/sbin/sysctl", "-n", "kern.bootsessionuuid"], timeout=3, text=True, env=CLEAN_ENV,
    ).stdout.strip()
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", session):
        raise ValueError("invalid macOS boot session")
    token = hashlib.sha256(f"{session}:{pid}:{started}".encode()).hexdigest()[:32]
    return int(uid), token


def launchd_identity(target):
    job = subprocess.check_output(
        ["/bin/launchctl", "print", UNIT], timeout=3, text=True, env=CLEAN_ENV,
    )
    pids = re.findall(r"^\s+pid = ([1-9][0-9]*)$", job, re.MULTILINE)
    if len(pids) != 1 or not re.search(r"^\s+state = running$", job, re.MULTILINE):
        raise ValueError("Preview LaunchDaemon is inactive")
    pid = int(pids[0])
    uid, token = macos_process(pid)
    cwd = subprocess.check_output(
        ["/usr/sbin/lsof", "-nP", "-a", "-p", str(pid), "-d", "cwd", "-Fn"],
        timeout=3, text=True, env=CLEAN_ENV,
    )
    listener = subprocess.check_output(
        ["/usr/sbin/lsof", "-nP", "-iTCP:18000", "-sTCP:LISTEN", "-Fpn"],
        timeout=3, text=True, env=CLEAN_ENV,
    )
    names = [line for line in listener.splitlines() if line.startswith(("p", "n"))]
    if (uid != target["service_uid"]
            or re.findall(r"^n(.+)$", cwd, re.MULTILINE) != [target["checkout"]]
            or names != [f"p{pid}", "n127.0.0.1:18000"]):
        raise ValueError("Preview launchd PID, working directory or listener differs")
    return pid, token, token


def service_identity(target):
    return launchd_identity(target) if sys.platform == "darwin" else systemd_identity(target)


def launch_macos(target):
    """Record the fixed Web launch, then permanently drop UID before the checkout runs."""
    uid = target["service_uid"]
    account = pwd.getpwuid(uid)
    root = Path(target["checkout"])
    if (account.pw_name != "_basepreview" or root.parent != Path(account.pw_dir)
            or Path(account.pw_dir) != Path("/Users/_basepreview") or account.pw_gid == 0):
        raise PermissionError("unexpected macOS Preview executor")
    _, token = macos_process(os.getpid())
    record_start(target, token, int(time.time()))
    os.setgroups([])
    os.setgid(account.pw_gid)
    os.setuid(uid)
    if (os.getuid() != uid or os.geteuid() != uid or os.getgid() != account.pw_gid
            or os.getegid() != account.pw_gid or set(os.getgroups()) - {account.pw_gid}):
        raise PermissionError("Preview launcher did not drop privileges")
    os.chdir(root)
    os.umask(0o077)
    os.execve("/bin/bash", ["/bin/bash", str(root / "deploy/macmini/manage.sh"), "serve"],
              {**CLEAN_ENV, "HOME": account.pw_dir, "USER": account.pw_name,
               "LOGNAME": account.pw_name, "APP_INIT_SYSTEM_SERVICE": "1"})


def healthy():
    # HTTP is a liveness check after independently binding the listener and SHA.
    connection = HTTPConnection("127.0.0.1", 18000, timeout=2)
    try:
        connection.request("GET", "/api/health")
        response = connection.getresponse()
        return response.status == 200 and json.loads(response.read(1025)) == {"status": "ok"}
    finally:
        connection.close()


def last_rollback(log, failed, restored):
    attempt = None
    terminal = None
    for line in log.decode("utf-8", "replace").splitlines():
        values = line.split("\t")
        if len(values) < 3:
            continue
        at, code, sha = values[:3]
        if code == "update_started":
            attempt = {"started": at, "previous": sha}
        elif attempt is not None:
            if code == "update_candidate":
                attempt["candidate"] = sha
            if code == "rollback_ok":
                attempt["rollback"] = sha
            if code in FAILURES | {"update_ok", "update_schema_failed", "update_preflight_failed"}:
                terminal = (attempt, at, code, sha)
                attempt = None
            if code == "update_held":
                if sha != failed:
                    terminal = None
                attempt = None
            if code == "update_no_change":
                terminal = None
                attempt = None
    if attempt is not None or terminal is None:
        raise ValueError("rollback attempt incomplete")
    attempt, finished, code, sha = terminal
    if (code not in FAILURES or sha != failed or attempt.get("candidate") != failed
            or attempt.get("rollback") != restored or attempt["previous"] != restored):
        raise ValueError("journal does not match the held rollback")
    def parse(stamp):
        return int(datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ")
                   .replace(tzinfo=timezone.utc).timestamp())

    return attempt["started"], finished, parse(attempt["started"]), parse(finished)


def transaction(target, approval, failed, restored):
    """Read only the existing ledger. Treat its values as untrusted corroboration."""
    directory = Path(target["checkout"]).parent / ".basepreview-transactions"
    path = directory / "deploy.sqlite3"
    uid = target["service_uid"]
    if directory.resolve(strict=True) != directory or directory.lstat().st_uid != uid:
        raise ValueError("unsafe transaction directory")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != uid or info.st_nlink != 1
                or info.st_mode & 0o077 or info.st_size > 16 * 1024 * 1024):
            raise ValueError("unsafe transaction ledger")
        # Parse a bounded snapshot with the same unprivileged UID that owns it.
        # The privileged observer never loads an application-owned SQLite database.
        command = ["/usr/bin/python3", "-I", str(Path(__file__).resolve()), "ledger"]
        stat_before = os.fstat(fd)
        with os.fdopen(os.dup(fd), "rb") as stream:
            account = pwd.getpwuid(uid)
            response = subprocess.check_output(
                command, stdin=stream, timeout=3, user=uid, group=account.pw_gid,
                extra_groups=(), cwd="/", env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
            )
        stat_after = os.fstat(fd)
        if (stat_before.st_mtime_ns, stat_before.st_size) != (stat_after.st_mtime_ns, stat_after.st_size):
            raise ValueError("transaction ledger changed during read")
    finally:
        os.close(fd)
    operation, binding, expected, previous, state = json.loads(response)
    scope, candidate, principal, run, generation = json.loads(binding)
    if (state not in {"ROLLED_BACK", "RESTORED"} or expected != failed or previous != restored
            or scope != {"repo_id": REPO, "app_id": "basepreview", "host_id": target["host_id"],
                         "service_id": "basepreview-web"}
            or candidate != approval["candidate"] or principal != f"preview-operator:{uid}"
            or not re.fullmatch(r"run_[0-9a-f]{32}", run) or type(generation) is not int
            or operation != hashlib.sha256(binding.encode()).hexdigest()):
        raise ValueError("rollback does not match the approved transaction")
    return operation


def ledger():
    raw = sys.stdin.buffer.read(16 * 1024 * 1024 + 1)
    if len(raw) > 16 * 1024 * 1024:
        return 1
    # The macOS system Python can predate sqlite3.Connection.deserialize.
    # Read the bounded copied bytes using the same read-only URI on both hosts.
    with tempfile.TemporaryDirectory(prefix="basepreview-ledger-") as directory:
        snapshot = Path(directory) / "snapshot.sqlite3"
        snapshot.write_bytes(raw)
        with sqlite3.connect(snapshot.as_uri() + "?mode=ro&immutable=1", uri=True) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA query_only=ON")
            row = db.execute(
                "SELECT operation, binding, expected, previous, state FROM deploy ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
            if not row or len(json.dumps(row)) > 8192:
                return 1
            print(json.dumps(row))
    return 0


@contextmanager
def transaction_fence(target):
    path = Path(target["checkout"]).parent / ".basepreview-transactions/deploy.lock"
    if path.parent.resolve(strict=True) != path.parent:
        raise ValueError("unsafe Preview transaction directory")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != target["service_uid"]
                or info.st_nlink != 1 or info.st_mode & 0o077):
            raise ValueError("unsafe Preview transaction lock")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def observe(target, now):
    protected_directory(STATE)
    root = Path(target["checkout"])
    uid = target["service_uid"]
    if os.path.lexists(root / ".webapp-deploy.lock"):
        raise ValueError("Preview updater is busy")
    approval_raw = read(CONFIG / "deployment.json", 0, 16384, protected=True)
    approval = json.loads(approval_raw)
    failed, restored = approval["candidate"]["merge"], approval["candidate"]["base"]
    if (approval["repository"] != REPO or approval["environment"] != "preview"
            or approval["host_id"] != target["host_id"] or approval["executor_uid"] != uid
            or type(approval["expires_at"]) is not int or approval["expires_at"] <= now
            or not SHA.fullmatch(failed) or not SHA.fullmatch(restored) or failed == restored):
        raise ValueError("no current exact Preview approval")
    history = read(STATE / "launch.json", 0, 4096, protected=True)
    launch = json.loads(history)
    actual = service_identity(target)
    held = read(root / ".webapp-failed-sha", uid, 41)
    if held.strip() != failed.encode("ascii") or checkout_sha(root, uid) != restored:
        raise ValueError("checkout or held SHA differs")
    start, finish, started, finished = last_rollback(
        read(root / "logs/operations.tsv", uid, 1024 * 1024, tail=True), failed, restored)
    previous, current = launch["previous"], launch["current"]
    if (launch["scope"] != {key: target[key] for key in ("host_id", "checkout", "service_uid")}
            or previous is None or previous["sha"] != failed or current["sha"] != restored
            or not started <= previous["at"] <= finished <= now
            or not previous["at"] <= current["at"] <= now
            or actual[1] != current["invocation"]):
        raise ValueError("rollback lacks independent launch witnesses")
    operation = transaction(target, approval, failed, restored)
    if (not healthy() or service_identity(target) != actual or os.path.lexists(root / ".webapp-deploy.lock")
            or history != read(STATE / "launch.json", 0, 4096, protected=True)
            or held != read(root / ".webapp-failed-sha", uid, 41)
            or checkout_sha(root, uid) != restored
            or approval_raw != read(CONFIG / "deployment.json", 0, 16384, protected=True)
            or transaction(target, approval, failed, restored) != operation):
        raise ValueError("Preview changed during observation")
    return {
        "schema": 1, "repository": REPO, "environment": "preview",
        "host_id": target["host_id"], "service_uid": uid, "checkout": str(root),
        "service": UNIT, "observed_at": now, "transaction": operation,
        "attempt_started": start, "attempt_finished": finish,
        "failed_sha": failed, "held_sha": failed, "running_sha": current["sha"],
        "checkout_sha": restored, "active_healthy": True, "state": "rolled_back_held",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("start", "start-macos", "observe", "ledger"))
    args = parser.parse_args()
    if args.action == "ledger":
        return ledger() if os.getuid() != 0 else 2
    if os.getuid() != 0 or os.geteuid() != 0:
        return 2
    protected_directory(Path(__file__).resolve().parent)
    protected_directory(STATE)
    if args.action == "start-macos":
        if sys.platform != "darwin":
            return 2
        launch_macos(load_target())
        return 2
    if args.action == "start":
        if sys.platform != "linux":
            return 2
        record_start(load_target(), os.environ.get("INVOCATION_ID", ""), int(time.time()))
        return 0
    output = STATE / "macci-rollback-observation.json"
    diagnostic = STATE / "status.json"
    target = None
    try:
        target = load_target()
        with transaction_fence(target):
            observation = observe(target, int(time.time()))
            atomic_write(output, observation, 0o444)
    except (OSError, ValueError, KeyError, TypeError, IndexError, HTTPException, subprocess.SubprocessError) as error:
        output.unlink(missing_ok=True)
        result = ("busy" if isinstance(error, BlockingIOError) else
                  "probe-failed" if isinstance(error, (HTTPException, subprocess.SubprocessError)) else
                  "unverified")
        if target is not None:
            atomic_write(diagnostic, {"schema": 1, "host_id": target["host_id"],
                                      "checked_at": int(time.time()), "state": result}, 0o444)
        else:
            diagnostic.unlink(missing_ok=True)
        print(f"Preview rollback authorization unavailable ({type(error).__name__})", flush=True)
        return 1
    atomic_write(diagnostic, {"schema": 1, "host_id": target["host_id"],
                              "checked_at": int(time.time()), "state": "verified"}, 0o444)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
