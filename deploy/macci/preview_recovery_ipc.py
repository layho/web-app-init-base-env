"""Exact, bounded Unix-domain lease exchange for Preview recovery."""
from array import array
from contextlib import contextmanager
from dataclasses import asdict, dataclass
import fcntl
import json
import os
from pathlib import Path
import re
import socket
import stat
import struct
import sys
import time


LIMIT = 1024
TIMEOUT = 4
SHA = re.compile(r"[0-9a-f]{40}\Z")
OPERATION = re.compile(r"[0-9a-f]{64}\Z")
GRANT = struct.Struct("!cQ")
HOST = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}\Z")


@dataclass(frozen=True)
class RecoveryRequest:
    host_id: str
    operation: str
    number: int
    head: str
    base: str
    merge: str
    restored: str

    def __post_init__(self):
        if (type(self.number) is not int or not 0 < self.number <= 2147483647
                or any(not isinstance(value, str) or pattern.fullmatch(value) is None
                       for value, pattern in ((self.host_id, HOST), (self.operation, OPERATION),
                                              (self.head, SHA), (self.base, SHA),
                                              (self.merge, SHA), (self.restored, SHA)))
                or len({self.base, self.merge, self.restored}) != 3):
            raise ValueError("invalid exact Preview recovery request")

    def encode(self):
        return json.dumps(asdict(self), sort_keys=True, separators=(",", ":")).encode("ascii")


@dataclass(frozen=True)
class RecoveryGrant:
    fd: int
    expires_at: int

    def valid(self):
        return 0 < self.expires_at - time.time() <= 300


def peer_uid(connection):
    if sys.platform == "darwin":
        import ctypes

        if connection.type != socket.SOCK_STREAM:
            raise PermissionError("Darwin peer credentials require a connected Unix stream")
        getpeereid = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True).getpeereid
        getpeereid.argtypes = (ctypes.c_int, ctypes.POINTER(ctypes.c_uint), ctypes.POINTER(ctypes.c_uint))
        getpeereid.restype = ctypes.c_int
        uid, gid = ctypes.c_uint(), ctypes.c_uint()
        if getpeereid(connection.fileno(), ctypes.byref(uid), ctypes.byref(gid)) != 0:
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error))
        return uid.value
    if not hasattr(socket, "SO_PEERCRED"):
        raise PermissionError("Preview recovery IPC needs verified kernel peer credentials")
    credentials = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    pid, uid, _ = struct.unpack("3i", credentials)
    if pid <= 0 or uid < 0:
        raise PermissionError("invalid Preview recovery peer")
    return uid


def protected_socket(path):
    path = Path(path)
    if path.anchor != "/" or ".." in path.parts:
        raise ValueError("invalid protected socket path")
    for directory in (path.parent, *path.parent.parents):
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise PermissionError("unprotected Preview recovery socket directory")
    info = path.lstat()
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o660:
        raise PermissionError("unprotected Preview recovery socket")


def receive_grant(connection):
    fd_size = array("i").itemsize
    data, controls, flags, _ = connection.recvmsg(GRANT.size, socket.CMSG_SPACE(fd_size))
    received = array("i")
    try:
        for level, kind, payload in controls:
            if (level, kind) != (socket.SOL_SOCKET, socket.SCM_RIGHTS):
                raise PermissionError("unexpected Preview recovery control message")
            received.frombytes(payload[:len(payload) - len(payload) % fd_size])
        if len(data) != GRANT.size or flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC) or len(received) != 1:
            raise PermissionError("Preview recovery fence was not granted")
        fd, = received
        version, expires = GRANT.unpack(data)
        grant = RecoveryGrant(fd, expires)
        if version != b"G" or not grant.valid():
            raise PermissionError("expired or malformed Preview recovery grant")
        os.set_inheritable(fd, False)
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0
                or stat.S_IMODE(info.st_mode) not in (0o600, 0o640) or info.st_nlink != 1):
            raise PermissionError("invalid Preview recovery fence descriptor")
        received.pop()
        return grant
    finally:
        for fd in received:
            os.close(fd)


@contextmanager
def request_fence(path, request):
    protected_socket(path)
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as connection:
        connection.settimeout(TIMEOUT)
        connection.connect(os.fspath(path))
        if peer_uid(connection) != 0:
            raise PermissionError("untrusted Preview recovery broker")
        connection.sendall(request.encode())
        grant = receive_grant(connection)
    try:
        yield grant
    finally:
        # Closing this copy must never unlock a copy held by the Git process.
        os.close(grant.fd)


