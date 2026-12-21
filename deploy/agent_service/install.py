"""Operator entry point for staging and activating a pinned Agent Service release."""

import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import http.client
import json
import os
from pathlib import Path
import plistlib
import pwd
import re
import socket
import stat
import subprocess
import sys
import tempfile
from tempfile import TemporaryDirectory
import time

FILES = (
    "app/__init__.py", "app/agent_service_client.py", "app/github_budget.py",
    *("deploy/agent_service/" + name for name in (
        "__init__.py", "budget.py", "client.py", "codex.py", "codex_quota.py", "enrollment.py", "execution.py", "executor.py", "hosts.py", "notifications.py", "notify_channels.py", "sessions.py",
        "application_lifecycle.py", "github.py", "hostops_lifecycle.py", "grok.py", "macci.py", "polling.py", "project.py", "release.py", "server.py", "store.py",
        "service/base-agent.service", "service/com.layho.base-agent.plist",
    )),
)
ROOT = Path("/usr/local/libexec/base-agent")
# Canonical service socket; the maintenance service verifies health through it.
SOCK = Path("/private/var/db/base-agent/socket/service.sock")
CONTROLLER_PYTHON = Path("/Library/Developer/CommandLineTools/usr/bin/python3")
MACOS_DEFINITION = "deploy/agent_service/service/com.layho.base-agent.plist"
CODEX_LAUNCHER = Path("/private/var/db/base-agent-executor/launcher.py")
CODEX_JOB = "system/com.layho.base-agent.executor.codex"
EXECUTION_GUARD_ARGS = ("--execution-guards", "/private/var/db/base-agent-guards")
# MacCI runs as the approved operator, uid 501. Connect needs search on the
# service directories and write on the socket inode. It is not a controller admin.
MACCI_READER = "layho"
SERVICE_DIRECTORIES = (
    Path("/private/var/db/base-agent"),
    Path("/private/var/db/base-agent/socket"),
)
GROK_MODULE = "deploy/agent_service/grok.py"
BUDGET_MODULE = "deploy/agent_service/budget.py"
QUOTA_MODULE = "deploy/agent_service/codex_quota.py"
PRE_BUDGET_FILES = tuple(name for name in FILES if name not in {BUDGET_MODULE, "app/github_budget.py"})
LEGACY_FILES = tuple(name for name in PRE_BUDGET_FILES if name != GROK_MODULE)
# A validated generation created before the quota module was added carries the
# same inventory minus that one file; its directory name is its original digest.
PRE_QUOTA_FILES = tuple(name for name in FILES if name != QUOTA_MODULE)


