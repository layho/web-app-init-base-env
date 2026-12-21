"""Host-owner bootstrap for Issue #515 on the existing Mac mini services.

The launcher independently pins this script and the candidate manifest. The
transaction never runs a program from a checkout or mutates the Agent database.
"""

import argparse
import base64
import fcntl
import hashlib
import http.client
import json
import os
from pathlib import Path
import plistlib
import pwd
import re
import secrets
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import time
import uuid

REPO = "layho/issue513-lifecycle-probe"
PROJECT = REPO.split("/")[1]
APP = hashlib.sha256(REPO.encode()).hexdigest()
AGENT = "com.layho.base-agent"
MAINTENANCE = "com.layho.base-maintenance"
TIMER = AGENT + ".release-upgrade"
EXECUTORS = tuple(AGENT + ".executor." + agent for agent in ("codex", "deepseek", "grok"))
AGENT_ROOT = Path("/usr/local/libexec/base-agent")
MAINT_ROOT = Path("/usr/local/libexec/base-maintenance")
STATE = Path("/private/var/db/base-maintenance")
AGENT_STATE = Path("/private/var/db/base-agent")
IPC = Path("/private/var/db/base-maintenance-ipc")
UPGRADER = Path("/usr/local/libexec/base-agent-upgrade/release_upgrade.py")
INSTALLER = Path("/usr/local/sbin/base-agent-install")
REGISTRY = STATE / "application-lifecycle.json"
GRANTS = AGENT_STATE / "config/hostops-lifecycle.json"
JOURNAL = STATE / "probe-activation.json"
LAUNCH = Path("/Library/LaunchDaemons")
LAUNCHERS = tuple(Path("/private/var/db/base-agent-executor") / name for name in (
    "launcher.py", "launcher.deepseek.py", "launcher.grok.py"))
FILES = {UPGRADER: 0o555, INSTALLER: 0o555, LAUNCH / (AGENT + ".plist"): 0o644,
         **{path: 0o500 for path in LAUNCHERS}, MAINT_ROOT / "maintenance.py": 0o644,
         STATE / "policy.json": 0o600, STATE / "entry-release.json": 0o600,
         REGISTRY: 0o600, GRANTS: 0o600}
OPTIONAL = {STATE / "entry-release.json", REGISTRY, GRANTS}
DIGEST = re.compile(r"[a-f0-9]{64}\Z")
PORTS = {"main": 21232, "preview": 22232}
WEB_ROLES = ("web", "db", "updater", "feedback")
AGENT_ROLES = {"agent-poll": AGENT + ".preview-poll." + PROJECT,
               "agent-project": AGENT + ".project." + PROJECT,
               "agent-coordinator": AGENT + ".app-coordinator." + PROJECT}
BUNDLE = {"automation-bundle.json", "install-agent.py", "install-maintenance-entry.py",
          "maintenance.py", "release-upgrade.py"}
ENV = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LC_ALL": "C"}
TRANSACTION_FD = None


class Abort(RuntimeError):
    pass


def digest(data):
    return hashlib.sha256(data).hexdigest()


def log(stage, state, detail=None):
    print(json.dumps({"stage": stage, "state": state, **({"detail": detail} if detail else {})}), flush=True)


def read(path, limit, *, root=False, allow_empty=False):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        minimum = 0 if allow_empty else 1
        if (not stat.S_ISREG(info.st_mode) or not minimum <= info.st_size <= limit
                or (root and (info.st_uid != 0 or info.st_nlink != 1 or info.st_mode & 0o022))):
            raise Abort("unsafe input: " + path.name)
        data = stream.read(limit + 1)
    if not minimum <= len(data) <= limit:
        raise Abort("input size limit: " + path.name)
    return data


