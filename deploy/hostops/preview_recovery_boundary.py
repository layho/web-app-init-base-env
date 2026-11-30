"""Review-only primitives for a protected Preview recovery broker.

The exact deployment entry can use the pre-provisioned shared fence. The
remote repair broker is still isolated. Its caller must independently
authorize the deployment and its exact candidate. POSIX metadata checks here
require Linux without writable ACL grants. macOS requires separate ACL proof.
"""
from contextlib import ExitStack, contextmanager
import fcntl
import hashlib
import os
from pathlib import Path
import re
import stat
import subprocess
import sys


def _same_inode(a, b):
    return (a.st_dev, a.st_ino) == (b.st_dev, b.st_ino)


@contextmanager
def _directory(path, owner=0, *, parent=None, immutable=False):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        before = os.fstat(fd)
        mode_mask = 0o222 if immutable else 0o022
        if before.st_uid != owner or before.st_mode & mode_mask:
            raise PermissionError("unprotected Preview directory")
        yield fd
        after = os.stat(path, dir_fd=parent, follow_symlinks=False)
        if (not _same_inode(before, after) or after.st_uid != owner
                or after.st_mode & mode_mask):
            raise PermissionError("Preview directory changed")
    finally:
        os.close(fd)


@contextmanager
def _protected_root(path, owner, *, immutable=False):
    path = Path(path)
    if sys.platform != "linux":
        raise PermissionError("Preview immutable boundary requires a separate macOS ACL implementation")
    if not path.is_absolute() or len(path.parts) < 2 or ".." in path.parts or path.anchor != "/":
        raise ValueError("expected a fixed absolute Preview boundary")
    # Check system ownership from / down, rejecting symlinks in every component.
    with ExitStack() as stack:
        fd = stack.enter_context(_directory("/", owner))
        for i, part in enumerate(path.parts[1:]):
            fd = stack.enter_context(_directory(
                part, owner, parent=fd, immutable=immutable and i == len(path.parts) - 2))
        yield fd


@contextmanager
def protected_fence(directory, *, owner=0, reader_gid=None):
    """Take the pre-provisioned transaction inode, with no create or repair."""
    with _protected_root(directory, owner) as parent:
        name = "transaction.lock"
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        try:
            before = os.fstat(fd)
            def trusted(info):
                private = reader_gid is None and stat.S_IMODE(info.st_mode) == 0o600
                shared = (reader_gid is not None and info.st_gid == reader_gid
                          and stat.S_IMODE(info.st_mode) == 0o640)
                return (stat.S_ISREG(info.st_mode) and info.st_uid == owner and info.st_nlink == 1
                        and (private or shared))

            if not trusted(before):
                raise PermissionError("unprotected Preview transaction fence")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            current = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if not _same_inode(before, current) or not trusted(current):
                raise PermissionError("Preview fence replaced before acquisition")
            yield fd
            current = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if not _same_inode(before, current) or not trusted(current):
                raise PermissionError("Preview fence changed during transaction")
        finally:
            os.close(fd)


def verify_startup_artifact(directory, relative_name, expected_sha256, *, owner=0):
    """Verify one manifest-pinned file under an immutable slot. Never execute it."""
    relative = Path(relative_name)
    if (relative.is_absolute() or not relative.parts or ".." in relative.parts
            or not isinstance(expected_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_sha256)):
        raise ValueError("invalid Preview manifest entry")
    with _protected_root(directory, owner, immutable=True) as root, ExitStack() as stack:
        parent = root
        for component in relative.parts[:-1]:
            parent = stack.enter_context(_directory(component, owner, parent=parent, immutable=True))
        name = relative.parts[-1]
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as stream:
            before = os.fstat(stream.fileno())
            if (not stat.S_ISREG(before.st_mode) or before.st_uid != owner
                    or before.st_mode & 0o222 or before.st_nlink != 1):
                raise PermissionError("unprotected Preview startup artifact")
            digest = hashlib.sha256()
            for chunk in iter(lambda: stream.read(65536), b""):
                digest.update(chunk)
            after = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if (not _same_inode(before, after) or before.st_mtime_ns != after.st_mtime_ns
                    or before.st_size != after.st_size or after.st_uid != owner
                    or after.st_mode & 0o222 or after.st_nlink != 1):
                raise PermissionError("Preview startup artifact changed")
            if digest.hexdigest() != expected_sha256:
                raise ValueError("Preview startup manifest digest mismatch")



def verify_startup_image(directory, manifest, *, owner=0):
    """Match the complete file set, plus metadata and digest of every entry."""
    if not isinstance(manifest, dict) or not manifest:
        raise ValueError("missing immutable startup manifest")
    directories = set()
    for name in manifest:
        if (not isinstance(name, str) or not name or Path(name).is_absolute()
                or ".." in Path(name).parts or str(Path(name)) != name or name == "."):
            raise ValueError("invalid immutable image path")
        directories.update(str(parent) for parent in Path(name).parents if str(parent) != ".")

    def read_tree(fd, at):
        for name in os.listdir(fd):
            relative = str(at / name)
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode) and relative in directories:
                with _directory(name, owner, parent=fd, immutable=True) as child:
                    yield from read_tree(child, at / name)
            elif stat.S_ISREG(info.st_mode) and relative in manifest:
                yield relative
            else:
                raise PermissionError("unexpected item in immutable startup image")

    with _protected_root(directory, owner, immutable=True) as fd:
        if set(read_tree(fd, Path())) != set(manifest):
            raise ValueError("immutable startup file set differs from manifest")
        for name, digest in manifest.items():
            verify_startup_artifact(directory, name, digest, owner=owner)


def dispatch_fenced_recovery(directory, journal, *, number, head, base, candidate,
                             startup_slot, startup_manifest, authorize, read_preview, send, reader_gid=None):
    """Exercise the broker contract without giving this module deployment credentials.

    The trusted broker supplies live authorization and a sender bound to the
    exact advertised old tip. A pending dispatch is reconciled under the same
    fence before touching any new attempt. A transport exception never clears it.
    """
    if (type(number) is not int or number <= 0 or not isinstance(startup_manifest, dict)
            or not startup_manifest
            or any(not isinstance(ref, str) or not re.fullmatch(r"[0-9a-f]{40}", ref)
                   for ref in (head, base, candidate)) or base == candidate):
        raise ValueError("invalid exact Preview recovery candidate")
    if journal.path != Path(directory) / "recovery.sqlite3":
        raise ValueError("recovery journal is outside its protected fence directory")
    with protected_fence(directory, reader_gid=reader_gid):
        pending = journal.pending()
        if not journal.reconcile(read_preview):
            return "reconciliation_required"
        if pending:
            # Reconciliation ends this tick; a new dispatch needs a fresh cycle.
            return "reconciled"
        if read_preview() != base:
            return "preview_changed"
        verify_startup_image(startup_slot, startup_manifest)
        if authorize(number, head, base, candidate) is not True:
            return "not_authorized"
        journal.prepare(number, head, base, candidate)
        try:
            send(base, candidate)
        except (OSError, subprocess.SubprocessError):
            return "reconciliation_required"
        if not journal.reconcile(read_preview):
            return "reconciliation_required"
        return "integrated"
