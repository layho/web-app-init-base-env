"""Measure Darwin IPC credentials against an isomorphic socket.

This process does not install a service, edit launchd, read credentials, or
change /private/var/db/base-agent. It stats the live socket, then measures
inside a root-owned private directory. The service identity receives search
on that directory and owns only the inner measurement directory.
"""

import errno
import json
import os
import pwd
import socket
import stat
import subprocess
import tempfile
from pathlib import Path

EXECUTOR_NAME = "_basecodex"
SERVICE_NAME = "_baseagent"
PRODUCTION_SOCKET = Path("/private/var/db/base-agent/socket/service.sock")
SERVICE_PREFIXES = ("/private/var/db/base-agent", "/usr/local/libexec/base-agent", "/Library/LaunchDaemons")
WRITER_ACE = "user:_basecodex allow write"


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def service_path(path):
    text = os.path.abspath(str(path))
    return any(text == prefix or text.startswith(prefix + "/") for prefix in SERVICE_PREFIXES)


def directory_groups(name):
    completed = subprocess.run(["/usr/bin/id", "-G", name], check=True, capture_output=True, text=True, timeout=10)
    return [int(item) for item in completed.stdout.split()]


def aces(path):
    completed = subprocess.run(["/bin/ls", "-led", str(path)], check=False, capture_output=True, text=True, timeout=10)
    entries = []
    for line in completed.stdout.splitlines():
        text = line.strip()
        if text[:1].isdigit() and ": " in text:
            entries.append(text.split(": ", 1)[1])
    return entries


def production_socket():
    try:
        info = PRODUCTION_SOCKET.lstat()
    except OSError as exc:
        return {"errno": errno.errorcode.get(exc.errno or 0, "unavailable")}
    return {
        "socket": stat.S_ISSOCK(info.st_mode),
        "mode": oct(stat.S_IMODE(info.st_mode)),
        "uid": info.st_uid,
        "gid": info.st_gid,
    }


def capture(write_fd, payload):
    encoded = json.dumps(payload).encode()
    require(len(encoded) <= 4096, "measurement output exceeded the limit")
    os.write(write_fd, encoded)
    os.close(write_fd)


def credential_stages(executor, service):
    read_fd, write_fd = os.pipe()
    pid = os.fork()
    if pid == 0:
        try:
            os.close(read_fd)
            os.setgroups([service.pw_gid])
            after_setgroups = sorted(set(os.getgroups()))
            os.setgid(executor.pw_gid)
            after_setgid = sorted(set(os.getgroups()))
            os.setuid(executor.pw_uid)
            capture(write_fd, {
                "uid": os.geteuid(), "gid": os.getegid(),
                "after_setgroups": after_setgroups,
                "after_setgid": after_setgid,
                "after_setuid": sorted(set(os.getgroups())),
            })
            os._exit(0)
        except BaseException:
            os._exit(1)
    os.close(write_fd)
    payload = os.read(read_fd, 4096)
    os.close(read_fd)
    _pid, status = os.waitpid(pid, 0)
    require(os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0, "credential stage failed")
    return json.loads(payload.decode())


def connect_as_executor(executor, service, path):
    read_fd, write_fd = os.pipe()
    pid = os.fork()
    if pid == 0:
        try:
            os.close(read_fd)
            close_inherited({write_fd})
            os.setgroups([service.pw_gid])
            os.setgid(executor.pw_gid)
            os.setuid(executor.pw_uid)
            info = path.lstat()
            outcome = "refused"
            if stat.S_ISSOCK(info.st_mode) and info.st_uid == service.pw_uid and info.st_gid == service.pw_gid:
                client = socket.socket(socket.AF_UNIX)
                client.settimeout(3)
                try:
                    client.connect(str(path))
                    outcome = "ok"
                except OSError as exc:
                    outcome = errno.errorcode.get(exc.errno or 0, "unavailable")
                finally:
                    client.close()
            capture(write_fd, {
                "uid": os.geteuid(), "gid": os.getegid(),
                "groups": sorted(set(os.getgroups())),
                "connect": outcome,
            })
            os._exit(0)
        except BaseException:
            os._exit(1)
    os.close(write_fd)
    payload = os.read(read_fd, 4096)
    os.close(read_fd)
    _pid, status = os.waitpid(pid, 0)
    require(os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0, "executor connect failed")
    return json.loads(payload.decode())


