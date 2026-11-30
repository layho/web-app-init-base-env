"""Verify the protected activation of a Linux Preview service generation."""
import hashlib
import json
import os
from pathlib import Path
import re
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
