"""Preview launch witness and read-only rollback observer.

Install independently of the Preview checkout. See PREVIEW-OBSERVER.md.
"""

import argparse
from contextlib import ExitStack, contextmanager
import errno
import fcntl
import grp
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


CONFIG = Path("/private/etc/basepreview" if sys.platform == "darwin" else "/etc/basepreview")
PROGRAM = CONFIG / "observer" / "preview-observer.py"
STATE = CONFIG / "observer-state" if sys.platform == "darwin" else Path("/run/basepreview-observer")
REPO = "layho/web-app-init-base-env"
UNIT = "system/com.layho.basepreview.web" if sys.platform == "darwin" else "basepreview-web.service"
CLEAN_ENV = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LC_ALL": "C"}
SHA = re.compile(r"[0-9a-f]{40}\Z")
INVOCATION = re.compile(r"[0-9a-f]{32}\Z")
LINUX_LOADER_ENV = {"GLIBC_TUNABLES", "GCONV_PATH", "LOCPATH", "NLSPATH"}
FAILURES = {"update_test_build_failed", "update_restart_failed", "update_dependencies_failed"}


def protected_acl(path):
    # This standalone root entry runs with -I and no external imports.
    if sys.platform != "darwin":
        return
    import ctypes

    libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
    get_acl = libc.acl_get_link_np
    get_acl.argtypes = (ctypes.c_char_p, ctypes.c_int)
    get_acl.restype = ctypes.c_void_p
    libc.acl_free.argtypes = (ctypes.c_void_p,)
    libc.acl_free.restype = ctypes.c_int
    ctypes.set_errno(0)
    acl = get_acl(os.fsencode(path), 0x100)
    if acl:
        libc.acl_free(acl)
        raise PermissionError("unexpected ACL on protected observer path")
    if ctypes.get_errno() != errno.ENOENT:
        raise PermissionError("unable to verify protected observer ACL")



def protected_directory(path):
    for part in (path, *path.parents):
        info = part.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise PermissionError("unprotected observer directory")
        protected_acl(part)


def same_entry(before, after):
    return (before.st_dev, before.st_ino, before.st_uid, before.st_mode, before.st_nlink,
            before.st_size, before.st_mtime_ns, before.st_ctime_ns) == (
            after.st_dev, after.st_ino, after.st_uid, after.st_mode, after.st_nlink,
            after.st_size, after.st_mtime_ns, after.st_ctime_ns)


@contextmanager
def regular_file(path, owner, *, mask, maximum=None, parent=None):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != owner or info.st_nlink != 1
                or info.st_mode & mask):
            raise PermissionError("untrusted observer input")
        if maximum is not None and info.st_size > maximum:
            raise ValueError("oversized observer input")
        yield fd, info
        if not same_entry(info, os.stat(path, dir_fd=parent, follow_symlinks=False)):
            raise PermissionError("observer input changed")
    finally:
        os.close(fd)


def read(path, owner, limit, *, protected=False, tail=False, dir_fd=None):
    if protected and owner == 0 and dir_fd is None:
        protected_acl(path)
    with regular_file(path, owner, mask=0o222 if protected else 0o022,
                      maximum=None if tail else limit, parent=dir_fd) as (fd, info):
        with os.fdopen(os.dup(fd), "rb") as stream:
            if tail and info.st_size > limit:
                stream.seek(info.st_size - limit)
            data = stream.read(limit if tail else limit + 1)
        if len(data) > limit:
            raise ValueError("oversized observer input")
        return data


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
    if root.name != "web-app-init-base-env-preview":
        raise ValueError("invalid Preview checkout")
    with anchored_directory(root, target["service_uid"]):
        pass
    return target


@contextmanager
def checkout_directory(path, owner, *, parent=None):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY, dir_fd=parent)
    try:
        info = os.fstat(fd)
        if owner is not None and (info.st_uid != owner or info.st_mode & 0o022):
            raise PermissionError("unexpected Preview checkout directory identity")
        yield fd
        current = os.stat(path, dir_fd=parent, follow_symlinks=False)
        if ((current.st_dev, current.st_ino) != (info.st_dev, info.st_ino)
                or current.st_mode != info.st_mode or current.st_uid != info.st_uid):
            raise PermissionError("Preview checkout directory changed")
    finally:
        os.close(fd)


