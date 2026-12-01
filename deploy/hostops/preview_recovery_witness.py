"""Verify the protected activation of a Linux Preview service generation."""
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys

from deploy.hostops.preview_recovery_boundary import verify_startup_image

SHA = re.compile(r"[0-9a-f]{40}\Z")
INVOCATION = re.compile(r"[0-9a-f]{32}\Z")


def manifest_digest(manifest):
    normalized = json.dumps(manifest, separators=(",", ":"), sort_keys=True, ensure_ascii=True)
    return hashlib.sha256(normalized.encode("ascii")).hexdigest()


def running_slot_identity(pid, uid, slot, interpreter):
    """Read kernel identity for a process selected by the fixed system service."""
    if sys.platform != "linux" or type(pid) is not int or pid <= 1:
        raise PermissionError("unsupported Preview activation identity")
    proc = Path(f"/proc/{pid}")
    start = (proc / "stat").read_text().rsplit(")", 1)[1].split()[19]
    status = (proc / "status").read_text()
    if not re.search(rf"^Uid:\s+{uid}\s+{uid}\s+{uid}\s+{uid}$", status, re.MULTILINE):
        raise PermissionError("Preview activation runs as a different account")
    expected_pwd = slot.stat()
    actual_pwd = (proc / "cwd").stat()
    expected_exe = interpreter.stat()
    actual_exe = (proc / "exe").stat()
    if (not os.path.samestat(expected_pwd, actual_pwd) or not os.path.samestat(expected_exe, actual_exe)
            or start != (proc / "stat").read_text().rsplit(")", 1)[1].split()[19]):
        raise PermissionError("Preview process is outside the reviewed startup generation")
    return start


def verify_running_activation(
    activation, *, host_id, uid, restored, slot_root, manifest, service_identity, interpreter,
):
    """Bind a root-sourced launch witness, manifest and kernel service identity.

    The caller must obtain activation from its protected launcher and select
    the process using the fixed service, not inputs supplied by Preview.
    The launcher is responsible for restricting runtime imports to this slot.
    """
    if not isinstance(activation, dict) or activation.keys() != {
        "host_id", "sha", "uid", "manifest", "invocation",
    }:
        raise ValueError("invalid protected Preview activation")
    invocation = activation["invocation"]
    if (not isinstance(restored, str) or not SHA.fullmatch(restored) or type(uid) is not int or uid <= 0
            or not isinstance(invocation, str) or not INVOCATION.fullmatch(invocation)
            or activation != {"host_id": host_id, "sha": restored, "uid": uid,
                              "manifest": manifest_digest(manifest), "invocation": invocation}
            or type(activation["uid"]) is not int):
        raise ValueError("protected Preview activation binding differs")
    slot = Path(slot_root) / restored
    before = service_identity()
    if before[1] != invocation:
        raise PermissionError("stale Preview activation invocation")
    verify_startup_image(slot, manifest)
    start = running_slot_identity(before[0], uid, slot, Path(interpreter))
    if start != before[2] or service_identity() != before:
        raise PermissionError("Preview service changed during activation verification")
    return True


# Python -I -S removes the ambient checkout, PYTHONPATH, user site and .pth
# hooks. System stdlib remains part of the independently verified OS image.
BOOTSTRAP = (
    "from pathlib import Path; import runpy, sys; "
    "slot = Path(sys.argv[1]); sys.path[:0] = [str(slot), str(slot / 'deps')]; "
    "sys.argv[:] = [str(slot / 'entry.py')]; "
    "runpy.run_path(sys.argv[0], run_name='__main__')"
)


def launch_immutable_linux(*, slot_root, sha, manifest, interpreter_sha256, uid, gid,
                           host_id, invocation, evidence, service_environment=None):
    """Launch a pinned artifact with the dedicated UID and a fixed import path."""
    from deploy.hostops.preview_observer import atomic_write, protected_directory

    if (sys.platform != "linux" or os.getuid() != 0 or os.geteuid() != 0
            or type(uid) is not int or uid <= 0 or type(gid) is not int or gid <= 0
            or not SHA.fullmatch(sha) or not INVOCATION.fullmatch(invocation)
            or "entry.py" not in manifest):
        raise PermissionError("invalid immutable Linux Preview launch")
    slot = Path(slot_root) / sha
    verify_startup_image(slot, manifest)
    interpreter = Path("/usr/bin/python3").resolve(strict=True)
    protected_directory(interpreter.parent)
    info = interpreter.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        raise PermissionError("unprotected Preview interpreter")
    with interpreter.open("rb") as binary:
        digest = hashlib.sha256()
        for chunk in iter(lambda: binary.read(65536), b""):
            digest.update(chunk)
    if digest.hexdigest() != interpreter_sha256:
        raise PermissionError("Preview interpreter digest differs")
    evidence = Path(evidence)
    protected_directory(evidence.parent)
    atomic_write(evidence, {"host_id": host_id, "sha": sha, "uid": uid,
                           "manifest": manifest_digest(manifest), "invocation": invocation}, 0o400)

    additions = service_environment or {}
    if additions.keys() - {"DATABASE_URL", "APP_PUBLIC_ORIGIN", "APP_PREVIEW_WEB_PORT"}:
        raise PermissionError("unexpected Preview Web environment key")
    os.setgroups([])
    os.setgid(gid)
    os.setuid(uid)
    if (os.getuid(), os.geteuid(), os.getgid(), os.getegid(), os.getgroups()) != (uid, uid, gid, gid, []):
        raise PermissionError("immutable Preview launcher did not drop privileges")
    os.chdir(slot)
    os.umask(0o077)
    os.execve(interpreter, [str(interpreter), "-I", "-S", "-B", "-c", BOOTSTRAP, str(slot)],
              {**additions, "PATH": "/usr/bin:/bin", "LC_ALL": "C", "APP_BASE_PREVIEW": "1", "APP_RUNNING_SHA": sha})
