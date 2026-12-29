"""Protected host maintenance service with a one-time authorization (W09 P0).

A root LaunchDaemon executes ONLY the fixed whitelist below, after validating
the caller identity (Unix-socket peer UID), the one-time authorization policy,
the trusted material digests, the transaction id and its expiry (anti-replay
via the private ledger). Daily agent development, MacCI and authorized
maintenance never need sudo timestamps or cached credentials; anything outside
the whitelist, any expanded scope or any policy change still requires a real
administrator action.

Reuses the reviewed fixed installer (deploy/agent_service/install.py) for
runtime activation, rollback and health verification. Never a shell, never
arbitrary paths, never user-writable scripts, never stored passwords.
"""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import errno
import hashlib
import json
import os
import plistlib
import shutil
import re
import socket
import sqlite3
import stat
import struct
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

try:
    from deploy.agent_service import install as agent_install
    from deploy.agent_service.install import artifact as _artifact
except ImportError:  # pragma: no cover - the daemon runs from the staged runtime
    agent_install = None
    _artifact = None

# Captured at process startup so an on-disk replacement cannot make an
# already running daemon report the new release before launchd restarts it.
RUNTIME_ENTRY_SHA256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


STATE_ROOT = Path("/private/var/db/base-maintenance")
SOCKET_PATH = Path("/private/var/run/base-maintenance.sock")
MAINTENANCE_ROOT = Path("/usr/local/libexec/base-maintenance")
SERVICE_LABEL = "com.layho.base-maintenance"
PLIST_SOURCE = Path("deploy/app-init/service/" + SERVICE_LABEL + ".plist")
AGENT_RUNTIME_ROOT = Path("/usr/local/libexec/base-agent")
POLICY_SCHEMA = 1
MAX_REQUEST_BYTES = 8192
MAX_RESPONSE_BYTES = 4096

# Fixed system-domain service registry: component -> launchd label.
SYSTEM_SERVICES = {
    "agent": "com.layho.base-agent",
    "codex-executor": "com.layho.base-agent.executor.codex",
    "macci": "com.layho.macci",
    "preview-merge": "com.layho.delivery.preview-merge",
    "main-publish": "com.layho.delivery.main-publish",
    "receipts": "com.layho.delivery.receipts",
    "hostops": "com.layho.hostops.agent",
}
# Host services the agent layer runs as the operator's LaunchAgents live in
# the gui domain; only the agent runtime and its executor are system daemons.
USER_DOMAIN_SERVICES = frozenset({"macci", "preview-merge", "main-publish", "receipts", "hostops"})
RESTARTABLE = frozenset(SYSTEM_SERVICES)


def _operator_uid():
    try:
        import pwd
        return pwd.getpwnam("layho").pw_uid
    except (KeyError, OSError, ImportError):
        return None


def _service_domain(component):
    if component in USER_DOMAIN_SERVICES:
        uid = _operator_uid()
        if uid is None:
            raise MaintenanceError("operator identity is unavailable")
        return f"gui/{uid}"
    return "system"
COMPONENTS = ("agent-runtime", "agent-socket", "host-services", "credentials", "app-environments",
             "agent", "codex-executor", "macci", "preview-merge", "main-publish", "receipts", "hostops")
ACTIONS = ("diagnostics", "service_restart", "agent_runtime_switch", "agent_runtime_rollback",
           "health_check", "permission_repair", "policy_status",
           "credential_status", "credential_store", "credential_verify", "credential_disable",
           "environment_provision", "environment_backup", "environment_restore")
CREDENTIAL_FIELDS = {
    "credential_status": ("slot",),
    "credential_verify": ("slot",),
    "credential_disable": ("slot", "reason"),
    "credential_store": ("slot", "value", "expected_generation", "source"),
}
ENVIRONMENT_FIELDS = {
    "environment_provision": ("label", "environment", "paths"),
    "environment_backup": ("label", "environment", "paths"),
    "environment_restore": ("label", "environment", "paths", "backup"),
}
APP_LABEL = re.compile(r"[a-z0-9][a-z0-9-]{0,63}\Z")
ENVIRONMENT_ROOT = Path("/private/var/db/app-environments")
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")
SHA = re.compile(r"[0-9a-f]{64}\Z")

# Reviewed generation of the maintenance runtime's imported trusted modules.
# maintenance.py itself is repo-reviewed, staged root-only and recorded in the
# policy at authorize time; the digest never covers the file holding the pin.
MAINTENANCE_FILES = (
    "deploy/agent_service/install.py",
    "deploy/agent_service/macos_executor.py",
    "deploy/app-init/credentials.py",
)
MAINTENANCE_DIGEST = "600265fb019933537c04643971f3a186d8d050e2d3ce2acd89bbe5ea74a28d6b"
PLIST_DIGEST = "b02ddb47cda9f22f46f9ca6bd2f49b66ebd3c5b57834e9869533197eb758b2a0"


class MaintenanceError(RuntimeError):
    pass


def _root_ok():
    """Production state requires root ownership; MAINTENANCE_TEST relaxes it
    for the isolated unit-test state roots (documented test-only escape)."""
    return bool(os.environ.get("MAINTENANCE_TEST")) or os.geteuid() == 0


def maintenance_digest(source):
    if _artifact is None:
        raise MaintenanceError("artifact helper unavailable")
    digest, _ = _artifact(source, MAINTENANCE_FILES)
    return digest


def policy_path(root=STATE_ROOT):
    return root / "policy.json"


def ledger_path(root=STATE_ROOT):
    return root / "ledger.sqlite3"


def default_policy(authorized_uids, admin_uid):
    return {
        "schema": POLICY_SCHEMA, "version": 1,
        "authorized_uids": sorted({int(uid) for uid in authorized_uids} | {int(admin_uid), 0}),
        # uid 0 is the administrator identity and stays authorized.
        "actions": list(ACTIONS),
        "components": list(COMPONENTS),
        "max_request_ttl": 300,
        "trusted_digests": {},
        "created_at": int(time.time()),
    }


def validate_policy(data):
    required = {"schema", "version", "authorized_uids", "actions", "components",
                "max_request_ttl", "trusted_digests", "created_at"}
    if (not isinstance(data, dict) or set(data) != required or data["schema"] != POLICY_SCHEMA
            or type(data["version"]) is not int or not 0 < data["version"] < 2**31
            or not isinstance(data["authorized_uids"], list) or not data["authorized_uids"]
            or not all(isinstance(uid, int) and 0 <= uid < 2**32 for uid in data["authorized_uids"])
            or not isinstance(data["actions"], list) or not set(data["actions"]) <= set(ACTIONS)
            or not isinstance(data["components"], list) or not set(data["components"]) <= set(COMPONENTS)
            or type(data["max_request_ttl"]) is not int or not 0 < data["max_request_ttl"] <= 3600
            or not isinstance(data["trusted_digests"], dict)
            or not set(data["trusted_digests"]) <= {"agent-runtime", "maintenance", "maintenance-entry"}
            or not all(SHA.fullmatch(str(value)) for value in data["trusted_digests"].values())
            or type(data["created_at"]) is not int):
        raise MaintenanceError("invalid maintenance policy")
    return data


def read_policy(root=STATE_ROOT):
    path = policy_path(root)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as error:
        raise MaintenanceError(f"maintenance policy unreadable: {error}") from None
    with os.fdopen(fd, "r", encoding="utf-8") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or (not _root_ok() and info.st_uid != 0)
                or info.st_mode & 0o077 or info.st_size > 16384):
            raise MaintenanceError("unsafe maintenance policy file")
        data = json.load(stream)
    return validate_policy(data)


def open_ledger(root=STATE_ROOT):
    path = ledger_path(root)
    try:
        info = path.lstat()
    except OSError as error:
        raise MaintenanceError("maintenance ledger missing") from None
    if (not stat.S_ISREG(info.st_mode) or (not _root_ok() and info.st_uid != 0)
            or info.st_mode & 0o077):
        raise MaintenanceError("unsafe maintenance ledger")
    db = sqlite3.connect(str(path))
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA busy_timeout=5000")
    return db


def bootstrap_state(root, policy):
    validate_policy(policy)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = root.lstat()
    if (not stat.S_ISDIR(info.st_mode) or (not _root_ok() and info.st_uid != 0)
            or info.st_mode & 0o077):
        raise MaintenanceError("unsafe maintenance state root")
    os.chmod(root, 0o700)
    for path in (policy_path(root), ledger_path(root)):
        if path.exists():
            raise MaintenanceError(f"maintenance state already initialized: {path.name}")
    staged = root / ".policy.staging"
    staged.write_text(json.dumps(policy, sort_keys=True))
    os.chmod(staged, 0o600)
    os.replace(staged, policy_path(root))
    db = sqlite3.connect(str(ledger_path(root)))
    db.execute("""CREATE TABLE transactions (
        id TEXT PRIMARY KEY, action TEXT NOT NULL, component TEXT NOT NULL,
        created INTEGER NOT NULL, expires INTEGER NOT NULL, peer_uid INTEGER NOT NULL,
        status TEXT NOT NULL)""")
    db.execute("""CREATE TABLE audits (
        sequence INTEGER PRIMARY KEY AUTOINCREMENT, at INTEGER NOT NULL,
        action TEXT NOT NULL, component TEXT NOT NULL, status TEXT NOT NULL,
        detail TEXT NOT NULL DEFAULT '')""")
    db.commit()
    db.close()
    os.chmod(ledger_path(root), 0o600)


def peer_uid(connection):
    """Peer credential: getpeereid, then Linux SO_PEERCRED (struct ucred),
    then Darwin LOCAL_PEERCRED (xucred). Fail closed when none is available."""
    if hasattr(connection, "getpeereid"):
        return int(connection.getpeereid()[0])
    if hasattr(socket, "SO_PEERCRED"):
        # struct ucred: pid, uid, gid (three native ints); uid at offset 4.
        data = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        if len(data) >= 8:
            return int(struct.unpack("<i", data[4:8])[0])
    if hasattr(socket, "LOCAL_PEERCRED"):
        data = connection.getsockopt(0, socket.LOCAL_PEERCRED, 76)
        if len(data) >= 8:
            return int(struct.unpack("<i", data[4:8])[0])
    raise MaintenanceError("peer identity unavailable")


