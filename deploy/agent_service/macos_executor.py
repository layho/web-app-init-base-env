"""Install one idle macOS Codex executor against the verified Agent Service release.

Run this file only from a root-owned, unwritable copy, with system Python -I.
The root process stays on the system interpreter. Homebrew Python starts only
after the process has dropped to the non-production executor account.
The launcher is pinned to the service artifact DIGEST and stops when that
public release moves. Install it only after the fixed installer has migrated
the approved plist and both current and known-good name that digest.
The executor does not grant socket write and does not edit the service plist.
"""

import errno
import hashlib
import json
import os
import plistlib
import pwd
import re
import runpy
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from http import client as http_client
from pathlib import Path

BASE = Path("/private/var/db/base-agent")
ROOT = Path("/private/var/db/base-agent-executor")
SOCK = BASE / "socket/service.sock"
RUNTIME = Path("/usr/local/libexec/base-agent")
DIGEST = "d84698c43511e9700fb57bf9815806b9d7f494395dd6855abc19430600171724"
INSTALLER_DIGEST = "022b99849251655156cdbd14a2daab5233923aa10b2660a06e5e1d8caac4d08e"
RELEASE = RUNTIME / DIGEST
LABEL = "com.layho.base-agent.executor.codex"
UNIT = Path("/Library/LaunchDaemons") / (LABEL + ".plist")
SERVICE_UNIT = Path("/Library/LaunchDaemons/com.layho.base-agent.plist")
SERVICE_DEFINITION = "deploy/agent_service/service/com.layho.base-agent.plist"
INSTALLER = Path("/usr/local/sbin/base-agent-install")
DOMAIN = "system/" + LABEL
AGENT = "codex-main"
EXECUTOR_NAME = "_basecodex"
SERVICE_NAME = "_baseagent"
SECRET_KEYS = ("state", "token", "config", "state_file", "preview_env", "preview_secret")
SECRET_PATHS = {
    "state": (BASE / "state", os.X_OK),
    "token": (BASE / "config/controller-token", os.R_OK),
    "config": (BASE / "config", os.X_OK),
    "state_file": (BASE / "state/state.sqlite3", os.R_OK),
    "preview_env": (Path("/Users/layho/web-app-init-base-env-preview/.env"), os.R_OK),
    "preview_secret": (Path("/Users/layho/web-app-init-base-env-preview/.base-preview.env"), os.R_OK),
}
SERVICE_PREFIXES = ("/private/var/db/base-agent", "/usr/local/libexec/base-agent", "/Library/LaunchDaemons")
UPDATE_ORDER = (
    "Review the service artifact digest and the fixed installer digest before running either as root.",
    "Replace /usr/local/sbin/base-agent-install only from that reviewed installer digest, and keep the previous installer for rollback.",
    "Run that fixed installer. It migrates the previous approved plist, restarts, and restores the previous release and definition if health fails.",
    "Install the executor only after current, known-good, and the migrated plist all match the pinned release.",
    "The launcher stops when the public release moves. Leave this pull request in draft until the publish gate.",
)