@contextmanager
def anchored_directory(path, owner):
    path = Path(path)
    if path.anchor != "/" or len(path.parts) < 2 or ".." in path.parts:
        raise ValueError("expected a canonical absolute Preview path")
    with ExitStack() as stack:
        fd = stack.enter_context(checkout_directory("/", None))
        for part in path.parts[1:-1]:
            fd = stack.enter_context(checkout_directory(part, None, parent=fd))
        yield stack.enter_context(checkout_directory(path.name, owner, parent=fd))


def read_operations(root, uid):
    with anchored_directory(root, uid) as checkout:
        with checkout_directory("logs", uid, parent=checkout) as logs:
            return read("operations.tsv", uid, 1024 * 1024, tail=True, dir_fd=logs)


def checkout_sha(root, uid):
    # Never follow a component of .git metadata or invoke checkout Git config.
    with anchored_directory(root, uid) as checkout, checkout_directory(".git", uid, parent=checkout) as git:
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
    if (result["ActiveState"] != "active" or pid <= 1 or not INVOCATION.fullmatch(result["InvocationID"])):
        raise ValueError("Preview service inactive or misbound")
    proc = Path(f"/proc/{pid}")
    expected_cwd = target["checkout"]
    if result["WorkingDirectory"] == "/":
        selected = json.loads(read(CONFIG / "web-activation.json", 0, 4096, protected=True))
        active = json.loads(read(STATE / "activation.json", 0, 4096, protected=True))
        sha = selected["sha"]
        if (not isinstance(sha, str) or not SHA.fullmatch(sha)
                or active != {"host_id": target["host_id"], "uid": target["service_uid"], "sha": sha,
                              "manifest": selected["manifest_sha256"], "invocation": result["InvocationID"]}
                or not os.path.samestat((proc / "exe").stat(), Path("/usr/bin/python3").stat())):
            raise ValueError("immutable Preview activation witness differs")
        expected_cwd = str(Path("/var/lib/basepreview-releases") / sha)
    elif result["WorkingDirectory"] != expected_cwd:
        raise ValueError("Preview service working directory differs")
    process_status = (proc / "status").read_text()
    uid = target["service_uid"]
    if (not re.search(rf"^Uid:\s+{uid}\s+{uid}\s+{uid}\s+{uid}$", process_status, re.MULTILINE)
            or str((proc / "cwd").resolve(strict=True)) != expected_cwd):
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
    output = subprocess.check_output(
        ["/bin/ps", "-p", str(pid), "-o", "uid=", "-o", "lstart="],
        timeout=3, text=True, env=CLEAN_ENV,
    )
    uid, started = output.strip().split(maxsplit=1)
    session = subprocess.check_output(
        ["/usr/sbin/sysctl", "-n", "kern.bootsessionuuid"], timeout=3, text=True, env=CLEAN_ENV,
    ).strip()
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
    uid = target["service_uid"]
    with anchored_directory(directory, uid) as parent:
        with regular_file("deploy.sqlite3", uid, mask=0o077, maximum=16 * 1024 * 1024,
                          parent=parent) as (fd, _):
            # Copy and parse the descriptor under the owning unprivileged UID.
            command = ["/usr/bin/python3", "-I", str(PROGRAM), "ledger"]
            with os.fdopen(os.dup(fd), "rb") as stream:
                account = pwd.getpwuid(uid)
                response = subprocess.check_output(
                    command, stdin=stream, timeout=3, user=uid, group=account.pw_gid,
                    extra_groups=(), cwd="/", env=CLEAN_ENV,
                )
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
    directory = Path(target["checkout"]).parent / ".basepreview-transactions"
    uid = target["service_uid"]
    with anchored_directory(directory, uid) as parent:
        with regular_file("deploy.lock", uid, mask=0o077, parent=parent) as (fd, info):
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            def verify_lock():
                if not same_entry(info, os.stat("deploy.lock", dir_fd=parent, follow_symlinks=False)):
                    raise PermissionError("Preview transaction lock changed")
                with anchored_directory(directory, uid) as current:
                    old, new = os.fstat(parent), os.fstat(current)
                    if (old.st_dev, old.st_ino) != (new.st_dev, new.st_ino):
                        raise PermissionError("Preview transaction directory changed")
            yield verify_lock