def write_message(write_fd, payload):
    encoded = json.dumps(payload).encode() + b"\n"
    require(len(encoded) <= 4096, "measurement output exceeded the limit")
    os.write(write_fd, encoded)


def read_message(read_fd):
    data = b""
    while b"\n" not in data and len(data) < 8192:
        piece = os.read(read_fd, 4096)
        if not piece:
            break
        data += piece
    require(b"\n" in data, "service listener did not report")
    return json.loads(data.split(b"\n", 1)[0].decode())


def listener_status(path, lock):
    info = path.lstat()
    return {
        "uid": os.geteuid(), "gid": os.getegid(),
        "groups": sorted(set(os.getgroups())), "inode": info.st_ino,
        "mode": oct(stat.S_IMODE(info.st_mode)),
        "socket_uid": info.st_uid, "socket_gid": info.st_gid,
        "socket_aces": aces(path), "lock_aces": aces(lock),
    }


def close_inherited(keep):
    for fd in range(3, 256):
        if fd in keep:
            continue
        try:
            os.close(fd)
        except OSError:
            pass


def drop_service(service):
    os.setgroups([])
    os.setgid(service.pw_gid)
    os.setuid(service.pw_uid)
    groups = set(os.getgroups())
    if (os.getuid() != service.pw_uid or os.geteuid() != service.pw_uid
            or os.getgid() != service.pw_gid or os.getegid() != service.pw_gid
            or os.geteuid() == 0 or 0 in groups):
        os._exit(2)


def service_identity(status, service):
    require(status["uid"] == service.pw_uid and status["gid"] == service.pw_gid
            and 0 not in status["groups"], "service identity")


def spawn_listener(service, path, grant_fd, grant_now):
    read_fd, write_fd = os.pipe()
    pid = os.fork()
    if pid == 0:
        try:
            os.close(read_fd)
            keep = {write_fd}
            if not grant_now:
                keep.add(grant_fd)
            close_inherited(keep)
            drop_service(service)
            if os.path.lexists(path):
                os.unlink(path)
            listener = socket.socket(socket.AF_UNIX)
            listener.bind(str(path))
            os.chmod(path, 0o660)
            lock = path.with_name(path.name + ".lock")
            if os.path.lexists(lock):
                os.unlink(lock)
            lock_fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            os.close(lock_fd)
            if grant_now:
                result = subprocess.run(
                    ["/bin/chmod", "+a", WRITER_ACE, str(path)],
                    check=False, capture_output=True, text=True, timeout=10,
                )
                if result.returncode:
                    os._exit(3)
            listener.listen(16)
            write_message(write_fd, listener_status(path, lock))
            if not grant_now:
                command = os.read(grant_fd, 1)
                if command == b"g":
                    result = subprocess.run(
                        ["/bin/chmod", "+a", WRITER_ACE, str(path)],
                        check=False, capture_output=True, text=True, timeout=10,
                    )
                    if result.returncode:
                        os._exit(3)
                write_message(write_fd, listener_status(path, lock))
            while True:
                try:
                    connection, _address = listener.accept()
                    connection.close()
                except OSError:
                    os._exit(0)
        except BaseException:
            os._exit(1)
    os.close(write_fd)
    try:
        ready = read_message(read_fd)
    except BaseException:
        os.close(read_fd)
        try:
            os.kill(pid, 15)
        except OSError:
            pass
        _pid, status = os.waitpid(pid, 0)
        code = os.WEXITSTATUS(status) if os.WIFEXITED(status) else "signal"
        raise RuntimeError("service listener exited %s" % code)
    return pid, read_fd, ready