LAUNCHER = r'''import os, pwd, stat, re
from pathlib import Path
root = Path("/private/var/db/base-agent-executor")
runtime = Path("/usr/local/libexec/base-agent")
release = runtime / "__DIGEST__"
sock = "/private/var/db/base-agent/socket/service.sock"
use_group = __SETGROUPS__

def fail(message):
    raise SystemExit(message)

def protected(path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        fail("unsafe protected directory")

def load_token():
    fd = os.open(root / "executor-token", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077 or info.st_nlink != 1:
            fail("unsafe executor credential")
        token = handle.read(80).strip()
    if not re.fullmatch(rb"[A-Za-z0-9_-]{43}", token):
        fail("invalid executor credential")
    return token

def drop_and_exec(token):
    user = pwd.getpwnam("_basecodex")
    service = pwd.getpwnam("_baseagent")
    if not 400 <= user.pw_uid <= 499 or user.pw_dir != "/Users/_basecodex" or user.pw_uid == service.pw_uid:
        fail("unexpected executor identity")
    read_fd, write_fd = os.pipe()
    os.write(write_fd, token)
    os.close(write_fd)
    os.set_inheritable(read_fd, True)
    os.setgroups([service.pw_gid] if use_group else [])
    os.setgid(user.pw_gid)
    os.setuid(user.pw_uid)
    os.umask(0o077)
    denied = (
        os.geteuid() == user.pw_uid
        and not os.access("/private/var/db/base-agent/config/controller-token", os.R_OK)
        and not os.access("/private/var/db/base-agent/state", os.X_OK)
    )
    if not denied:
        fail("executor isolation failed")
    os.chdir(release)
    binary = "/opt/homebrew/bin/python3"
    argv = [binary, "-B", "-s", "-m", "deploy.agent_service.executor",
            "--socket", sock, "--token-fd", str(read_fd),
            "--workspace-root", user.pw_dir, "--binary", "/opt/homebrew/bin/codex",
            "--home", user.pw_dir, "--codex-home", user.pw_dir + "/.codex", "--vendor", "codex",
            "--watch"]
    os.execve(binary, argv, {"HOME": user.pw_dir, "PATH": "/opt/homebrew/bin:/usr/bin:/bin", "LANG": "en_US.UTF-8"})

if os.geteuid() != 0 or (runtime / "current").resolve() != release:
    fail("runtime changed; operator review required")
for directory in (root, runtime, release):
    protected(directory)
drop_and_exec(load_token())
'''


def secrets_denied(probe):
    try:
        return all(probe[key] is False for key in SECRET_KEYS)
    except KeyError:
        return False


def plan(model, steps, probe, executor_uid, service_gid):
    """Choose the next allowlisted directory permission from one dropped-privilege probe."""
    if "socket-write" in steps:
        return ("stop", "socket-write")
    if probe.get("error"):
        return ("stop", str(probe["error"]))
    if probe.get("uid") != executor_uid:
        return ("stop", "identity")
    groups = probe.get("groups") or []
    if model == "acl" and service_gid in groups:
        return ("stop", "identity")
    # setuid restores Directory Services groups. Absence of the service gid is the measured ACL path.
    if service_gid not in groups:
        if not secrets_denied(probe):
            return ("stop", "isolation")
        if probe.get("connect") is True:
            return ("use", "acl")
        if probe.get("errno") != "EACCES":
            return ("stop", probe.get("errno") or "unavailable")
        if "search" not in steps:
            return ("add-user-search",)
        return ("stop", "EACCES")
    if probe.get("connect") is True and secrets_denied(probe):
        return ("use", model)
    if not secrets_denied(probe):
        if model == "group" and not steps:
            return ("switch-acl",)
        return ("stop", "isolation")
    if probe.get("errno") != "EACCES":
        return ("stop", probe.get("errno") or "unavailable")
    if "search" not in steps:
        return ("add-search",)
    if model == "group":
        return ("switch-acl",)
    return ("stop", "EACCES")


def launcher_settings(model, steps):
    if "socket-write" in steps or model not in {"group", "acl"}:
        raise RuntimeError("socket inode ACL replay is not enabled")
    return {"setgroups": model == "group"}


def entries_added(before, after):
    return [item for item in after if item not in before]


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def run(args, check=True):
    return subprocess.run(args, check=check, capture_output=True, text=True, timeout=20)


def protected_script():
    path = Path(__file__).resolve()
    info = path.lstat()
    require(
        stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022,
        "installer must be a root-owned unwritable file",
    )


def acl_entries(path):
    completed = run(["/bin/ls", "-lde", str(path)])
    entries = []
    for line in completed.stdout.splitlines():
        text = line.strip()
        if text[:1].isdigit() and ": " in text:
            entries.append(text.split(": ", 1)[1])
    return entries