def _bounded_launchctl_print(label, timeout=4, domain="system", *, strict=False, identity=False):
    """Fixed-argv read-only launchctl print; only fixed fields escape.

    Raw launchctl output can carry environment values and paths, so the
    response is reduced to state/pid/exit fields with no free text."""
    try:
        result = subprocess.run(["/bin/launchctl", "print", f"{domain}/{label}"],
                                capture_output=True, text=True, timeout=timeout,
                                stdin=subprocess.DEVNULL, check=False,
                                env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"} if strict else None)
    except (OSError, subprocess.SubprocessError):
        return {"label": label, "state": "unknown"}
    stdout = result.stdout or ""
    if strict and result.returncode and not any(
            detail in (result.stderr or "").lower() for detail in
            ("could not find service", "service not found", "no such process")):
        return {"label": label, "state": "unknown"}
    pid_match = re.search(r"(?m)^\s*pid = (\d+)", stdout)
    exit_match = re.search(r"(?m)^\s*last exit code = (\d+)", stdout)
    observation = {
        "label": label, "state": "loaded" if result.returncode == 0 else "not_loaded",
        "exit_code": result.returncode, "pid": int(pid_match.group(1)) if pid_match else None,
        "last_exit_code": int(exit_match.group(1)) if exit_match else None,
    }

    if identity:
        username = re.search(r"(?m)^\s*username = ([A-Za-z0-9_.-]+)\s*$", stdout)
        observation["username"] = username.group(1) if username else None
    return observation


def _restart_service(component):
    if component not in RESTARTABLE:
        raise MaintenanceError("component is not in the restart whitelist")
    label = SYSTEM_SERVICES[component]
    domain = _service_domain(component)
    try:
        result = subprocess.run(["/bin/launchctl", "kickstart", "-k", f"{domain}/{label}"],
                                capture_output=True, text=True, timeout=30,
                                stdin=subprocess.DEVNULL, check=False)
    except (OSError, subprocess.SubprocessError) as error:
        raise MaintenanceError(f"restart refused by launchd: {type(error).__name__}") from None
    return {"label": label, "kickstart_exit": result.returncode,
            "state": "restarted" if result.returncode == 0 else "refused",
            "detail": (result.stderr or "")[-200:]}


def _selected_runtime():
    """The runtime root holds numbered generations; the selected one is the
    current symlink target, and only that tree can be verified. A flat legacy
    root (an artifact tree directly, pre-generation layout) is also valid."""
    current = AGENT_RUNTIME_ROOT / "current"
    try:
        target = current.readlink() if current.is_symlink() else None
    except OSError:
        target = None
    text = str(target) if target is not None else ""
    if not re.fullmatch(r"[0-9a-f]{64}", text):
        text = Path(text).name if text else ""
    if re.fullmatch(r"[0-9a-f]{64}", text):
        return current, text
    if (AGENT_RUNTIME_ROOT / "app/__init__.py").is_file():
        return AGENT_RUNTIME_ROOT, ""
    raise MaintenanceError("agent runtime selection cannot be verified")


def _agent_runtime_artifact(runtime):
    if agent_install is None or _artifact is None:
        raise MaintenanceError("trusted agent installer unavailable")
    if SHA.fullmatch(runtime.name):
        record = STATE_ROOT / ("agent-runtime-files-" + runtime.name + ".json")
        try:
            fd = os.open(record, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            pass
        else:
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1
                        or info.st_mode & 0o077 or not 0 < info.st_size <= 16384):
                    raise MaintenanceError("unsafe Agent runtime inventory")
                inventory = json.loads(stream.read(16385))
            if (type(inventory) is not list or not 0 < len(inventory) <= 256
                    or any(not isinstance(name, str) or not re.fullmatch(
                        r"(?:app|deploy/agent_service)/(?:[A-Za-z0-9_][A-Za-z0-9_.-]*/)*[A-Za-z0-9_][A-Za-z0-9_.-]*", name)
                           for name in inventory) or len(set(inventory)) != len(inventory)):
                raise MaintenanceError("invalid Agent runtime inventory")
            return _artifact(runtime, inventory)[0]
    inventory = tuple(agent_install.FILES)
    # The installed maintenance helper can predate either lifecycle module.
    # Only these reviewed additions are allowed, and their bytes participate
    # in the same independently approved digest as the original inventory.
    additions = ("deploy/agent_service/application_lifecycle.py",
                 "deploy/agent_service/hostops_lifecycle.py")
    inventory += tuple(name for name in additions if name not in inventory and os.path.lexists(runtime / name))
    return _artifact(runtime, inventory)[0]


def _runtime_digest_check(policy):
    selected, target = _selected_runtime()
    observed = _agent_runtime_artifact(selected)
    if target and observed != target:
        raise MaintenanceError("agent runtime generation does not match its selection")
    expected = policy["trusted_digests"].get("agent-runtime")
    if not expected or observed != expected:
        raise MaintenanceError("agent runtime digest does not match the authorized policy")
    return observed


def _runtime_switch(policy, version, rollback=False):
    if agent_install is None:
        raise MaintenanceError("trusted agent installer unavailable")
    observed = _runtime_digest_check(policy)
    current = AGENT_RUNTIME_ROOT / "current"
    if rollback:
        known = AGENT_RUNTIME_ROOT / "known-good"
        if not known.is_symlink():
            raise MaintenanceError("no known-good generation to roll back to")
        previous = str(known.readlink())
        if previous == observed:
            raise MaintenanceError("runtime already at the known-good generation")
        agent_install.activate(AGENT_RUNTIME_ROOT, previous,
                               agent_install.reload_launchd_service("system/" + agent_install.LABEL),
                               lambda digest: agent_install.verify_health(agent_install.SOCK, digest))
        return {"generation": previous, "rollback": True}
    if not SHA.fullmatch(str(version)):
        raise MaintenanceError("invalid runtime digest")
    if version == observed:
        raise MaintenanceError("runtime already at the requested generation")
    agent_install.activate(AGENT_RUNTIME_ROOT, version,
                           agent_install.reload_launchd_service("system/" + agent_install.LABEL),
                           lambda digest: agent_install.verify_health(agent_install.SOCK, digest))
    return {"generation": version, "rollback": False}


def _permission_repair(component):
    """Re-apply only the reviewed measured permission plan for the agent socket."""
    if component != "agent-socket":
        raise MaintenanceError("component has no authorized permission repair")
    from deploy.agent_service.macos_executor import (
        add_user_search, measure_directory_model, plan, require_migrated_definition,
    )
    require_migrated_definition()
    measured = measure_directory_model(Path("/private/var/db/base-agent"))
    step, reason = plan(measured["model"], set(), measured, 498, 499)
    if step == "use":
        return {"step": step, "detail": reason}
    if step == "add-search" and callable(add_user_search):
        add_user_search("/private/var/db/base-agent")
        return {"step": step, "detail": reason}
    raise MaintenanceError(f"unapproved permission step: {step}")


def execute(action, component, policy, *, root=STATE_ROOT, fields=None):
    """Dispatch one fixed action; every step stays inside the whitelist."""
    fields = fields or {}
    if action == "diagnostics":
        return {"services": [_bounded_launchctl_print(label, domain=_service_domain(name))
                             for name, label in SYSTEM_SERVICES.items()]}
    if action == "policy_status":
        policy = read_policy(root)
        return {"policy_version": policy["version"],
                "authorized_uids": policy["authorized_uids"],
                "entry_sha256": RUNTIME_ENTRY_SHA256}
    if action == "health_check":
        services = {name: _bounded_launchctl_print(label, domain=_service_domain(name))
                    for name, label in SYSTEM_SERVICES.items()}
        health = None
        if policy["trusted_digests"].get("agent-runtime") and agent_install is not None:
            health = agent_install.verify_health(agent_install.SOCK,
                                                 policy["trusted_digests"]["agent-runtime"])
        return {"services": services, "agent_health": health}
    if action == "service_restart":
        return _restart_service(component)
    if action == "agent_runtime_switch":
        version = policy["trusted_digests"].get("agent-runtime")
        if not version:
            raise MaintenanceError("no authorized agent runtime digest in policy")
        return _runtime_switch(policy, version, rollback=False)
    if action == "agent_runtime_rollback":
        return _runtime_switch(policy, "", rollback=True)
    if action == "permission_repair":
        return _permission_repair(component)
    if action == "environment_provision":
        return _environment_provision(fields)
    if action == "environment_backup":
        return _environment_backup(fields)
    if action == "environment_restore":
        return _environment_restore(fields)
    if action in CREDENTIAL_FIELDS:
        import credentials as credential_vault  # staged beside this module
        if action == "credential_status":
            return credential_vault.status(fields.get("slot"))
        if action == "credential_store":
            return credential_vault.store(fields["slot"], fields["value"],
                                          fields["expected_generation"], fields["source"])
        if action == "credential_verify":
            return credential_vault.verify(fields["slot"], [])
        if action == "credential_disable":
            return credential_vault.disable(fields["slot"], fields["reason"])
    raise MaintenanceError(f"action not implemented: {action}")


def validate_request(request, peer_uid, policy, now=None):
    """Fail closed on identity, scope, freshness; replay is ledger-enforced."""
    now = int(time.time()) if now is None else int(now)
    base = {"schema", "transaction_id", "action", "component", "created_at",
            "expires_at", "policy_version", "nonce"}
    if not isinstance(request, dict) or not set(request).issuperset(base) or request.get("schema") != 1:
        raise MaintenanceError("invalid request shape")
    action = request["action"]
    component = request["component"]
    if not isinstance(action, str) or not isinstance(component, str):
        raise MaintenanceError("invalid request shape")
    extras = tuple(CREDENTIAL_FIELDS.get(action, ()) or ENVIRONMENT_FIELDS.get(action, ()))
    if set(request) != base | set(extras):
        raise MaintenanceError("invalid request shape")
    if peer_uid not in policy["authorized_uids"]:
        raise MaintenanceError("requesting identity is not authorized")
    if action != "policy_status" and request["policy_version"] != policy["version"]:
        raise MaintenanceError("policy version mismatch")
    if action not in policy["actions"] or action not in ACTIONS:
        raise MaintenanceError("action is not authorized")
    if component not in policy["components"] or component not in COMPONENTS:
        raise MaintenanceError("component is not authorized")
    if not UUID.fullmatch(str(request["transaction_id"])):
        raise MaintenanceError("invalid transaction id")
    if not isinstance(request["nonce"], str) or not 8 <= len(request["nonce"]) <= 64:
        raise MaintenanceError("invalid nonce")
    created, expires = request["created_at"], request["expires_at"]
    if (type(created) is not int or type(expires) is not int
            or expires - created > policy["max_request_ttl"]
            or created > now + 30 or expires <= now or expires <= created):
        raise MaintenanceError("request window is invalid or expired")
    if action == "service_restart" and component not in RESTARTABLE:
        raise MaintenanceError("component is not restartable")
    if action in {"agent_runtime_switch", "agent_runtime_rollback"} and component != "agent-runtime":
        raise MaintenanceError("runtime actions target agent-runtime only")
    if action == "permission_repair" and component != "agent-socket":
        raise MaintenanceError("permission repair targets agent-socket only")
    if action in {"diagnostics", "health_check", "policy_status"} and component != "host-services":
        raise MaintenanceError("diagnostics target host-services only")
    fields = {}
    if action in CREDENTIAL_FIELDS:
        if component != "credentials":
            raise MaintenanceError("credential actions target credentials only")
        slot = request.get("slot")
        if slot not in ("web_pat", "forge_pat", "macci_pat",
                        "notify_smtp", "notify_wecom", "notify_webhook"):
            raise MaintenanceError("unknown credential slot")
        fields["slot"] = slot
        if action == "credential_store":
            value = request.get("value")
            if not isinstance(value, str) or not 20 <= len(value) <= 300:
                raise MaintenanceError("invalid credential value")
            expected = request.get("expected_generation")
            if expected is not None and (type(expected) is not int or expected < 0):
                raise MaintenanceError("invalid expected generation")
            source = request.get("source")
            if not isinstance(source, str) or not source or len(source) > 120:
                raise MaintenanceError("invalid credential source")
            fields.update({"value": value, "expected_generation": expected, "source": source})
        if action == "credential_disable":
            reason = request.get("reason")
            if not isinstance(reason, str) or not reason or len(reason) > 120:
                raise MaintenanceError("invalid disable reason")
            fields["reason"] = reason
    elif action in ENVIRONMENT_FIELDS:
        if component != "app-environments":
            raise MaintenanceError("environment actions target app-environments only")
        label = request.get("label")
        if not isinstance(label, str) or not APP_LABEL.fullmatch(label):
            raise MaintenanceError("invalid application label")
        environment = request.get("environment")
        if environment not in ("main", "preview", "both"):
            raise MaintenanceError("invalid environment name")
        paths = request.get("paths")
        if not isinstance(paths, list) or not 1 <= len(paths) <= 20:
            raise MaintenanceError("invalid environment paths")
        root_prefix = str(ENVIRONMENT_ROOT / label) + "/"
        root_depth = len((ENVIRONMENT_ROOT / label).parts)
        for path in paths:
            if not isinstance(path, str) or not path:
                raise MaintenanceError("invalid environment path")
            parts = Path(path).parts
            if not path.startswith(root_prefix) \
                    or any(part in {"", ".", ".."} for part in parts[root_depth:]):
                raise MaintenanceError("environment path escapes the application root")
        if action == "environment_restore":
            backup = request.get("backup")
            if not isinstance(backup, str) or not backup.startswith(root_prefix) \
                    or any(part in {"", ".", ".."} for part in Path(backup).parts[root_depth:]):
                raise MaintenanceError("restore source escapes the application root")
            fields.update({"label": label, "environment": environment, "paths": paths,
                           "backup": backup})
        else:
            fields.update({"label": label, "environment": environment, "paths": paths})
    elif any(key in request for key in ("slot", "value", "expected_generation", "source", "reason",
                                        "label", "environment", "paths")):
        raise MaintenanceError("action-specific fields are not allowed for this action")
    return action, component, fields


# Application lifecycle has a separate, operator-provisioned authorization
# file. The legacy maintenance policy and HTTP HostOps credentials do not grant
# access to this protocol.
LIFECYCLE_SCHEMA = 2
LIFECYCLE_REGISTRY = "application-lifecycle.json"
LIFECYCLE_SOCKET = Path("/private/var/db/base-maintenance-ipc/lifecycle.sock")
LIFECYCLE_ROLES = frozenset({"web", "db", "updater", "feedback"})
LIFECYCLE_AUTOMATION = {
    "agent-poll": "com.layho.base-agent.preview-poll.",
    "agent-project": "com.layho.base-agent.project.",
    "agent-coordinator": "com.layho.base-agent.app-coordinator.",
}
LIFECYCLE_CONTROLS = frozenset({"service.start", "service.stop", "service.restart",
                                "service.install", "service.uninstall"})
LIFECYCLE_REGISTRATION_OPERATIONS = {
    "agent.status": "request_id", "agent.register": "request_id", "agent.credential": "credential_request_id",
    "agent.source": "source_operation_id", "agent.quiesce": "quiesce_id",
    "agent.drain": "drain_id", "agent.unregister": "unregister_id", "agent.restore": "restore_id",
}
LIFECYCLE_LAUNCHD = Path("/Library/LaunchDaemons")
LIFECYCLE_COORDINATOR_ROOT = Path("/private/var/db/base-agent-app-automation")
LIFECYCLE_CLEANUP_ROLE = "coordinator-runtime"
LIFECYCLE_AGENT_FILE_SUFFIXES = {
    "agent-app-token": ".token", "agent-forge-token": "-forge.token",
    "agent-git-helper": "-git-credential",
}
LIFECYCLE_AGENT_LOG_SUFFIXES = {
    "agent-poll-out": ".out.log", "agent-poll-err": ".err.log",
    "agent-project-out": "-project.out.log", "agent-project-err": "-project.err.log",
}
LIFECYCLE_WORKSPACE_ROLE = "agent-workspace"
LIFECYCLE_COORDINATOR_DATA = "coordinator-data"
LIFECYCLE_AGENT_PURGE_ROLES = ({LIFECYCLE_WORKSPACE_ROLE, LIFECYCLE_COORDINATOR_DATA}
                               | LIFECYCLE_AGENT_FILE_SUFFIXES.keys() | LIFECYCLE_AGENT_LOG_SUFFIXES.keys())
LIFECYCLE_AUTOMATION_ADOPTION_ROLES = ({LIFECYCLE_WORKSPACE_ROLE, LIFECYCLE_COORDINATOR_DATA}
                                      | LIFECYCLE_AGENT_FILE_SUFFIXES.keys())
LIFECYCLE_CLEANUP_ROLES = {LIFECYCLE_CLEANUP_ROLE} | LIFECYCLE_AGENT_PURGE_ROLES
LIFECYCLE_WORKSPACES = Path("/private/var/db/base-agent-workspaces")
LIFECYCLE_AGENT_LOGS = Path("/Users/_basepreview/.local/share/base-agent")
LIFECYCLE_AGENT_FILES = Path("/Users/_basepreview/.config/basepreview/apps")
LIFECYCLE_AUTOMATION_FILES = {"app_coordinator.py", "delivery_lane.py", "merge_refresh.py"}
LIFECYCLE_AUTOMATION_INVENTORY = "automation-inventory"
LIFECYCLE_GENERATION_ROLE = "generation"
LIFECYCLE_FIELDS = frozenset({
    "schema", "request_id", "correlation_id", "operation", "app_id",
    "environment", "generation", "resource_id", "policy_revision",
})


class LifecycleRequestError(ValueError):
    """A public code that cannot include request data or filesystem details."""


def _strict_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise LifecycleRequestError("INVALID_REQUEST")
        result[key] = value
    return result


def _positive_revision(value):
    return type(value) is int and 0 < value < 2**31


def _valid_purge_permit(permit, controller_uid):
    if type(permit) is not dict or not isinstance(permit.get("request_id"), str) or not UUID.fullmatch(permit["request_id"]):
        return False
    if set(permit) == {"request_id", "absent"}:
        return permit["absent"] is True
    return (set(permit) == {"request_id", "device", "inode", "uid"}
            and all(type(permit[key]) is int and 0 < permit[key] < 2**63 for key in ("device", "inode", "uid"))
            and permit["uid"] != controller_uid)


def _automation_forge_base(value):
    match = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})/api/v1", value)
    if not match or int(match[1]) > 65535:
        raise LifecycleRequestError("UNAVAILABLE")
    return value.removesuffix("/api/v1")


def _validate_lifecycle_status_request(request):
    if (type(request) is not dict or type(request.get("schema")) is not int or request["schema"] != LIFECYCLE_SCHEMA
            or not isinstance(request.get("operation"), str)):
        raise LifecycleRequestError("INVALID_REQUEST")
    preparing = request["operation"] == "automation.prepare"
    if set(request) != LIFECYCLE_FIELDS | ({"credentials"} if preparing else set()):
        raise LifecycleRequestError("INVALID_REQUEST")
    for key, pattern in (("request_id", UUID), ("correlation_id", UUID), ("app_id", SHA)):
        if not isinstance(request[key], str) or not pattern.fullmatch(request[key]):
            raise LifecycleRequestError("INVALID_REQUEST")
    if (request["environment"] not in ("main", "preview")
            or not isinstance(request["resource_id"], str)
            or request["resource_id"] not in LIFECYCLE_ROLES | LIFECYCLE_AUTOMATION.keys()
            | LIFECYCLE_CLEANUP_ROLES | {"registration", LIFECYCLE_AUTOMATION_INVENTORY, LIFECYCLE_GENERATION_ROLE}
            or not _positive_revision(request["generation"])
            or not _positive_revision(request["policy_revision"])):
        raise LifecycleRequestError("INVALID_REQUEST")
    if (not isinstance(request["operation"], str)
            or request["operation"] not in LIFECYCLE_CONTROLS | LIFECYCLE_REGISTRATION_OPERATIONS.keys()
            | {"service.status", "service.plan", "service.uninstall.plan", "request.status",
               "resource.cleanup", "resource.cleanup.plan", "automation.prepare", "generation.advance", "generation.plan"}):
        raise LifecycleRequestError("OPERATION_UNAVAILABLE")
    if (request["resource_id"] == "registration") != (request["operation"] in LIFECYCLE_REGISTRATION_OPERATIONS):
        raise LifecycleRequestError("INVALID_REQUEST")
    if request["resource_id"] in LIFECYCLE_AUTOMATION and request["operation"] not in {
            "service.status", "request.status", "service.plan", "service.install",
            "service.uninstall.plan", "service.uninstall"}:
        raise LifecycleRequestError("OPERATION_UNAVAILABLE")
    if preparing:
        credentials = request["credentials"]
        if (type(credentials) is not dict or set(credentials) != {"application", "forge"}
                or not isinstance(credentials["application"], str)
                or not re.fullmatch(r"[A-Za-z0-9_-]{43}", credentials["application"])
                or not isinstance(credentials["forge"], str)
                or not re.fullmatch(r"[A-Za-z0-9_-]{20,300}", credentials["forge"])
                or credentials["application"] == credentials["forge"]):
            raise LifecycleRequestError("INVALID_REQUEST")
    if (preparing and request["resource_id"] != LIFECYCLE_AUTOMATION_INVENTORY
            or request["resource_id"] == LIFECYCLE_AUTOMATION_INVENTORY
            and request["operation"] not in {"automation.prepare", "request.status"}):
        raise LifecycleRequestError("INVALID_REQUEST")
    if (request["resource_id"] == LIFECYCLE_GENERATION_ROLE) != (request["operation"] in {"generation.advance", "generation.plan"}):
        raise LifecycleRequestError("INVALID_REQUEST")
    cleanup_operations = {"resource.cleanup", "resource.cleanup.plan"}
    if (request["resource_id"] in LIFECYCLE_CLEANUP_ROLES and request["operation"] not in cleanup_operations | {"request.status"}
            or request["resource_id"] not in LIFECYCLE_CLEANUP_ROLES and request["operation"] in cleanup_operations
            or request["resource_id"] == LIFECYCLE_CLEANUP_ROLE and request["operation"] == "resource.cleanup.plan"):
        raise LifecycleRequestError("INVALID_REQUEST")


def _read_lifecycle_registry(root):
    """Open the independent root-owned authorization registry by descriptor."""
    try:
        directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            owner = os.fstat(directory)
            if owner.st_uid != 0 or owner.st_mode & 0o022:
                raise LifecycleRequestError("UNAVAILABLE")
            fd = os.open(LIFECYCLE_REGISTRY, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1
                        or info.st_mode & 0o077 or info.st_size > 65536):
                    raise LifecycleRequestError("UNAVAILABLE")
                raw = stream.read(65537)
        finally:
            os.close(directory)
        if len(raw) > 65536:
            raise LifecycleRequestError("UNAVAILABLE")
        data = json.loads(raw, object_pairs_hook=_strict_object)
    except (OSError, ValueError, RecursionError):
        raise LifecycleRequestError("UNAVAILABLE") from None
    return _validate_lifecycle_registry(data)