def grant_fence(connection, *, coordinator_uid, fence, authorize):
    """Handle one exact request, using locally configured authorization."""
    connection.settimeout(TIMEOUT)
    if type(coordinator_uid) is not int or coordinator_uid <= 0 or peer_uid(connection) != coordinator_uid:
        raise PermissionError("untrusted Preview recovery requester")
    raw, _, flags, _ = connection.recvmsg(LIMIT + 1)
    if flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC) or not 0 < len(raw) <= LIMIT:
        raise ValueError("invalid Preview recovery message size")
    request = RecoveryRequest(**json.loads(raw))
    if raw != request.encode():
        raise ValueError("noncanonical Preview recovery message")
    with fence() as fd:
        expires = authorize(request)
        if type(expires) is not int or not RecoveryGrant(fd, expires).valid():
            raise PermissionError("unapproved exact Preview recovery")
        connection.sendmsg(
            [GRANT.pack(b"G", expires)], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array("i", [fd]))],
        )


class DispatchBarrier:
    """Durable cross-UID marker. A caller must hold the shared kernel fence."""

    def __init__(self, directory, coordinator_uid):
        if type(coordinator_uid) is not int or coordinator_uid <= 0:
            raise PermissionError("invalid Preview coordinator account")
        self.directory = Path(directory)
        self.owner = coordinator_uid
        self.file = self.directory / "pending.json"
        if self.directory.anchor != "/" or ".." in self.directory.parts:
            raise ValueError("invalid Preview pending path")
        for part in self.directory.parents:
            info = part.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
                raise PermissionError("unprotected Preview pending ancestry")
        info = self.directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != self.owner or info.st_mode & 0o022:
            raise PermissionError("unprotected Preview pending directory")

    def read(self):
        try:
            fd = os.open(self.file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return None
        with os.fdopen(fd, "rb") as file:
            info = os.fstat(file.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != self.owner or info.st_nlink != 1
                    or stat.S_IMODE(info.st_mode) != 0o444 or info.st_size > LIMIT):
                raise PermissionError("unprotected Preview pending record")
            raw = file.read(LIMIT + 1)
        record = json.loads(raw)
        if (not isinstance(record, dict) or record.keys() != {"mode", "seq", "pr", "head", "base", "candidate", "dispatch_id"}
                or record["mode"] not in ("preview-integration.sqlite3", "integration-queue.sqlite3")
                or not isinstance(record["dispatch_id"], str) or OPERATION.fullmatch(record["dispatch_id"]) is None
                or any(type(record[key]) is not int or record[key] <= 0 for key in ("seq", "pr"))
                or any(not isinstance(record[key], str) or SHA.fullmatch(record[key]) is None
                       for key in ("head", "base", "candidate"))):
            raise ValueError("invalid Preview pending record")
        return record

    def _sync(self):
        fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def prepare(self, record):
        from tempfile import NamedTemporaryFile

        if self.read() is not None:
            raise BlockingIOError("Preview dispatch requires reconciliation")
        with NamedTemporaryFile(dir=self.directory, prefix=".staged-dispatch-", delete=False) as stream:
            temporary = Path(stream.name)
            try:
                stream.write(json.dumps(record, sort_keys=True, separators=(",", ":")).encode("ascii"))
                stream.flush()
                os.fchmod(stream.fileno(), 0o444)
                os.fsync(stream.fileno())
                os.replace(temporary, self.file)
                self._sync()
            finally:
                temporary.unlink(missing_ok=True)

    def require_idle(self):
        if self.read() is not None:
            raise BlockingIOError("Preview dispatch requires reconciliation")

    def resolve(self, record, terminal):
        if terminal not in ("REJECTED", "INTEGRATED") or self.read() != record:
            raise PermissionError("Preview pending result has not been proven")
        self.file.unlink()
        self._sync()


@contextmanager
def coordinator_fence(directory):
    """Take the fixed root-provisioned Linux fence using the coordinator group."""
    import grp
    import sys

    if sys.platform != "linux":
        raise PermissionError("Preview coordinator ACL gate is unapplied on this platform")
    directory = Path(directory)
    for part in (directory, *directory.parents):
        info = part.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise PermissionError("unprotected Preview coordinator fence directory")
    group = grp.getgrnam("basepreview-fence").gr_gid
    path = directory / "transaction.lock"
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        entry = os.fstat(fd)
        if (group == 0 or entry.st_uid != 0 or entry.st_gid != group or entry.st_nlink != 1
                or not stat.S_ISREG(entry.st_mode) or stat.S_IMODE(entry.st_mode) != 0o640):
            raise PermissionError("unprotected Preview coordinator fence")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not os.path.samestat(entry, path.lstat()):
            raise PermissionError("Preview coordinator fence changed")
        yield fd
    finally:
        os.close(fd)