def add_ace(path, ace, added):
    current = acl_entries(path)
    if ace in current:
        return
    run(["/bin/chmod", "+a", ace, str(path)])
    new = entries_added(current, acl_entries(path))
    if not new:
        raise RuntimeError("socket access change was not applied")
    added.setdefault(str(path), []).extend(new)


def restore_modes(changed):
    errors = []
    for path, mode in reversed(changed):
        try:
            os.chmod(path, mode)
        except OSError:
            errors.append("mode")
    return errors


def remove_aces(added):
    errors = []
    for path, entries in added.items():
        for entry in reversed(entries):
            if run(["/bin/chmod", "-a", entry, path], check=False).returncode:
                errors.append("acl")
    return errors


def group_search(path, service_gid, changed):
    info = path.lstat()
    mode = stat.S_IMODE(info.st_mode)
    if info.st_gid != service_gid or mode & 0o010 or mode & 0o067:
        return False
    os.chmod(path, mode | 0o010)
    changed.append((str(path), mode))
    return True


def launcher_source(settings):
    if set(settings) != {"setgroups"}:
        raise RuntimeError("socket inode ACL replay is not enabled")
    source = (LAUNCHER
              .replace("__DIGEST__", DIGEST)
              .replace("__SETGROUPS__", "True" if settings["setgroups"] else "False"))
    compile(source, "launcher.py", "exec")
    return source


def service_path(path):
    text = os.path.abspath(str(path))
    return any(text == prefix or text.startswith(prefix + "/") for prefix in SERVICE_PREFIXES)


def socket_inode_ok(path):
    try:
        info = path.lstat()
    except OSError:
        return False
    return stat.S_ISSOCK(info.st_mode)


def bind_private_socket(path, umask_value):
    if os.path.lexists(path):
        raise RuntimeError("measurement socket already exists")
    handle = socket.socket(socket.AF_UNIX)
    previous = os.umask(umask_value)
    try:
        handle.bind(str(path))
    except OSError:
        handle.close()
        raise
    finally:
        os.umask(previous)
    if not socket_inode_ok(path):
        handle.close()
        raise RuntimeError("measurement socket was replaced")
    handle.listen(4)
    return handle


def try_connect(path):
    client = socket.socket(socket.AF_UNIX)
    client.settimeout(3)
    try:
        client.connect(str(path))
        return True, None
    except OSError as exc:
        return False, errno.errorcode.get(exc.errno or 0, "unavailable")
    finally:
        client.close()


def connect_and_exit(path):
    completed = subprocess.run(
        ["/usr/bin/python3", "-I", "-c",
         "import socket,sys\n"
         "s=socket.socket(socket.AF_UNIX)\n"
         "s.settimeout(3)\n"
         "s.connect(sys.argv[1])\n"
         "s.close()\n",
         str(path)],
        check=False, capture_output=True, timeout=10,
    )
    return completed.returncode == 0


def measurement_directory_ok(root):
    parent = Path(os.path.realpath(str(root.parent)))
    socket_name = str(root / "service.sock")
    if service_path(root) or service_path(parent) or root.is_symlink() or len(socket_name) > 100:
        return False
    if not root.exists():
        return True
    info = root.lstat()
    return (
        stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid()
        and stat.S_IMODE(info.st_mode) == 0o700
    )