def artifact(source, inventory=FILES):
    files = {}
    for name in inventory:
        fd = os.open(source / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > 1024 * 1024:
                raise ValueError("invalid release file: " + name)
            data = stream.read(1024 * 1024 + 1)
        if len(data) > 1024 * 1024:
            raise ValueError("release file exceeded limit: " + name)
        if name.endswith(".py"):
            compile(data, name, "exec")
        files[name] = data
    manifest = {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}
    digest = hashlib.sha256(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return digest, files


def safe_directory(path):
    path.mkdir(mode=0o755, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise ValueError("unsafe installation directory: " + str(path))


@contextmanager
def installation(root):
    safe_directory(root)
    fd = os.open(root / "install.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "rb") as lock:
        info = os.fstat(lock.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError("unsafe installation lock")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def stage(root, digest, files):
    path = root / digest
    if not path.exists():
        with TemporaryDirectory(dir=root, prefix=".stage-") as scratch:
            candidate = Path(scratch) / digest
            candidate.mkdir(mode=0o755)
            for name, data in files.items():
                item = candidate / name
                item.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
                item.write_bytes(data)
                item.chmod(0o644)
            candidate.rename(path)
    safe_directory(path)
    if artifact(path)[0] != digest:
        raise ValueError("staged artifact does not match pinned digest")
    return path


def select(root, version, name="current"):
    current = root / name
    with TemporaryDirectory(dir=root, prefix=".activate-") as scratch:
        link = Path(scratch) / "current"
        link.symlink_to(version, target_is_directory=True)
        os.replace(link, current)


def verified_generation(root, version):
    if not re.fullmatch(r"[0-9a-f]{64}", str(version)):
        raise ValueError("existing runtime selection cannot be verified")
    directory = root / version
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise ValueError("unsafe installed generation")
    # A historical generation is still required to match its originally
    # approved SHA-256, with every present file in the approved inventory.
    inventory = tuple(name for name in FILES if os.path.lexists(directory / name))
    if not inventory:
        raise ValueError("existing runtime selection cannot be verified")
    observed, files = artifact(directory, inventory)
    if observed != str(version):
        raise ValueError("existing runtime selection cannot be verified")
    return files


def activate(root, version, restart, verify):
    current = root / "current"
    def read_link(link):
        if link.is_symlink():
            target = link.readlink()
            verified_generation(root, target)
            return target
        if link.exists():
            raise ValueError("refusing to replace an unmanaged runtime path")
        return None

    selected = read_link(current)
    previous = read_link(root / "known-good")
    if previous is None and selected and verify(str(selected)):
        previous = selected
        select(root, previous, "known-good")
    if str(selected or "") == version and verify(version):
        select(root, version, "known-good")
        return
    select(root, version)
    try:
        restart()
        if not verify(version):
            raise RuntimeError("new runtime health or version verification failed")
        select(root, version, "known-good")
    except Exception:
        if previous is None:
            current.unlink()
        else:
            select(root, previous)
            restart()
            if not verify(str(previous)):
                raise RuntimeError("previous runtime restoration not confirmed") from None
        raise


def run(*args):
    subprocess.run(args, check=True, timeout=60)


def reload_launchd_service(domain, unit):
    """Load the plist now on disk. bootout returns before removal finishes.

    A bootstrap in that window fails with EALREADY, errno 37: Operation
    already in progress. Wait until launchd drops the job, and retry only
    that overlap. Any other launchctl error is returned with its text.
    """
    if not isinstance(domain, str) or not domain.startswith("system/") or "/" in domain[7:]:
        raise ValueError("unsupported launchd domain")

    def launchctl(*args):
        completed = subprocess.run(
            ["/bin/launchctl", *args], check=False, capture_output=True, text=True, timeout=30,
        )
        detail = (completed.stderr or completed.stdout or "").strip()
        return completed.returncode, detail or f"exit {completed.returncode}"

    code, _detail = launchctl("print", domain)
    if code == 0:
        code, detail = launchctl("bootout", domain)
        if code:
            raise RuntimeError(f"controller bootout failed: {detail}")
        deadline = time.time() + 15
        while time.time() < deadline:
            code, _detail = launchctl("print", domain)
            if code != 0:
                break
            time.sleep(0.2)
        else:
            raise RuntimeError("controller remained loaded after bootout")
        # print can fail before launchd finishes "removing service".
        time.sleep(0.5)
    last = "exit 1"
    for _attempt in range(8):
        code, last = launchctl("bootstrap", "system", str(unit))
        if code == 0:
            return
        overlapped = code == 37 or "Operation already in progress" in last or "failed (37:" in last
        if not overlapped:
            break
        time.sleep(0.2)
    raise RuntimeError(f"controller bootstrap failed: {last}")


class LocalConnection(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=2)
        self.socket_path = str(path)

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.socket_path)


def verify_health(path, version):
    deadline = time.monotonic() + 18
    while time.monotonic() < deadline:
        connection = LocalConnection(path)
        try:
            connection.request("GET", "/v1/health")
            response = connection.getresponse()
            if response.status == 200 and json.loads(response.read(1024)).get("release") == version:
                return True
        except (OSError, ValueError, http.client.HTTPException):
            pass
        finally:
            connection.close()
        time.sleep(0.25)
    return False


def service_definition(root, release, relative, host):
    if not re.fullmatch(r"[0-9a-f]{64}", str(release)):
        raise ValueError("existing runtime selection cannot be verified")
    path = root / str(release) / relative
    if path.is_symlink() or not path.is_file():
        raise ValueError("existing runtime selection cannot be verified")
    data = path.read_bytes()
    if b"__HOST_ID__" in data:
        data = data.replace(b"__HOST_ID__", host.encode())
    return data


def classify_service_definition(current, approved, previous):
    """Allow the previous approved unit to move forward. Any other edit stays blocked."""
    if current == approved:
        return "current"
    if previous is not None and current == previous and previous != approved:
        return "migrate"
    raise ValueError("existing service definition differs from the approved release")


def sync_service_definition(root, unit, relative, host):
    """Write the selected release's definition. Rollback selects the previous release first."""
    selected = (root / "current").readlink()
    payload = service_definition(root, selected, relative, host)
    if unit.is_symlink() or not unit.is_file() or unit.read_bytes() != payload:
        write_service_definition(unit, payload)
    return payload


def write_service_definition(path, payload, *, mode=0o644):
    if path.is_symlink():
        raise ValueError("refusing to replace a symlinked service definition")
    fd, temporary = tempfile.mkstemp(prefix=".service-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except Exception:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def public_preview_definition(payload, extra_writers=("_basepreview", MACCI_READER)):
    """Render the approved Mac mini profile with its existing task fences.

    The template names the executor. Preview also names the project watcher and
    the MacCI operator. Each name is a socket writer, not a controller admin.
    """
    definition = plistlib.loads(payload)
    args = definition["ProgramArguments"]
    legacy = ["/opt/homebrew/bin/python3", "-s", "-m", "deploy.agent_service.server"]
    if (args[:4] != legacy or args[-2:] != ["--socket-writer", "_basecodex"]
            or definition["UserName"] != "_baseagent" or definition["WorkingDirectory"] != str(ROOT / "current")):
        raise ValueError("public Preview requires the approved macOS service template")
    if (isinstance(extra_writers, str)
            or any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,31}", writer) for writer in extra_writers)):
        raise ValueError("public Preview socket writer is unsafe")
    bootstrap = (
        "import pathlib,runpy,sys;"
        "sys.path.insert(0,str(pathlib.Path.cwd().resolve()));"
        "runpy.run_module('deploy.agent_service.server',run_name='__main__')"
    )
    granted = [item for writer in extra_writers for item in ("--socket-writer", writer)]
    definition["ProgramArguments"] = [
        str(CONTROLLER_PYTHON), "-I", "-B", "-c", bootstrap,
        *args[4:], *EXECUTION_GUARD_ARGS, *granted,
    ]
    return plistlib.dumps(definition, sort_keys=False)


def acl_entries(path):
    completed = subprocess.run(
        ["/bin/ls", "-lde", str(path)], check=False, capture_output=True, text=True, timeout=10,
    )
    if completed.returncode:
        raise ValueError("directory search grant failed")
    entries = []
    for line in completed.stdout.splitlines():
        text = line.strip()
        if text[:1].isdigit() and ": " in text:
            entries.append(text.split(": ", 1)[1])
    return entries


def grant_named_search(directory, user):
    """Grant one account directory search. The mode and every other ACE stay put.

    The ACE is exactly ``user:<account> allow search``: no list, no write, and
    no inherit onto the lock file or a replacement socket.
    """
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,31}", user):
        raise ValueError("unsafe directory search account")
    info = directory.lstat()
    if (stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode)
            or directory.resolve(strict=True) != directory or info.st_mode & 0o022):
        raise ValueError("unsafe service directory")
    ace = f"user:{user} allow search"
    entries = acl_entries(directory)
    if any(item.startswith(f"user:{user} ") and item != ace for item in entries):
        raise ValueError("directory search grant refuses a wider named ACE")
    if ace in entries:
        return
    before = stat.S_IMODE(info.st_mode)
    subprocess.run(["/bin/chmod", "+a", ace, str(directory)], check=True, timeout=10)
    current = directory.lstat()
    confirmed = acl_entries(directory)
    others = [item for item in entries if item != ace]
    if (stat.S_IMODE(current.st_mode) != before or current.st_uid != info.st_uid
            or [item for item in confirmed if item != ace] != others
            or confirmed.count(ace) != entries.count(ace) + 1):
        raise ValueError("directory search grant changed more than the named search ACE")


def check_public_preview_python():
    accounts = [pwd.getpwnam(name) for name in ("_baseagent", "_basecodex", "_basepreview", MACCI_READER)]
    if any(account.pw_uid <= 0 for account in accounts) or len({account.pw_uid for account in accounts}) != 4:
        raise ValueError("public Preview identities must be distinct non-root accounts")
    resolved = CONTROLLER_PYTHON.resolve(strict=True)
    for entry in {*CONTROLLER_PYTHON.parents, *resolved.parents, CONTROLLER_PYTHON, resolved}:
        info = entry.lstat()
        if info.st_uid != 0 or not stat.S_ISLNK(info.st_mode) and info.st_mode & 0o022:
            raise ValueError(f"unsafe macOS system Python path: {entry}")
        listing = subprocess.check_output(["/bin/ls", "-lde", str(entry)], text=True,
                                          env={"LC_ALL": "C", "PATH": "/usr/bin:/bin"}, timeout=5)
        if len(listing.splitlines()) != 1:
            raise ValueError(f"unexpected ACL on macOS system Python path: {entry}")
    subprocess.run(["/usr/bin/codesign", "--verify", "--strict", "-R=anchor apple", str(resolved)],
                   env={"PATH": "/usr/bin:/bin"}, check=True, timeout=10)


def preview_previous_definition(actual, template):
    """Accept the original installed unit or its single authorized guard edit."""
    existing = plistlib.loads(actual)
    approved = plistlib.loads(template)
    if existing == approved:
        return actual
    approved["ProgramArguments"].extend(EXECUTION_GUARD_ARGS)
    if existing == approved:
        return actual
    if existing == plistlib.loads(public_preview_definition(template)):
        return actual
    # The first switched profile named the project watcher and not the MacCI reader.
    if existing == plistlib.loads(public_preview_definition(template, ("_basepreview",))):
        return actual
    raise ValueError("existing public Preview definition differs from its approved release")


def retarget_codex_launcher(source, previous, target):
    for digest in (previous, target):
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("invalid executor release pin")
    pin = re.compile(rb'(?m)^release = runtime / "([0-9a-f]{64})"$')
    if pin.findall(source) != [previous.encode()]:
        raise ValueError("installed Codex launcher does not pin the selected release")
    updated = pin.sub(f'release = runtime / "{target}"'.encode(), source)
    compile(updated, str(CODEX_LAUNCHER), "exec")
    return updated


def stopped_codex_launcher():
    result = subprocess.run(["/bin/launchctl", "print", CODEX_JOB], text=True,
                            capture_output=True, timeout=5)
    if result.returncode == 0 or "could not find service" not in result.stderr.lower():
        raise ValueError("drain and unload the existing Codex executor before changing its release pin")
    directory = CODEX_LAUNCHER.parent
    meta = directory.lstat()
    if not stat.S_ISDIR(meta.st_mode) or meta.st_uid != 0 or stat.S_IMODE(meta.st_mode) != 0o700:
        raise ValueError("unsafe installed executor directory")
    fd = os.open(CODEX_LAUNCHER, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) != 0o500 or info.st_size > 32768):
            raise ValueError("unsafe installed executor launcher")
        return stream.read(32769)


def install(source, expected, host, *, public_preview=False, rollback_from=None):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}", host):
        raise ValueError("invalid host identity")
    if rollback_from is not None:
        if not public_preview or source != ROOT / expected:
            raise ValueError("rollback requires the exact installed public Preview generation")
        if not re.fullmatch(r"[0-9a-f]{64}", rollback_from):
            raise ValueError("rollback requires the exact currently selected digest")
        digest, files = expected, verified_generation(ROOT, expected)
    else:
        digest, files = artifact(source)
        if digest != expected:
            raise ValueError("release digest mismatch")
    if public_preview and sys.platform != "darwin":
        raise ValueError("public Preview profile is only supported on macOS")
    if sys.platform == "darwin":
        unit = Path("/Library/LaunchDaemons/com.layho.base-agent.plist")
        socket = SOCK
        definition = files[MACOS_DEFINITION].replace(
            b"__HOST_ID__", host.encode(),
        )
        relative = MACOS_DEFINITION
        domain = "system/com.layho.base-agent"
    elif sys.platform.startswith("linux"):
        unit = Path("/etc/systemd/system/base-agent.service")
        socket = Path("/run/base-agent/service.sock")
        config = Path("/etc/base-agent/host.conf")
        if config.read_text() != f"BASE_AGENT_HOST_ID={host}\n":
            raise ValueError("HostOps configuration does not match the supplied host")
        definition = files["deploy/agent_service/service/base-agent.service"]
        relative = "deploy/agent_service/service/base-agent.service"
    else:
        raise ValueError("unsupported host")
    if public_preview:
        check_public_preview_python()
        if not (ROOT / "current").is_symlink() or not (ROOT / "known-good").is_symlink():
            raise ValueError("public Preview transition requires an existing validated generation")
        definition = public_preview_definition(definition)
    safe_directory(ROOT.parent)
    with installation(ROOT):
        if rollback_from is not None:
            current = ROOT / "current"
            if not current.is_symlink() or str(current.readlink()) != rollback_from:
                raise ValueError("current release changed; refusing to roll back a different release")
            if verified_generation(ROOT, expected) != files:
                raise ValueError("rollback generation changed during maintenance")
        else:
            stage(ROOT, digest, files)
        created = not unit.exists() and not unit.is_symlink()
        rollback_definition = None
        if public_preview and created:
            raise ValueError("public Preview transition requires an installed service definition")
        if not created:
            meta = unit.lstat()
            if not stat.S_ISREG(meta.st_mode) or meta.st_uid != 0 or meta.st_mode & 0o022:
                raise ValueError("existing service definition differs from the approved release")
            if not (ROOT / "current").is_symlink():
                raise ValueError("existing service has no managed runtime selection")
            previous_definition = None
            known = ROOT / "known-good"
            if known.is_symlink():
                try:
                    previous_definition = service_definition(ROOT, known.readlink(), relative, host)
                except ValueError:
                    previous_definition = None
            installed = unit.read_bytes()
            if public_preview:
                selected = (ROOT / "current").readlink()
                if known.readlink() != selected or not verify_health(socket, str(selected)):
                    raise ValueError("public Preview transition requires a healthy selected generation")
                if previous_definition is None:
                    raise ValueError("public Preview rollback definition unavailable")
                rollback_definition = preview_previous_definition(installed, previous_definition)
                if str(selected) == digest and installed != definition:
                    raise ValueError("public Preview transition requires a distinct approved generation")
                former_launcher = stopped_codex_launcher()
                proposed_launcher = retarget_codex_launcher(former_launcher, str(selected), digest)
            else:
                classify_service_definition(installed, definition, previous_definition)
        if created:
            with unit.open("xb") as stream:
                stream.write(definition)
            unit.chmod(0o644)

        def restart():
            if public_preview:
                forward = str((ROOT / "current").readlink()) == digest
                payload = definition if forward else rollback_definition
                launcher = proposed_launcher if forward else former_launcher
                on_disk = stopped_codex_launcher()
                if on_disk not in (former_launcher, proposed_launcher):
                    raise ValueError("executor launcher changed during maintenance")
                if on_disk != launcher:
                    write_service_definition(CODEX_LAUNCHER, launcher, mode=0o500)
                if unit.read_bytes() != payload:
                    write_service_definition(unit, payload)
                if forward:
                    # Root owns the service parent. The service account cannot
                    # rebuild that search ACE after a later socket bind.
                    for directory in SERVICE_DIRECTORIES:
                        for account in ("_basecodex", "_basepreview", MACCI_READER):
                            grant_named_search(directory, account)
            else:
                sync_service_definition(ROOT, unit, relative, host)
            if sys.platform == "darwin":
                reload_launchd_service(domain, unit)
            else:
                run("/usr/bin/systemctl", "daemon-reload")
                run("/usr/bin/systemctl", "enable", "base-agent.service")
                run("/usr/bin/systemctl", "restart", "base-agent.service")

        try:
            activate(ROOT, digest, restart, lambda version: verify_health(socket, version))
        except Exception:
            if created and not (ROOT / "current").is_symlink():
                if sys.platform == "darwin":
                    subprocess.run(["/bin/launchctl", "bootout", domain], timeout=10)
                else:
                    subprocess.run(["/usr/bin/systemctl", "disable", "--now", "base-agent.service"], timeout=30)
                unit.unlink()
                if sys.platform != "darwin":
                    run("/usr/bin/systemctl", "daemon-reload")
            raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--digest")
    parser.add_argument("--host")
    parser.add_argument("--public-preview", action="store_true")
    parser.add_argument("--rollback-from-sha256")
    args = parser.parse_args()
    if args.digest is None and args.host is None and args.rollback_from_sha256 is None:
        print(artifact(args.source)[0])
        return
    if os.geteuid() or args.digest is None or args.host is None:
        parser.error("activation requires an authorized root operator and an exact digest/host")
    os.umask(0o022)
    try:
        install(args.source, args.digest, args.host, public_preview=args.public_preview,
                rollback_from=args.rollback_from_sha256)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        parser.exit(1, f"Agent Service installation failed: {error}\n")
    print(f"Verified Agent Service release {args.digest}")


if __name__ == "__main__":
    main()
