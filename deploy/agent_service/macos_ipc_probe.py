"""Measure Darwin IPC credentials against an isomorphic socket.

This process does not install a service, edit launchd, read credentials, or
change /private/var/db/base-agent. It only stats the live socket, then creates
a private directory owned by the real service uid.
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
    completed = subprocess.run(["/bin/ls", "-le", str(path)], check=False, capture_output=True, text=True, timeout=10)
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
        "uid": os.geteuid(), "inode": info.st_ino,
        "mode": oct(stat.S_IMODE(info.st_mode)),
        "socket_uid": info.st_uid, "socket_gid": info.st_gid,
        "socket_aces": aces(path), "lock_aces": aces(lock),
    }


def spawn_listener(service, path, grant_fd, grant_now):
    read_fd, write_fd = os.pipe()
    pid = os.fork()
    if pid == 0:
        try:
            os.close(read_fd)
            os.setgid(service.pw_gid)
            os.setuid(service.pw_uid)
            if os.geteuid() != service.pw_uid:
                os._exit(2)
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
        os.kill(pid, 15)
        os.waitpid(pid, 0)
        os.close(read_fd)
        raise
    return pid, read_fd, ready


def stop_listener(pid):
    try:
        os.kill(pid, 15)
    except OSError:
        return
    os.waitpid(pid, 0)


def isomorphic(executor, service):
    work = Path(tempfile.mkdtemp(prefix="ba-ipc.", dir="/tmp"))
    os.chmod(work, 0o700)
    listener_pid = None
    report_fd = None
    try:
        require(not service_path(work), "measurement refused on a service path")
        os.chown(work, service.pw_uid, service.pw_gid)
        os.chmod(work, 0o700)
        search = subprocess.run(
            ["/bin/chmod", "+a", "user:_basecodex allow search", str(work)],
            check=False, capture_output=True, text=True, timeout=10,
        )
        require(search.returncode == 0, "private directory search grant failed")
        path = work / "service.sock"
        grant_read, grant_write = os.pipe()
        listener_pid, report_fd, ready = spawn_listener(service, path, grant_read, False)
        os.close(grant_read)
        denied = connect_as_executor(executor, service, path)
        os.write(grant_write, b"g")
        os.close(grant_write)
        granted_status = read_message(report_fd)
        os.close(report_fd)
        report_fd = None
        granted = connect_as_executor(executor, service, path)
        stop_listener(listener_pid)
        listener_pid = None
        listener_pid, report_fd, recreated = spawn_listener(service, path, grant_write, True)
        os.close(report_fd)
        report_fd = None
        reconnected = connect_as_executor(executor, service, path)
        return {
            "listener_uid": ready["uid"],
            "socket_mode": ready["mode"],
            "socket_uid": ready["socket_uid"],
            "socket_gid": ready["socket_gid"],
            "before_grant": denied,
            "owner_grant": granted_status,
            "same_inode_after_owner_grant": granted,
            "same_inode": granted_status["inode"] == ready["inode"],
            "recreated_inode": recreated["inode"],
            "inode_changed": recreated["inode"] != ready["inode"],
            "after_recreation": reconnected,
            "lock_has_writer": (
                WRITER_ACE in granted_status["lock_aces"] or WRITER_ACE in recreated["lock_aces"]
            ),
        }
    finally:
        if listener_pid is not None:
            stop_listener(listener_pid)
        if report_fd is not None:
            os.close(report_fd)
        try:
            os.chown(work, 0, 0)
            os.chmod(work, 0o700)
        except OSError:
            pass
        subprocess.run(["/bin/rm", "-rf", str(work)], check=False, timeout=10)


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