def measure_directory_model(root=None):
    """Measure a private directory socket. Root bypasses this denial, so callers drop first."""
    if os.geteuid() == 0:
        raise RuntimeError("measurement refused for root")
    created = None
    if root is None:
        created = Path(tempfile.mkdtemp(prefix="ba-m.", dir="/tmp"))
        os.chmod(created, 0o700)
        root = created
    if not measurement_directory_ok(root):
        raise RuntimeError("measurement refused on a service path")
    if not root.exists():
        root.mkdir(mode=0o700)
        os.chmod(root, 0o700)
        if not measurement_directory_ok(root):
            raise RuntimeError("measurement identity")
    opened = []
    listener = None
    result = {
        "uid": os.geteuid(), "gid": os.getegid(),
        "recreated": False, "permission_denied": False,
        "replaced_object_refused": False, "recovered_after_exit": False,
    }
    sock_path = root / "service.sock"
    try:
        listener = bind_private_socket(sock_path, 0o777)
        opened.append(listener)
        connected, reason = try_connect(sock_path)
        mode_denied = (not connected) and reason == "EACCES" and socket_inode_ok(sock_path)
        listener.close()
        listener = None
        sock_path.unlink()
        listener = bind_private_socket(sock_path, 0o077)
        opened.append(listener)
        first = sock_path.lstat().st_ino
        connected, _reason = try_connect(sock_path)
        if not connected:
            return result
        previous = root / "previous.sock"
        sock_path.rename(previous)
        replacement = bind_private_socket(sock_path, 0o077)
        opened.append(replacement)
        second = sock_path.lstat()
        connected, _reason = try_connect(sock_path)
        result["recreated"] = (
            second.st_ino != first and socket_inode_ok(previous) and socket_inode_ok(sock_path) and connected
        )
        listener.close()
        listener = replacement
        previous.unlink()
        os.chmod(root, 0o000)
        try:
            connected, reason = try_connect(sock_path)
        finally:
            os.chmod(root, 0o700)
        result["permission_denied"] = mode_denied and (not connected) and reason == "EACCES"
        listener.close()
        listener = None
        held = root / "held.sock"
        sock_path.rename(held)
        sock_path.symlink_to(held.name)
        link_refused = not socket_inode_ok(sock_path)
        sock_path.unlink()
        sock_path.write_bytes(b"replaced")
        file_refused = not socket_inode_ok(sock_path)
        sock_path.unlink()
        held.rename(sock_path)
        result["replaced_object_refused"] = link_refused and file_refused and socket_inode_ok(sock_path)
        sock_path.unlink()
        listener = bind_private_socket(sock_path, 0o077)
        opened.append(listener)
        exited = connect_and_exit(sock_path)
        connected, _reason = try_connect(sock_path)
        result["recovered_after_exit"] = exited and connected
        return result
    finally:
        for handle in opened:
            handle.close()
        try:
            os.chmod(root, 0o700)
        except OSError:
            pass
        if created is not None and not service_path(created):
            shutil.rmtree(created, ignore_errors=True)


def access_report(measurement):
    keys = ("recreated", "permission_denied", "replaced_object_refused", "recovered_after_exit")
    uid = measurement.get("uid")
    gid = measurement.get("gid")
    identity_ok = isinstance(uid, int) and isinstance(gid, int) and uid > 0 and gid > 0
    passed = identity_ok and all(measurement.get(key) is True for key in keys)
    return {
        "production_service": "not-measured",
        "directory_model": "measured" if passed else "failed",
        "uid": uid if isinstance(uid, int) else None,
        "gid": gid if isinstance(gid, int) else None,
        "recreated": bool(measurement.get("recreated")),
        "permission_denied": bool(measurement.get("permission_denied")),
        "replaced_object_refused": bool(measurement.get("replaced_object_refused")),
        "recovered_after_exit": bool(measurement.get("recovered_after_exit")),
    }


def require_operator(user):
    try:
        service = pwd.getpwnam(SERVICE_NAME)
        executor = pwd.getpwnam(EXECUTOR_NAME)
    except KeyError:
        raise RuntimeError("measurement identity") from None
    require(
        user.pw_name == "layho" and user.pw_uid > 0 and user.pw_gid > 0
        and user.pw_uid not in (service.pw_uid, executor.pw_uid),
        "measurement identity",
    )