def atomic(path, data, mode):
    fd, name = tempfile.mkstemp(prefix=".probe-hostops-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as file:
            os.fchmod(file.fileno(), mode)
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        os.replace(name, path)
        sync_dir(path.parent)
    finally:
        Path(name).unlink(missing_ok=True)


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def encoded(value):
    return (json.dumps(value, sort_keys=True) + "\n").encode("ascii")


def command(*args, check=True, timeout=15, **options):
    # A root child changing launchd or an installed release can outlive a
    # killed terminal process. Keep recovery out until that child exits.
    if TRANSACTION_FD is not None and "user" not in options:
        options["pass_fds"] = (TRANSACTION_FD,)
    result = subprocess.run(args, capture_output=True, check=False, timeout=timeout, env=ENV, **options)
    if check and result.returncode:
        action = next((Path(arg).name for arg in args[1:] if arg.endswith(".py")), Path(args[0]).name)
        detail = f"{action} exited {result.returncode}"
        try:
            response = json.loads(result.stdout)
            code = response.get("code") if isinstance(response, dict) else None
            if isinstance(code, str) and re.fullmatch(r"[A-Z_]{1,64}", code):
                detail += " (" + code + ")"
        except (UnicodeError, ValueError):
            pass
        raise Abort(detail)
    return result


def inspect_job(label):
    result = command("/bin/launchctl", "print", "system/" + label, check=False)
    text = result.stdout.decode(errors="replace")
    if result.returncode:
        error = result.stderr.decode(errors="replace").lower()
        if "could not find service" in error or "no such process" in error:
            return None
        raise Abort("cannot inspect " + label)
    return text


def job_pid(label):
    text = inspect_job(label)
    match = re.search(r"^\s*pid = ([1-9][0-9]*)$", text or "", re.M)
    return int(match[1]) if match else None


def wait_for(predicate, message, timeout=15):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        if predicate():
            return
        time.sleep(0.15)
    raise Abort(message)


def stop(label):
    if inspect_job(label) is not None:
        command("/bin/launchctl", "bootout", "system/" + label)
        wait_for(lambda: inspect_job(label) is None, "job did not unload: " + label)


def start(label):
    if inspect_job(label) is None:
        command("/bin/launchctl", "bootstrap", "system", str(LAUNCH / (label + ".plist")))


def signal_agent(signal):
    command("/bin/launchctl", "kill", signal, "system/" + AGENT)


def state_query():
    user = pwd.getpwnam("_baseagent")
    query = (
        'import json,sqlite3\n'
        'db=sqlite3.connect("file:/private/var/db/base-agent/state/state.sqlite3?mode=ro",uri=True,timeout=2)\n'
        'result={}\n'
        'result["busy"]=bool(db.execute("SELECT 1 FROM executions WHERE state=\'leased\' '
        'AND (expires IS NULL OR expires > unixepoch()) LIMIT 1").fetchone())\n'
        'result["probe"]=db.execute("SELECT registration_generation,provider,forge_instance,registration_request_id,state '
        'FROM application_lifecycle WHERE project=? AND repository=? AND environment=\'preview\' '
        'ORDER BY registration_generation DESC LIMIT 1",("issue513-lifecycle-probe","layho/issue513-lifecycle-probe")).fetchone()\n'
        'print(json.dumps(result))\n'
    )
    return json.loads(command("/usr/bin/python3", "-IB", "-c", query, timeout=5,
                              user=user.pw_uid, group=user.pw_gid, extra_groups=[]).stdout)


def selection(name):
    path = AGENT_ROOT / name
    if path.lstat().st_uid != 0 or not DIGEST.fullmatch(str(path.readlink())):
        raise Abort("untrusted Agent selection: " + name)
    return str(path.readlink())


def restore_selection(name, target):
    if name not in {"current", "known-good"} or not DIGEST.fullmatch(target):
        raise Abort("invalid Agent rollback selection")
    with tempfile.TemporaryDirectory(prefix=".rollback-", dir=AGENT_ROOT) as temp:
        link = Path(temp) / name
        # Darwin applies the process umask to symlinks. Service accounts
        # must be able to resolve the same root-controlled release as before.
        previous_mask = os.umask(0o022)
        try:
            link.symlink_to(target)
        finally:
            os.umask(previous_mask)
        os.replace(link, AGENT_ROOT / name)
    sync_dir(AGENT_ROOT)


def repair_reverted_selections(record, expected):
    if not record or record.get("stage") != "rolled_back":
        return
    for name in ("current", "known-good"):
        if (record.get("selection", {}).get(name) == expected and selection(name) == expected
                and stat.S_IMODE((AGENT_ROOT / name).lstat().st_mode) == 0o700):
            restore_selection(name, expected)
            log("repair_rollback_selection", "complete", name)


def approved_material(directory, expected, stage):
    raw = read(directory / "manifest.json", 65536)
    if not DIGEST.fullmatch(expected) or digest(raw) != expected:
        raise Abort("candidate manifest digest differs from the independently approved digest")
    manifest = json.loads(raw)
    fixed, inventory = manifest["sha256"], manifest["agent_source"]
    if set(fixed) != BUNDLE or not 1 <= len(inventory) <= 50:
        raise Abort("unexpected release inventory")
    for name, sha in {**fixed, **{"agent-source/" + p: h for p, h in inventory.items()}}.items():
        if not re.fullmatch(r"[a-zA-Z0-9_./-]+", name) or any(s in ("", ".", "..") for s in name.split("/")):
            raise Abort("unexpected candidate path")
        data = read(directory / name, 1024 * 1024, allow_empty=name.startswith("agent-source/"))
        if digest(data) != sha:
            raise Abort("candidate file digest differs: " + name)
        output = stage / name
        output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        atomic(output, data, 0o600)
    if digest(json.dumps(inventory, sort_keys=True, separators=(",", ":")).encode()) != manifest["agent_runtime_sha256"]:
        raise Abort("Agent artifact manifest has a different digest")
    return manifest


def load(stage, name):
    path = stage / name
    scope = {"__name__": name, "__file__": str(path)}
    exec(compile(read(path, 1024 * 1024, root=True), str(path), "exec"), scope)
    return scope


def snapshot():
    values = {}
    for path, mode in FILES.items():
        try:
            value = read(path, 512 * 1024, root=True)
        except FileNotFoundError:
            if path not in OPTIONAL:
                raise
            value = None
        if value is not None and stat.S_IMODE(path.lstat().st_mode) != mode:
            raise Abort("unexpected installed mode: " + path.name)
        values[str(path)] = None if value is None else base64.b64encode(value).decode()
    return values


def save(record, stage):
    atomic(JOURNAL, encoded({**record, "stage": stage}), 0o600)
    record["stage"] = stage
    log(stage, "running")


def appctl(stage, action, path):
    command("/usr/bin/python3", "-IB", str(stage / "maintenance.py"), action,
            "--registry" if action == "authorize-app-lifecycle" else "--grants", str(path))


def agent_connection():
    class Local(http.client.HTTPConnection):
        def connect(self):
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.sock.settimeout(2)
            self.sock.connect(str(AGENT_STATE / "socket/service.sock"))
            peer = self.sock.getsockopt(0, socket.LOCAL_PEERCRED, 76)
            if len(peer) < 8 or struct.unpack_from("=I", peer, 4)[0] != pwd.getpwnam("_baseagent").pw_uid:
                raise Abort("untrusted Agent Service peer")
    return Local("localhost", timeout=2)


def verify_delegations(target, count):
    account = pwd.getpwnam("_baseagent")
    verifier = (
        "import json,sys\n"
        "sys.path.insert(0,sys.argv[1])\n"
        "from deploy.agent_service.hostops_lifecycle import _read_grants\n"
        "from deploy.agent_service.store import ServiceError\n"
        "try:\n"
        "    print(json.dumps({'count':len(_read_grants())}))\n"
        "except ServiceError:\n"
        "    print(json.dumps({'code':'HOSTOPS_DELEGATION_UNAVAILABLE'}))\n"
        "    raise SystemExit(1) from None\n"
    )
    observed = command("/usr/bin/python3", "-IB", "-c", verifier, str(AGENT_ROOT / target),
                       user=account.pw_uid, group=account.pw_gid, extra_groups=[], timeout=5)
    if json.loads(observed.stdout) != {"count": count}:
        raise Abort("Agent Service read a different delegation inventory")


def send_probe(token, payload, expected_status, expected_error=None):
    connection = agent_connection()
    try:
        connection.request("POST", "/v1/hostops/application-lifecycle", encoded(payload),
                           {"Authorization": "Bearer " + token, "Content-Type": "application/json"})
        response = connection.getresponse()
        body = json.loads(response.read(4096))
        if (response.status != expected_status or (body.get("accepted") is True) != (expected_status == 200)
                or (expected_error is not None and body.get("error") != expected_error)):
            code = body.get("error") or body.get("code")
            reason = (f", {code}" if isinstance(code, str)
                      and re.fullmatch(r"hostops_[a-z_]{1,55}|[A-Z_]{1,64}", code) else "")
            raise Abort(f"scoped Agent bridge verification failed (HTTP {response.status}{reason})")
    finally:
        connection.close()


def probe_resource_locations():
    locations = {
        "agent-workspace": (Path("/private/var/db/base-agent-workspaces") / PROJECT, "_basepreview", True),
        "coordinator-data": (Path("/private/var/db/base-agent-app-automation") / PROJECT, "layho", True),
    }
    # The service account's login home can be /var/empty. These are the
    # resource roots used by the installed jobs and the maintenance helper.
    credential_dir = Path("/Users/_basepreview/.config/basepreview/apps")
    log_dir = Path("/Users/_basepreview/.local/share/base-agent")
    for role, suffix in {"agent-app-token": ".token", "agent-forge-token": "-forge.token",
                         "agent-git-helper": "-git-credential"}.items():
        locations[role] = (credential_dir / (PROJECT + suffix), "_basepreview", False)
    for role, suffix in {"agent-poll-out": ".out.log", "agent-poll-err": ".err.log",
                         "agent-project-out": "-project.out.log", "agent-project-err": "-project.err.log"}.items():
        directory = log_dir / "poll-logs" if role.startswith("agent-poll") else log_dir
        locations[role] = (directory / (PROJECT + suffix), "_basepreview", False)
    return locations


def probe_policy(row, material, agent):
    if not row or len(row) != 5:
        raise Abort("Probe has no active Preview registration")
    generation, provider, forge, registration_id, state = row
    if (type(generation) is not int or generation < 1 or provider != "gitea"
            or forge != "http://127.0.0.1:3000/api/v1" or state != "active"
            or str(uuid.UUID(registration_id)) != registration_id):
        raise Abort("Probe registration does not match the approved Gitea identity")
    operator = pwd.getpwnam("layho")
    controller = pwd.getpwnam("_baseagent")
    proof = {}
    adoption = {}
    locations = probe_resource_locations()
    for role, (path, account, is_dir) in locations.items():
        if path.resolve(strict=False) != path:
            raise Abort("Probe path changed type: " + role)
        try:
            item = path.lstat()
        except FileNotFoundError:
            proof[role] = {"absent": True}
            continue
        if (item.st_uid != pwd.getpwnam(account).pw_uid
                or not (stat.S_ISDIR(item.st_mode) if is_dir else stat.S_ISREG(item.st_mode))
                or (not is_dir and item.st_nlink != 1)):
            raise Abort("Probe resource owner or type differs: " + role)
        proof[role] = {"device": item.st_dev, "inode": item.st_ino, "uid": item.st_uid}
        if role not in {"agent-poll-err", "agent-poll-out", "agent-project-err", "agent-project-out"}:
            adoption[role] = proof[role]
    grants = []
    profiles = {}
    tokens = {}
    scopes = {}
    next_id = lambda: str(uuid.uuid4())
    for environment, port in PORTS.items():
        preview = environment == "preview"
        roles = list(WEB_ROLES) + (list(AGENT_ROLES) if preview else [])
        labels = {r: "com.appinit." + APP[:12] + (".preview" if preview else "") + "." + r for r in WEB_ROLES}
        if preview:
            labels.update(AGENT_ROLES)
        old_digests = {}
        for role, label in labels.items():
            raw = read(LAUNCH / (label + ".plist"), 65536, root=True)
            definition = plistlib.loads(raw)
            expected = "layho" if role not in {"agent-poll", "agent-project"} else "_basepreview"
            if definition.get("Label") != label or definition.get("UserName") != expected:
                raise Abort("legacy Probe definition identity differs: " + role)
            old_digests[role] = digest(raw)
        env_profiles = []
        for offset in range(3):
            n = generation + offset
            token = secrets.token_urlsafe(32)
            name = f"{environment}-{n}.token"
            tokens[name] = token + "\n"
            delegation = str(Path(operator.pw_dir) / ".config/app-init/hostops-probe-515" / name)
            profile = profiles.setdefault(n, {"schema": 1, "repository": REPO, "environments": {}})
            entry = {"generation": n, "delegation_file": delegation}
            profile["environments"][environment] = entry
            template = {r: "template" if r in WEB_ROLES else "automation-template" for r in roles}
            env = {"generation": n, "state": "active", "services": roles, "template": {"uid": operator.pw_uid, "port": port},
                   "install": template, "uninstall": old_digests if offset == 0 else template,
                   **{action: {r: old_digests[r] if offset == 0 else "template" for r in ("web", "db")}
                      for action in ("start", "stop", "restart")}}
            permissions = {"service.status": roles, "request.status": roles[:], "generation.plan": ["generation"],
                           "service.plan": roles, "service.uninstall.plan": roles, "service.install": roles,
                           "service.uninstall": roles,
                           **{f"service.{action}": ["web", "db"] for action in ("start", "stop", "restart")}}
            if offset < 2:
                entry["advance_id"] = next_id()
                permissions["generation.advance"] = ["generation"]
            grant = {"fingerprint": digest(token.encode()), "repository": REPO, "environment": environment,
                     "generation": n, "revision": 1, "expires_at": int(time.time()) + 7 * 86400,
                     "permissions": permissions}
            if preview:
                ids = {key: next_id() for key in ("quiesce", "drain", "unregister")}
                entry["removal_ids"] = ids
                registration = {"request_id": registration_id if offset == 0 else next_id(),
                                "provider": provider, "forge_instance": forge,
                                **{key + "_id": value for key, value in ids.items()}}
                for operation in ("status", *ids):
                    permissions[f"agent.{operation}"] = ["registration"]
                config = {"runtime": agent, "material": material, "forge_instance": forge, "prepare_id": next_id()}
                if offset:
                    registration.update(credential_request_id=next_id(), source_operation_id=next_id())
                    entry["registration_ids"] = {
                        "register": registration["request_id"], "credential": registration["credential_request_id"],
                        "source": registration["source_operation_id"], "prepare": config["prepare_id"],
                    }
                    if offset == 1 and adoption:
                        config["adopt"] = adoption
                    for operation in ("register", "credential", "source"):
                        permissions[f"agent.{operation}"] = ["registration"]
                env["registration"] = grant["registration"] = registration
                env["automation"] = config
                permissions["automation.prepare"] = ["automation-inventory"]
                permissions["request.status"].append("automation-inventory")
                purge = {role: {"request_id": next_id(), **evidence} for role, evidence in proof.items()}
                env["purge_resources"] = purge
                entry["purge_ids"] = {role: permit["request_id"] for role, permit in purge.items()}
                permissions["resource.cleanup"] = list(purge)
                permissions["resource.cleanup.plan"] = list(purge)
                permissions["request.status"].extend(purge)
            grants.append(grant)
            env_profiles.append(env)
        first, *future = env_profiles
        first["successors"] = [{"request_id": profiles[env["generation"] - 1]["environments"][environment]["advance_id"],
                               "profile": env} for env in future]
        scopes[environment] = first
    for n, profile in profiles.items():
        tokens[f"profile-{n}.json"] = encoded(profile).decode()
    return {"revision": 1, "controller_uid": controller.pw_uid,
            "applications": {APP: {"repository": REPO, "environments": scopes}}}, grants, tokens


PROFILE_WORKER = r"""
import json, os, stat, sys, tempfile
from pathlib import Path
data=json.load(sys.stdin)
owner=os.getuid()
root=Path.home()/".config/app-init"
for p in (Path.home(),Path.home()/".config",root):
    info=p.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid!=owner or info.st_mode&0o022:
        raise SystemExit("unsafe application profile directory")
target=root/"hostops-probe-515"
if data["action"]=="check":
    if os.path.lexists(target): raise SystemExit("Probe profiles already exist")
elif data["action"]=="write":
    if os.path.lexists(target): raise SystemExit("Probe profiles already exist")
    with tempfile.TemporaryDirectory(dir=root,prefix=".hostops-probe-") as temp:
        output=Path(temp)/"profiles"
        output.mkdir(mode=0o700)
        os.umask(0o077)
        (output/".transaction").write_text(data["id"])
        for key,value in data["files"].items():
            if not __import__("re").fullmatch(r"(?:main-|preview-)[0-9]+\.token|profile-[0-9]+\.json",key):
                raise SystemExit("unexpected profile name")
            with (output/key).open("x") as f:
                f.write(value)
                f.flush()
                os.fsync(f.fileno())
        output.rename(target)
elif data["action"]=="rollback" and os.path.lexists(target):
    info=target.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid!=owner or info.st_mode&0o077:
        raise SystemExit("unsafe Probe profile location")
    marker=target/".transaction"
    if marker.is_symlink() or not marker.is_file() or marker.read_text()!=data["id"]:
        raise SystemExit("Probe profile transaction changed")
    for item in target.iterdir():
        if item.name!=".transaction" and not __import__("re").fullmatch(r"(?:main-|preview-)[0-9]+\.token|profile-[0-9]+\.json",item.name):
            raise SystemExit("unexpected Probe profile entry")
    for item in sorted(target.iterdir(), key=lambda p: p.name==".transaction"): item.unlink()
    target.rmdir()
"""


def profiles(action, files=None, *, transaction=None):
    user = pwd.getpwnam("layho")
    command("/usr/bin/python3", "-IB", "-c", PROFILE_WORKER,
            input=encoded({"action": action, "files": files, "id": transaction}), user=user.pw_uid,
            group=user.pw_gid, extra_groups=[],
            cwd=user.pw_dir)


def freeze_idle_executors(record, upgrade):
    save(record, "fence_claims")
    pid = job_pid(AGENT)
    if pid is None:
        raise Abort("Agent Service is not running")
    signal_agent("SIGSTOP")
    try:
        def frozen():
            result = command("/bin/ps", "-o", "state=", "-p", str(pid), check=False)
            return result.returncode == 0 and result.stdout.strip().startswith(b"T") and job_pid(AGENT) == pid
        wait_for(frozen, "Agent claim fence was not confirmed", timeout=2)
        if state_query()["busy"] or upgrade["_busy"]():
            raise Abort("active Agent execution found; no executor was stopped")
        save(record, "stop_executors")
        for label in EXECUTORS:
            stop(label)
    finally:
        signal_agent("SIGCONT")


def restore(record, helper):
    failed_phase = record["stage"]
    log(failed_phase, "rolling_back")

    def restore_byte(path):
        saved = record["files"][str(path)]
        if saved is None:
            path.unlink(missing_ok=True)
            sync_dir(path.parent)
        else:
            data = base64.b64decode(saved, validate=True)
            if not path.exists() or read(path, 512 * 1024, root=True) != data:
                atomic(path, data, FILES[path])

    if failed_phase == "resume_services":
        stop(TIMER)
        for label in EXECUTORS:
            stop(label)
        profiles("rollback", transaction=record["id"])
    if failed_phase != "stop_timer" and job_pid(AGENT):
        signal_agent("SIGCONT")
    if failed_phase not in {"stop_timer", "fence_claims"}:
        # Executors are resumed only after verification. Before that point
        # there is no claimant that can create a new lease during rollback.
        if failed_phase != "stop_executors":
            stop(AGENT)
            stop(MAINTENANCE)
            for path in FILES:
                restore_byte(path)
            if IPC.exists():
                info = IPC.lstat()
                if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
                    raise Abort("cannot restore an unexpected HostOps IPC directory")
                expected = {"lifecycle.sock": stat.S_ISSOCK, "policy.lock": stat.S_ISREG}
                entries = tuple(IPC.iterdir())
                if any(p.name not in expected or not expected[p.name](p.lstat().st_mode)
                       or p.lstat().st_uid != 0 for p in entries):
                    raise Abort("cannot restore unexpected HostOps IPC files")
                for path in entries:
                    path.unlink()
                IPC.rmdir()
                sync_dir(IPC.parent)
            for name, target in record["selection"].items():
                restore_selection(name, target)
            start(AGENT)
            wait_agent(helper, record["selection"]["current"])
            start(MAINTENANCE)
            def maintenance_restored():
                try:
                    result = helper["_policy_status"]()
                    return (result["policy_version"] == record["policy_version"] and
                            result.get("entry_sha256", record["entry_sha256"] if record["legacy"] else None)
                            == record["entry_sha256"])
                except (OSError, ValueError, RuntimeError):
                    return False
            wait_for(maintenance_restored, "previous maintenance runtime did not return")
        for label in EXECUTORS:
            if record["jobs"][label]:
                start(label)
    if record["jobs"][TIMER]:
        start(TIMER)
    if any((inspect_job(label) is not None) != registered for label, registered in record["jobs"].items()):
        raise Abort("rollback could not confirm the original launchd registration")
    save(record, "rolled_back")
    log("rollback", "complete")


def wait_agent(helper, sha):
    def healthy():
        try:
            helper["_verify_live_agent_release"](sha)
            return True
        except (OSError, ValueError, RuntimeError, http.client.HTTPException):
            return False
    wait_for(healthy, "prior Agent runtime did not return", timeout=20)


def verify_scope(helper, target, tokens, row):
    helper["_verify_live_agent_release"](target)
    revision = helper["_policy_status"]()
    if revision.get("entry_sha256") != digest(read(MAINT_ROOT / "maintenance.py", 256 * 1024, root=True)):
        raise Abort("maintenance process did not confirm its approved bytes")
    user = pwd.getpwnam("_baseagent")
    item = (IPC / "lifecycle.sock").lstat()
    if not stat.S_ISSOCK(item.st_mode) or item.st_uid != 0 or item.st_mode & 0o077:
        raise Abort("HostOps lifecycle socket identity differs")
    request_id = str(uuid.uuid4())
    token = tokens[f"preview-{row[0]}.token"].strip()
    scope = {"request_id": request_id, "correlation_id": request_id,
             "operation": "service.status", "resource_id": "web",
             "target": {"repository": REPO, "environment": "preview", "generation": row[0]}}
    send_probe(token, scope, 200)
    send_probe(token, {**scope, "target": {**scope["target"], "repository": "layho/web-app-init-base-env"}},
               403, "hostops_target_mismatch")
    if json.loads(read(REGISTRY, 65536, root=True))["controller_uid"] != user.pw_uid:
        raise Abort("HostOps controller identity differs")


def activate(directory, expected, expected_prior, *, recover=False):
    with tempfile.TemporaryDirectory(prefix=".probe-candidate-", dir=STATE) as scratch:
        stage = Path(scratch)
        manifest = approved_material(directory, expected, stage)
        helper = load(stage, "install-maintenance-entry.py")
        installer = load(stage, "install-agent.py")
        upgrade = load(stage, "release-upgrade.py")
        target = manifest["agent_runtime_sha256"]
        for parent in {AGENT_ROOT, STATE, MAINT_ROOT, LAUNCH, *(p.parent for p in FILES)}:
            helper["_protected_directory"](parent)
        prior = None
        if JOURNAL.exists():
            prior = json.loads(read(JOURNAL, 4 * 1024 * 1024, root=True))
            if prior["stage"] not in {"rolled_back", "complete"}:
                if (not recover or prior["manifest_sha256"] != expected
                        or prior["selection"]["current"] != expected_prior):
                    raise Abort("joint activation is incomplete; recover the same approved bundle first")
                if prior["stage"] == "release_admission":
                    signal_agent("SIGCONT")
                    helper["_verify_live_agent_release"](target)
                    save(prior, "complete")
                    log("installation", "complete", "recovered final task admission")
                else:
                    restore(prior, helper)
                return
            if prior["stage"] == "complete":
                raise Abort("first activation already completed; use the existing service diagnostics")
        if recover:
            raise Abort("no incomplete activation to recover")
        before = selection("current")
        if before != expected_prior or before == target or selection("known-good") != before:
            raise Abort("Agent current and known-good must agree on the prior release")
        before_files = installer["verified_generation"](AGENT_ROOT, before)
        new, new_files = installer["artifact"](stage / "agent-source")
        changed = {name for name in new_files.keys() | before_files.keys() if new_files.get(name) != before_files.get(name)}
        if new != target or not changed <= {"app/agent_service_client.py", "deploy/agent_service/server.py",
                                           "deploy/agent_service/hostops_lifecycle.py"}:
            raise Abort("Agent artifact includes changes outside the approved HostOps bridge")
        helper["_verify_live_agent_release"](before)
        repair_reverted_selections(prior, before)
        old_policy = json.loads(read(STATE / "policy.json", 16384, root=True))
        before_status = helper["_policy_status"]()
        entry_sha256 = digest(read(MAINT_ROOT / "maintenance.py", 256 * 1024, root=True))
        if (old_policy["trusted_digests"].get("maintenance-entry") != entry_sha256
                or before_status["policy_version"] != old_policy["version"]
                or before_status.get("entry_sha256", entry_sha256) != entry_sha256):
            raise Abort("maintenance and Agent rollback identities differ")
        launch = {label: inspect_job(label) for label in (*EXECUTORS, TIMER, MAINTENANCE)}
        if any(value is None for value in launch.values()) or job_pid(TIMER):
            raise Abort("shared upgrade jobs must be registered and the periodic upgrader idle")
        if os.path.lexists(REGISTRY) or os.path.lexists(GRANTS) or os.path.lexists(IPC):
            raise Abort("first activation refuses to overwrite any existing HostOps registration")
        rows = state_query()
        if rows["busy"] or upgrade["_busy"]():
            raise Abort("active Agent execution found; no shared state was changed")
        profiles("check")
        policy, grants, tokens = probe_policy(rows["probe"], manifest["sha256"]["automation-bundle.json"], target)
        for name, value in (("registry", policy), ("delegations", grants)):
            atomic(stage / (name + ".json"), encoded(value), 0o600)
        generation = 1
        existing = STATE / "entry-release.json"
        if existing.exists():
            old_entry = json.loads(read(existing, helper["JOURNAL_LIMIT"], root=True))
            if old_entry["state"] == "pending":
                raise Abort("existing maintenance entry has an unresolved release")
            generation = old_entry["generation"] + 1
        helper["stage_automation"](stage / "automation-bundle.json", manifest["sha256"]["automation-bundle.json"])
        previous = snapshot()
        record = {"id": str(uuid.uuid4()), "manifest_sha256": expected, "files": previous,
                  "selection": {"current": before, "known-good": before},
                  "jobs": {label: launch[label] is not None for label in (*EXECUTORS, TIMER)},
                  "entry_sha256": entry_sha256, "policy_version": before_status["policy_version"],
                  "legacy": "entry_sha256" not in before_status}
        save(record, "stop_timer")
        try:
            stop(TIMER)
            # No scheduled updater may run while the Agent and maintenance pins differ.
            freeze_idle_executors(record, upgrade)
            save(record, "switch_agent")
            atomic(UPGRADER, read(stage / "release-upgrade.py", 1024 * 1024, root=True), FILES[UPGRADER])
            atomic(INSTALLER, read(stage / "install-agent.py", 1024 * 1024, root=True), FILES[INSTALLER])
            command("/usr/bin/python3", "-IB", str(stage / "install-agent.py"), str(stage / "agent-source"),
                    "--digest", target, "--host", "macmini-office", "--public-preview", timeout=120)
            helper["_verify_live_agent_release"](target)
            mode = os.umask(0o022)
            try:
                upgrade["_ensure_check"](target, [before])
            finally:
                os.umask(mode)
            for path in LAUNCHERS:
                old = read(path, 65536, root=True)
                pin = upgrade["launcher_action"](old, target)
                if pin:
                    atomic(path, upgrade["retarget_launcher"](old, pin, target), FILES[path])
            save(record, "authorize_probe")
            appctl(stage, "authorize-app-lifecycle", stage / "registry.json")
            appctl(stage, "authorize-agent-delegations", stage / "delegations.json")
            verify_delegations(target, len(grants))
            helper["change_entry"](stage / "maintenance.py", manifest["sha256"]["maintenance.py"], generation,
                                   agent_runtime=target, prior_agent_runtime=before)
            save(record, "verify_probe")
            verify_scope(helper, target, tokens, rows["probe"])
            if (selection("known-good") != target or not upgrade["_owner_pinned_predecessor"](target, before)
                    or digest(read(UPGRADER, 1024 * 1024, root=True)) != manifest["sha256"]["release-upgrade.py"]
                    or digest(read(INSTALLER, 1024 * 1024, root=True)) != manifest["sha256"]["install-agent.py"]):
                raise Abort("Agent release, installed tools and updater downgrade guard did not agree")
            save(record, "resume_services")
            # Keep task admission frozen until all executors and the verified
            # replacement timer have loaded against the same release.
            signal_agent("SIGSTOP")
            try:
                for label in EXECUTORS:
                    start(label)
                wait_for(lambda: all(job_pid(label) for label in EXECUTORS), "executor jobs did not start", timeout=8)
                start(TIMER)
                profiles("write", tokens, transaction=record["id"])
            except BaseException:
                stop(TIMER)
                for label in EXECUTORS:
                    stop(label)
                raise
            save(record, "release_admission")
            signal_agent("SIGCONT")
            helper["_verify_live_agent_release"](target)
            save(record, "complete")
        except BaseException:
            if record["stage"] != "release_admission":
                restore(record, helper)
            raise
        log("installation", "complete",
            {"repository": REPO, "agent_runtime_sha256": target,
             "maintenance_entry_sha256": manifest["sha256"]["maintenance.py"],
             "profiles": "/Users/layho/.config/app-init/hostops-probe-515",
             "agent_generation": rows["probe"][0], "scope_verified": True})


def main():
    global TRANSACTION_FD
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("material", type=Path)
    parser.add_argument("--approved-manifest-sha256", required=True)
    parser.add_argument("--approved-prior-sha256", required=True)
    parser.add_argument("--recover", action="store_true")
    args = parser.parse_args()
    if sys.platform != "darwin" or os.geteuid() != 0:
        parser.error("run from an authorized Mac mini administrator terminal")
    os.umask(0o077)
    if not stat.S_ISDIR(STATE.lstat().st_mode) or STATE.lstat().st_uid != 0 or STATE.lstat().st_mode & 0o077:
        parser.error("existing private maintenance state is required")
    try:
        fd = os.open(STATE / ".probe-activation.lock", os.O_RDONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "rb") as lock:
            item = os.fstat(lock.fileno())
            if not stat.S_ISREG(item.st_mode) or item.st_uid != 0 or item.st_nlink != 1 or item.st_mode & 0o077:
                raise Abort("untrusted activation transaction lock")
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            TRANSACTION_FD = lock.fileno()
            try:
                activate(args.material, args.approved_manifest_sha256, args.approved_prior_sha256, recover=args.recover)
            finally:
                TRANSACTION_FD = None
    except (Exception, KeyboardInterrupt) as error:
        log("installation", "failed", str(error) if isinstance(error, Abort) else type(error).__name__)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
