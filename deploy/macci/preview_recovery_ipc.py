"""Exact, bounded Unix-domain lease exchange for Preview recovery."""
from array import array
from contextlib import contextmanager
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import re
import socket
import stat
import struct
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
