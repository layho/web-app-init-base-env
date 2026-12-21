"""Standalone administrator upgrade for the existing macOS maintenance entry.

Run with the system interpreter in isolated mode from separately reviewed
installer bytes. The candidate is data until its approved digest is checked
and the entry is staged in the existing root-protected runtime directory.
"""
import argparse
import base64
import fcntl
import hashlib
import http.client
import json
import os
from pathlib import Path
import pwd
import re
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import time
import uuid


RUNTIME = Path("/usr/local/libexec/base-maintenance")
STATE = Path("/private/var/db/base-maintenance")
SOCKET = Path("/private/var/run/base-maintenance.sock")
AGENT_RUNTIME = Path("/usr/local/libexec/base-agent")
AGENT_SOCKET = Path("/private/var/db/base-agent/socket/service.sock")
SERVICE = "system/com.layho.base-maintenance"
ENTRY_LIMIT = 256 * 1024
JOURNAL_LIMIT = 2 * ENTRY_LIMIT
AUTOMATION_LIMIT = 4 * ENTRY_LIMIT
AUTOMATION_FILES = {"app_coordinator.py", "delivery_lane.py", "merge_refresh.py"}
DIGEST = re.compile(r"[0-9a-f]{64}\Z")


class ReleaseError(RuntimeError):
    pass


def _hash(data):
    return hashlib.sha256(data).hexdigest()


def _readonly_acl(output):
    # An extended ACL can grant modification independently of BSD mode.
    # Unknown allow permissions are rejected rather than interpreted as safe.
    read_permissions = {"list", "search", "read", "readattr", "readextattr", "readsecurity",
                        "file_inherit", "directory_inherit", "limit_inherit", "only_inherit", "inherited"}
    for entry in output.splitlines()[1:]:
        match = re.fullmatch(r"\s*\d+: (.+) (allow|deny) ([a-z_,]+)", entry)
        if not match or (match[2] == "allow" and not set(match[3].split(",")) <= read_permissions):
            return False
    return True


def _check_acl(path):
    command = ["/bin/ls", "-lde", str(path)]
    report = subprocess.run(command, capture_output=True, text=True, timeout=3,
                            stdin=subprocess.DEVNULL, check=False, env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"})
    if not report.stdout or report.returncode != 0 or not _readonly_acl(report.stdout):
        raise ReleaseError("installation permissions include an unsafe or unknown ACL")


def _protected_directory(path):
    for current in (*reversed(path.parents), path):
        info = current.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise ReleaseError("untrusted installation directory")
        _check_acl(current)


def _read(path, limit, *, protected=False):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_size > limit
                or (protected and (info.st_uid != 0 or info.st_nlink != 1 or info.st_mode & 0o022))):
            raise ReleaseError("unsafe release file")
        if protected:
            _check_acl(path)
        data = stream.read(limit + 1)
    if not data or len(data) > limit:
        raise ReleaseError("invalid release file length")
    return data


