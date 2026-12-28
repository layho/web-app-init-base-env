"""Switch the live Agent Service to the reviewed Preview generation.

The web updater publishes the checkout. This root job publishes the matching
Agent Service, project bridges and executors. It runs only when the checkout
is a clean coordinator commit and the artifact digest, installer digest and
executor checker all agree. A failed health check is restored by the reviewed
installer. The previous generation directory is left in place for rollback.
"""

import base64
from contextlib import ExitStack, contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import time

RUNTIME = Path("/usr/local/libexec/base-agent")
INSTALL_ROOT = Path("/usr/local/libexec/base-agent-upgrade")
MAINTENANCE_STATE = Path("/private/var/db/base-maintenance")
LIFECYCLE_LOCK = Path("/private/var/db/base-maintenance-ipc/policy.lock")
AGENT_UNIT = Path("/Library/LaunchDaemons/com.layho.base-agent.plist")
SBIN = Path("/usr/local/sbin/base-agent-install")
TARGET = Path("/etc/basepreview/macci-target.json")
SOCK = Path("/private/var/db/base-agent/socket/service.sock")
HOST = "macmini-office"
CHECK_SHA256 = "ff7eeca7f85a6492081de6f8d0d9486904f3603ad23660895d774a7cdccdba1c"
LAUNCHERS = (
    Path("/private/var/db/base-agent-executor/launcher.py"),
    Path("/private/var/db/base-agent-executor/launcher.deepseek.py"),
    Path("/private/var/db/base-agent-executor/launcher.grok.py"),
)
EXECUTOR_LABELS = (
    "com.layho.base-agent.executor.codex",
    "com.layho.base-agent.executor.deepseek",
    "com.layho.base-agent.executor.grok",
)
BRIDGE_LABELS = (
    "com.layho.base-agent.project",
    "com.layho.base-agent.project.hunter",
    "com.layho.base-agent.preview-poll",
    "com.layho.base-agent.preview-poll.hunter",
)
_PIN = re.compile(rb'(?m)^release = runtime / "([0-9a-f]{64})"$')
_CHECK = re.compile(rb"/usr/local/libexec/base-agent/([0-9a-f]{64})/check\.py")
_DIGEST = re.compile(r'^DIGEST = "([0-9a-f]{64})"$', re.M)
_INSTALLER = re.compile(r'^INSTALLER_DIGEST = "([0-9a-f]{64})"$', re.M)
_SHA = re.compile(r"[0-9a-f]{64}\Z")
_COMMIT = re.compile(r"[0-9a-f]{40}\Z")


class UpgradeRefused(RuntimeError):
    """The checkout is not eligible. The live release stays where it is."""


def read_pins(text):
    """Return the release digest and installer digest declared by one file."""
    digests = _DIGEST.findall(text)
    installers = _INSTALLER.findall(text)
    if len(digests) != 1 or len(installers) != 1:
        raise UpgradeRefused("release pin is not unique")
    return digests[0], installers[0]


def decide(*, current, artifact, pinned_digest, pinned_installer, installer_hash,
           clean, committer, busy):
    """Choose current, busy, or upgrade. A mismatched review pin is a refusal."""
    if current is not None and not _SHA.fullmatch(str(current)):
        raise UpgradeRefused("live release selection is not a generation")
    if not clean:
        raise UpgradeRefused("preview checkout is not a clean commit")
    if committer != "MacCI":
        raise UpgradeRefused("preview commit was not produced by the coordinator")
    if (artifact != pinned_digest or installer_hash != pinned_installer
            or not _SHA.fullmatch(artifact)):
        raise UpgradeRefused("reviewed digest does not match the checkout")
    if current == pinned_digest:
        return "current"
    if busy:
        return "busy"
    return "upgrade"


def retarget_launcher(source, previous, target):
    """Point one launcher at the new generation. Any other shape is refused.

    The service installer may already have replaced the release pin. The
    check-command path still has to name the new generation before restart.
    """
    if not _SHA.fullmatch(previous) or not _SHA.fullmatch(target) or previous == target:
        raise UpgradeRefused("invalid launcher generation")
    pins = _PIN.findall(source)
    if pins not in ([previous.encode()], [target.encode()]):
        raise UpgradeRefused("launcher does not pin the selected release")
    old_check = f"/usr/local/libexec/base-agent/{previous}/check.py".encode()
    new_check = f"/usr/local/libexec/base-agent/{target}/check.py".encode()
    if source.count(old_check) + source.count(new_check) != 1:
        raise UpgradeRefused("launcher check path is not the selected release")
    updated = source
    if pins == [previous.encode()]:
        updated = _PIN.sub(f'release = runtime / "{target}"'.encode(), updated, count=1)
    updated = updated.replace(old_check, new_check)
    compile(updated, "launcher", "exec")
    if _PIN.findall(updated) != [target.encode()] or updated.count(new_check) != 1:
        raise UpgradeRefused("launcher retarget did not converge")
    return updated