def _validate_lifecycle_registry(data):
    if (type(data) is not dict or set(data) != {"revision", "controller_uid", "applications"}
            or not _positive_revision(data["revision"]) or not _positive_revision(data["controller_uid"])
            or type(data["applications"]) is not dict or len(data["applications"]) > 100
            or not all(SHA.fullmatch(app_id) for app_id in data["applications"])):
        raise LifecycleRequestError("UNAVAILABLE")
    # launchd labels use the short app id, so separate authorization subjects
    # cannot be registered against the same launchd namespace.
    if len({app_id[:12] for app_id in data["applications"]}) != len(data["applications"]):
        raise LifecycleRequestError("UNAVAILABLE")
    cleanup_owners = set()
    automation_owners = set()
    projects_seen = set()
    project_collisions = set()
    active_ports = set()
    for app_id, item in data["applications"].items():
        if (type(item) is not dict or set(item) != {"repository", "environments"}
                or not isinstance(item["repository"], str)
                or not re.fullmatch(r"[a-z0-9][a-z0-9._-]*/[a-z0-9][a-z0-9._-]*", item["repository"])
                or item["repository"] == "layho/web-app-init-base-env"
                or hashlib.sha256(item["repository"].encode("ascii")).hexdigest() != app_id
                or type(item["environments"]) is not dict
                or not set(item["environments"]) <= {"main", "preview"}):
            raise LifecycleRequestError("UNAVAILABLE")
        project = _coordinator_project(item["repository"])
        if project in projects_seen:
            project_collisions.add(project)
        projects_seen.add(project)
        for name, env in item["environments"].items():
            if (type(env) is not dict or not {"generation", "state", "services"} <= set(env)
                    or not set(env) <= {"generation", "state", "services", "start", "stop",
                                        "restart", "install", "uninstall", "template", "automation",
                                        "cleanup", "purge_resources", "registration", "successors"}
                    or not _positive_revision(env["generation"])
                    or env["state"] not in ("active", "revoked") or type(env["services"]) is not list
                    or any(not isinstance(role, str) or role not in LIFECYCLE_ROLES | LIFECYCLE_AUTOMATION.keys()
                           for role in env["services"])
                    or len(set(env["services"])) != len(env["services"])):
                raise LifecycleRequestError("UNAVAILABLE")
            if set(env["services"]) & LIFECYCLE_AUTOMATION.keys():
                if name != "preview" or project in {"app", "base", "panel"}:
                    raise LifecycleRequestError("UNAVAILABLE")
                automation_owners.add(project)
            if "successors" in env:
                successors = env["successors"]
                if type(successors) is not list or not 1 <= len(successors) <= 8:
                    raise LifecycleRequestError("UNAVAILABLE")
                successor_ids = set()
                for offset, successor in enumerate(successors, 1):
                    if (type(successor) is not dict or set(successor) != {"request_id", "profile"}
                            or not isinstance(successor["request_id"], str) or not UUID.fullmatch(successor["request_id"])
                            or successor["request_id"] in successor_ids or type(successor["profile"]) is not dict):
                        raise LifecycleRequestError("UNAVAILABLE")
                    successor_ids.add(successor["request_id"])
                    profile = successor["profile"]
                    if ("successors" in profile or profile.get("generation") != env["generation"] + offset
                            or profile.get("state") != "active" or profile.get("template") != env.get("template")):
                        raise LifecycleRequestError("UNAVAILABLE")
                    _validate_lifecycle_registry({"revision": data["revision"], "controller_uid": data["controller_uid"],
                                                 "applications": {app_id: {"repository": item["repository"],
                                                                          "environments": {name: profile}}}})
                    if not set(profile["services"]) <= set(env["services"]):
                        raise LifecycleRequestError("UNAVAILABLE")
            if "automation" in env:
                automation = env["automation"]
                if (name != "preview" or type(automation) is not dict
                        or not {"material", "forge_instance"} <= set(automation)
                        or not set(automation) <= {"material", "runtime", "forge_instance", "prepare_id", "adopt"}
                        or any(not isinstance(automation[key], str) or not SHA.fullmatch(automation[key])
                               for key in ("material", "runtime") if key in automation)
                        or not isinstance(automation["forge_instance"], str)
                        or ("prepare_id" in automation and (not isinstance(automation["prepare_id"], str)
                                                           or not UUID.fullmatch(automation["prepare_id"])))):
                    raise LifecycleRequestError("UNAVAILABLE")
                _automation_forge_base(automation["forge_instance"])
                if "adopt" in automation:
                    adoption = automation["adopt"]
                    if ("prepare_id" not in automation or type(adoption) is not dict or not adoption
                            or not set(adoption) <= LIFECYCLE_AUTOMATION_ADOPTION_ROLES
                            or any(type(evidence) is not dict or set(evidence) != {"device", "inode", "uid"}
                                   or any(type(value) is not int or not 0 < value < 2**63 for value in evidence.values())
                                   for evidence in adoption.values())):
                        raise LifecycleRequestError("UNAVAILABLE")
            if "registration" in env:
                from urllib.parse import urlsplit

                binding = env["registration"]
                if (env["state"] != "active" or type(binding) is not dict
                        or not {"request_id", "provider", "forge_instance"} <= set(binding)
                        or not set(binding) <= ({"provider", "forge_instance"}
                                                | set(LIFECYCLE_REGISTRATION_OPERATIONS.values()))
                        or any(not isinstance(binding[key], str) or not UUID.fullmatch(binding[key])
                               for key in set(binding) - {"provider", "forge_instance"})
                        or (name != "preview" and "source_operation_id" in binding)
                        or not isinstance(binding["request_id"], str) or not UUID.fullmatch(binding["request_id"])
                        or binding["provider"] not in ("gitea", "github")
                        or not isinstance(binding["forge_instance"], str) or len(binding["forge_instance"]) > 300):
                    raise LifecycleRequestError("UNAVAILABLE")
                try:
                    uri = urlsplit(binding["forge_instance"])
                    if (uri.scheme not in {"http", "https"} or not uri.hostname or uri.username is not None
                            or uri.password is not None or uri.query or uri.fragment
                            or ".." in uri.path.split("/") or "%" in uri.path):
                        raise ValueError()
                except ValueError:
                    raise LifecycleRequestError("UNAVAILABLE") from None
                if "automation" in env and (binding["provider"] != "gitea"
                        or binding["forge_instance"] != env["automation"]["forge_instance"]):
                    raise LifecycleRequestError("UNAVAILABLE")
            if "cleanup" in env:
                cleanup = env["cleanup"]
                if (name != "preview" or env["state"] != "revoked" or project in cleanup_owners
                        or type(cleanup) is not dict or set(cleanup) != {"request_id", "device", "inode", "uid"}
                        or not isinstance(cleanup["request_id"], str) or not UUID.fullmatch(cleanup["request_id"])
                        or any(type(cleanup[key]) is not int or not 0 < cleanup[key] < 2**63
                               for key in ("device", "inode", "uid"))
                        or cleanup["uid"] == data["controller_uid"]):
                    raise LifecycleRequestError("UNAVAILABLE")
                cleanup_owners.add(project)
            if "purge_resources" in env:
                permits = env["purge_resources"]
                if (name != "preview" or project in {"app", "base", "panel"}
                        or type(permits) is not dict
                        or not permits or not set(permits) <= LIFECYCLE_AGENT_PURGE_ROLES
                        or any(not _valid_purge_permit(permit, data["controller_uid"]) for permit in permits.values())
                        or len({permit["request_id"] for permit in permits.values()}) != len(permits)):
                    raise LifecycleRequestError("UNAVAILABLE")
                cleanup_owners.add(project)
            template = env.get("template")
            if template is not None and (type(template) is not dict or set(template) != {"uid", "port"}
                    or not _positive_revision(template["uid"]) or template["uid"] == data["controller_uid"]
                    or type(template["port"]) is not int or not 18000 <= template["port"] < 29000):
                raise LifecycleRequestError("UNAVAILABLE")
            if template is not None and env["state"] == "active":
                if template["port"] in active_ports:
                    raise LifecycleRequestError("UNAVAILABLE")
                active_ports.add(template["port"])
            for action in ("start", "stop", "restart", "install", "uninstall"):
                grants = env.get(action, {})
                roles = {"web", "db"}
                if action in {"install", "uninstall"}:
                    roles = LIFECYCLE_ROLES | LIFECYCLE_AUTOMATION.keys()
                if (type(grants) is not dict or not set(grants) <= roles
                        or not set(grants) <= set(env["services"])
                        or any(not isinstance(digest, str) or not (
                            (digest == "template" and template is not None)
                            or (digest == "automation-template" and role in LIFECYCLE_AUTOMATION
                                and "automation" in env and action in {"install", "uninstall"})
                            or (action != "install" and SHA.fullmatch(digest)))
                            or (role in LIFECYCLE_AUTOMATION and digest == "template")
                            for role, digest in grants.items())):
                    raise LifecycleRequestError("UNAVAILABLE")
    if (cleanup_owners | automation_owners) & project_collisions:
        raise LifecycleRequestError("UNAVAILABLE")
    return data


def _authorized_lifecycle_label(request, peer_uid, registry):
    if peer_uid != registry["controller_uid"]:
        raise LifecycleRequestError("AUTH_DENIED")
    if request["policy_revision"] != registry["revision"]:
        raise LifecycleRequestError("POLICY_STALE")
    app = registry["applications"].get(request["app_id"])
    if (type(app) is not dict or set(app) != {"repository", "environments"}
            or not isinstance(app["repository"], str) or type(app["environments"]) is not dict):
        raise LifecycleRequestError("RESOURCE_MISMATCH")
    repository = app["repository"]
    if (not re.fullmatch(r"[a-z0-9][a-z0-9._-]*/[a-z0-9][a-z0-9._-]*", repository)
            or repository == "layho/web-app-init-base-env"
            or hashlib.sha256(repository.encode("ascii")).hexdigest() != request["app_id"]):
        raise LifecycleRequestError("RESOURCE_MISMATCH")
    env = app["environments"].get(request["environment"])
    if type(env) is not dict:
        raise LifecycleRequestError("RESOURCE_MISMATCH")
    if request["operation"] == "generation.plan":
        successor = _approved_successor(env)
        if (request["generation"] != env["generation"]
                and (successor is None or request["generation"] != successor["profile"]["generation"])):
            raise LifecycleRequestError("GENERATION_STALE")
        return LIFECYCLE_GENERATION_ROLE
    if not _positive_revision(env.get("generation")) or env["generation"] != request["generation"]:
        raise LifecycleRequestError("GENERATION_STALE")
    if request["resource_id"] == "registration":
        field = LIFECYCLE_REGISTRATION_OPERATIONS[request["operation"]]
        if env["state"] != "active" or env.get("registration", {}).get(field) != request["request_id"]:
            raise LifecycleRequestError("AUTH_DENIED")
        return "registration"
    if request["resource_id"] in LIFECYCLE_CLEANUP_ROLES:
        resource = request["resource_id"]
        permit = env.get("cleanup") if resource == LIFECYCLE_CLEANUP_ROLE else env.get("purge_resources", {}).get(resource)
        if (not permit or permit["request_id"] != request["request_id"]
                or (resource == LIFECYCLE_CLEANUP_ROLE and env["state"] != "revoked")):
            raise LifecycleRequestError("AUTH_DENIED")
        return resource
    if request["resource_id"] == LIFECYCLE_AUTOMATION_INVENTORY:
        if (env["state"] != "active" or request["environment"] != "preview"
                or env.get("automation", {}).get("prepare_id") != request["request_id"]):
            raise LifecycleRequestError("AUTH_DENIED")
        return LIFECYCLE_AUTOMATION_INVENTORY
    if request["resource_id"] == LIFECYCLE_GENERATION_ROLE:
        if env["state"] not in {"active", "revoked"} or _approved_successor(env, request["request_id"]) is None:
            raise LifecycleRequestError("AUTH_DENIED")
        return LIFECYCLE_GENERATION_ROLE
    if env["state"] != "active" or request["resource_id"] not in env["services"]:
        raise LifecycleRequestError("RESOURCE_MISMATCH")
    return _lifecycle_job_label(request["app_id"], repository, request["environment"], request["resource_id"])


def _lifecycle_job_label(app_id, repository, environment, resource):
    if resource in LIFECYCLE_AUTOMATION:
        return LIFECYCLE_AUTOMATION[resource] + _coordinator_project(repository)
    label = "com.appinit." + app_id[:12]
    if environment == "preview":
        label += ".preview"
    return label + "." + resource


def _approved_successor(env, request_id=None):
    return next((item for item in env.get("successors", [])
                 if item["profile"]["generation"] == env["generation"] + 1
                 and (request_id is None or item["request_id"] == request_id)), None)


def _effective_lifecycle_registry(root):
    registry = _read_lifecycle_registry(root)
    if not any(env.get("successors") for app in registry["applications"].values()
               for env in app["environments"].values()):
        return registry
    db = _open_lifecycle_ledger(root)
    try:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='lifecycle_generation_cursor'").fetchone():
            return registry
        rows = db.execute("SELECT app, environment, generation FROM lifecycle_generation_cursor WHERE revision=?",
                          (registry["revision"],)).fetchall()
    finally:
        db.close()
    for app_id, environment, generation in rows:
        envs = registry["applications"].get(app_id, {}).get("environments", {})
        initial = envs.get(environment, {})
        successors = initial.get("successors", [])
        active = next((item["profile"] for item in successors if item["profile"]["generation"] == generation), None)
        if active is None:
            raise LifecycleRequestError("UNAVAILABLE")
        envs[environment] = {**active, "successors": successors}
    return registry