@contextmanager
def deployment_recovery_fence(target):
    """Serialize periodic observation with a provisioned Linux recovery broker."""
    directory = CONFIG / "recovery"
    protected_directory(CONFIG)
    if read(CONFIG / "recovery-policy", 0, 64, protected=True) != b"basepreview-protected-v1\n":
        raise PermissionError("invalid protected Preview policy")
    protected_directory(directory)
    reader_gid = grp.getgrnam("basepreview-fence").gr_gid
    protected_acl(directory / "transaction.lock")
    with anchored_directory(directory, 0) as parent:
        with regular_file("transaction.lock", 0, mask=0o137, parent=parent) as (fd, info):
            if reader_gid == 0 or info.st_gid != reader_gid or stat.S_IMODE(info.st_mode) != 0o640:
                raise PermissionError("unexpected protected recovery fence group")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            coordinator = directory / "coordinator-state"
            entry = coordinator.lstat()
            if (not stat.S_ISDIR(entry.st_mode) or entry.st_uid != target["reader_uid"]
                    or entry.st_mode & 0o022):
                raise PermissionError("unprotected Preview pending directory")
            protected_acl(coordinator)
            if os.path.lexists(coordinator / "pending.json"):
                raise BlockingIOError("Preview dispatch requires reconciliation")
            yield


def updater_busy(root, uid):
    with anchored_directory(root, uid) as checkout:
        try:
            os.stat(".webapp-deploy.lock", dir_fd=checkout, follow_symlinks=False)
        except FileNotFoundError:
            return False
        return True


def observe(target, now):
    protected_directory(STATE)
    root = Path(target["checkout"])
    uid = target["service_uid"]
    if updater_busy(root, uid):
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
    with anchored_directory(root, uid) as checkout:
        held = read(".webapp-failed-sha", uid, 41, dir_fd=checkout)
    if held.strip() != failed.encode("ascii") or checkout_sha(root, uid) != restored:
        raise ValueError("checkout or held SHA differs")
    start, finish, started, finished = last_rollback(
        read_operations(root, uid), failed, restored)
    previous, current = launch["previous"], launch["current"]
    if (launch["scope"] != {key: target[key] for key in ("host_id", "checkout", "service_uid")}
            or previous is None or previous["sha"] != failed or current["sha"] != restored
            or not started <= previous["at"] <= finished <= now
            or not previous["at"] <= current["at"] <= now
            or actual[1] != current["invocation"]):
        raise ValueError("rollback lacks independent launch witnesses")
    operation = transaction(target, approval, failed, restored)
    with anchored_directory(root, uid) as checkout:
        current_held = read(".webapp-failed-sha", uid, 41, dir_fd=checkout)
    if (not healthy() or service_identity(target) != actual or updater_busy(root, uid)
            or history != read(STATE / "launch.json", 0, 4096, protected=True)
            or held != current_held
            or (start, finish, started, finished) != last_rollback(read_operations(root, uid), failed, restored)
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


def loader_environment_present(environment):
    return any(name.startswith("LD_") or name in LINUX_LOADER_ENV for name in environment)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("start", "start-macos", "observe", "ledger"))
    args = parser.parse_args()
    if args.action == "ledger":
        return ledger() if os.getuid() != 0 else 2
    if os.getuid() != 0 or os.geteuid() != 0:
        return 2
    if sys.platform == "linux" and loader_environment_present(os.environ):
        print("Privileged Preview observer refuses an unexpected loader environment", file=sys.stderr)
        return 2
    os.chdir("/")
    if Path(__file__) != PROGRAM:
        return 2
    protected_directory(PROGRAM.parent)
    with regular_file(PROGRAM, 0, mask=0o222):
        pass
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
        with deployment_recovery_fence(target), transaction_fence(target) as verify_lock:
            observation = observe(target, int(time.time()))
            verify_lock()
            atomic_write(output, observation, 0o444)
    except (OSError, ValueError, KeyError, TypeError, IndexError, HTTPException, subprocess.SubprocessError) as error:
        # A holder can still be using the last positive snapshot. It is
        # bounded by its original time; do not revoke it on lock contention.
        if not isinstance(error, BlockingIOError):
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
                              "checked_at": observation["observed_at"], "state": "verified"}, 0o444)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