def stop_listener(pid):
    try:
        os.kill(pid, 15)
    except OSError:
        return
    os.waitpid(pid, 0)


def safe_user(name):
    if not name or len(name) > 32 or not (name[0].isalpha() or name[0] == "_"):
        return False
    return all(ch.isalnum() or ch == "_" for ch in name)


def same_directory(path, dir_fd):
    current = os.lstat(path)
    held = os.fstat(dir_fd)
    require(not stat.S_ISLNK(current.st_mode) and stat.S_ISDIR(current.st_mode)
            and stat.S_ISDIR(held.st_mode) and current.st_dev == held.st_dev
            and current.st_ino == held.st_ino and current.st_uid == held.st_uid,
            "measurement directory changed")
    return held


def grant_search(path, dir_fd, user):
    require(safe_user(user), "search grant refused")
    same_directory(path, dir_fd)
    result = subprocess.run(
        ["/bin/chmod", "+a", "user:" + user + " allow search", str(path)],
        check=False, capture_output=True, text=True, timeout=10,
    )
    require(result.returncode == 0, "private directory search grant failed")
    expect = "user:" + user + " allow search"
    entries = aces(path)
    require(expect in entries and all(
        "inherit" not in entry and "write" not in entry and "delete" not in entry for entry in entries
    ), "search grant widened")


def clear_acl(path, dir_fd):
    same_directory(path, dir_fd)
    result = subprocess.run(["/bin/chmod", "-N", str(path)], check=False, capture_output=True, text=True, timeout=10)
    require(result.returncode == 0, "private directory acl reset failed")


def purge(dir_fd):
    for name in os.listdir(dir_fd):
        if name in (".", "..") or "/" in name:
            continue
        info = os.lstat(name, dir_fd=dir_fd)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            os.unlink(name, dir_fd=dir_fd)
            continue
        child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
        try:
            purge(child)
        finally:
            os.close(child)
        os.rmdir(name, dir_fd=dir_fd)