def commit_is_preview(head, branch):
    """Accept only the preview branch tip. A release digest is not a commit."""
    if head != branch or _COMMIT.fullmatch(head) is None:
        raise UpgradeRefused("checkout is not the preview branch tip")
    return True


def launcher_action(source, target):
    """Return the digest to retarget, or None when the launcher already matches.

    The service installer rewrites the Codex release pin and leaves the
    check-command path on the previous generation. Both shapes are accepted.
    """
    if not _SHA.fullmatch(target):
        raise UpgradeRefused("invalid launcher generation")
    pins = _PIN.findall(source)
    checks = _CHECK.findall(source)
    if len(pins) != 1 or len(checks) != 1:
        raise UpgradeRefused("launcher does not pin the selected release")
    pinned, checked = pins[0].decode(), checks[0].decode()
    if pinned == target and checked == target:
        return None
    if pinned == checked or (pinned == target and checked != target):
        previous = checked if pinned == target else pinned
        if previous == target or not _SHA.fullmatch(previous):
            raise UpgradeRefused("launcher does not pin the selected release")
        return previous
    raise UpgradeRefused("launcher does not pin the selected release")


def _log(text):
    line = "release-upgrade: " + text
    print(line, flush=True)
    try:
        INSTALL_ROOT.mkdir(mode=0o755, exist_ok=True)
        with (INSTALL_ROOT / "upgrade.log").open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        pass


def _run(args, timeout=180, check=True, *, pass_fds=()):
    completed = subprocess.run(args, check=False, text=True, capture_output=True, timeout=timeout,
                               pass_fds=pass_fds)
    if check and completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip().splitlines()
        raise UpgradeRefused((detail[-1] if detail else "command failed")[:200])
    return completed


def _service_loaded(label):
    return _run(["/bin/launchctl", "print", "system/" + label], check=False, timeout=15).returncode == 0


def _bootout(label):
    _run(["/bin/launchctl", "bootout", "system/" + label], check=False, timeout=30)
    deadline = time.time() + 20
    while time.time() < deadline:
        if not _service_loaded(label):
            return
        time.sleep(0.3)
    raise UpgradeRefused("service stayed loaded after bootout")


def _bootstrap(label):
    unit = "/Library/LaunchDaemons/" + label + ".plist"
    last = "exit 1"
    for _attempt in range(8):
        completed = _run(["/bin/launchctl", "bootstrap", "system", unit], check=False, timeout=30)
        if completed.returncode == 0 or _service_loaded(label):
            return
        last = (completed.stderr or completed.stdout or "").strip()
        time.sleep(0.4)
    raise UpgradeRefused("bootstrap failed: " + last[-160:])