def _advance_lifecycle_generation(request, peer_uid, root, connection=None):
    import fcntl

    fd = os.open(_lifecycle_policy_lock(root), os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            raise LifecycleRequestError("BUSY") from None
        _require_lifecycle_connection(connection)
        registry = _effective_lifecycle_registry(root)
        _authorized_lifecycle_label(request, peer_uid, registry)
        app = registry["applications"][request["app_id"]]
        env = app["environments"][request["environment"]]
        approved = _approved_successor(env, request["request_id"])
        roles = LIFECYCLE_ROLES | LIFECYCLE_AUTOMATION.keys() if request["environment"] == "preview" else LIFECYCLE_ROLES
        for role in roles:
            label = _lifecycle_job_label(request["app_id"], app["repository"], request["environment"], role)
            if (_bounded_launchctl_print(label, strict=True)["state"] != "not_loaded"
                    or os.path.lexists(LIFECYCLE_LAUNCHD / (label + ".plist"))):
                raise LifecycleRequestError("BUSY")
        generation = approved["profile"]["generation"]
        db = _open_lifecycle_ledger(root)
        try:
            with db:
                db.execute("BEGIN IMMEDIATE")
                table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='lifecycle_service_bindings'").fetchone()
                if table and db.execute("SELECT 1 FROM lifecycle_service_bindings WHERE app=? AND environment=?",
                                        (request["app_id"], request["environment"])).fetchone():
                    raise LifecycleRequestError("BUSY")
                db.execute("""CREATE TABLE IF NOT EXISTS lifecycle_generation_cursor (
                    revision INTEGER NOT NULL, app TEXT NOT NULL, environment TEXT NOT NULL, generation INTEGER NOT NULL,
                    PRIMARY KEY(revision, app, environment))""")
                key = (registry["revision"], request["app_id"], request["environment"])
                current = db.execute("SELECT generation FROM lifecycle_generation_cursor WHERE revision=? AND app=? AND environment=?",
                                     key).fetchone()
                if current is not None and current[0] != request["generation"]:
                    raise LifecycleRequestError("GENERATION_STALE")
                db.execute("""INSERT INTO lifecycle_generation_cursor VALUES (?, ?, ?, ?)
                    ON CONFLICT(revision, app, environment) DO UPDATE SET generation=excluded.generation""", (*key, generation))
        finally:
            db.close()
    return {"resource": LIFECYCLE_GENERATION_ROLE, "state": "advanced", "generation": generation}


LIFECYCLE_RECEIPT_LIMIT = 10_000


def _open_lifecycle_ledger(root):
    # SQLite creates rollback journals beside the file. Both the directory
    # and existing database must be protected before opening it.
    for path, expected_type in ((Path(root), stat.S_ISDIR), (ledger_path(root), stat.S_ISREG)):
        info = path.lstat()
        if (not expected_type(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077
                or (path == ledger_path(root) and info.st_nlink != 1)):
            raise LifecycleRequestError("UNAVAILABLE")
    return open_ledger(root)


_SERVICE_BINDING_SCHEMA = """CREATE TABLE IF NOT EXISTS lifecycle_service_bindings (
    label TEXT PRIMARY KEY, app TEXT NOT NULL, environment TEXT NOT NULL,
    generation INTEGER NOT NULL, digest TEXT NOT NULL)"""


def _service_binding(request, digest):
    return (request["app_id"], request["environment"], request["generation"], digest)


def _existing_service_binding(db, label):
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='lifecycle_service_bindings'").fetchone():
        row = db.execute("SELECT app, environment, generation, digest FROM lifecycle_service_bindings WHERE label=?",
                         (label,)).fetchone()
        if row is not None:
            return tuple(row)
    return None


def _read_service_binding(root, label):
    ledger = ledger_path(root)
    info = ledger.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077 or info.st_nlink != 1:
        raise LifecycleRequestError("UNAVAILABLE")
    db = sqlite3.connect(ledger.as_uri() + "?mode=ro", uri=True, timeout=1)
    try:
        return _existing_service_binding(db, label)
    finally:
        db.close()


def _check_service_binding(root, request, label, digest, *, require_binding):
    current = _read_service_binding(root, label)
    if current != _service_binding(request, digest) and (require_binding or current is not None):
        raise LifecycleRequestError("RESOURCE_MISMATCH")


def _bind_template_service(root, request, label, digest, *, definition_exists, install=False, release=False,
                           rebind_absent=False):
    db = _open_lifecycle_ledger(root)
    try:
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(_SERVICE_BINDING_SCHEMA)
            current = _existing_service_binding(db, label)
            desired = _service_binding(request, digest)
            rebind = (rebind_absent and install and not definition_exists and current is not None
                      and current[:3] == desired[:3])
            if current != desired and (current is not None or definition_exists) and not rebind:
                raise LifecycleRequestError("RESOURCE_MISMATCH")
            if release:
                db.execute("DELETE FROM lifecycle_service_bindings WHERE label=?", (label,))
            elif rebind and current != desired:
                db.execute("UPDATE lifecycle_service_bindings SET digest=? WHERE label=?", (digest, label))
            elif install and current is None:
                db.execute("INSERT INTO lifecycle_service_bindings VALUES (?, ?, ?, ?, ?)", (label, *desired))
            elif not install and current is None:
                raise LifecycleRequestError("RESOURCE_MISMATCH")
    finally:
        db.close()


def _record_lifecycle_observation(db, request, peer, observer):
    db.execute("""CREATE TABLE IF NOT EXISTS lifecycle_receipts (
        request_id TEXT PRIMARY KEY, digest TEXT NOT NULL, peer INTEGER NOT NULL,
        app TEXT NOT NULL, environment TEXT NOT NULL, generation INTEGER NOT NULL,
        resource TEXT NOT NULL, policy_revision INTEGER NOT NULL, created INTEGER NOT NULL, response TEXT)""")
    scope = (peer, request["app_id"], request["environment"], request["generation"],
             request["resource_id"], request["policy_revision"])
    request_id = request["request_id"]
    audit_metadata = {key: request[key] for key in ("request_id", "correlation_id")}
    envelope = {"schema": LIFECYCLE_SCHEMA, **audit_metadata}
    digest = hashlib.sha256(json.dumps(
        request, sort_keys=True, separators=(",", ":")).encode("ascii")).hexdigest()
    resumable = (request["operation"] in {"automation.prepare", "generation.advance"} or request["operation"] == "resource.cleanup"
                 and request["resource_id"] in LIFECYCLE_AGENT_PURGE_ROLES)
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("""SELECT digest, peer, app, environment, generation, resource, policy_revision, response
                            FROM lifecycle_receipts WHERE request_id = ?""", (request_id,)).fetchone()
        if row:
            if tuple(row[1:7]) != scope:
                raise LifecycleRequestError("AUTH_DENIED")
            if request["operation"] != "request.status" and row[0] != digest:
                raise LifecycleRequestError("REQUEST_CONFLICT")
            if row[7] is None:
                if not resumable:
                    raise LifecycleRequestError("UNKNOWN_OUTCOME")
            else:
                result = json.loads(row[7])
                if request["operation"] == "request.status":
                    return {**envelope, "accepted": True, "code": "OK", "receipt": result}
                retry_codes = {"UNKNOWN_OUTCOME", "BUSY", "CONTROLLER_DISCONNECTED"}
                if request["operation"] == "automation.prepare":
                    retry_codes.add("RESOURCE_MISMATCH")
                if not resumable or result.get("code") not in retry_codes:
                    return result
        else:
            if request["operation"] == "request.status":
                raise LifecycleRequestError("REQUEST_NOT_FOUND")
            if db.execute("SELECT count(*) FROM lifecycle_receipts").fetchone()[0] >= LIFECYCLE_RECEIPT_LIMIT:
                raise LifecycleRequestError("RECEIPT_LIMIT")
            db.execute("INSERT INTO lifecycle_receipts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)",
                       (request_id, digest, *scope, int(time.time())))
    # The pending receipt is durable before observing launchd. No write lock
    # is held during the bounded service observation.
    try:
        observed = observer()
        code = {"unknown": "UNKNOWN_OUTCOME", "failed": "EXECUTION_FAILED"}.get(observed["state"], "OK")
        result = {**envelope, "accepted": code == "OK", "code": code, "observation": observed}
    except LifecycleRequestError as error:
        result = {**envelope, "accepted": False, "code": str(error)}
    except (OSError, subprocess.SubprocessError):
        raise LifecycleRequestError("UNKNOWN_OUTCOME") from None
    try:
        with db:
            db.execute("UPDATE lifecycle_receipts SET response = ? WHERE request_id = ?",
                       (json.dumps(result, sort_keys=True), request_id))
    except sqlite3.Error:
        raise LifecycleRequestError("UNKNOWN_OUTCOME") from None
    return result


def _registered_service_user(label, digest, controller_uid):
    import pwd

    parent = LIFECYCLE_LAUNCHD
    info = parent.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        raise LifecycleRequestError("RESOURCE_MISMATCH")
    fd = os.open(parent / (label + ".plist"), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1
                or info.st_mode & 0o022 or info.st_size > 65536):
            raise LifecycleRequestError("RESOURCE_MISMATCH")
        raw = stream.read(65537)
    if len(raw) > 65536 or hashlib.sha256(raw).hexdigest() != digest:
        raise LifecycleRequestError("RESOURCE_MISMATCH")
    spec = plistlib.loads(raw)
    if type(spec) is not dict or spec.get("Label") != label or not isinstance(spec.get("UserName"), str):
        raise LifecycleRequestError("RESOURCE_MISMATCH")
    account = pwd.getpwnam(spec["UserName"])
    if account.pw_uid in (0, controller_uid):
        raise LifecycleRequestError("RESOURCE_MISMATCH")
    return account.pw_name


def _control_lifecycle_service(action, label, account):
    before = _bounded_launchctl_print(label, strict=True, identity=True)
    target = f"system/{label}"
    if before["state"] == "not_loaded":
        if action == "stop":
            return {"label": label, "state": "not_loaded", "exit_code": 0}
        if action == "restart":
            return {"label": label, "state": "failed", "reason": "service_not_loaded"}
        command = ["bootstrap", "system", f"/Library/LaunchDaemons/{label}.plist"]
    elif before["state"] != "loaded" or before.get("username") != account:
        return {"label": label, "state": "failed", "reason": "live_service_identity_unverified"}
    elif action == "stop":
        command = ["bootout", target]
    elif action == "start" and before.get("pid"):
        return {"label": label, "state": "loaded", "pid": before["pid"], "exit_code": 0}
    elif action == "start":
        command = ["kickstart", target]
    elif before.get("pid"):
        command = ["kickstart", "-k", target]
    else:
        return {"label": label, "state": "failed", "reason": "service_not_running"}
    try:
        changed = subprocess.run(["/bin/launchctl", *command],
                                 capture_output=True, stdin=subprocess.DEVNULL, check=False, timeout=8,
                                 env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"})
    except (OSError, subprocess.SubprocessError):
        return {"label": label, "state": "unknown"}
    after = _bounded_launchctl_print(label, strict=True, identity=True)
    if changed.returncode != 0:
        return {"label": label, "state": "unknown", "exit_code": changed.returncode}
    if action == "stop" and after["state"] == "not_loaded":
        return {"label": label, "state": "not_loaded", "exit_code": 0}
    periodic = action == "start" and (
        label.endswith((".updater", ".feedback")) or label.startswith(LIFECYCLE_AUTOMATION["agent-poll"]))
    if (action != "stop" and after["state"] == "loaded" and after.get("username") == account
            and (periodic or after.get("pid")) and (action != "restart" or after["pid"] != before["pid"])):
        return {"label": label, "state": "loaded", "pid": after.get("pid"), "exit_code": 0}
    return {"label": label, "state": "unknown", "exit_code": changed.returncode}


def _protected_automation_bytes(path, limit):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1
                or info.st_mode & 0o022 or not 0 < info.st_size <= limit):
            raise LifecycleRequestError("RESOURCE_MISMATCH")
        data = stream.read(limit + 1)
    if not 0 < len(data) <= limit:
        raise LifecycleRequestError("RESOURCE_MISMATCH")
    return data


def _approved_automation_material(digest):
    import base64

    bundle = MAINTENANCE_ROOT / "automation-material" / digest
    for parent in (MAINTENANCE_ROOT, bundle.parent, bundle):
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise LifecycleRequestError("RESOURCE_MISMATCH")
    raw = _protected_automation_bytes(bundle / "bundle.json", 1024 * 1024)
    if hashlib.sha256(raw).hexdigest() != digest:
        raise LifecycleRequestError("RESOURCE_MISMATCH")
    envelope = json.loads(raw, object_pairs_hook=_strict_object)
    if (type(envelope) is not dict or set(envelope) != {"schema", "files"} or envelope["schema"] != 1
            or type(envelope["files"]) is not dict or set(envelope["files"]) != LIFECYCLE_AUTOMATION_FILES):
        raise LifecycleRequestError("RESOURCE_MISMATCH")
    for name, encoded in envelope["files"].items():
        if not isinstance(encoded, str) or _protected_automation_bytes(bundle / name, 256 * 1024) != base64.b64decode(
                encoded, validate=True):
            raise LifecycleRequestError("RESOURCE_MISMATCH")
    return bundle


def _approved_agent_job_runtime():
    policy = read_policy(STATE_ROOT)
    digest = policy["trusted_digests"].get("agent-runtime")
    if not isinstance(digest, str) or not SHA.fullmatch(digest):
        raise LifecycleRequestError("RESOURCE_MISMATCH")
    runtime = AGENT_RUNTIME_ROOT / digest
    for directory in (AGENT_RUNTIME_ROOT, runtime):
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise LifecycleRequestError("RESOURCE_MISMATCH")
    if (not (AGENT_RUNTIME_ROOT / "current").is_symlink()
            or str((AGENT_RUNTIME_ROOT / "current").readlink()) != digest
            or agent_install is None or _artifact is None):
        raise LifecycleRequestError("RESOURCE_MISMATCH")
    if _agent_runtime_artifact(runtime) != digest:
        raise LifecycleRequestError("RESOURCE_MISMATCH")
    return runtime


def _job_stdio(args, out, err):
    # launchd starts a non-root account before this fixed command opens logs.
    return ["/bin/bash", "-c",
            'umask 077; out=$1; err=$2; shift 2; /bin/mkdir -p "${out%/*}" || exit 1; exec "$@" >>"$out" 2>>"$err"',
            "app-init-service", str(out), str(err), *args]


def _automation_account(name, controller_uid):
    import pwd

    account = pwd.getpwnam(name)
    resource_home = Path("/Users") / name
    login_homes = {str(resource_home)}
    if name == "_basepreview":
        # A launchd-only account may have no login home. Its existing
        # app runtime uses the separately owned, fixed resource directory.
        login_homes.update(("/var/empty", "/private/var/empty"))
        if account.pw_shell not in {"/usr/bin/false", "/bin/false", "/sbin/nologin"}:
            raise LifecycleRequestError("RESOURCE_MISMATCH")
    if account.pw_uid in (0, controller_uid) or account.pw_dir not in login_homes:
        raise LifecycleRequestError("RESOURCE_MISMATCH")
    fd = _open_inventory_parent(resource_home, account.pw_uid, 0o022)
    os.close(fd)
    return account, resource_home


def _automation_job_template(registry, request, label, *, verify_inputs=True):
    app = registry["applications"][request["app_id"]]
    config = app["environments"]["preview"]["automation"]
    project = _coordinator_project(app["repository"])
    role = request["resource_id"]
    coordinator = role == "agent-coordinator"
    username = "layho" if coordinator else "_basepreview"
    account, resource_home = _automation_account(username, registry["controller_uid"])
    context = {"HOME": str(resource_home), "PATH": "/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin",
               "NO_PROXY": "localhost,127.0.0.1,::1", "no_proxy": "localhost,127.0.0.1,::1",
               "LC_ALL": "C"}
    if coordinator:
        material = (_approved_automation_material(config["material"]) if verify_inputs
                    else MAINTENANCE_ROOT / "automation-material" / config["material"])
        workdir = LIFECYCLE_COORDINATOR_ROOT / project
        forge_token = workdir / "gitea.token"
        args = ["/opt/homebrew/bin/python3", "-I", "-B", "-c",
                "import pathlib,runpy,sys; source=sys.argv.pop(1);"
                "sys.path.insert(0,str(pathlib.Path(source).parent));runpy.run_path(source,run_name='__main__')",
                str(material / "app_coordinator.py"), "--repository", app["repository"],
                "--web", _automation_forge_base(config["forge_instance"]), "--token-file", str(forge_token),
                "--merge-refresh", str(material / "merge_refresh.py")]
        logs = resource_home / "Library/Logs"
        out, err = (logs / f"{project}-coordinator{suffix}.log" for suffix in ("", ".err"))
        required = {forge_token}
    else:
        workdir = _approved_agent_job_runtime()
        app_token = LIFECYCLE_AGENT_FILES / f"{project}.token"
        forge_token = LIFECYCLE_AGENT_FILES / f"{project}-forge.token"
        helper = LIFECYCLE_AGENT_FILES / f"{project}-git-credential"
        context.update(APP_FORGE_PROVIDER="gitea", APP_FORGE_BASE_URL=config["forge_instance"],
                       APP_FORGE_TOKEN_FILE=str(forge_token), APP_VERIFY_PYTHON="/usr/bin/python3",
                       BASE_PROJECT_GIT_CREDENTIAL_HELPER=str(helper), BASE_PROJECT_TOKEN_FILE=str(forge_token))
        module = "github" if role == "agent-poll" else "project"
        args = ["/Library/Developer/CommandLineTools/usr/bin/python3", "-I", "-B", "-c",
                "import pathlib,runpy,sys;sys.path.insert(0,str(pathlib.Path.cwd().resolve()));"
                f"runpy.run_module('deploy.agent_service.{module}',run_name='__main__')",
                "--socket", "/private/var/db/base-agent/socket/service.sock"]
        logs = LIFECYCLE_AGENT_LOGS
        required = {app_token, forge_token}
        if role == "agent-poll":
            args.extend(["--application-token-file", str(app_token), "--github-token-file", str(forge_token)])
            out, err = (logs / "poll-logs" / f"{project}.{stream}.log" for stream in ("out", "err"))
        else:
            args.extend(["--token-file", str(app_token), "--repository", app["repository"],
                         "--workspaces", str(LIFECYCLE_WORKSPACES), "--watch"])
            out, err = (logs / f"{project}-project.{stream}.log" for stream in ("out", "err"))
            required.add(helper)
    for file in required if verify_inputs else ():
        info = file.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != account.pw_uid
                or info.st_nlink != 1 or info.st_mode & 0o077 or not 0 < info.st_size <= 4096):
            raise LifecycleRequestError("RESOURCE_MISMATCH")
        directory = file.parent.lstat()
        if not stat.S_ISDIR(directory.st_mode) or directory.st_uid != account.pw_uid or directory.st_mode & 0o077:
            raise LifecycleRequestError("RESOURCE_MISMATCH")
    payload = {"Label": label, "UserName": username, "WorkingDirectory": str(workdir),
               "ProgramArguments": _job_stdio(args, out, err), "EnvironmentVariables": context,
               "RunAtLoad": True, "Umask": 0o077}
    if role == "agent-poll":
        payload["StartInterval"] = 120
    else:
        payload.update(KeepAlive=True, ThrottleInterval=10)
    return plistlib.dumps(payload), username


def _open_inventory_parent(path, uid, denied_modes):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    current = os.open("/", flags)
    try:
        for part in Path(path).parts[1:]:
            child = os.open(part, flags, dir_fd=current)
            os.close(current)
            current = child
        attrs = os.fstat(current)
        if attrs.st_uid != uid or attrs.st_mode & denied_modes:
            raise LifecycleRequestError("RESOURCE_MISMATCH")
        return current
    except BaseException:
        os.close(current)
        raise


def _inventory_leaf(directory, name):
    try:
        return os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return None


def _claim_automation_inventory(root, request, project, *, unapproved_existing):
    db = _open_lifecycle_ledger(root)
    try:
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS lifecycle_automation_inventory (
                project TEXT PRIMARY KEY, app TEXT NOT NULL, generation INTEGER NOT NULL, request_id TEXT NOT NULL)""")
            row = db.execute("SELECT app, generation, request_id FROM lifecycle_automation_inventory WHERE project=?",
                             (project,)).fetchone()
            desired = (request["app_id"], request["generation"], request["request_id"])
            if row is None:
                if unapproved_existing:
                    raise LifecycleRequestError("RESOURCE_MISMATCH")
                db.execute("INSERT INTO lifecycle_automation_inventory VALUES (?, ?, ?, ?)", (project, *desired))
            elif tuple(row) != desired:
                if row[0] != request["app_id"] or row[1] + 1 != request["generation"]:
                    raise LifecycleRequestError("GENERATION_STALE")
                db.execute("UPDATE lifecycle_automation_inventory SET generation=?, request_id=? WHERE project=?",
                           (request["generation"], request["request_id"], project))
    finally:
        db.close()


def _unapproved_automation_inventory(config, observed):
    evidence = config.get("adopt", {})
    for role, attrs in observed.items():
        expected = evidence.get(role)
        if attrs is None:
            if expected is not None:
                return True
            continue
        if expected is None or (attrs.st_dev, attrs.st_ino, attrs.st_uid) != (
                expected["device"], expected["inode"], expected["uid"]):
            return True
    return False


def _inventory_directory(parent_path, parent, project, account, *, workspace=False):
    import tempfile

    attrs = _inventory_leaf(parent, project)
    if attrs is None:
        with tempfile.TemporaryDirectory(prefix=".app-prep-", dir=parent_path) as scratch:
            staging = Path(scratch) / "app"
            staging.mkdir(mode=0o700)
            if workspace:
                preview = staging / "preview"
                preview.mkdir(mode=0o700)
                for path in (staging, preview):
                    _set_lifecycle_acl(path, "_basecodex",
                                       "list,add_file,search,delete,add_subdirectory,delete_child,readattr,writeattr,"
                                       "readextattr,writeextattr,readsecurity,file_inherit,directory_inherit")
                    # The executor creates Git objects under its own UID with
                    # umask 077. The project bridge must be able to read those
                    # files even though it owns only the surrounding checkout.
                    _lifecycle_acl_grant(path, account.pw_name,
                                         "read,search,readattr,readextattr,readsecurity,"
                                         "file_inherit,directory_inherit")
                os.chown(preview, account.pw_uid, account.pw_gid)
            os.chown(staging, account.pw_uid, account.pw_gid)
            os.rename(staging, project, dst_dir_fd=parent)
            os.fsync(parent)
    directory = _open_inventory_parent(parent_path / project, account.pw_uid, 0o077)
    if workspace:
        try:
            preview = _inventory_leaf(directory, "preview")
            if (preview is None or not stat.S_ISDIR(preview.st_mode)
                    or preview.st_uid != account.pw_uid or preview.st_mode & 0o077):
                raise LifecycleRequestError("RESOURCE_MISMATCH")
        except BaseException:
            os.close(directory)
            raise
    return directory


def _inventory_identity(info):
    return (info.st_dev, info.st_ino, info.st_uid) if info is not None else None


def _permit_identity(permit):
    if not permit or permit.get("absent"):
        return None
    return (permit["device"], permit["inode"], permit["uid"])


def _credential_inventory_key(request, role, generation=None):
    return (request["app_id"], request["policy_revision"],
            request["generation"] if generation is None else generation, role)


def _credential_inventory(db, key):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='lifecycle_credential_inventory' "
                      "AND type='table'").fetchone():
        return None
    row = db.execute("SELECT operation, prior_device, prior_inode, prior_uid, device, inode, uid, committed "
                     "FROM lifecycle_credential_inventory WHERE app=? AND revision=? AND generation=? AND role=?",
                     key).fetchone()
    return (row[0], tuple(row[1:4]) if row[1] is not None else None, tuple(row[4:7]), row[7]) if row else None


def _lock_credential_inventory(root, request, stack, *, exclusive):
    import fcntl

    fd = os.open(Path(root) / (".credentials-" + request["app_id"] + ".lock"),
                 os.O_RDONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    handle = stack.enter_context(os.fdopen(fd, "rb"))
    info = os.fstat(handle.fileno())
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or info.st_nlink != 1 or info.st_mode & 0o077):
        raise LifecycleRequestError("UNAVAILABLE")
    try:
        fcntl.flock(handle, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
    except BlockingIOError:
        raise LifecycleRequestError("BUSY") from None
    return fd


def _remove_inventory_staging(address, owner):
    try:
        previous = address.lstat()
    except FileNotFoundError:
        return
    if (not stat.S_ISREG(previous.st_mode) or previous.st_uid not in (0, owner)
            or previous.st_nlink != 1 or previous.st_mode & 0o077):
        raise LifecycleRequestError("RESOURCE_MISMATCH")
    address.unlink()


def _write_inventory_file(root, directory, name, account, data, mode, request, role=None, permit=None):
    current = _inventory_leaf(directory, name)
    if current is not None and (not stat.S_ISREG(current.st_mode) or current.st_uid != account.pw_uid
                                or current.st_nlink != 1 or current.st_mode & 0o077):
        raise LifecycleRequestError("RESOURCE_MISMATCH")
    request_id = request["request_id"]
    address = Path(root) / f".app-secret-{request_id}-{role or 'coordinator'}"
    if role is not None:
        db = _open_lifecycle_ledger(root)
        try:
            _replace_inventory_credential(db, request, role, permit, current, address,
                                          directory, name, account, data, mode)
        finally:
            db.close()
        return
    _remove_inventory_staging(address, account.pw_uid)
    fd = os.open(address, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        try:
            stream.write(data)
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            os.fchown(stream.fileno(), account.pw_uid, account.pw_gid)
            os.fsync(stream.fileno())
            os.replace(address, name, dst_dir_fd=directory)
            os.fsync(directory)
        finally:
            address.unlink(missing_ok=True)


def _replace_inventory_credential(db, request, role, permit, current, address, directory, name,
                                  account, data, mode):
    key = _credential_inventory_key(request, role)
    request_id = request["request_id"]
    identity = _inventory_identity(current)
    row = _credential_inventory(db, key)
    if row is None:
        previous = _credential_inventory(db, _credential_inventory_key(request, role, request["generation"] - 1))
        if previous is not None and not previous[3]:
            raise LifecycleRequestError("RESOURCE_MISMATCH")
        approved = previous[2] if previous is not None else _permit_identity(permit)
        if identity is not None and identity != approved:
            raise LifecycleRequestError("RESOURCE_MISMATCH")
        # A crash before committing the intent can leave an unused private
        # temporary file. It has never authorized a destination inode.
        _remove_inventory_staging(address, account.pw_uid)
        fd = os.open(address, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            os.fchown(stream.fileno(), account.pw_uid, account.pw_gid)
            os.fsync(stream.fileno())
            replacement = _inventory_identity(os.fstat(stream.fileno()))
        parent = os.open(address.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
        # The exact staged inode is durable before it can become visible at
        # the approved name. No cleanup authority derives from the name.
        with db:
            db.execute("""CREATE TABLE IF NOT EXISTS lifecycle_credential_inventory (
                app TEXT NOT NULL, revision INTEGER NOT NULL, generation INTEGER NOT NULL,
                role TEXT NOT NULL, operation TEXT NOT NULL,
                prior_device INTEGER, prior_inode INTEGER, prior_uid INTEGER,
                device INTEGER NOT NULL, inode INTEGER NOT NULL, uid INTEGER NOT NULL,
                committed INTEGER NOT NULL CHECK(committed IN (0, 1)),
                PRIMARY KEY(app, revision, generation, role))""")
            db.execute("INSERT INTO lifecycle_credential_inventory VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)",
                       (*key, request_id, *(identity or (None, None, None)), *replacement))
        row = (request_id, identity, replacement, 0)

    operation, prior, replacement, committed = row
    if operation != request_id:
        raise LifecycleRequestError("REQUEST_CONFLICT")
    if committed:
        if identity != replacement:
            raise LifecycleRequestError("RESOURCE_MISMATCH")
        return
    if identity != replacement:
        if identity != prior:
            raise LifecycleRequestError("RESOURCE_MISMATCH")
        try:
            staged = address.lstat()
        except FileNotFoundError:
            raise LifecycleRequestError("RESOURCE_MISMATCH") from None
        if (not stat.S_ISREG(staged.st_mode) or staged.st_nlink != 1 or staged.st_mode & 0o077
                or _inventory_identity(staged) != replacement
                or _inventory_identity(_inventory_leaf(directory, name)) != prior):
            raise LifecycleRequestError("RESOURCE_MISMATCH")
        os.replace(address, name, dst_dir_fd=directory)
    os.fsync(directory)
    parent = os.open(address.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(parent)
    finally:
        os.close(parent)
    if _inventory_identity(_inventory_leaf(directory, name)) != replacement:
        raise LifecycleRequestError("RESOURCE_MISMATCH")
    with db:
        db.execute("UPDATE lifecycle_credential_inventory SET committed=1 "
                   "WHERE app=? AND revision=? AND generation=? AND role=?", key)


def _prepare_automation_inventory(request, peer_uid, root, connection=None):
    import fcntl

    fd = os.open(_lifecycle_policy_lock(root), os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as lock, ExitStack() as stack:
        try:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            raise LifecycleRequestError("BUSY") from None
        _require_lifecycle_connection(connection)
        registry = _effective_lifecycle_registry(root)
        _authorized_lifecycle_label(request, peer_uid, registry)
        app = registry["applications"][request["app_id"]]
        project = _coordinator_project(app["repository"])
        config = app["environments"]["preview"]["automation"]
        _lock_credential_inventory(root, request, stack, exclusive=True)
        _approved_automation_material(config["material"])
        _approved_agent_job_runtime()
        accounts = {name: _automation_account(name, registry["controller_uid"])[0]
                    for name in ("_basepreview", "layho", "_basecodex")}
        if len({account.pw_uid for account in accounts.values()}) != len(accounts):
            raise LifecycleRequestError("RESOURCE_MISMATCH")
        preview = accounts["_basepreview"]
        operator = accounts["layho"]
        for prefix in LIFECYCLE_AUTOMATION.values():
            if _bounded_launchctl_print(prefix + project, strict=True)["state"] != "not_loaded":
                raise LifecycleRequestError("BUSY")
        credentials = request["credentials"]
        paths = (f"{project}.token", f"{project}-forge.token", f"{project}-git-credential")
        files = _open_inventory_parent(LIFECYCLE_AGENT_FILES, preview.pw_uid, 0o077)
        stack.callback(os.close, files)
        workspaces = _open_inventory_parent(LIFECYCLE_WORKSPACES, 0, 0o077)
        stack.callback(os.close, workspaces)
        coordinators = _open_inventory_parent(LIFECYCLE_COORDINATOR_ROOT, 0, 0o022)
        stack.callback(os.close, coordinators)
        observed = {role: _inventory_leaf(files, project + suffix)
                    for role, suffix in LIFECYCLE_AGENT_FILE_SUFFIXES.items()}
        observed.update({LIFECYCLE_WORKSPACE_ROLE: _inventory_leaf(workspaces, project),
                         LIFECYCLE_COORDINATOR_DATA: _inventory_leaf(coordinators, project)})
        for role, attrs in observed.items():
            if attrs is None:
                continue
            if role in {LIFECYCLE_WORKSPACE_ROLE, LIFECYCLE_COORDINATOR_DATA}:
                owner = operator if role == LIFECYCLE_COORDINATOR_DATA else preview
                if not stat.S_ISDIR(attrs.st_mode) or attrs.st_uid != owner.pw_uid or attrs.st_mode & 0o077:
                    raise LifecycleRequestError("RESOURCE_MISMATCH")
            elif (not stat.S_ISREG(attrs.st_mode) or attrs.st_uid != preview.pw_uid
                  or attrs.st_nlink != 1 or attrs.st_mode & 0o077):
                raise LifecycleRequestError("RESOURCE_MISMATCH")
        _claim_automation_inventory(root, request, project,
                                    unapproved_existing=_unapproved_automation_inventory(config, observed))
        workspace = _inventory_directory(LIFECYCLE_WORKSPACES, workspaces, project, preview, workspace=True)
        os.close(workspace)
        coordinator = _inventory_directory(LIFECYCLE_COORDINATOR_ROOT, coordinators, project, operator)
        stack.callback(os.close, coordinator)
        script = ("#!/bin/sh\n[ \"${1-}\" = get ] || exit 0\n"
                  f"TOKEN_FILE={LIFECYCLE_AGENT_FILES / paths[1]}\n"
                  "[ -r \"$TOKEN_FILE\" ] || exit 1\n"
                  "printf 'username=_basepreview\\npassword=%s\\n' \"$(/bin/cat \"$TOKEN_FILE\")\"\n")
        values = ((credentials["application"] + "\n", 0o600),
                  (credentials["forge"] + "\n", 0o600), (script, 0o700))
        permits = app["environments"]["preview"].get("purge_resources", {})
        roles = ("agent-app-token", "agent-forge-token", "agent-git-helper")
        for role, name, (content, mode) in zip(roles, paths, values):
            _write_inventory_file(root, files, name, preview, content.encode("ascii"), mode,
                                  request, role, permits.get(role) or config.get("adopt", {}).get(role))
        _write_inventory_file(root, coordinator, "gitea.token", operator,
                              (credentials["forge"] + "\n").encode("ascii"), 0o600, request)
    return {"resource": LIFECYCLE_AUTOMATION_INVENTORY, "state": "prepared"}


def _service_template(registry, request, label, *, allow_missing_checkout=False):
    """Render a fixed app-owned launchd job from host-authorized data."""
    import pwd

    app = registry["applications"][request["app_id"]]
    environment = request["environment"]
    template = app["environments"][environment]["template"]
    account = pwd.getpwuid(template["uid"])
    if account.pw_uid in (0, registry["controller_uid"]) or Path(account.pw_dir) != Path("/Users") / account.pw_name:
        raise LifecycleRequestError("RESOURCE_MISMATCH")
    checkout = Path(account.pw_dir) / "Projects/app-init" / app["repository"].replace("/", "--")
    if environment == "preview":
        checkout = checkout.with_name(checkout.name + "-preview")
    home = Path(account.pw_dir)
    for directory in (home, *reversed(tuple(checkout.parents)[:2]), checkout):
        try:
            info = directory.lstat()
        except FileNotFoundError:
            if allow_missing_checkout and directory != home:
                continue
            raise
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != account.pw_uid or info.st_mode & 0o022:
            raise LifecycleRequestError("RESOURCE_MISMATCH")
    role = request["resource_id"]
    context = {"HOME": account.pw_dir, "PATH": "/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin",
               "GIT_SSH_COMMAND": "/usr/bin/ssh -o BatchMode=yes",
               "APP_INIT_SYSTEM_SERVICE": "1"}
    if environment == "preview":
        context.update(TRACK_BRANCH="preview", APP_INIT_PORT=str(template["port"]))
    manager = str(checkout / "deploy/macmini/manage.sh")
    if role == "db":
        socket_dir = "/private/tmp/" + label.removesuffix(".db")
        # This fixed script executes under the explicit non-root job account.
        args = ["/bin/bash", "-c", 'umask 077; /bin/mkdir -p "$1" && exec "$2" -D "$3" -h "" -k "$1"',
                "app-init-postgres", socket_dir, "/opt/homebrew/bin/postgres", str(checkout / ".postgres")]
        context["LC_ALL"] = "C"
    else:
        args = ["/bin/bash", manager, {"web": "serve", "updater": "update", "feedback": "feedback"}[role]]
    # The non-root job opens its own logs. launchd never opens an
    # application-controlled log path with the bootstrap caller's privileges.
    logs = checkout / "logs"
    args = _job_stdio(args, logs / (label + ".out"), logs / (label + ".err"))
    payload = {"Label": label, "UserName": account.pw_name, "WorkingDirectory": str(checkout),
               "ProgramArguments": args, "EnvironmentVariables": context, "RunAtLoad": True}
    if role in {"web", "db"}:
        payload.update(KeepAlive=True, ThrottleInterval=10)
    elif role == "updater":
        payload.update(StartInterval=300, WatchPaths=[str(checkout / "logs/update-request")])
    else:
        payload["StartInterval"] = 60
    return plistlib.dumps(payload), account.pw_name


def _plan_registered_service(request, label, registry, root):
    action = "uninstall" if request["operation"] == "service.uninstall.plan" else "install"
    env = registry["applications"][request["app_id"]]["environments"][request["environment"]]
    digest = env.get(action, {}).get(request["resource_id"])
    if not digest:
        raise LifecycleRequestError("AUTH_DENIED")
    app_template = digest == "template"
    template = digest in {"template", "automation-template"}
    definition = LIFECYCLE_LAUNCHD / (label + ".plist")
    exists = os.path.lexists(definition)
    if digest == "automation-template":
        _, digest, account = _automation_service_binding(root, registry, request, label, action, exists)
    elif app_template:
        desired, account = _service_template(registry, request, label, allow_missing_checkout=True)
        digest = hashlib.sha256(desired).hexdigest()
    else:
        account = None
    state = _bounded_launchctl_print(label, strict=True, identity=True)
    if exists:
        registered = _registered_service_user(label, digest, registry["controller_uid"])
        if account is not None and account != registered:
            raise LifecycleRequestError("RESOURCE_MISMATCH")
        account = registered
    elif state["state"] != "not_loaded":
        raise LifecycleRequestError("RESOURCE_MISMATCH")
    if state["state"] == "loaded" and state.get("username") != account:
        raise LifecycleRequestError("RESOURCE_MISMATCH")
    if state["state"] not in {"loaded", "not_loaded"}:
        raise LifecycleRequestError("UNAVAILABLE")
    _check_service_binding(root, request, label, digest, require_binding=exists and template)
    observation = {"label": label, "state": state["state"], "action": action}
    if app_template:
        observation.update(uid=env["template"]["uid"], port=env["template"]["port"])
    return observation


def _automation_service_binding(root, registry, request, label, action, exists):
    if not exists and action == "install":
        desired, account = _automation_job_template(registry, request, label)
        return desired, hashlib.sha256(desired).hexdigest(), account
    # Existing launchd bytes were bound when installed. Validate that exact
    # definition for replay/removal even after the host pin moves forward.
    binding = _read_service_binding(root, label)
    if binding is None:
        if exists:
            raise LifecycleRequestError("RESOURCE_MISMATCH")
        return None, None, None
    digest = binding[3]
    if binding != _service_binding(request, digest) or not SHA.fullmatch(digest):
        raise LifecycleRequestError("RESOURCE_MISMATCH")
    account = "layho" if request["resource_id"] == "agent-coordinator" else "_basepreview"
    return None, digest, account


def _install_registered_definition(label, desired):
    import tempfile

    directory = LIFECYCLE_LAUNCHD
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        raise LifecycleRequestError("RESOURCE_MISMATCH")
    target = directory / (label + ".plist")
    if os.path.lexists(target):
        # Existing definitions need explicit migration rather than replacement.
        _registered_service_user(label, hashlib.sha256(desired).hexdigest(), 0)
        return
    if _bounded_launchctl_print(label, strict=True)["state"] != "not_loaded":
        raise LifecycleRequestError("RESOURCE_MISMATCH")
    with tempfile.NamedTemporaryFile(mode="wb", dir=directory, prefix=".appinit.", delete=False) as out:
        staged = Path(out.name)
        try:
            out.write(desired)
            out.flush()
            os.fchmod(out.fileno(), 0o644)
            os.fsync(out.fileno())
            os.link(staged, target)
        finally:
            staged.unlink(missing_ok=True)


def _require_lifecycle_connection(connection):
    if connection is None:
        return
    timeout = connection.gettimeout()
    try:
        connection.setblocking(False)
        connection.recv(1, socket.MSG_PEEK)
    except BlockingIOError:
        return
    except OSError:
        pass
    finally:
        connection.settimeout(timeout)
    raise LifecycleRequestError("CONTROLLER_DISCONNECTED")


def _execute_registered_control(request, peer_uid, root, connection=None):
    import fcntl

    # The same policy lock guards approval changes and bounded dispatch. A
    # principal whose grant changed before dispatch cannot launch an operation.
    fd = os.open(_lifecycle_policy_lock(root), os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            raise LifecycleRequestError("BUSY") from None
        _require_lifecycle_connection(connection)
        registry = _effective_lifecycle_registry(root)
        label = _authorized_lifecycle_label(request, peer_uid, registry)
        scope = registry["applications"][request["app_id"]]["environments"][request["environment"]]
        action = request["operation"].split(".", 1)[1]
        digest = scope.get(action, {}).get(request["resource_id"])
        if not digest:
            raise LifecycleRequestError("AUTH_DENIED")
        definition = LIFECYCLE_LAUNCHD / (label + ".plist")
        try:
            template = digest in {"template", "automation-template"}
            automation_template = digest == "automation-template"
            expected_account = None
            exists = os.path.lexists(definition)
            if digest == "automation-template":
                desired, digest, expected_account = _automation_service_binding(
                    root, registry, request, label, action, exists)
            elif digest == "template":
                desired, _ = _service_template(registry, request, label, allow_missing_checkout=action == "uninstall")
                digest = hashlib.sha256(desired).hexdigest()
            if action == "uninstall" and not exists:
                if _bounded_launchctl_print(label, strict=True)["state"] != "not_loaded":
                    raise LifecycleRequestError("RESOURCE_MISMATCH")
                if template:
                    _bind_template_service(root, request, label, digest, definition_exists=False, release=True)
                else:
                    _check_service_binding(root, request, label, digest, require_binding=False)
                return {"label": label, "state": "not_loaded", "exit_code": 0}
            if template:
                if action == "install" and not exists and _bounded_launchctl_print(label, strict=True)["state"] != "not_loaded":
                    raise LifecycleRequestError("RESOURCE_MISMATCH")
                _bind_template_service(root, request, label, digest, definition_exists=exists,
                                       install=action == "install", rebind_absent=automation_template)
                if action == "install":
                    if not automation_template or desired is not None:
                        _install_registered_definition(label, desired)
                    action = "start"
            else:
                _check_service_binding(root, request, label, digest, require_binding=False)
            account = _registered_service_user(label, digest, registry["controller_uid"])
            if expected_account is not None and expected_account != account:
                raise LifecycleRequestError("RESOURCE_MISMATCH")
        except LifecycleRequestError:
            raise
        except (OSError, ValueError, KeyError, plistlib.InvalidFileException):
            raise LifecycleRequestError("RESOURCE_MISMATCH") from None
        if action != "uninstall":
            return _control_lifecycle_service(action, label, account)
        result = _control_lifecycle_service("stop", label, account)
        if result["state"] == "not_loaded":
            _registered_service_user(label, digest, registry["controller_uid"])
            definition.unlink()
            if template:
                _bind_template_service(root, request, label, digest, definition_exists=False, release=True)
        return result


def _coordinator_project(repository):
    return re.sub(r"[^a-z0-9-]+", "-", repository.rsplit("/", 1)[-1]).strip("-")[:40].strip("-") or "app"


def _cleanup_coordinator(request, peer_uid, root, connection=None):
    import fcntl

    fd = os.open(_lifecycle_policy_lock(root), os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            raise LifecycleRequestError("BUSY") from None
        _require_lifecycle_connection(connection)
        registry = _effective_lifecycle_registry(root)
        _authorized_lifecycle_label(request, peer_uid, registry)
        app = registry["applications"][request["app_id"]]
        permit = app["environments"]["preview"]["cleanup"]
        name = _coordinator_project(app["repository"])
        directory = os.open(LIFECYCLE_COORDINATOR_ROOT, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            parent = os.fstat(directory)
            if parent.st_uid != 0 or parent.st_mode & 0o022:
                raise LifecycleRequestError("RESOURCE_MISMATCH")
            try:
                info = os.stat(name, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                return {"resource": LIFECYCLE_CLEANUP_ROLE, "state": "removed"}
            if (not stat.S_ISDIR(info.st_mode) or info.st_dev != parent.st_dev
                    or (info.st_dev, info.st_ino, info.st_uid) !=
                       (permit["device"], permit["inode"], permit["uid"])):
                raise LifecycleRequestError("RESOURCE_MISMATCH")
            try:
                os.rmdir(name, dir_fd=directory)
            except OSError as error:
                if error.errno in (errno.ENOTEMPTY, errno.EEXIST):
                    raise LifecycleRequestError("RESOURCE_NOT_EMPTY") from None
                raise
        finally:
            os.close(directory)
    return {"resource": LIFECYCLE_CLEANUP_ROLE, "state": "removed"}


_UNLINK_SCOPED_AGENT_FILE = """import os, stat, sys
fd, name, device, inode, owner, denied_modes = sys.argv[1:]
fd = int(fd)
expected = (int(device), int(inode), int(owner))
if os.geteuid() == 0 or os.geteuid() != expected[2]:
    sys.exit(2)
try:
    current = os.stat(name, dir_fd=fd, follow_symlinks=False)
except FileNotFoundError:
    sys.exit(0)
if (not stat.S_ISREG(current.st_mode) or current.st_nlink != 1 or current.st_mode & int(denied_modes)
        or (current.st_dev, current.st_ino, current.st_uid) != expected):
    sys.exit(3)
os.unlink(name, dir_fd=fd)
"""


_CLEAR_SCOPED_WORKSPACE = """import os, stat, sys
fd, device, inode, owner, executor, apply = map(int, sys.argv[1:])
expected = (device, inode, owner)
owners = {owner, executor}
flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW

def identity(info):
    return info.st_dev, info.st_ino, info.st_uid

def check(info):
    if info.st_dev != device or info.st_uid not in owners:
        sys.exit(3)
    if not (stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode) or stat.S_ISDIR(info.st_mode)):
        sys.exit(3)