def drop_privileges(user):
    """Drop to the operator. Root can connect through a mode-000 socket, so it cannot measure."""
    require_operator(user)
    if os.geteuid() == 0:
        os.setgroups([])
    elif os.geteuid() != user.pw_uid:
        raise RuntimeError("measurement identity")
    os.setgid(user.pw_gid)
    os.setuid(user.pw_uid)
    if os.geteuid() != user.pw_uid or os.getegid() != user.pw_gid or os.geteuid() == 0 or os.getegid() == 0:
        raise RuntimeError("measurement identity")
    os.umask(0o077)
    os.environ.clear()
    os.environ["PATH"] = "/usr/bin:/bin"
    os.environ["LANG"] = "en_US.UTF-8"


def dropped_measurement(user, work):
    read_fd, write_fd = os.pipe()
    pid = os.fork()
    if pid == 0:
        try:
            os.close(read_fd)
            drop_privileges(user)
            encoded = json.dumps(measure_directory_model(work)).encode()
            if len(encoded) > 4096:
                os._exit(1)
            os.write(write_fd, encoded)
            os.close(write_fd)
            os._exit(0)
        except BaseException:
            os._exit(1)
    os.close(write_fd)
    chunks = []
    try:
        while sum(len(item) for item in chunks) <= 4096:
            piece = os.read(read_fd, 4096)
            if not piece:
                break
            chunks.append(piece)
    finally:
        os.close(read_fd)
    _pid, status = os.waitpid(pid, 0)
    require(os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0, "measurement identity")
    payload = b"".join(chunks)
    require(0 < len(payload) <= 4096, "measurement identity")
    try:
        report = json.loads(payload.decode())
    except ValueError:
        raise RuntimeError("measurement identity") from None
    require(isinstance(report, dict), "measurement identity")
    require(report.get("uid") == user.pw_uid and report.get("gid") == user.pw_gid, "measurement identity")
    return report


def measure_for_install(user):
    require_operator(user)
    if os.geteuid() not in (0, user.pw_uid):
        raise RuntimeError("measurement identity")
    work = Path(tempfile.mkdtemp(prefix="ba-m.", dir="/tmp"))
    try:
        info = work.lstat()
        if info.st_uid != user.pw_uid or info.st_gid != user.pw_gid:
            os.chown(work, user.pw_uid, user.pw_gid)
        os.chmod(work, 0o700)
        if service_path(work) or len(str(work / "service.sock")) > 100:
            raise RuntimeError("measurement refused on a service path")
        return access_report(dropped_measurement(user, work))
    finally:
        try:
            os.chmod(work, 0o700)
        except OSError:
            pass
        if not service_path(work):
            shutil.rmtree(work, ignore_errors=True)


def loaded():
    return run(["/bin/launchctl", "print", DOMAIN], check=False).returncode == 0


def private_file(path, uid, mode):
    info = path.lstat()
    require(
        stat.S_ISREG(info.st_mode) and info.st_uid == uid and info.st_nlink == 1
        and stat.S_IMODE(info.st_mode) == mode,
        "unsafe private file",
    )


def write_private(path, body, mode):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    with os.fdopen(fd, "wb") as handle:
        os.fchmod(handle.fileno(), mode)
        handle.write(body)
        handle.flush()
        os.fsync(handle.fileno())


def retain(path):
    if not path.exists():
        return
    candidate = path.with_name(path.name + ".retained")
    suffix = 1
    while candidate.exists():
        candidate = path.with_name(path.name + ".retained-" + str(suffix))
        suffix += 1
    path.rename(candidate)


class Connection(http_client.HTTPConnection):
    def __init__(self):
        super().__init__("localhost", timeout=10)

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(10)
        self.sock.connect(str(SOCK))


def api(controller, route, data=None):
    connection = Connection()
    try:
        connection.request(
            "GET" if data is None else "POST", "/v1/" + route,
            None if data is None else json.dumps(data),
            {"Authorization": "Bearer " + controller, "Content-Type": "application/json"},
        )
        reply = connection.getresponse()
        value = json.loads(reply.read(1024 * 1024))
        require(reply.status == 200, "API " + route + " HTTP " + str(reply.status))
        return value
    finally:
        connection.close()