def _sha256(path):
    digest = hashlib.sha256()
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise UpgradeRefused("release file is not regular")
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _artifact(source, files):
    manifest = {}
    for name in files:
        fd = os.open(Path(source) / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            data = stream.read(1024 * 1024 + 1)
        if len(data) > 1024 * 1024:
            raise UpgradeRefused("release file exceeded limit")
        if str(name).endswith(".py"):
            compile(data, str(name), "exec")
        manifest[name] = hashlib.sha256(data).hexdigest()
    encoded = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _checkout():
    fd = os.open(TARGET, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "r", encoding="utf-8") as handle:
        info = os.fstat(handle.fileno())
        if info.st_uid != 0 or info.st_mode & 0o022 or info.st_size > 4096:
            raise UpgradeRefused("preview target is not a root-owned file")
        data = json.loads(handle.read())
    checkout = Path(data.get("checkout") or "")
    if checkout != Path("/Users/_basepreview/web-app-init-base-env-preview"):
        raise UpgradeRefused("preview checkout is not the approved path")
    if checkout.is_symlink() or not checkout.is_dir():
        raise UpgradeRefused("preview checkout is not a directory")
    return checkout


def _identity(checkout):
    base = ["git", "-C", str(checkout), "-c", "safe.directory=" + str(checkout)]
    head = _run([*base, "rev-parse", "HEAD"], timeout=20).stdout.strip()
    branch = _run([*base, "rev-parse", "refs/heads/preview"], timeout=20).stdout.strip()
    committer = _run([*base, "log", "-1", "--format=%cn"], timeout=20).stdout.strip()
    # .verify holds Quality Guard evidence written by the project bridge.
    # Those untracked files must not block a coordinator commit. A change to
    # a tracked file still refuses the switch.
    dirty = _run([*base, "status", "--porcelain", "--untracked-files=no"], timeout=30).stdout.strip()
    commit_is_preview(head, branch)
    if dirty:
        raise UpgradeRefused("preview checkout has a tracked change: " + dirty.splitlines()[0][:160])
    return True, committer


def _busy():
    """An executor child that is not the executor itself blocks the switch.

    A stopped executor is idle. The upgrade starts it on the selected release.
    """
    parents = set()
    for label in EXECUTOR_LABELS:
        info = _run(["/bin/launchctl", "print", "system/" + label], check=False, timeout=15)
        if info.returncode != 0:
            continue
        for line in info.stdout.splitlines():
            text = line.strip()
            if text.startswith("pid = ") and text.rsplit(" ", 1)[-1].isdigit():
                parents.add(int(text.rsplit(" ", 1)[-1]))
    if not parents:
        return False
    listing = _run(["/bin/ps", "-ax", "-o", "pid=,ppid=,command="], timeout=15).stdout
    for line in listing.splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3 and parts[1].isdigit() and int(parts[1]) in parents:
            if "deploy.agent_service.executor" not in parts[2]:
                return True
    return False


def _health(version):
    import http.client
    import socket

    class Local(http.client.HTTPConnection):
        def __init__(self):
            super().__init__("localhost", timeout=2)

        def connect(self):
            import pwd
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.sock.settimeout(self.timeout)
            self.sock.connect(str(SOCK))
            peer = self.sock.getsockopt(0, 1, 76)  # Darwin LOCAL_PEERCRED
            if len(peer) < 8 or struct.unpack_from("=I", peer, 4)[0] != pwd.getpwnam("_baseagent").pw_uid:
                raise OSError("untrusted Agent health peer")

    deadline = time.time() + 25
    while time.time() < deadline:
        connection = Local()
        try:
            connection.request("GET", "/v1/health")
            response = connection.getresponse()
            if response.status == 200 and json.loads(response.read(1024)).get("release") == version:
                return True
        except (OSError, ValueError, http.client.HTTPException):
            pass
        finally:
            connection.close()
        time.sleep(0.4)
    return False


def _copy_one(checkout, stage, name):
    target = stage / name
    target.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    fd = os.open(checkout / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        data = stream.read(1024 * 1024 + 1)
    if len(data) > 1024 * 1024:
        raise UpgradeRefused("release file exceeded limit")
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
    return data


def _reviewed_files(stage, pinned_installer):
    """Load FILES from the installer only after its bytes match the pin."""
    path = stage / "deploy/agent_service/install.py"
    if _sha256(path) != pinned_installer:
        raise UpgradeRefused("installer digest does not match the reviewed pin")
    namespace = {"__name__": "reviewed_install"}
    exec(compile(path.read_bytes(), "install.py", "exec"), namespace)
    files = namespace.get("FILES")
    if not isinstance(files, tuple) or not files or not all(isinstance(item, str) for item in files):
        raise UpgradeRefused("reviewed installer has no file inventory")
    return files


def _verify_generation(directory, digest, inventory):
    """Confirm a live generation still hashes to its directory name."""
    candidates = [tuple(inventory)]
    # Verify the immediately preceding release against its original inventory.
    # The incoming artifact still requires the complete pinned manifest.
    lifecycle = {"deploy/agent_service/application_lifecycle.py",
                 "deploy/agent_service/hostops_lifecycle.py"}
    absent = {name for name in lifecycle & set(inventory) if not os.path.lexists(directory / name)}
    if absent:
        candidates.append(tuple(name for name in inventory if name not in absent))
    budget = "deploy/agent_service/budget.py"
    quota = "deploy/agent_service/codex_quota.py"
    grok = "deploy/agent_service/grok.py"
    if budget in inventory and not os.path.lexists(directory / budget):
        reduced = tuple(name for name in inventory
                        if name not in {budget, "app/github_budget.py"})
        if not os.path.lexists(directory / grok):
            reduced = tuple(name for name in reduced if name != grok)
        candidates.append(reduced)
    elif quota in inventory and not os.path.lexists(directory / quota):
        candidates.append(tuple(name for name in inventory if name != quota))
    for candidate in candidates:
        try:
            if candidate and _artifact(directory, candidate) == digest:
                return candidate
        except (OSError, UpgradeRefused):
            continue
    raise UpgradeRefused("current generation cannot be verified")


def _sync_parent(path):
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _atomic_bytes(path, data, mode):
    fd, name = tempfile.mkstemp(prefix=".agent-upgrade-", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        _sync_parent(path)
    finally:
        temporary.unlink(missing_ok=True)


def _atomic_json(path, value):
    _atomic_bytes(path, (json.dumps(value, sort_keys=True) + "\n").encode("ascii"), 0o600)


def _protected_bytes(path, limit, mode):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1
                or info.st_mode & mode or not 0 < info.st_size <= limit):
            raise UpgradeRefused("untrusted upgrade state: " + path.name)
        data = stream.read(limit + 1)
    if not 0 < len(data) <= limit:
        raise UpgradeRefused("upgrade state exceeded limit")
    return data


@contextmanager
def _maintenance_fence():
    # The host-owner entry installer and lifecycle dispatch use these same
    # locks. The application registry, revisions and grants are untouched.
    with ExitStack() as stack:
        try:
            info = MAINTENANCE_STATE.lstat()
        except FileNotFoundError:
            yield None
            return
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
            raise UpgradeRefused("maintenance state is untrusted")
        paths = [(MAINTENANCE_STATE / ".entry-release.lock", os.O_RDWR | os.O_CREAT)]
        if os.path.lexists(MAINTENANCE_STATE / "application-lifecycle.json"):
            info = LIFECYCLE_LOCK.parent.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
                raise UpgradeRefused("lifecycle lock directory is untrusted")
            paths.append((LIFECYCLE_LOCK, os.O_RDONLY))
        locks = []
        for path, flags in paths:
            fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
            handle = stack.enter_context(os.fdopen(fd, "rb"))
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1 or info.st_mode & 0o077:
                raise UpgradeRefused("maintenance upgrade lock is untrusted")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locks.append(fd)
        yield tuple(locks)


def _runtime_policy():
    path = MAINTENANCE_STATE / "policy.json"
    document = json.loads(_protected_bytes(path, 16384, 0o077))
    digests = document.get("trusted_digests")
    if not isinstance(digests, dict) or not isinstance(digests.get("agent-runtime"), str) or not _SHA.fullmatch(
            digests["agent-runtime"]):
        raise UpgradeRefused("maintenance Agent pin is missing or invalid")
    return document


def _select_generation(name, digest):
    current = RUNTIME / name
    if os.path.lexists(current) and not current.is_symlink():
        raise UpgradeRefused("unmanaged Agent generation link")
    if digest is None:
        current.unlink(missing_ok=True)
    else:
        with tempfile.TemporaryDirectory(prefix=".runtime-select-", dir=RUNTIME) as directory:
            candidate = Path(directory) / name
            candidate.symlink_to(digest, target_is_directory=True)
            os.replace(candidate, current)
    _sync_parent(current)


def _stable_generation(digest):
    return all((RUNTIME / name).is_symlink() and str((RUNTIME / name).readlink()) == digest
               for name in ("current", "known-good")) and _health(digest)


def _restore_runtime(record):
    previous, target = record["previous"], record["target"]
    if not all(isinstance(value, str) and _SHA.fullmatch(value) for value in (previous, target)):
        raise UpgradeRefused("invalid Agent rollback record")
    pin = _runtime_policy()["trusted_digests"]["agent-runtime"]
    selected = {str((RUNTIME / name).readlink()) for name in ("current", "known-good")}
    if pin not in {previous, target} or not selected <= {previous, target}:
        raise UpgradeRefused("Agent selection or policy changed outside the upgrade")
    if _artifact(RUNTIME / previous, record["inventory"]) != previous:
        raise UpgradeRefused("Agent rollback generation failed digest verification")
    files = (AGENT_UNIT, *LAUNCHERS)
    if len(record["definitions"]) != len(files):
        raise UpgradeRefused("invalid Agent rollback definitions")
    old = [base64.b64decode(item, validate=True) for item in record["definitions"]]
    if selected != {previous} or any(_protected_bytes(p, 65536, 0o022) != b for p, b in zip(files, old)):
        for label in EXECUTOR_LABELS:
            if _service_loaded(label):
                _bootout(label)
        _select_generation("current", previous)
        _select_generation("known-good", previous)
        for path, data, mode in zip(files, old, (0o644, 0o500, 0o500, 0o500)):
            _atomic_bytes(path, data, mode)
        _bootout("com.layho.base-agent")
        _bootstrap("com.layho.base-agent")
    if not _stable_generation(previous):
        raise UpgradeRefused("Agent rollback is not healthy; retained upgrade journal")
    _select_generation("previous", record["previous_link"])
    originally_loaded = record["loaded_executors"]
    if not isinstance(originally_loaded, list) or any(label not in EXECUTOR_LABELS for label in originally_loaded):
        raise UpgradeRefused("invalid rollback executor list")
    for label in originally_loaded:
        if not _service_loaded(label):
            _bootstrap(label)
    if pin != previous:
        policy = _runtime_policy()
        policy["trusted_digests"]["agent-runtime"] = previous
        _atomic_json(MAINTENANCE_STATE / "policy.json", policy)


def _finish_runtime_upgrade(journal, previous, target, state):
    _atomic_json(journal.with_name("agent-runtime-upgrade-last.json"),
                 {"previous": previous, "target": target, "state": state})
    journal.unlink()
    _sync_parent(journal)


def _recover_runtime_upgrade(journal):
    record = json.loads(_protected_bytes(journal, 512 * 1024, 0o077))
    pin = _runtime_policy()["trusted_digests"]["agent-runtime"]
    applied = (pin == record["target"] and _stable_generation(pin)
               and _artifact(RUNTIME / pin, record["target_inventory"]) == pin)
    if not applied:
        if _busy():
            raise UpgradeRefused("Agent task running; retained pending upgrade")
        _restore_runtime(record)
    _finish_runtime_upgrade(journal, record["previous"], record["target"],
                            "applied" if applied else "rolled_back")


def _read_file(path, limit=65536):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise UpgradeRefused("release file is not regular")
        return handle.read(limit + 1)


def _owner_pinned_predecessor(current, target, state=MAINTENANCE_STATE):
    """Keep an independently activated HostOps release when Preview still pins its predecessor."""
    if current == target:
        return False
    try:
        directory = state.lstat()
        if not stat.S_ISDIR(directory.st_mode) or directory.st_uid != 0 or directory.st_mode & 0o077:
            raise UpgradeRefused("maintenance release state is untrusted")
        receipt_path = state / "entry-release.json"
        fd = os.open(receipt_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return False
    with os.fdopen(fd, "rb") as receipt:
        info = os.fstat(receipt.fileno())
        limit = 512 * 1024
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1
                or info.st_mode & 0o077 or info.st_size > limit):
            raise UpgradeRefused("maintenance release receipt is untrusted")
        raw = receipt.read(limit + 1)
    try:
        if len(raw) > limit:
            raise ValueError()
        entry = json.loads(raw)
        if (entry.get("state") not in {"pending", "applied"}
                or entry.get("candidate_agent_runtime") != current):
            return False
        actual_previous = entry.get("previous_agent_runtime")
        if actual_previous is not None:
            if not isinstance(actual_previous, str) or not _SHA.fullmatch(actual_previous):
                raise ValueError()
            return actual_previous == target
        previous = json.loads(base64.b64decode(entry["previous_policy"], validate=True))
        return previous["trusted_digests"].get("agent-runtime") == target
    except (AttributeError, KeyError, TypeError, ValueError):
        raise UpgradeRefused("maintenance release receipt is invalid") from None


def _ensure_check(target, fallbacks):
    """Copy the reviewed checker into the generation. A different checker is refused."""
    destination = RUNTIME / target / "check.py"
    try:
        data = _read_file(destination, 4096)
    except FileNotFoundError:
        data = None
    except OSError as error:
        raise UpgradeRefused("check.py is not the reviewed checker") from error
    if data is not None:
        if hashlib.sha256(data).hexdigest() != CHECK_SHA256 or len(data) != 1681:
            raise UpgradeRefused("check.py is not the reviewed checker")
        return
    for previous in fallbacks:
        if previous == target or not _SHA.fullmatch(str(previous)):
            continue
        try:
            data = _read_file(RUNTIME / previous / "check.py", 4096)
        except (FileNotFoundError, OSError, UpgradeRefused):
            continue
        if hashlib.sha256(data).hexdigest() != CHECK_SHA256 or len(data) != 1681:
            continue
        fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o555)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            os.fchmod(handle.fileno(), 0o555)
        return
    raise UpgradeRefused("check.py is not the reviewed checker")


def _align_installed(target):
    """Point idle executors at the selected generation and start any that are down."""
    pending = []
    fallbacks = []
    for path in LAUNCHERS:
        data = _read_file(path)
        previous = launcher_action(data, target)
        if previous is None:
            continue
        fallbacks.append(previous)
        pending.append((path, retarget_launcher(data, previous, target)))
    _ensure_check(target, fallbacks)
    for path, updated in pending:
        fd = os.open(path, os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW)
        with os.fdopen(fd, "wb") as handle:
            handle.write(updated)
            os.fchmod(handle.fileno(), 0o500)
    restarted = False
    changed = {path for path, _updated in pending}
    for label, path in zip(EXECUTOR_LABELS, LAUNCHERS):
        loaded = _service_loaded(label)
        if path not in changed and loaded:
            continue
        if loaded:
            _bootout(label)
        _bootstrap(label)
        restarted = True
    return bool(pending) or restarted


def _bridges_follow(digest):
    """Restart project bridges once after the selected release changes."""
    stamp = INSTALL_ROOT / "applied-release"
    try:
        recorded = _read_file(stamp, 80).decode("ascii").strip()
    except (FileNotFoundError, OSError, UnicodeError, UpgradeRefused):
        recorded = ""
    if recorded == digest:
        return False
    restarted = False
    for label in BRIDGE_LABELS:
        if not _service_loaded(label):
            continue
        completed = _run(["/bin/launchctl", "kickstart", "-k", "system/" + label], check=False, timeout=30)
        if completed.returncode != 0:
            raise UpgradeRefused("project bridge did not restart")
        restarted = True
    if not restarted:
        return False
    INSTALL_ROOT.mkdir(mode=0o755, exist_ok=True)
    fd = os.open(stamp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o644)
    with os.fdopen(fd, "w", encoding="ascii") as handle:
        handle.write(digest + "\n")
    return True


def apply_once():
    """One upgrade attempt. Returns current, busy, or upgraded."""
    if os.geteuid() != 0:
        raise UpgradeRefused("upgrade requires the administrator identity")
    with _maintenance_fence() as locks:
        journal = MAINTENANCE_STATE / "agent-runtime-upgrade.json" if locks is not None else None
        if journal is not None and os.path.lexists(journal):
            _recover_runtime_upgrade(journal)
        return _apply_reviewed_release(journal, locks or ())


def _apply_reviewed_release(journal, locks):
    checkout = _checkout()
    clean, committer = _identity(checkout)
    stage = Path(tempfile.mkdtemp(prefix="release-upgrade-", dir="/private/var/db"))
    os.chmod(stage, 0o700)
    try:
        _copy_one(checkout, stage, "deploy/agent_service/install.py")
        _copy_one(checkout, stage, "deploy/agent_service/macos_executor.py")
        pinned_digest, pinned_installer = read_pins(
            (stage / "deploy/agent_service/macos_executor.py").read_text(encoding="utf-8"))
        files = _reviewed_files(stage, pinned_installer)
        for name in files:
            if name not in {"deploy/agent_service/install.py", "deploy/agent_service/macos_executor.py"}:
                _copy_one(checkout, stage, name)
        artifact = _artifact(stage, files)
        installer_hash = _sha256(stage / "deploy/agent_service/install.py")
        current = os.readlink(RUNTIME / "current") if (RUNTIME / "current").is_symlink() else None
        choice = decide(
            current=current, artifact=artifact, pinned_digest=pinned_digest,
            pinned_installer=pinned_installer, installer_hash=installer_hash,
            clean=clean, committer=committer, busy=False,
        )
        if journal is not None and _runtime_policy()["trusted_digests"]["agent-runtime"] != current:
            raise UpgradeRefused("installed Agent differs from the host-approved maintenance pin")
        if choice == "upgrade" and _owner_pinned_predecessor(current, pinned_digest):
            if not _health(current):
                raise UpgradeRefused("host-owner Agent release is unhealthy; review its explicit rollback")
            _log("host owner selected " + current[:12] + "; Preview still pins its predecessor")
            return "current"
        if choice == "current":
            if _busy():
                _log("current " + pinned_digest[:12])
                return "current"
            changed = _align_installed(pinned_digest)
            followed = _bridges_follow(pinned_digest)
            _log("current " + pinned_digest[:12]
                 + ("; executors aligned" if changed else "")
                 + ("; bridges restarted" if followed else ""))
            return "current"
        if _busy():
            _log("busy; executor has a child task")
            return "busy"
        if not _health(current):
            raise UpgradeRefused("current release is not healthy")
        previous_inventory = _verify_generation(RUNTIME / current, current, files)
        if _sha256(SBIN) != pinned_installer:
            rollback = Path(str(SBIN) + ".rollback-" + _sha256(SBIN))
            if not rollback.exists():
                shutil.copy2(SBIN, rollback)
                os.chmod(rollback, 0o555)
            shutil.copy2(stage / "deploy/agent_service/install.py", SBIN)
            os.chmod(SBIN, 0o555)
        if _sha256(SBIN) != pinned_installer:
            raise UpgradeRefused("installer digest does not match the reviewed pin")
        _switch_reviewed_runtime(stage, current, pinned_digest, previous_inventory, files, journal, locks)
        _align_installed(pinned_digest)
        _bridges_follow(pinned_digest)
        _log("upgraded " + current[:12] + " -> " + pinned_digest[:12])
        return "upgraded"
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def _switch_reviewed_runtime(stage, current, target, inventory, target_inventory, journal, locks):
    previous_link = RUNTIME / "previous"
    if os.path.lexists(previous_link) and not previous_link.is_symlink():
        raise UpgradeRefused("previous generation link is not a symlink")
    if journal is not None:
        if not _stable_generation(current):
            raise UpgradeRefused("selected and known-good Agent do not agree")
        prior = str(previous_link.readlink()) if previous_link.is_symlink() else None
        if prior is not None and not _SHA.fullmatch(prior):
            raise UpgradeRefused("previous generation link is invalid")
        _atomic_json(journal, {
            "previous": current, "target": target, "previous_link": prior, "inventory": inventory,
            "target_inventory": target_inventory,
            "loaded_executors": [label for label in EXECUTOR_LABELS if _service_loaded(label)],
            "definitions": [base64.b64encode(_protected_bytes(path, 65536, 0o022)).decode("ascii")
                            for path in (AGENT_UNIT, *LAUNCHERS)],
        })
    try:
        _bootout(EXECUTOR_LABELS[0])
        _run(["/usr/bin/python3", "-I", str(SBIN), str(stage),
              "--digest", target, "--host", HOST, "--public-preview"], pass_fds=locks)
        if not _stable_generation(target):
            raise UpgradeRefused("reviewed Agent did not become the healthy selected release")
        if _artifact(RUNTIME / target, target_inventory) != target:
            raise UpgradeRefused("selected Agent does not hash to the reviewed artifact")
        _select_generation("previous", current)
        if journal is not None:
            policy = _runtime_policy()
            if policy["trusted_digests"]["agent-runtime"] != current:
                raise UpgradeRefused("maintenance Agent pin changed during upgrade")
            _atomic_json(MAINTENANCE_STATE / ("agent-runtime-files-" + target + ".json"),
                         list(target_inventory))
            policy["trusted_digests"]["agent-runtime"] = target
            _atomic_json(MAINTENANCE_STATE / "policy.json", policy)
    except Exception:
        if journal is not None:
            _recover_runtime_upgrade(journal)
        elif not _service_loaded(EXECUTOR_LABELS[0]):
            _bootstrap(EXECUTOR_LABELS[0])
        raise
    if journal is not None:
        _finish_runtime_upgrade(journal, current, target, "applied")


def main(argv):
    if argv != ["--once"]:
        raise SystemExit("usage: release_upgrade.py --once")
    try:
        apply_once()
    except UpgradeRefused as error:
        _log("refused: " + str(error)[:200])
        return 0
    except Exception as error:
        _log("refused: " + type(error).__name__ + ": " + str(error)[:200])
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
