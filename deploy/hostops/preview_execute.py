"""Local operator entry for a root-approved, exact Preview deployment.

install-retry and restore-retry are the administrator install pair. They do
not read the deployment approval and they do not run an update.
"""

import argparse
from dataclasses import asdict
import grp
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
import time

from app.control_identity.lease import token_hash

from app.control_authz.principal import Principal
from app.control_joint.preview_authority import DeploymentCandidate, PreviewAuthority, PreviewTarget
from deploy.hostops.preview_transaction import LinuxPreviewService, MacOSPreviewService, PreviewTransaction


APPROVAL = Path("/etc/basepreview/deployment.json")
HOST_ID_FILE = Path("/etc/basepreview/host-id")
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


def retry_operation(approval, now):
    """Return the operation id from a root-owned retry approval.

    An approval without a retry block is an ordinary deployment. A present
    block must name one operation and the candidate merge, and it must still
    be inside the approval expiry.
    """
    if "retry" not in approval:
        return None
    retry = approval.get("retry")
    candidate = approval.get("candidate") if isinstance(approval.get("candidate"), dict) else {}
    operation = retry.get("operation_id") if isinstance(retry, dict) else None
    failed = retry.get("failed_sha") if isinstance(retry, dict) else None
    if (not isinstance(retry, dict)
            or set(retry) != {"schema", "failed_sha", "operation_id", "decision"}
            or type(retry.get("schema")) is not int or retry.get("schema") != 1
            or retry.get("decision") != "approved"
            or not isinstance(operation, str) or re.fullmatch(r"[0-9a-f]{32}", operation) is None
            or not isinstance(failed, str) or re.fullmatch(r"[0-9a-f]{40}", failed) is None
            or failed != candidate.get("merge")
            or type(approval.get("expires_at")) is not int or type(now) is not int
            or approval["expires_at"] <= now):
        raise ValueError("Preview retry approval is invalid")
    return operation


def _retry_lease_is_dispatched(digest, operation_id, sha, dispatch):
    """The open update transaction is the only consume record."""
    root = Path.home() / ".basepreview-transactions"
    try:
        info = root.lstat()
    except OSError:
        return False
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        return False
    path = root / "deploy.sqlite3"
    if path.parent != root:
        return False
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return False
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_nlink != 1 or info.st_mode & 0o077):
            return False
    finally:
        os.close(fd)
    try:
        database = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)
    except sqlite3.Error:
        return False
    try:
        database.execute("PRAGMA query_only=ON")
        database.execute("PRAGMA trusted_schema=OFF")
        found = database.execute("SELECT record FROM lease WHERE approval=?", (digest,)).fetchone()
        if found is None:
            return False
        try:
            record = json.loads(found[0])
        except ValueError:
            return False
        run_id = record.get("run_id") if isinstance(record, dict) else None
        generation = record.get("generation") if isinstance(record, dict) else None
        stored_hash = record.get("token_hash") if isinstance(record, dict) else None
        if (not isinstance(record, dict) or record.get("operation_id") != operation_id
                or record.get("merge") != sha or not isinstance(run_id, str)
                or type(generation) is not int or not isinstance(stored_hash, str)
                or not isinstance(dispatch, str) or not dispatch):
            return False
        try:
            if not hmac.compare_digest(token_hash(dispatch), stored_hash):
                return False
        except (TypeError, ValueError):
            return False
        rows = database.execute(
            "SELECT binding FROM deploy WHERE expected=? AND state='DISPATCHED'", (sha,)
        ).fetchall()
        matched = 0
        for (binding,) in rows:
            try:
                parsed = json.loads(binding)
            except ValueError:
                continue
            if isinstance(parsed, list) and len(parsed) == 5 and parsed[3] == run_id and parsed[4] == generation:
                matched += 1
        return matched == 1
    except sqlite3.Error:
        return False
    finally:
        database.close()


def retry_is_authorized(sha, dispatch):
    """True only for the update call that carries this approval's dispatch token."""
    if not isinstance(sha, str) or re.fullmatch(r"[0-9a-f]{40}", sha) is None:
        return False
    if not isinstance(dispatch, str) or not dispatch:
        return False
    try:
        approval, digest = read_approval()
        host = read_host_id()
        operation = retry_operation(approval, int(time.time()))
    except (OSError, ValueError, KeyError, TypeError):
        return False
    if (operation is None or not designated_account(approval)
            or approval.get("environment") != "preview" or approval.get("repository") != REPOSITORY
            or approval.get("host_id") != host or approval.get("retry", {}).get("failed_sha") != sha):
        return False
    return _retry_lease_is_dispatched(digest, operation, sha, dispatch)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action", nargs="?",
        choices=("deploy", "status", "recover", "verify-fault", "verify-retry",
                 "install-retry", "restore-retry"),
        default="deploy",
    )
    parser.add_argument("sha", nargs="?")
    parser.add_argument("--source")
    parser.add_argument("--runtime")
    parser.add_argument("--evidence")
    arguments = parser.parse_args(argv)
    action = arguments.action
    if action in {"install-retry", "restore-retry"}:
        if arguments.sha is not None:
            parser.error("install-retry and restore-retry do not take a SHA")
        from deploy.hostops.retry_install import InstallRefused, install_retry_updater, restore_retry_updater
        try:
            if action == "restore-retry":
                if any((arguments.source, arguments.runtime, arguments.evidence)):
                    parser.error("restore-retry reads only the enablement record")
                payload = restore_retry_updater()
            else:
                if not all((arguments.source, arguments.runtime, arguments.evidence)):
                    parser.error("install-retry requires --source, --runtime, and --evidence")
                payload = install_retry_updater(arguments.source, arguments.runtime, arguments.evidence)
        except InstallRefused as error:
            print(error.reason, file=sys.stderr)
            return 2
        print(json.dumps(payload, sort_keys=True))
        return 0
    approval, digest = read_approval()
    local_host_id = read_host_id()
    if approval.get("host_id") != local_host_id:
        raise PermissionError("Preview approval is bound to a different host")
    clock = lambda: int(time.time())
    if action == "verify-fault":
        return 0 if verify_fault(approval, arguments.sha or "", clock()) else 2
    if action == "verify-retry":
        return 0 if retry_is_authorized(arguments.sha or "", os.environ.get("PREVIEW_RETRY_DISPATCH")) else 2
    if arguments.sha is not None:
        parser.error("A SHA argument is only accepted by verify-fault or verify-retry")
    if (not designated_account(approval)
            or approval["environment"] != "preview" or approval["repository"] != REPOSITORY
            or type(approval["expires_at"]) is not int):
        raise PermissionError("No Preview deployment approval for this account")
    fault = approval.get("fault")
    if fault not in (None, "reject_healthy_switch"):
        raise ValueError("Unsupported Preview fault")
    operation_id = retry_operation(approval, clock())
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
        clock=clock, approval_resolver=resolve,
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
    run_id, token, generation = executor.issue(candidate, operation_id=operation_id)
    state = executor.execute(run_id=run_id, token=token, generation=generation, candidate=candidate)
    print(json.dumps({"state": state, "run_id": run_id}))
    return 0 if state in {"COMMITTED", "UNCHANGED"} else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, RuntimeError, KeyError) as error:
        print(f"Preview execution blocked: {type(error).__name__}", file=sys.stderr)
        raise SystemExit(2)