def presence(agent):
    database = BASE / "state/state.sqlite3"
    with sqlite3.connect("file:" + str(database) + "?mode=ro", uri=True, timeout=5) as db:
        row = db.execute("SELECT seen FROM executor_presence WHERE agent=?", (agent,)).fetchone()
    return row[0] if row else 0


def run_probe(model, executor, service):
    info = SOCK.lstat()
    if model == "group":
        os.setgroups([service.pw_gid])
    else:
        os.setgroups([])
    after_setgroups = sorted(set(os.getgroups()))
    os.setgid(executor.pw_gid)
    after_setgid = sorted(set(os.getgroups()))
    os.setuid(executor.pw_uid)
    report = {
        "model": model, "uid": os.geteuid(), "gid": os.getegid(),
        "groups": sorted(set(os.getgroups())),
        "groups_after_setgroups": after_setgroups,
        "groups_after_setgid": after_setgid,
        "socket_mode": oct(stat.S_IMODE(info.st_mode)),
        "socket_uid": info.st_uid, "socket_gid": info.st_gid,
        "connect": False, "errno": None,
    }
    for key, (path, bit) in SECRET_PATHS.items():
        report[key] = bool(os.access(path, bit))
    probe = socket.socket(socket.AF_UNIX)
    probe.settimeout(3)
    try:
        probe.connect(str(SOCK))
        report["connect"] = True
    except OSError as exc:
        report["errno"] = errno.errorcode.get(exc.errno or 0, "unavailable")
    finally:
        probe.close()
    print(json.dumps(report, sort_keys=True), flush=True)


def probe(model):
    completed = run([
        "/usr/bin/python3", "-I", str(Path(__file__).resolve()), "--probe", model,
    ], check=False)
    if completed.returncode or not completed.stdout.strip():
        return {"model": model, "error": "probe", "status": completed.returncode}
    try:
        return json.loads(completed.stdout.strip().splitlines()[-1])
    except ValueError:
        return {"model": model, "error": "probe"}


def add_user_search(added):
    add_ace(BASE, "user:_basecodex allow search", added)
    add_ace(SOCK.parent, "user:_basecodex allow search", added)


def add_search(service_gid, added, changed):
    group_search(SOCK.parent, service_gid, changed)
    add_user_search(added)


def require_pinned_installer(path, expected):
    info = path.lstat()
    require(
        stat.S_ISREG(info.st_mode) and not stat.S_ISLNK(info.st_mode) and info.st_nlink == 1
        and info.st_uid == 0 and not info.st_mode & 0o022,
        "unexpected installer",
    )
    require(hashlib.sha256(path.read_bytes()).hexdigest() == expected, "unexpected installer")


def require_migrated_definition(release, unit_bytes, public_profile=None):
    template = (release / SERVICE_DEFINITION).read_bytes()
    try:
        live = plistlib.loads(unit_bytes)
        args = live["ProgramArguments"]
        host = args[args.index("--host") + 1]
        writer = args[args.index("--socket-writer") + 1]
    except (plistlib.InvalidFileException, ValueError, KeyError, TypeError, IndexError):
        raise RuntimeError("service definition was not migrated by the installer") from None
    require(
        re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}", str(host)) and writer == EXECUTOR_NAME,
        "service definition was not migrated by the installer",
    )
    approved = template.replace(b"__HOST_ID__", host.encode())
    expected = (approved,) if public_profile is None else (approved, public_profile(approved))
    require(unit_bytes in expected and b"file_inherit" not in unit_bytes,
            "service definition was not migrated by the installer")