def visit(directory, depth, budget, apply):
    if depth > 64:
        sys.exit(3)
    entries = []
    scan = os.open(".", flags, dir_fd=directory)
    try:
        with os.scandir(scan) as rows:
            for row in rows:
                budget[0] -= 1
                if budget[0] < 0:
                    sys.exit(3)
                entries.append((row.name, row.stat(follow_symlinks=False)))
    finally:
        os.close(scan)
    for name, info in entries:
        check(info)
        if stat.S_ISDIR(info.st_mode):
            child = os.open(name, flags, dir_fd=directory)
            try:
                if identity(os.fstat(child)) != identity(info):
                    sys.exit(3)
                visit(child, depth + 1, budget, apply)
            finally:
                os.close(child)
        if not apply:
            continue
        current = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if identity(current) != identity(info) or stat.S_IFMT(current.st_mode) != stat.S_IFMT(info.st_mode):
            sys.exit(3)
        if stat.S_ISDIR(info.st_mode):
            os.rmdir(name, dir_fd=directory)
        else:
            os.unlink(name, dir_fd=directory)

if os.geteuid() == 0 or os.geteuid() != owner or identity(os.fstat(fd)) != expected:
    sys.exit(3)
visit(fd, 0, [25000], False)
if apply:
    visit(fd, 0, [25000], True)
