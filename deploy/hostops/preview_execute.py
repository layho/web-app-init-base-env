"""Local operator entry for a root-approved, exact Preview deployment."""

import argparse
from contextlib import contextmanager
from dataclasses import asdict
import grp
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import time

from app.control_authz.principal import Principal
from app.control_joint.preview_authority import DeploymentCandidate, PreviewAuthority, PreviewTarget
from deploy.hostops.preview_recovery_boundary import protected_fence
from deploy.hostops.preview_transaction import LinuxPreviewService, MacOSPreviewService, PreviewTransaction


APPROVAL = Path("/etc/basepreview/deployment.json")
HOST_ID_FILE = Path("/etc/basepreview/host-id")
RECOVERY_DIRECTORY = Path("/etc/basepreview/recovery")
FENCE_GROUP = "basepreview-fence"
REPOSITORY = "layho/web-app-init-base-env"


def read_approval():
    path = APPROVAL.parent.resolve(strict=True)
    for directory in (path, *path.parents):
        info = directory.stat()
        if info.st_uid != 0 or info.st_mode & 0o022:
            raise PermissionError("Preview approval directory is not administrator-controlled")
    fd = os.open(path / APPROVAL.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0
                or info.st_nlink != 1 or info.st_mode & 0o222):
            raise PermissionError("Preview approval must be a read-only administrator file")
        data = stream.read(16385)
    if len(data) > 16384:
        raise ValueError("Preview approval exceeds the approved size")
    return json.loads(data), hashlib.sha256(data).hexdigest()


def read_host_id():
    """Read root-controlled local identity, not an identity asserted by approval."""
    parent = HOST_ID_FILE.parent.resolve(strict=True)
    for directory in (parent, *parent.parents):
        info = directory.stat()
        if info.st_uid != 0 or info.st_mode & 0o022:
            raise PermissionError("Preview host identity directory is not administrator-controlled")
    fd = os.open(parent / HOST_ID_FILE.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0
                or info.st_nlink != 1 or info.st_mode & 0o222):
            raise PermissionError("Preview host identity must be a read-only administrator file")
        data = stream.read(98)
    if len(data) > 97:
        raise ValueError("Preview host identity exceeds the approved size")
    try:
        host_id = data.decode("ascii").strip()
    except UnicodeDecodeError as error:
        raise ValueError("Preview host identity is invalid") from error
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}", host_id):
        raise ValueError("Preview host identity is invalid")
    return host_id


def designated_account(approval):
    uid = os.getuid()
    memberships = set(os.getgroups()) | {os.getgid()}
    for name in ("admin", "sudo", "wheel"):
        try:
            if grp.getgrnam(name).gr_gid in memberships:
                return False
        except KeyError:
            continue
    return uid != 0 and type(approval["executor_uid"]) is int and approval["executor_uid"] == uid


def verify_fault(approval, sha, now):
    return (designated_account(approval)
            and approval["environment"] == "preview"
            and approval["repository"] == REPOSITORY
            and approval["host_id"] == read_host_id()
            and approval.get("fault") == "reject_healthy_switch"
            and re.fullmatch(r"[0-9a-f]{40}", sha)
            and approval["candidate"]["merge"] == sha
            and type(approval["expires_at"]) is int
            and approval["expires_at"] > now)


@contextmanager
def exact_deployment_fence():
    """Join a provisioned shared fence before opening the local deploy ledger."""
    try:
        RECOVERY_DIRECTORY.lstat()
    except FileNotFoundError:
        # Existing installations use the local ledger until maintenance
        # provisions the protected recovery boundary.
        yield
        return
    reader_gid = grp.getgrnam(FENCE_GROUP).gr_gid
    if reader_gid == 0:
        raise PermissionError("Preview recovery requires its dedicated fence group")
    with protected_fence(RECOVERY_DIRECTORY, reader_gid=reader_gid) as fd:
        yield fd


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", nargs="?", choices=("deploy", "status", "recover", "verify-fault"), default="deploy")
    parser.add_argument("sha", nargs="?")
    arguments = parser.parse_args(argv)
    action = arguments.action
    approval, digest = read_approval()
    local_host_id = read_host_id()
    if approval.get("host_id") != local_host_id:
        raise PermissionError("Preview approval is bound to a different host")
    clock = lambda: int(time.time())
    if action == "verify-fault":
        return 0 if verify_fault(approval, arguments.sha or "", clock()) else 2
    if arguments.sha is not None:
        parser.error("A SHA argument is only accepted by verify-fault")
    if (not designated_account(approval)
            or approval["environment"] != "preview" or approval["repository"] != REPOSITORY
            or type(approval["expires_at"]) is not int):
        raise PermissionError("No Preview deployment approval for this account")
    fault = approval.get("fault")
    if fault not in (None, "reject_healthy_switch"):
        raise ValueError("Unsupported Preview fault")
    target = PreviewTarget(REPOSITORY, "basepreview", approval["host_id"])
    candidate = DeploymentCandidate(**approval["candidate"])
    principal = Principal(
        f"preview-operator:{os.getuid()}", "host", target.repo_id, target.app_id,
        "basepreview-deployer", "basepreview-deploy",
        frozenset({"deploy", f"task:{candidate.task_id}"}), "host_deployer",
    )
    factory = {"darwin": MacOSPreviewService, "linux": LinuxPreviewService}.get(sys.platform)
    if factory is None:
        raise RuntimeError("Unsupported Preview host")

    def resolve(bound_target, bound_principal, bound_candidate, now):
        current, current_digest = read_approval()
        if (read_host_id() == target.host_id and current.get("host_id") == target.host_id
                and current_digest == digest and current["expires_at"] > now
                and bound_target == target and bound_principal == principal
                and asdict(bound_candidate) == current["candidate"]):
            return digest
        return None

    executor = PreviewTransaction(
        Path.home() / ".basepreview-transactions", PreviewAuthority(target, principal), factory(fault=fault),
        clock=clock, approval_resolver=resolve, host_fence=exact_deployment_fence,
    )
    if action == "status":
        pending = executor.unresolved()
        print(json.dumps({"pending": pending}))
        return 1 if pending else 0
    reconciled = executor.recover()
    if action == "recover":
        pending = executor.unresolved()
        print(json.dumps({"reconciled": reconciled, "pending": pending}))
        return 1 if pending else 0
    if approval["expires_at"] <= clock():
        raise PermissionError("Preview deployment approval expired")
    if reconciled:
        print(json.dumps({"reconciled": reconciled}))
        return 0
    run_id, token, generation = executor.issue(candidate)
    state = executor.execute(run_id=run_id, token=token, generation=generation, candidate=candidate)
    print(json.dumps({"state": state, "run_id": run_id}))
    return 0 if state in {"COMMITTED", "UNCHANGED"} else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, RuntimeError, KeyError) as error:
        print(f"Preview execution blocked: {type(error).__name__}", file=sys.stderr)
        raise SystemExit(2)