def install():
    protected_script()
    require(os.geteuid() == 0 and os.uname().sysname == "Darwin", "authorized Mac operator required")
    require(os.environ.get("SUDO_USER") == "layho", "authorized Mac operator required")
    operator = pwd.getpwnam(os.environ["SUDO_USER"])
    require_operator(operator)
    executor = pwd.getpwnam(EXECUTOR_NAME)
    service = pwd.getpwnam(SERVICE_NAME)
    require(400 <= executor.pw_uid <= 499 and executor.pw_dir == "/Users/_basecodex", "unexpected identity")
    require(executor.pw_uid != service.pw_uid, "unexpected identity")
    require((RUNTIME / "current").resolve() == RELEASE and (RUNTIME / "known-good").resolve() == RELEASE,
            "unexpected release")
    require_pinned_installer(INSTALLER, INSTALLER_DIGEST)
    profile = runpy.run_path(str(INSTALLER))["public_preview_definition"]
    require_migrated_definition(RELEASE, SERVICE_UNIT.read_bytes(), profile)
    require(not UNIT.exists() and not loaded(), "existing executor service; review first")
    for directory in (Path("/private/var/db"), Path("/Library/LaunchDaemons"), RUNTIME, RELEASE):
        info = directory.lstat()
        require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022,
                "unsafe parent")
    for directory in (Path(executor.pw_dir), Path(executor.pw_dir) / ".codex"):
        info = directory.lstat()
        require(stat.S_ISDIR(info.st_mode) and info.st_uid == executor.pw_uid
                and stat.S_IMODE(info.st_mode) == 0o700, "unsafe executor home")
    info = SOCK.lstat()
    require(stat.S_ISSOCK(info.st_mode) and info.st_uid == service.pw_uid and info.st_gid == service.pw_gid,
            "unexpected socket identity")
    private_file(BASE / "config/controller-token", service.pw_uid, 0o600)
    if ROOT.exists():
        root_info = ROOT.lstat()
        require(stat.S_ISDIR(root_info.st_mode) and not ROOT.is_symlink() and root_info.st_uid == 0
                and stat.S_IMODE(root_info.st_mode) == 0o700, "unexpected executor directory")
        require(not (ROOT / "executor-token").exists(), "existing executor credential file; review first")
    survival = measure_for_install(operator)
    if survival["directory_model"] != "measured":
        print(json.dumps({
            "release": DIGEST, "result": "FAIL", "restart_survival": survival,
            "upgrade_behavior": "launcher stops when the public release digest changes",
            "update_order": list(UPDATE_ORDER),
        }, sort_keys=True), flush=True)
        raise RuntimeError("directory access model was not measured")
    controller = (BASE / "config/controller-token").read_text(encoding="ascii").strip()
    pool = api(controller, "pool")
    require(not pool["applications"] and not pool["grants"] and not pool["sources"],
            "applications already configured; stop")
    agent = next(item for item in pool["agents"] if item["id"] == AGENT)
    require(not agent["enabled"] and agent["vendor"] == "codex", "unexpected agent state")
    with sqlite3.connect("file:" + str(BASE / "state/state.sqlite3") + "?mode=ro", uri=True, timeout=5) as db:
        require(not db.execute("SELECT 1 FROM executor_credentials WHERE agent=?", (AGENT,)).fetchone(),
                "existing credential")
        require(not db.execute("SELECT 1 FROM executions WHERE state IN ('pending','leased')").fetchone(),
                "existing executions")
    config = {key: agent[key] for key in ("vendor", "account", "model", "effort")}
    config["agent"] = AGENT

    added, changed, probes = {}, [], []
    model, steps = "group", set()
    chosen = None
    try:
        for _ in range(6):
            observed = probe(model)
            probes.append({key: observed.get(key) for key in (
                "model", "uid", "gid", "groups", "connect", "errno", "error", "socket_mode",
                "socket_uid", "socket_gid", *SECRET_KEYS,
            )})
            action = plan(model, steps, observed, executor.pw_uid, service.pw_gid)
            if action[0] == "use":
                chosen = action[1]
                break
            if action[0] == "add-user-search":
                add_user_search(added)
                steps.add("search")
            elif action[0] == "add-search":
                add_search(service.pw_gid, added, changed)
                steps.add("search")
            elif action[0] == "switch-acl":
                model = "acl"
            else:
                break
    except BaseException:
        remove_aces(added)
        restore_modes(changed)
        raise
    report = {
        "release": DIGEST, "model": chosen, "steps": sorted(steps), "probes": probes,
        "restart_survival": survival,
        "upgrade_behavior": "launcher stops when the public release digest changes",
        "update_order": list(UPDATE_ORDER),
    }
    if chosen is None:
        report["result"] = "FAIL"
        report["cleanup"] = remove_aces(added) + restore_modes(changed)
        print(json.dumps(report, sort_keys=True), flush=True)
        raise RuntimeError("no isolated IPC path")

    settings = launcher_settings(chosen, steps)
    source = launcher_source(settings)
    os.umask(0o077)
    if not ROOT.exists():
        ROOT.mkdir(mode=0o700)
    provisioned = False
    try:
        token = api(controller, "execution/credential", {"agent": AGENT, "enabled": True})["token"]
        require(isinstance(token, str) and re.fullmatch(r"[A-Za-z0-9_-]{43}", token), "invalid issued token")
        provisioned = True
        retain(ROOT / "launcher.py")
        write_private(ROOT / "executor-token", (token + "\n").encode(), 0o600)
        write_private(ROOT / "launcher.py", source.encode(), 0o500)
        plist = {
            "Label": LABEL,
            "ProgramArguments": ["/usr/bin/python3", "-I", str(ROOT / "launcher.py")],
            "WorkingDirectory": "/", "RunAtLoad": True, "KeepAlive": True, "ThrottleInterval": 10,
            "StandardOutPath": str(ROOT / "service.out.log"),
            "StandardErrorPath": str(ROOT / "service.err.log"),
        }
        write_private(UNIT, plistlib.dumps(plist), 0o644)
        run(["/usr/bin/plutil", "-lint", str(UNIT)])
        old = presence(AGENT)
        api(controller, "resources", dict(config, enabled=True))
        run(["/bin/launchctl", "bootstrap", "system", str(UNIT)])
        for _ in range(30):
            time.sleep(1)
            if presence(AGENT) > old and loaded():
                break
        else:
            raise RuntimeError("no new executor heartbeat")
        require(not api(controller, "pool")["grants"], "unexpected grant")
        final = probe(chosen)
        probes.append({key: final.get(key) for key in ("model", "connect", "errno", *SECRET_KEYS)})
        require(final.get("connect") is True and secrets_denied(final), "executor isolation failed after start")
        report.update(result="PASS", probes=probes, grants=0)
        print(json.dumps(report, sort_keys=True), flush=True)
        print("PASS: persistent Codex idle executor; no project grants")
    except BaseException:
        errors = []
        if provisioned:
            for route, data in (
                ("resources", dict(config, enabled=False)),
                ("execution/credential", {"agent": AGENT, "enabled": False}),
            ):
                try:
                    api(controller, route, data)
                except Exception:
                    errors.append(route)
            if loaded():
                run(["/bin/launchctl", "bootout", DOMAIN], check=False)
            if loaded():
                errors.append("executor still loaded")
            elif UNIT.exists():
                UNIT.unlink()
            token_path = ROOT / "executor-token"
            if token_path.exists():
                token_path.unlink()
        errors.extend(remove_aces(added))
        errors.extend(restore_modes(changed))
        report.update(result="FAIL", cleanup=errors)
        print(json.dumps(report, sort_keys=True), flush=True)
        raise


def main(argv):
    if argv[:1] == ["--probe"]:
        protected_script()
        require(len(argv) == 2 and argv[1] in {"group", "acl"}, "unknown probe")
        run_probe(argv[1], pwd.getpwnam(EXECUTOR_NAME), pwd.getpwnam(SERVICE_NAME))
        return
    try:
        install()
    except RuntimeError as error:
        raise SystemExit("Agent Service executor installation failed: " + str(error)) from None
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError, KeyError):
        raise SystemExit("Agent Service executor installation failed") from None


if __name__ == "__main__":
    main(sys.argv[1:])