def _replace(path, content, mode):
    fd, name = tempfile.mkstemp(prefix=".maintenance-entry.", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


def _json(data):
    return json.dumps(data, sort_keys=True).encode("ascii") + b"\n"


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ReleaseError("duplicate automation bundle field")
        result[key] = value
    return result


def _enable_automation_search(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if info.st_uid != 0 or info.st_mode & 0o022:
            raise ReleaseError("untrusted automation directory")
        # Jobs need to open exact, approved filenames. Keep directory listing
        # private when the existing mode does not grant it.
        mode = stat.S_IMODE(info.st_mode)
        if mode & 0o111 != 0o111:
            os.fchmod(fd, mode | 0o111)
            os.fsync(fd)
    finally:
        os.close(fd)


def stage_automation(source, expected, *, runtime=RUNTIME):
    """Stage fixed non-root job scripts without activating any service."""
    if os.geteuid() != 0:
        raise ReleaseError("automation staging requires the host owner")
    if not isinstance(expected, str) or not DIGEST.fullmatch(expected):
        raise ReleaseError("an independently approved automation digest is required")
    bundle = _read(source, AUTOMATION_LIMIT)
    if _hash(bundle) != expected:
        raise ReleaseError("automation bundle digest differs from the approved artifact")
    document = json.loads(bundle, object_pairs_hook=_unique_object)
    if (type(document) is not dict or set(document) != {"schema", "files"}
            or type(document["schema"]) is not int or document["schema"] != 1
            or type(document["files"]) is not dict or set(document["files"]) != AUTOMATION_FILES):
        raise ReleaseError("automation bundle does not have the fixed inventory")
    files = {}
    for name, encoded in document["files"].items():
        if not isinstance(encoded, str):
            raise ReleaseError("invalid automation file content")
        raw = base64.b64decode(encoded, validate=True)
        if not raw or len(raw) > ENTRY_LIMIT:
            raise ReleaseError("invalid automation file size")
        try:
            compile(raw, name, "exec")
        except (SyntaxError, ValueError):
            raise ReleaseError("automation file does not compile") from None
        files[name] = raw
    _protected_directory(runtime)
    parent = runtime / "automation-material"
    parent.mkdir(mode=0o711, exist_ok=True)
    _protected_directory(parent)
    target = parent / expected
    lock_fd = os.open(parent / ".staging.lock", os.O_RDONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(lock_fd, "rb") as lock:
        info = os.fstat(lock.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1 or info.st_mode & 0o077:
            raise ReleaseError("unsafe automation staging lock")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if os.path.lexists(target):
            _protected_directory(target)
            if ({child.name for child in target.iterdir()} != AUTOMATION_FILES | {"bundle.json"}
                    or _read(target / "bundle.json", AUTOMATION_LIMIT, protected=True) != bundle
                    or any(_read(target / name, ENTRY_LIMIT, protected=True) != content
                           for name, content in files.items())):
                raise ReleaseError("staged automation material differs from the approved bundle")
        else:
            with tempfile.TemporaryDirectory(prefix=".bundle-", dir=parent) as scratch:
                staging = Path(scratch) / "release"
                staging.mkdir(mode=0o711)
                for name, content in files.items():
                    _replace(staging / name, content, 0o644)
                _replace(staging / "bundle.json", bundle, 0o644)
                os.rename(staging, target)
                directory = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        # The activation process may run with umask 077. Repair only the
        # verified bundle and its fixed parent after checking all contents.
        _enable_automation_search(target)
        _enable_automation_search(parent)
    return {"state": "staged", "automation_sha256": expected}


def _policy_status():
    now = int(time.time())
    payload = {
        "schema": 1, "transaction_id": str(uuid.uuid4()), "nonce": uuid.uuid4().hex,
        "action": "policy_status", "component": "host-services",
        "policy_version": 0, "created_at": now, "expires_at": now + 10,
    }
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(2)
        connection.connect(str(SOCKET))
        credential = connection.getsockopt(0, socket.LOCAL_PEERCRED, 76)
        if len(credential) < 8 or struct.unpack_from("=I", credential, 4)[0] != 0:
            raise ReleaseError("maintenance peer is not root")
        connection.sendall(_json(payload))
        with connection.makefile("rb") as reader:
            response = json.loads(reader.readline(4096))
    if not isinstance(response, dict):
        raise ReleaseError("invalid maintenance health response")
    result = response.get("result")
    if response.get("accepted") is not True or not isinstance(result, dict):
        raise ReleaseError("maintenance service rejected its administrator health check")
    return result


def _activate(expected, revision, *, legacy=False):
    command = ["/bin/launchctl", "kickstart", "-k", SERVICE]
    result = subprocess.run(command, capture_output=True, stdin=subprocess.DEVNULL,
                            timeout=12, check=False, env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"})
    if result.returncode != 0:
        raise ReleaseError("maintenance service activation failed")
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        try:
            status = _policy_status()
            if (status.get("policy_version") == revision
                    and (status.get("entry_sha256") == expected or (legacy and "entry_sha256" not in status))):
                return
        except (OSError, ValueError, ReleaseError):
            pass
        time.sleep(0.2)
    raise ReleaseError("maintenance runtime identity was not confirmed")


def _verify_live_agent_release(expected):
    if not isinstance(expected, str) or not DIGEST.fullmatch(expected):
        raise ReleaseError("invalid independently approved Agent release digest")
    generation = AGENT_RUNTIME / expected
    _protected_directory(generation)
    selected = AGENT_RUNTIME / "current"
    if not selected.is_symlink() or selected.lstat().st_uid != 0 or selected.resolve() != generation:
        raise ReleaseError("approved Agent release is not the live selection")
    account = pwd.getpwnam("_baseagent")
    endpoint = AGENT_SOCKET.lstat()
    if not stat.S_ISSOCK(endpoint.st_mode) or account.pw_uid == 0 or endpoint.st_uid != account.pw_uid:
        raise ReleaseError("Agent release health endpoint is untrusted")

    class LocalAgent(http.client.HTTPConnection):
        def connect(self):
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.sock.settimeout(3)
            self.sock.connect(str(AGENT_SOCKET))
            peer = self.sock.getsockopt(0, socket.LOCAL_PEERCRED, 76)
            if len(peer) < 8 or struct.unpack_from("=I", peer, 4)[0] != account.pw_uid:
                raise ReleaseError("Agent release health peer is untrusted")

    connection = LocalAgent("localhost", timeout=3)
    try:
        connection.request("GET", "/v1/health")
        reply = connection.getresponse()
        payload = reply.read(4097)
        if reply.status != 200 or len(payload) > 4096:
            raise ReleaseError("approved Agent release did not identify itself")
        body = json.loads(payload)
        if type(body) is not dict or body.get("release") != expected:
            raise ReleaseError("approved Agent release did not identify itself")
    finally:
        connection.close()


def _restore(entry, policy, journal, record, activate):
    prior_entry = base64.b64decode(record["previous_entry"], validate=True)
    prior_policy = base64.b64decode(record["previous_policy"], validate=True)
    data = json.loads(prior_policy)
    previous = data["trusted_digests"]["maintenance-entry"]
    if _hash(prior_entry) != previous:
        raise ReleaseError("rollback receipt is corrupt")
    current_entry = _hash(_read(entry, ENTRY_LIMIT, protected=True))
    current_policy = json.loads(_read(policy, 16384, protected=True))
    proposed_policy = json.loads(prior_policy)
    proposed_policy["trusted_digests"]["maintenance-entry"] = record["candidate"]
    if "candidate_agent_runtime" in record:
        proposed_policy["trusted_digests"]["agent-runtime"] = record["candidate_agent_runtime"]
    if current_entry not in {previous, record["candidate"]} or current_policy not in (data, proposed_policy):
        raise ReleaseError("maintenance changed outside the recorded release; review before rollback")
    _replace(entry, prior_entry, 0o644)
    _replace(policy, prior_policy, 0o600)
    activate(previous, data["version"], legacy=record["previous_legacy"])
    record["state"] = "rolled_back"
    _replace(journal, _json(record), 0o600)


def change_entry(source=None, expected=None, generation=None, *, runtime=RUNTIME, state=STATE,
                 activate=_activate, status=_policy_status, agent_runtime=None,
                 verify_agent=_verify_live_agent_release, prior_agent_runtime=None, maintenance_only=False):
    """Apply a pinned entry or resume rollback from the durable prior bytes."""
    if os.geteuid() != 0:
        raise ReleaseError("maintenance entry changes require the host owner")
    _protected_directory(runtime)
    _protected_directory(state)
    entry, policy = runtime / "maintenance.py", state / "policy.json"
    if maintenance_only and (agent_runtime is not None or prior_agent_runtime is not None):
        raise ReleaseError("maintenance-only upgrade cannot change the Agent release")
    journal = state / ("entry-maintenance-refresh.json" if maintenance_only else "entry-release.json")
    lock_fd = os.open(state / ".entry-release.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(lock_fd, "rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            previous_record = json.loads(_read(journal, JOURNAL_LIMIT, protected=True))
        except FileNotFoundError:
            previous_record = None
        if source is None:
            if previous_record is None or previous_record["state"] not in {"pending", "applied"}:
                raise ReleaseError("no maintenance entry release to roll back")
            _restore(entry, policy, journal, previous_record, activate)
            return {"state": "rolled_back", "generation": previous_record["generation"]}
        if not isinstance(expected, str) or not DIGEST.fullmatch(expected) or type(generation) is not int or generation <= 0:
            raise ReleaseError("an independently approved digest and positive release generation are required")
        if previous_record:
            if previous_record["state"] == "pending":
                raise ReleaseError("previous upgrade is indeterminate; run rollback before retrying")
            if generation <= previous_record["generation"]:
                raise ReleaseError("maintenance entry release generation must advance")
        candidate = _read(source, ENTRY_LIMIT)
        if _hash(candidate) != expected:
            raise ReleaseError("candidate digest differs from the approved entry")
        if agent_runtime is not None:
            verify_agent(agent_runtime)
        if prior_agent_runtime is not None and (agent_runtime is None or prior_agent_runtime == agent_runtime
                or not isinstance(prior_agent_runtime, str) or not DIGEST.fullmatch(prior_agent_runtime)):
            raise ReleaseError("invalid prior Agent runtime observation")
        prior_entry = _read(entry, ENTRY_LIMIT, protected=True)
        prior_policy = _read(policy, 16384, protected=True)
        configuration = json.loads(prior_policy)
        if maintenance_only:
            verify_agent(configuration["trusted_digests"]["agent-runtime"])
        before_hash = _hash(prior_entry)
        if configuration["trusted_digests"].get("maintenance-entry") != before_hash:
            raise ReleaseError("installed entry differs from its current trusted pin")
        before = status()
        if (before.get("policy_version") != configuration["version"]
                or before.get("entry_sha256", before_hash) != before_hash):
            raise ReleaseError("installed and running maintenance identities differ")
        record = {
            "generation": generation, "state": "pending", "candidate": expected,
            "previous_entry": base64.b64encode(prior_entry).decode("ascii"),
            "previous_policy": base64.b64encode(prior_policy).decode("ascii"),
            "previous_legacy": "entry_sha256" not in before,
        }
        configuration["trusted_digests"]["maintenance-entry"] = expected
        if agent_runtime is not None:
            configuration["trusted_digests"]["agent-runtime"] = agent_runtime
            record["candidate_agent_runtime"] = agent_runtime
            if prior_agent_runtime is not None:
                record["previous_agent_runtime"] = prior_agent_runtime
        _replace(journal, _json(record), 0o600)
        try:
            _replace(entry, candidate, 0o644)
            _replace(policy, _json(configuration), 0o600)
            activate(expected, configuration["version"])
        except (OSError, ValueError, ReleaseError, subprocess.SubprocessError):
            _restore(entry, policy, journal, record, activate)
            raise ReleaseError("candidate activation failed; prior trusted entry restored") from None
        record["state"] = "applied"
        _replace(journal, _json(record), 0o600)
        result = {"state": "applied", "generation": generation, "entry_sha256": expected}
        if agent_runtime is not None:
            result["agent_runtime_sha256"] = agent_runtime
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    command = parser.add_subparsers(dest="action", required=True)
    upgrade = command.add_parser("upgrade")
    upgrade.add_argument("--entry", type=Path, required=True)
    upgrade.add_argument("--approved-sha256", required=True)
    upgrade.add_argument("--generation", type=int, required=True)
    upgrade.add_argument("--agent-runtime-sha256")
    upgrade.add_argument("--maintenance-only", action="store_true")
    automation = command.add_parser("stage-automation")
    automation.add_argument("--bundle", type=Path, required=True)
    automation.add_argument("--approved-sha256", required=True)
    rollback = command.add_parser("rollback")
    rollback.add_argument("--maintenance-only", action="store_true")
    args = parser.parse_args()
    if sys.platform != "darwin":
        parser.error("macOS system launchd is required")
    try:
        if args.action == "upgrade":
            result = change_entry(args.entry, args.approved_sha256, args.generation,
                                  agent_runtime=args.agent_runtime_sha256, maintenance_only=args.maintenance_only)
        elif args.action == "stage-automation":
            result = stage_automation(args.bundle, args.approved_sha256)
        else:
            result = change_entry(maintenance_only=args.maintenance_only)
    except (OSError, ValueError, KeyError, ReleaseError, http.client.HTTPException, subprocess.SubprocessError) as error:
        print(json.dumps({"state": "failed", "detail": str(error) if isinstance(error, ReleaseError)
                          else type(error).__name__}))
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