def remove_outer(outer, outer_fd):
    if outer is None or outer_fd is None or outer.parent != Path("/private/tmp") or "/" in outer.name:
        return
    if not outer.name.startswith("ba-ipc."):
        return
    try:
        held = os.fstat(outer_fd)
        if not stat.S_ISDIR(held.st_mode) or held.st_uid != 0:
            return
        purge(outer_fd)
        parent = os.open("/private/tmp", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            probe = os.open(outer.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            try:
                current = os.fstat(probe)
            finally:
                os.close(probe)
            if (stat.S_ISDIR(current.st_mode) and current.st_uid == 0
                    and current.st_dev == held.st_dev and current.st_ino == held.st_ino):
                os.rmdir(outer.name, dir_fd=parent)
        finally:
            os.close(parent)
    except OSError:
        return


def isomorphic(executor, service):
    outer = None
    outer_fd = None
    first_pid = None
    second_pid = None
    report_fd = None
    try:
        outer = Path(tempfile.mkdtemp(prefix="ba-ipc.", dir="/private/tmp"))
        require(outer.parent == Path("/private/tmp") and outer.name.startswith("ba-ipc.")
                and not service_path(outer), "measurement refused on a service path")
        outer_fd = os.open(outer, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        info = os.fstat(outer_fd)
        require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0
                and (stat.S_IMODE(info.st_mode) & 0o022) == 0, "measurement directory is writable")
        os.fchmod(outer_fd, 0o700)
        clear_acl(outer, outer_fd)
        grant_search(outer, outer_fd, service.pw_name)
        grant_search(outer, outer_fd, executor.pw_name)
        held_outer = os.fstat(outer_fd)
        require(held_outer.st_uid == 0 and stat.S_IMODE(held_outer.st_mode) == 0o700,
                "measurement directory is writable")
        inner = outer / "m"
        os.mkdir(inner, 0o700)
        inner_fd = os.open(inner, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fchown(inner_fd, service.pw_uid, service.pw_gid)
            os.fchmod(inner_fd, 0o700)
            inner_info = os.fstat(inner_fd)
            require(stat.S_ISDIR(inner_info.st_mode) and inner_info.st_uid == service.pw_uid
                    and inner_info.st_gid == service.pw_gid and stat.S_IMODE(inner_info.st_mode) == 0o700,
                    "measurement directory changed")
            clear_acl(inner, inner_fd)
            grant_search(inner, inner_fd, executor.pw_name)
        finally:
            os.close(inner_fd)
        path = inner / "service.sock"
        require(len(str(path)) < 104, "socket path too long")
        grant_read, grant_write = os.pipe()
        report = None
        try:
            first_pid, report_fd, ready = spawn_listener(service, path, grant_read, False)
            os.close(grant_read)
            grant_read = None
            service_identity(ready, service)
            denied = connect_as_executor(executor, service, path)
            os.write(grant_write, b"g")
            os.close(grant_write)
            grant_write = None
            granted_status = read_message(report_fd)
            os.close(report_fd)
            report_fd = None
            service_identity(granted_status, service)
            granted = connect_as_executor(executor, service, path)
            held = inner / "held.sock"
            os.rename(path, held)
            held_info = held.lstat()
            require(stat.S_ISSOCK(held_info.st_mode) and held_info.st_ino == ready["inode"], "held socket changed")
            second_pid, report_fd, recreated = spawn_listener(service, path, None, True)
            os.close(report_fd)
            report_fd = None
            service_identity(recreated, service)
            reconnected = connect_as_executor(executor, service, path)
            still_held = held.lstat()
            report = {
                "listener_uid": ready["uid"],
                "listener_gid": ready["gid"],
                "listener_groups": ready["groups"],
                "socket_mode": ready["mode"],
                "socket_uid": ready["socket_uid"],
                "socket_gid": ready["socket_gid"],
                "before_grant": denied,
                "owner_grant": granted_status,
                "same_inode_after_owner_grant": granted,
                "same_inode": granted_status["inode"] == ready["inode"],
                "held_inode": still_held.st_ino,
                "recreated_inode": recreated["inode"],
                "inode_changed": stat.S_ISSOCK(still_held.st_mode) and recreated["inode"] != still_held.st_ino,
                "after_recreation": reconnected,
                "lock_has_writer": (
                    WRITER_ACE in granted_status["lock_aces"] or WRITER_ACE in recreated["lock_aces"]
                ),
            }
        finally:
            if grant_read is not None:
                os.close(grant_read)
            if grant_write is not None:
                os.close(grant_write)
        return report
    finally:
        if second_pid is not None:
            stop_listener(second_pid)
        if first_pid is not None:
            stop_listener(first_pid)
        if report_fd is not None:
            os.close(report_fd)
        remove_outer(outer, outer_fd)
        if outer_fd is not None:
            os.close(outer_fd)


def main():
    require(os.geteuid() == 0 and os.uname().sysname == "Darwin", "root measurement required")
    require(os.environ.get("SUDO_USER") == "layho", "authorized Mac operator required")
    executor = pwd.getpwnam(EXECUTOR_NAME)
    service = pwd.getpwnam(SERVICE_NAME)
    require(executor.pw_uid == 498 and service.pw_uid == 499, "unexpected host identity")
    require(executor.pw_uid != service.pw_uid, "unexpected host identity")
    report = {
        "kind": "ipc-access-measurement",
        "production_changes": False,
        "executor_directory_groups": directory_groups(EXECUTOR_NAME),
        "service_directory_groups": directory_groups(SERVICE_NAME),
        "production_socket": production_socket(),
        "credential_stages": credential_stages(executor, service),
        "isomorphic": isomorphic(executor, service),
    }
    print(json.dumps(report, sort_keys=True), flush=True)


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as error:
        raise SystemExit("IPC access measurement failed: " + str(error)) from None
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError, KeyError):
        raise SystemExit("IPC access measurement failed") from None