"""


def _purge_agent_resource(request, peer_uid, root, connection=None, *, apply=True):
    import fcntl
    import pwd

    fd = os.open(_lifecycle_policy_lock(root), os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as lock, ExitStack() as stack:
        try:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            raise LifecycleRequestError("BUSY") from None
        _require_lifecycle_connection(connection)
        registry = _effective_lifecycle_registry(root)
        role = _authorized_lifecycle_label(request, peer_uid, registry)
        app = registry["applications"][request["app_id"]]
        scope = app["environments"]["preview"]
        permit = scope["purge_resources"][role]
        credential_lock = None
        if role in LIFECYCLE_AGENT_FILE_SUFFIXES:
            credential_lock = _lock_credential_inventory(root, request, stack, exclusive=False)
        # The Agent bridge has checked the retired business generation.
        # Independently check the targets that could still use these resources.
        if scope["state"] == "active":
            for environment in app["environments"]:
                roles = LIFECYCLE_ROLES | LIFECYCLE_AUTOMATION.keys() if environment == "preview" else LIFECYCLE_ROLES
                for resource in roles:
                    label = _lifecycle_job_label(request["app_id"], app["repository"], environment, resource)
                    if (_bounded_launchctl_print(label, strict=True)["state"] != "not_loaded"
                            or os.path.lexists(LIFECYCLE_LAUNCHD / (label + ".plist"))):
                        raise LifecycleRequestError("BUSY")
        inherited_locks = ()
        if apply:
            invocation_fd = os.open(Path(root) / (".purge-" + permit["request_id"] + ".lock"),
                                    os.O_RDONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
            invocation = stack.enter_context(os.fdopen(invocation_fd, "rb"))
            attrs = os.fstat(invocation.fileno())
            if (not stat.S_ISREG(attrs.st_mode) or attrs.st_uid != os.geteuid()
                    or attrs.st_mode & 0o077 or attrs.st_nlink != 1):
                raise LifecycleRequestError("UNAVAILABLE")
            try:
                fcntl.flock(invocation.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise LifecycleRequestError("BUSY") from None
            # The worker holds both locks if the daemon exits before it does.
            inherited_locks = (lock.fileno(), invocation.fileno())
            if credential_lock is not None:
                inherited_locks += (credential_lock,)
        coordinator = role == LIFECYCLE_COORDINATOR_DATA
        account = pwd.getpwnam("layho" if coordinator else "_basepreview")
        if account.pw_uid in (0, registry["controller_uid"]) or account.pw_uid != permit.get("uid", account.pw_uid):
            raise LifecycleRequestError("RESOURCE_MISMATCH")
        tree = role in {LIFECYCLE_WORKSPACE_ROLE, LIFECYCLE_COORDINATOR_DATA}
        log = role in LIFECYCLE_AGENT_LOG_SUFFIXES
        prefix = _coordinator_project(app["repository"])
        if tree:
            parent_path = LIFECYCLE_COORDINATOR_ROOT if coordinator else LIFECYCLE_WORKSPACES
            parent_owner = 0
            name = prefix
        else:
            parent_path = LIFECYCLE_AGENT_FILES
            if log:
                parent_path = LIFECYCLE_AGENT_LOGS
                if role.startswith("agent-poll-"):
                    parent_path /= "poll-logs"
            parent_owner = account.pw_uid
            suffixes = LIFECYCLE_AGENT_LOG_SUFFIXES if log else LIFECYCLE_AGENT_FILE_SUFFIXES
            name = prefix + suffixes[role]
        parent_modes = 0o022 if coordinator or log else 0o077
        file_modes = 0o022 if log else 0o077
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        directory = os.open("/", flags)
        try:
            for component in parent_path.parts[1:]:
                try:
                    child = os.open(component, flags, dir_fd=directory)
                except FileNotFoundError:
                    return {"resource": role, "state": "removed"}
                os.close(directory)
                directory = child
            parent = os.fstat(directory)
            if parent.st_uid != parent_owner or parent.st_mode & parent_modes:
                raise LifecycleRequestError("RESOURCE_MISMATCH")
            try:
                item = os.stat(name, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                return {"resource": role, "state": "removed"}
            initial = _permit_identity(permit)
            if credential_lock is not None:
                db = _open_lifecycle_ledger(root)
                try:
                    row = _credential_inventory(db, _credential_inventory_key(request, role))
                finally:
                    db.close()
                if row is not None:
                    if not row[3] or row[0] != scope.get("automation", {}).get("prepare_id"):
                        raise LifecycleRequestError("RESOURCE_MISMATCH")
                    initial = row[2]
            if (item.st_dev != parent.st_dev or (item.st_dev, item.st_ino, item.st_uid) != initial
                    or (tree and not stat.S_ISDIR(item.st_mode))
                    or (not tree and (not stat.S_ISREG(item.st_mode) or item.st_mode & file_modes or item.st_nlink != 1))):
                raise LifecycleRequestError("RESOURCE_MISMATCH")
            if not tree and not apply:
                return {"resource": role, "state": "present"}
            invoke = ["/usr/bin/python3", "-I", "-B", "-c"]
            descriptor = directory
            if tree:
                executor_uid = account.pw_uid
                if not coordinator:
                    executor = pwd.getpwnam("_basecodex")
                    if executor.pw_uid in (0, registry["controller_uid"]) or executor.pw_dir != "/Users/_basecodex":
                        raise LifecycleRequestError("RESOURCE_MISMATCH")
                    executor_uid = executor.pw_uid
                descriptor = os.open(name, flags, dir_fd=directory)
                invoke.extend([_CLEAR_SCOPED_WORKSPACE, str(descriptor), *(str(part) for part in initial),
                               str(executor_uid), str(int(apply))])
            else:
                invoke.extend([_UNLINK_SCOPED_AGENT_FILE, str(directory), name, *(str(part) for part in initial),
                               str(file_modes)])
            try:
                result = subprocess.run(
                    invoke, cwd="/", user=account.pw_uid, group=account.pw_gid, extra_groups=[],
                    pass_fds=(descriptor, *inherited_locks), env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    check=False, timeout=20 if tree else 8,
                )
            finally:
                if tree:
                    os.close(descriptor)
            if result.returncode:
                raise LifecycleRequestError("UNKNOWN_OUTCOME")
            if not apply:
                return {"resource": role, "state": "present"}
            if tree:
                current = os.stat(name, dir_fd=directory, follow_symlinks=False)
                if (current.st_dev, current.st_ino, current.st_uid) != initial:
                    raise LifecycleRequestError("RESOURCE_MISMATCH")
                os.rmdir(name, dir_fd=directory)
            try:
                os.stat(name, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                return {"resource": role, "state": "removed"}
            raise LifecycleRequestError("UNKNOWN_OUTCOME")
        finally:
            os.close(directory)


def _serve_lifecycle_status(request, peer_uid, root, connection=None):
    try:
        _validate_lifecycle_status_request(request)
        registry = _effective_lifecycle_registry(root)
        label = _authorized_lifecycle_label(request, peer_uid, registry)
        if label == "registration":
            return {"schema": LIFECYCLE_SCHEMA, "accepted": True, "code": "OK",
                    "request_id": request["request_id"], "correlation_id": request["correlation_id"]}
        if request["operation"] in {"service.plan", "service.uninstall.plan"}:
            observation = _plan_registered_service(request, label, registry, root)
            return {"schema": LIFECYCLE_SCHEMA, "accepted": True, "code": "OK",
                    "request_id": request["request_id"], "correlation_id": request["correlation_id"],
                    "observation": observation}
        if request["operation"] == "resource.cleanup.plan":
            observation = _purge_agent_resource(request, peer_uid, root, connection, apply=False)
            return {"schema": LIFECYCLE_SCHEMA, "accepted": True, "code": "OK",
                    "request_id": request["request_id"], "correlation_id": request["correlation_id"],
                    "observation": observation}
        if request["operation"] == "generation.plan":
            env = registry["applications"][request["app_id"]]["environments"][request["environment"]]
            return {"schema": LIFECYCLE_SCHEMA, "accepted": True, "code": "OK",
                    "request_id": request["request_id"], "correlation_id": request["correlation_id"],
                    "observation": {"resource": LIFECYCLE_GENERATION_ROLE, "generation": request["generation"],
                                    "state": "active" if env["generation"] == request["generation"] else "planned"}}
        observer = lambda: _bounded_launchctl_print(label, strict=True)
        if request["operation"] in LIFECYCLE_CONTROLS:
            env = registry["applications"][request["app_id"]]["environments"][request["environment"]]
            action = request["operation"].split(".", 1)[1]
            if request["resource_id"] not in env.get(action, {}):
                raise LifecycleRequestError("AUTH_DENIED")
            observer = lambda: _execute_registered_control(request, peer_uid, root, connection)
        if request["operation"] == "automation.prepare":
            observer = lambda: _prepare_automation_inventory(request, peer_uid, root, connection)
        if request["operation"] == "generation.advance":
            observer = lambda: _advance_lifecycle_generation(request, peer_uid, root, connection)
        if request["operation"] == "resource.cleanup":
            if request["resource_id"] == LIFECYCLE_CLEANUP_ROLE:
                observer = lambda: _cleanup_coordinator(request, peer_uid, root, connection)
            else:
                observer = lambda: _purge_agent_resource(request, peer_uid, root, connection)
        db = _open_lifecycle_ledger(root)
        try:
            return _record_lifecycle_observation(db, request, peer_uid, observer)
        finally:
            db.close()
    except LifecycleRequestError as error:
        return {"schema": LIFECYCLE_SCHEMA, "accepted": False, "code": str(error)}
    except (OSError, sqlite3.Error, ValueError, RecursionError):
        return {"schema": LIFECYCLE_SCHEMA, "accepted": False, "code": "UNAVAILABLE"}


def lifecycle_transport_status():
    """Discover whether the trusted endpoint exists without probing authorization."""
    try:
        parent = LIFECYCLE_SOCKET.parent.lstat()
        endpoint = LIFECYCLE_SOCKET.lstat()
    except FileNotFoundError:
        return {"schema": LIFECYCLE_SCHEMA, "transport": "not_installed"}
    except PermissionError:
        return {"schema": LIFECYCLE_SCHEMA, "transport": "access_denied"}
    except OSError:
        return {"schema": LIFECYCLE_SCHEMA, "transport": "unavailable"}
    if (not stat.S_ISDIR(parent.st_mode) or parent.st_uid != 0 or parent.st_mode & 0o022
            or not stat.S_ISSOCK(endpoint.st_mode) or endpoint.st_uid != 0
            or endpoint.st_mode & 0o007):
        return {"schema": LIFECYCLE_SCHEMA, "transport": "unsafe"}
    return {"schema": LIFECYCLE_SCHEMA, "transport": "present_unverified"}


def query_lifecycle_status(request):
    """Public local reader for the two application lifecycle observations."""
    _validate_lifecycle_status_request(request)
    if request["operation"] not in {"service.status", "service.plan", "service.uninstall.plan", "request.status"}:
        raise LifecycleRequestError("OPERATION_UNAVAILABLE")
    return _lifecycle_call(request)


def _lifecycle_call(request):
    """Fixed transport for the dedicated controller; authorization is server-side."""
    _validate_lifecycle_status_request(request)
    payload = json.dumps(request, sort_keys=True, separators=(",", ":")).encode("ascii")
    try:
        if lifecycle_transport_status()["transport"] != "present_unverified":
            raise LifecycleRequestError("UNAVAILABLE")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(12)
            client.connect(str(LIFECYCLE_SOCKET))
            if peer_uid(client) != 0:
                raise LifecycleRequestError("UNAVAILABLE")
            client.sendall(payload + b"\n")
            with client.makefile("rb") as stream:
                frame = stream.readline(MAX_RESPONSE_BYTES + 2)
        if not frame.endswith(b"\n") or len(frame) > MAX_RESPONSE_BYTES + 1:
            raise LifecycleRequestError("UNKNOWN_OUTCOME")
        response = json.loads(frame, object_pairs_hook=_strict_object)
    except (OSError, MaintenanceError, RecursionError, json.JSONDecodeError):
        raise LifecycleRequestError("UNAVAILABLE") from None
    if type(response) is not dict or response.get("schema") != LIFECYCLE_SCHEMA:
        raise LifecycleRequestError("PROTOCOL_UNSUPPORTED")
    if (response.get("accepted") is True
            and any(response.get(key) != request[key] for key in ("request_id", "correlation_id"))):
        raise LifecycleRequestError("UNKNOWN_OUTCOME")
    return response


def serve_request(request, peer_uid, *, root=STATE_ROOT, connection=None):
    """Validate, execute once and audit. Duplicate ids are rejected atomically."""
    if type(request) is dict and type(request.get("schema")) is int and request["schema"] == LIFECYCLE_SCHEMA:
        return _serve_lifecycle_status(request, peer_uid, root, connection)
    policy = read_policy(root)
    action, component, fields = validate_request(request, peer_uid, policy)
    db = open_ledger(root)
    try:
        db.execute(
            "INSERT INTO transactions (id, action, component, created, expires, peer_uid, status)"
            " VALUES (?, ?, ?, ?, ?, ?, 'pending')",
            (request["transaction_id"], action, component, request["created_at"],
             request["expires_at"], peer_uid))
        db.commit()
    except sqlite3.IntegrityError:
        db.close()
        raise MaintenanceError("transaction id was already used")
    try:
        result = execute(action, component, policy, root=root, fields=fields)
        status, detail = "completed", ""
    except MaintenanceError as error:
        result, status, detail = None, "refused", str(error)
    except Exception as error:  # a crash is never a success
        result, status, detail = None, "failed", f"{type(error).__name__}: {error}"
    db.execute("UPDATE transactions SET status=? WHERE id=?", (status, request["transaction_id"]))
    db.execute("INSERT INTO audits (at, action, component, status, detail) VALUES (?, ?, ?, ?, ?)",
               (int(time.time()), action, component, status, detail[:400]))
    db.commit()
    db.close()
    response = {"accepted": status == "completed", "action": action, "status": status, "result": result}
    if detail:
        response["detail"] = detail
    return response


def audit_denial(peer_uid, detail, *, root=STATE_ROOT):
    """Best-effort denial audit; failures here never crash the socket loop."""
    try:
        db = open_ledger(root)
        db.execute("INSERT INTO audits (at, action, component, status, detail) VALUES (?, ?, ?, ?, ?)",
                   (int(time.time()), "denied", "", "refused", f"uid={peer_uid} {detail}"[:400]))
        db.commit()
        db.close()
    except (MaintenanceError, sqlite3.Error, OSError):
        pass


def _handle_connection(connection, root, *, lifecycle=False):
    uid = None
    with connection:
        try:
            uid = peer_uid(connection)
            deadline = time.monotonic() + 4
            frame = bytearray()
            while b"\n" not in frame and len(frame) <= MAX_REQUEST_BYTES:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise LifecycleRequestError("INVALID_REQUEST")
                connection.settimeout(remaining)
                part = connection.recv(min(4096, MAX_REQUEST_BYTES + 2 - len(frame)))
                if not part:
                    break
                frame.extend(part)
            if not frame.endswith(b"\n") or len(frame) > MAX_REQUEST_BYTES + 1:
                raise LifecycleRequestError("INVALID_REQUEST")
            request = json.loads(frame, object_pairs_hook=_strict_object)
            request_v2 = type(request) is dict and request.get("schema") == LIFECYCLE_SCHEMA
            if lifecycle != request_v2:
                raise LifecycleRequestError("PROTOCOL_UNSUPPORTED")
            response = serve_request(request, uid, root=root, connection=connection)
        except (MaintenanceError, ValueError, OSError, RecursionError, sqlite3.Error) as error:
            if lifecycle:
                code = str(error) if isinstance(error, LifecycleRequestError) else "INVALID_REQUEST"
                response = {"schema": LIFECYCLE_SCHEMA, "accepted": False, "code": code}
            else:
                audit_denial(uid if uid is not None else -1, str(error), root=root)
                response = {"accepted": False, "status": "refused", "detail": str(error)[:200]}
        try:
            encoded = json.dumps(response, sort_keys=True).encode("utf-8")
            connection.sendall(encoded[:MAX_RESPONSE_BYTES] + b"\n")
        except OSError:
            pass


def _controller_account(uid):
    import pwd

    account = pwd.getpwuid(uid)
    if (account.pw_shell not in ("/usr/bin/false", "/sbin/nologin", "/bin/false")
            or not re.fullmatch(r"_[a-z][a-z0-9_-]{1,30}", account.pw_name)):
        raise LifecycleRequestError("CONTROLLER_NOT_DEDICATED")
    return account.pw_name


def _lifecycle_acl_grant(path, account, permissions):
    result = subprocess.run(
        ["/bin/chmod", "+a", f"user:{account} allow {permissions}", str(path)],
        capture_output=True, stdin=subprocess.DEVNULL, check=False, timeout=4,
        env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
    )
    if result.returncode:
        raise LifecycleRequestError("UNAVAILABLE")


def _set_lifecycle_acl(path, account, permissions):
    # These two entries are entirely owned by the maintenance listener.
    # Replace any earlier grant instead of leaving access for a rotated UID.
    result = subprocess.run(["/bin/chmod", "-N", str(path)], capture_output=True, stdin=subprocess.DEVNULL,
                            check=False, timeout=4, env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"})
    if result.returncode:
        raise LifecycleRequestError("UNAVAILABLE")
    _lifecycle_acl_grant(path, account, permissions)


def _lifecycle_policy_lock(root):
    if Path(root) == STATE_ROOT:
        return LIFECYCLE_SOCKET.with_name("policy.lock")
    return Path(root) / ".lifecycle-policy.lock"


def _prepare_lifecycle_ipc_parent():
    parent = LIFECYCLE_SOCKET.parent
    ancestor = parent.parent.lstat()
    if not stat.S_ISDIR(ancestor.st_mode) or ancestor.st_uid != 0 or ancestor.st_mode & 0o022:
        raise LifecycleRequestError("UNAVAILABLE")
    parent.mkdir(mode=0o700, exist_ok=True)
    info = parent.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
        raise LifecycleRequestError("UNAVAILABLE")
    return parent


def replace_lifecycle_registry(source, *, root=STATE_ROOT):
    """Independent host-owner entry. The daemon never invokes this from IPC."""
    import fcntl
    import tempfile

    if os.geteuid() != 0:
        raise LifecycleRequestError("AUTH_DENIED")
    root = Path(root)
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
        raise LifecycleRequestError("UNAVAILABLE")
    fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise LifecycleRequestError("INVALID_REQUEST")
        raw = stream.read(65537)
    if len(raw) > 65536:
        raise LifecycleRequestError("INVALID_REQUEST")
    proposed = _validate_lifecycle_registry(json.loads(raw, object_pairs_hook=_strict_object))
    _controller_account(proposed["controller_uid"])
    target = root / LIFECYCLE_REGISTRY
    if root == STATE_ROOT:
        _prepare_lifecycle_ipc_parent()
    lock_fd = os.open(_lifecycle_policy_lock(root), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(lock_fd, "rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if os.path.lexists(target):
            previous = _read_lifecycle_registry(root)
            if proposed == previous:
                return proposed["revision"]
            if proposed["revision"] <= previous["revision"]:
                raise LifecycleRequestError("POLICY_STALE")
            _check_lifecycle_registry_transition(_effective_lifecycle_registry(root), proposed)
        with tempfile.NamedTemporaryFile(mode="wb", dir=root, prefix=".lifecycle.", delete=False) as out:
            staged = Path(out.name)
            try:
                out.write(raw)
                out.flush()
                os.fsync(out.fileno())
                os.replace(staged, target)
                directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            finally:
                staged.unlink(missing_ok=True)
    return proposed["revision"]


DELEGATION_TTL = 24 * 60 * 60
DELEGATION_RENEW_WINDOW = 60 * 60
DELEGATION_OWNER_TTL = 30 * DELEGATION_TTL
CONTROLLER_DELEGATIONS = Path("/private/var/db/base-agent/config/hostops-lifecycle.json")


def _validated_controller_delegations(data, registry, now):
    fields = {"fingerprint", "repository", "environment", "generation", "revision",
              "expires_at", "permissions"}
    if type(data) is not list or len(data) > 100:
        raise LifecycleRequestError("INVALID_REQUEST")
    records = set()
    for entry in data:
        if (type(entry) is not dict or not fields <= entry.keys() <= fields | {"registration", "renew_until"}
                or not isinstance(entry["fingerprint"], str) or not SHA.fullmatch(entry["fingerprint"])
                or entry["fingerprint"] in records or not isinstance(entry["repository"], str)
                or entry["environment"] not in ("main", "preview")
                or not _positive_revision(entry["generation"])
                or not _positive_revision(entry["revision"]) or entry["revision"] != registry["revision"]
                or type(entry["expires_at"]) is not int or entry["expires_at"] <= now
                or type(entry["permissions"]) is not dict):
            raise LifecycleRequestError("INVALID_REQUEST")
        if "renew_until" in entry and (type(entry["renew_until"]) is not int
                or not entry["expires_at"] <= entry["renew_until"] <= now + DELEGATION_OWNER_TTL
                or entry["expires_at"] > now + DELEGATION_TTL):
            raise LifecycleRequestError("INVALID_REQUEST")
        records.add(entry["fingerprint"])
        app_id = hashlib.sha256(entry["repository"].encode("utf-8")).hexdigest()
        app = registry["applications"].get(app_id, {})
        env = app.get("environments", {}).get(entry["environment"])
        if env and env["generation"] != entry["generation"]:
            successors = env.get("successors", [])
            profile = next((item["profile"] for item in successors if item["profile"]["generation"] == entry["generation"]), None)
            env = {**profile, "successors": successors} if profile is not None else None
        if not env:
            raise LifecycleRequestError("GENERATION_STALE")
        if "registration" in entry and (env["state"] != "active"
                or not env.get("registration") or entry["registration"] != env["registration"]):
            raise LifecycleRequestError("AUTH_DENIED")
        for operation, resources in entry["permissions"].items():
            if operation in LIFECYCLE_REGISTRATION_OPERATIONS:
                field = LIFECYCLE_REGISTRATION_OPERATIONS[operation]
                eligible = {"registration"} if field in entry.get("registration", {}) else set()
            elif operation == "automation.prepare":
                eligible = {LIFECYCLE_AUTOMATION_INVENTORY} if env["state"] == "active" and env.get(
                    "automation", {}).get("prepare_id") else set()
            elif operation == "generation.advance":
                eligible = {LIFECYCLE_GENERATION_ROLE} if _approved_successor(env) is not None else set()
            elif operation == "generation.plan":
                eligible = {LIFECYCLE_GENERATION_ROLE}
            elif operation in {"resource.cleanup", "resource.cleanup.plan"}:
                eligible = set(env.get("purge_resources", {}))
                if operation == "resource.cleanup" and env["state"] == "revoked" and env.get("cleanup"):
                    eligible.add(LIFECYCLE_CLEANUP_ROLE)
            elif operation in ("service.status", "request.status"):
                eligible = set(env["services"]) if env["state"] == "active" else set()
                if operation == "request.status" and env["state"] == "revoked" and env.get("cleanup"):
                    eligible.add(LIFECYCLE_CLEANUP_ROLE)
                if operation == "request.status":
                    eligible.update(env.get("purge_resources", {}))
                if operation == "request.status" and env["state"] == "active" and env.get("automation", {}).get("prepare_id"):
                    eligible.add(LIFECYCLE_AUTOMATION_INVENTORY)
            elif operation in {"service.plan", "service.uninstall.plan"} and env["state"] == "active":
                action = "uninstall" if operation == "service.uninstall.plan" else "install"
                eligible = set(env.get(action, {}))
            elif operation in LIFECYCLE_CONTROLS and env["state"] == "active":
                eligible = set(env.get(operation.split(".", 1)[1], {}))
            else:
                eligible = set()
            if (type(resources) is not list or not resources
                    or any(not isinstance(resource, str) or resource not in eligible for resource in resources)):
                raise LifecycleRequestError("AUTH_DENIED")
    return data


def _write_controller_delegations(path, raw, account):
    import tempfile

    if len(raw) > 65536:
        raise LifecycleRequestError("INVALID_REQUEST")
    with tempfile.NamedTemporaryFile(mode="wb", dir=path.parent, prefix=".hostops-grants.", delete=False) as out:
        staged = Path(out.name)
        try:
            out.write(raw)
            out.flush()
            _set_lifecycle_acl(staged, account, "read")
            os.fsync(out.fileno())
            os.replace(staged, path)
            parent_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(parent_fd)
            finally:
                os.close(parent_fd)
        finally:
            staged.unlink(missing_ok=True)


def _renewal_projection(data, registry, now):
    if type(data) is not list or len(data) > 100:
        raise LifecycleRequestError("INVALID_REQUEST")
    results = []
    for entry in data:
        if (type(entry) is not dict or "renew_until" not in entry
                or type(entry.get("expires_at")) is not int or type(entry["renew_until"]) is not int
                or not entry["expires_at"] <= entry["renew_until"] <= now + DELEGATION_OWNER_TTL
                or not now < entry["renew_until"]
                or entry["expires_at"] > now + DELEGATION_RENEW_WINDOW):
            results.append(entry)
            continue
        repository = entry.get("repository")
        if not isinstance(repository, str):
            raise LifecycleRequestError("INVALID_REQUEST")
        app = registry["applications"].get(hashlib.sha256(repository.encode()).hexdigest(), {})
        env = app.get("environments", {}).get(entry.get("environment"), {})
        # Renew the active grant or the independently approved immediate successor.
        # Preserve every existing binding. Older generations and revoked profiles
        # must never be made live by a renewal.
        successor = _approved_successor(env)
        eligible = env
        if successor and entry.get("generation") == successor["profile"]["generation"]:
            eligible = successor["profile"]
        if (eligible.get("state") != "active" or entry.get("generation") != eligible.get("generation")
                or entry.get("revision") != registry["revision"] or app.get("repository") != repository):
            results.append(entry)
            continue
        renewed = {**entry, "expires_at": min(now + DELEGATION_TTL, entry["renew_until"])}
        _validated_controller_delegations([renewed], registry, now)
        results.append(renewed)
    return results


def _renew_controller_delegations(root, entry_digest):
    """Refresh only expressly renewable leases with a still-valid owner deadline."""
    import fcntl

    if os.geteuid() != 0:
        raise LifecycleRequestError("AUTH_DENIED")
    path = CONTROLLER_DELEGATIONS
    fd = os.open(_lifecycle_policy_lock(root), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not path.exists():
            return 0
        for parent in (path.parent.parent, path.parent):
            item = parent.lstat()
            if not stat.S_ISDIR(item.st_mode) or item.st_uid != 0 or item.st_mode & 0o022:
                raise LifecycleRequestError("UNAVAILABLE")
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            item = os.fstat(stream.fileno())
            if (not stat.S_ISREG(item.st_mode) or item.st_uid != 0 or item.st_mode & 0o037
                    or item.st_nlink != 1 or item.st_size > 65536):
                raise LifecycleRequestError("UNAVAILABLE")
            data = json.load(stream, object_pairs_hook=_strict_object)
        registry = _effective_lifecycle_registry(root)
        renewed = _renewal_projection(data, registry, int(time.time()))
        count = sum(old != new for old, new in zip(data, renewed))
        if count:
            policy = read_policy(root)
            entry = policy["trusted_digests"].get("maintenance-entry")
            if not entry or entry_digest != entry:
                raise LifecycleRequestError("POLICY_STALE")
            _runtime_digest_check(policy)
            account = _controller_account(registry["controller_uid"])
            if account != "_baseagent":
                raise LifecycleRequestError("CONTROLLER_NOT_DEDICATED")
            _write_controller_delegations(path, json.dumps(renewed, sort_keys=True).encode(), account)
        return count


def replace_controller_delegations(source):
    """Root-only provisioning of fingerprints for the existing Agent controller."""
    import fcntl

    if os.geteuid() != 0:
        raise LifecycleRequestError("AUTH_DENIED")
    directory = CONTROLLER_DELEGATIONS.parent
    for parent in (Path("/private/var/db"), directory.parent, directory):
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise LifecycleRequestError("UNAVAILABLE")
    fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise LifecycleRequestError("INVALID_REQUEST")
        raw = stream.read(65537)
    if len(raw) > 65536:
        raise LifecycleRequestError("INVALID_REQUEST")
    data = json.loads(raw, object_pairs_hook=_strict_object)
    lock_fd = os.open(_lifecycle_policy_lock(STATE_ROOT), os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(lock_fd, "rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        registry = _read_lifecycle_registry(STATE_ROOT)
        account = _controller_account(registry["controller_uid"])
        if account != "_baseagent":
            raise LifecycleRequestError("CONTROLLER_NOT_DEDICATED")
        _validated_controller_delegations(data, registry, int(time.time()))
        _write_controller_delegations(CONTROLLER_DELEGATIONS, raw, account)
    return len(data)


def _check_lifecycle_registry_transition(previous, proposed):
    # Keep revocation tombstones so an older grant cannot be rebuilt at a
    # reused generation, even with a newly authorized policy revision.
    for app_id, app in previous["applications"].items():
        successor = proposed["applications"].get(app_id, {}).get("environments", {})
        for name, env in app["environments"].items():
            current = successor.get(name)
            if (current is None or current["generation"] < env["generation"]
                    or (env["state"] == "revoked" and current["state"] == "active"
                        and current["generation"] == env["generation"])):
                raise LifecycleRequestError("GENERATION_STALE")


def _start_lifecycle_listener(root):
    """Optional private listener in the existing daemon; no legacy authorization."""
    import threading

    listener = None
    bound = False
    try:
        registry = _read_lifecycle_registry(root)
        entry_digest = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
        account = _controller_account(registry["controller_uid"])
        parent = _prepare_lifecycle_ipc_parent()
        _set_lifecycle_acl(parent, account, "search")
        path = _lifecycle_policy_lock(root)
        fd = os.open(path, os.O_CREAT | os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        with os.fdopen(fd, "rb") as lock:
            item = os.fstat(lock.fileno())
            if not stat.S_ISREG(item.st_mode) or item.st_uid != 0 or item.st_mode & 0o077 or item.st_nlink != 1:
                raise LifecycleRequestError("UNAVAILABLE")
            _set_lifecycle_acl(path, account, "read")
        try:
            info = LIFECYCLE_SOCKET.lstat()
            if not stat.S_ISSOCK(info.st_mode) or info.st_uid != 0:
                raise LifecycleRequestError("UNAVAILABLE")
            LIFECYCLE_SOCKET.unlink()
        except FileNotFoundError:
            pass
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(str(LIFECYCLE_SOCKET))
        bound = True
        os.chmod(LIFECYCLE_SOCKET, 0o600)
        _set_lifecycle_acl(LIFECYCLE_SOCKET, account, "read,write")
        listener.listen(8)
    except (LifecycleRequestError, KeyError, OSError, subprocess.SubprocessError):
        if listener is not None:
            listener.close()
        if bound:
            LIFECYCLE_SOCKET.unlink(missing_ok=True)
        return None

    def serve_application():
        while True:
            try:
                connection, _ = listener.accept()
            except OSError:
                break
            try:
                _handle_connection(connection, root, lifecycle=True)
            except Exception as error:
                # The handler closes the failed connection. Keep accepting
                # other scoped requests and leave a safe diagnostic in launchd.
                print(f"application lifecycle handler failed: {type(error).__name__}", file=sys.stderr, flush=True)

    threading.Thread(target=serve_application, daemon=True, name="application-lifecycle").start()

    def renew_delegations():
        problem = None
        while listener.fileno() >= 0:
            try:
                count = _renew_controller_delegations(root, entry_digest)
            except (OSError, ValueError, KeyError, RecursionError, sqlite3.Error,
                    LifecycleRequestError, MaintenanceError, subprocess.SubprocessError) as error:
                current = str(error) if isinstance(error, LifecycleRequestError) else type(error).__name__
                if current != problem:
                    print(f"hostops delegation renewal deferred: {current}", file=sys.stderr, flush=True)
                problem = current
            else:
                if count or problem:
                    print(f"hostops delegation renewal checked: {count} leases", flush=True)
                problem = None
            time.sleep(60)

    threading.Thread(target=renew_delegations, daemon=True, name="hostops-delegation-renewal").start()
    return listener


def serve(root=STATE_ROOT, socket_path=SOCKET_PATH):
    """Root-only socket loop; the socket is transport only, every request is
    re-validated by peer identity, policy and the replay ledger. A lifetime
    lock guarantees at most one daemon instance per state root."""
    if os.geteuid() != 0 and not os.environ.get("MAINTENANCE_TEST"):
        raise MaintenanceError("maintenance service requires root")
    if not root.is_dir():
        raise MaintenanceError("maintenance state root is missing")
    lock_fd = os.open(root / ".serve.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        import fcntl
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(lock_fd)
        raise MaintenanceError("another maintenance service instance holds the state root")
    if os.path.lexists(socket_path):
        try:
            info = socket_path.lstat()
            if not stat.S_ISSOCK(info.st_mode):
                raise MaintenanceError("maintenance socket path is not a socket")
            socket_path.unlink()
        except FileNotFoundError:
            pass
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(socket_path))
    os.chmod(socket_path, 0o666)
    server.listen(8)
    lifecycle = _start_lifecycle_listener(root) if sys.platform == "darwin" and os.geteuid() == 0 and root == STATE_ROOT else None
    try:
        while True:
            connection, _ = server.accept()
            _handle_connection(connection, root)
    finally:
        server.close()
        if lifecycle:
            lifecycle.close()
            LIFECYCLE_SOCKET.unlink(missing_ok=True)
        os.close(lock_fd)
        try:
            socket_path.unlink()
        except OSError:
            pass


def request(action, component, *, socket_path=SOCKET_PATH, timeout=15,
            policy_version=None, nonce=None, ttl=120, fields=None):
    """Client helper for authorized identities.

    Non-root callers cannot read the root-owned policy file, so they must
    carry an explicit policy_version (the daemon re-validates it anyway)."""
    if os.geteuid() != 0 and not os.environ.get("MAINTENANCE_TEST") and policy_version is None:
        raise MaintenanceError("non-root callers must pass an explicit policy_version")
    if policy_version is None:
        policy_version = read_policy()["version"]
    nonce = nonce or os.urandom(16).hex()
    payload = {"schema": 1,
               "transaction_id": "%08x-%04x-%04x-%04x-%012x" % (
                   int(time.time()) & 0xFFFFFFFF, os.getpid() & 0xFFFF, os.getuid() & 0xFFFF,
                   0, int(nonce, 16) & 0xFFFFFFFFFFFF),
               "action": action, "component": component,
               "created_at": int(time.time()), "expires_at": int(time.time()) + ttl,
               "policy_version": policy_version, "nonce": nonce}
    if fields:
        payload.update(fields)
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(timeout)
    try:
        client.connect(str(socket_path))
        client.sendall(json.dumps(payload, sort_keys=True).encode("utf-8") + b"\n")
        chunks = []
        total = 0
        while total < MAX_RESPONSE_BYTES:
            chunk = client.recv(min(4096, MAX_RESPONSE_BYTES - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if b"\n" in chunk:
                break
        data = b"".join(chunks).rstrip(b"\n")
    finally:
        client.close()
    return json.loads(data.decode("utf-8"))


def stage_maintenance(source, digest):
    """Copy the pinned maintenance files into the trusted runtime root."""
    if _artifact is None:
        raise MaintenanceError("artifact helper unavailable")
    observed, files = _artifact(source, MAINTENANCE_FILES)
    if digest != MAINTENANCE_DIGEST or observed != MAINTENANCE_DIGEST:
        raise MaintenanceError("maintenance source digest does not match the reviewed pin")
    entries = dict(files)
    entries["maintenance.py"] = (source / "deploy/app-init/maintenance.py").read_bytes()
    entries["credentials.py"] = (source / "deploy/app-init/credentials.py").read_bytes()
    MAINTENANCE_ROOT.mkdir(mode=0o755, parents=True, exist_ok=True)
    for relative, content in entries.items():
        target = MAINTENANCE_ROOT / relative
        target.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o644)
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
        os.chmod(target, 0o644)
    return observed


def install_service_definition(source=Path(".")):
    """Copy the reviewed LaunchDaemon definition and bootstrap the service.
    Idempotent: an already-bootstrapped service is kicked instead of failing."""
    raw = (source / PLIST_SOURCE).read_bytes()
    if hashlib.sha256(raw).hexdigest() != PLIST_DIGEST:
        raise MaintenanceError("maintenance service definition digest mismatch")
    target = Path("/Library/LaunchDaemons") / (SERVICE_LABEL + ".plist")
    staged = Path("/private/var/db") / (".maintenance-plist." + os.urandom(8).hex())
    staged.write_bytes(raw)
    os.chmod(staged, 0o644)
    os.replace(staged, target)
    bootstrapped = subprocess.run(["/bin/launchctl", "bootstrap", "system", str(target)],
                                  capture_output=True, text=True, timeout=30, check=False,
                                  stdin=subprocess.DEVNULL)
    if bootstrapped.returncode not in (0, 37):  # 37: service already bootstrapped
        raise MaintenanceError("launchd refused the maintenance service bootstrap")
    subprocess.run(["/bin/launchctl", "kickstart", f"system/{SERVICE_LABEL}"],
                   capture_output=True, text=True, timeout=30, check=True,
                   stdin=subprocess.DEVNULL)


def authorize(authorized_uids, admin_uid, source=Path(".")):
    """One-time administrator authorization: verify pins, stage the trusted
    runtime, register the LaunchDaemon, bootstrap policy/ledger and verify
    health through the real socket. Requires the administrator identity."""
    if os.geteuid() != 0:
        raise MaintenanceError("authorization requires the administrator identity")
    if agent_install is None or _artifact is None:
        raise MaintenanceError("trusted agent installer unavailable")
    selected, _target = _selected_runtime()
    agent_digest = _artifact(selected)[0]
    stage_maintenance(source, maintenance_digest(source))
    policy = default_policy(authorized_uids, admin_uid)
    policy["trusted_digests"] = {
        "agent-runtime": agent_digest,
        "maintenance": MAINTENANCE_DIGEST,
        "maintenance-entry": hashlib.sha256(
            (source / "deploy/app-init/maintenance.py").read_bytes()).hexdigest(),
    }
    # Order matters: the LaunchDaemon starts on bootstrap and immediately
    # needs its state root, policy and launchd log directory, so the state is
    # prepared before the service definition is installed.
    if policy_path(STATE_ROOT).exists():
        # Partial-failure resume: an existing state must match what this
        # authorization would write; anything else needs the administrator.
        existing = read_policy()
        if existing["authorized_uids"] != policy["authorized_uids"] \
                or existing["trusted_digests"] != policy["trusted_digests"]:
            raise MaintenanceError("existing maintenance policy differs; administrator review required")
    else:
        bootstrap_state(STATE_ROOT, policy)
    STATE_ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    install_service_definition(source)
    for _ in range(40):
        try:
            response = request("health_check", "host-services", ttl=60)
            if response.get("accepted"):
                return {"policy_version": policy["version"], "state_root": str(STATE_ROOT),
                        "authorized_uids": policy["authorized_uids"],
                        "agent_runtime": agent_digest, "maintenance": MAINTENANCE_DIGEST}
        except (OSError, ValueError, MaintenanceError):
            pass
        time.sleep(0.25)
    raise MaintenanceError("maintenance service did not become healthy after bootstrap")


def reconcile():
    """Expected vs installed vs running generation and health (read-only)."""
    policy = read_policy()
    rows = {"policy_version": policy["version"]}
    staged = MAINTENANCE_ROOT / "maintenance.py"
    try:
        observed = hashlib.sha256(staged.read_bytes()).hexdigest()
    except OSError:
        observed = None
    pinned = policy["trusted_digests"].get("maintenance-entry")
    rows["maintenance"] = {"staged_entry": observed, "policy_entry": pinned,
                           "drift": (None if not pinned or not observed else pinned != observed)}
    if agent_install is not None:
        expected = policy["trusted_digests"].get("agent-runtime")
        try:
            current = AGENT_RUNTIME_ROOT / "current"
            observed = str(current.readlink()) if current.is_symlink() else None
            healthy = agent_install.verify_health(agent_install.SOCK, observed) if observed else False
        except (OSError, ValueError):
            observed, healthy = None, False
        rows.update({"expected_agent_runtime": expected, "installed_agent_runtime": observed,
                     "runtime_healthy": bool(healthy),
                     "drift": None if expected is None else (expected != observed)})
    rows["services"] = {name: _bounded_launchctl_print(label, domain=_service_domain(name))
                        for name, label in SYSTEM_SERVICES.items()}
    return rows


def main():
    parser = argparse.ArgumentParser(prog="base-maintenance")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("serve")
    a = sub.add_parser("authorize")
    a.add_argument("--uid", type=int, action="append", default=[], required=True)
    a.add_argument("--admin-uid", type=int, required=True)
    sub.add_parser("status")
    sub.add_parser("reconcile")
    policy_command = sub.add_parser("authorize-app-lifecycle")
    policy_command.add_argument("--registry", type=Path, required=True)
    delegation_command = sub.add_parser("authorize-agent-delegations")
    delegation_command.add_argument("--grants", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "serve":
        serve()
        return 0
    if args.command == "authorize":
        print(json.dumps(authorize(args.uid, args.admin_uid), sort_keys=True))
        return 0
    if args.command == "status":
        print(json.dumps({"policy_version": read_policy()["version"],
                          "state_root": str(STATE_ROOT), "socket": str(SOCKET_PATH)}, sort_keys=True))
        return 0
    if args.command == "authorize-app-lifecycle":
        try:
            revision = replace_lifecycle_registry(args.registry)
        except (LifecycleRequestError, OSError, KeyError, ValueError) as error:
            code = str(error) if isinstance(error, LifecycleRequestError) else "UNAVAILABLE"
            print(json.dumps({"accepted": False, "code": code}))
            return 1
        print(json.dumps({"accepted": True, "policy_revision": revision}))
        return 0
    if args.command == "authorize-agent-delegations":
        try:
            count = replace_controller_delegations(args.grants)
        except (LifecycleRequestError, OSError, ValueError, KeyError, RecursionError) as error:
            code = str(error) if isinstance(error, LifecycleRequestError) else "UNAVAILABLE"
            print(json.dumps({"accepted": False, "code": code}))
            return 1
        print(json.dumps({"accepted": True, "grants": count}))
        return 0
    if args.command == "reconcile":
        print(json.dumps(reconcile(), sort_keys=True))
        return 0
    parser.error("unknown command")


if __name__ == "__main__":
    sys.exit(main())


MAX_BACKUP_FILES = 100_000
MAX_BACKUP_BYTES = 2 * 1024 ** 3


def _environment_provision(fields):
    """Create the isolated environment directories; records the plan, never
    touches databases or services. Every path is label-scoped and verified
    after creation; a symlink or foreign owner fails closed."""
    created = []
    for path in fields["paths"]:
        target = Path(path)
        try:
            target.mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError as error:
            raise MaintenanceError(f"workspace creation failed: {type(error).__name__}") from None
        info = target.lstat()
        required_uid = os.getuid() if os.environ.get("MAINTENANCE_TEST") else 0
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != required_uid or target.resolve() != target:
            raise MaintenanceError("workspace path is not a root-owned directory")
        created.append(path)
    plan = {"schema": 1, "label": fields["label"], "environment": fields["environment"],
            "paths": created, "provisioned_at": int(time.time())}
    plan_path = ENVIRONMENT_ROOT / fields["label"] / f"environment-plan-{fields['environment']}.json"
    staged = plan_path.with_name(plan_path.name + ".staging")
    staged.write_text(json.dumps(plan, ensure_ascii=False, indent=2) + "\n")
    os.chmod(staged, 0o600)
    staged.replace(plan_path)
    return {"created": created, "plan": str(plan_path)}


def _environment_backup(fields):
    """Timestamped copy of existing environment directories with hard bounds."""
    backups = []
    for path in fields["paths"]:
        source = Path(path)
        if not source.is_dir():
            continue
        destination = source.with_name(source.name + f".backup-{int(time.time())}")
        files = 0
        bytes_total = 0

        def _copy(source_dir, target_dir):
            nonlocal files, bytes_total
            target_dir.mkdir(mode=0o700, exist_ok=True)
            for entry in source_dir.iterdir():
                if entry.is_symlink():
                    raise MaintenanceError("refusing to back up a symlink tree")
                info = entry.lstat()
                if entry.is_dir():
                    _copy(entry, target_dir / entry.name)
                elif stat.S_ISREG(info.st_mode):
                    files += 1
                    bytes_total += info.st_size
                    if files > MAX_BACKUP_FILES or bytes_total > MAX_BACKUP_BYTES:
                        raise MaintenanceError("backup exceeds bounds; review required")
                    shutil.copy2(entry, target_dir / entry.name)
        _copy(source, destination)
        backups.append(str(destination))
    return {"backups": backups}


def _bounded_copy(source_dir, target_dir, *, replace=False):
    """Bounded regular-file copy; symlinks are refused on both sides."""
    files = 0
    bytes_total = 0

    def _copy(source, target):
        nonlocal files, bytes_total
        if replace and target.is_dir():
            shutil.rmtree(target)
        target.mkdir(mode=0o700, exist_ok=True)
        for entry in source.iterdir():
            if entry.is_symlink():
                raise MaintenanceError("refusing to copy a symlink tree")
            info = entry.lstat()
            if entry.is_dir():
                _copy(entry, target / entry.name)
            elif stat.S_ISREG(info.st_mode):
                files += 1
                bytes_total += info.st_size
                if files > MAX_BACKUP_FILES or bytes_total > MAX_BACKUP_BYTES:
                    raise MaintenanceError("copy exceeds bounds; review required")
                shutil.copy2(entry, target / entry.name)

    _copy(source_dir, target_dir)


def _environment_restore(fields):
    """Restore one workspace from a recorded backup and verify the byte count."""
    source = Path(fields["backup"])
    if not source.is_dir() or source.is_symlink():
        raise MaintenanceError("restore source is missing or unsafe")
    restored = []
    for path in fields["paths"]:
        target = Path(path)
        _bounded_copy(source, target, replace=True)
        restored.append(str(target))
    return {"restored": restored, "source": str(source)}
