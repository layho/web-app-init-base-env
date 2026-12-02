"""Operator entry point for staging and activating a pinned Agent Service release."""

import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import http.client
import json
import os
from pathlib import Path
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
        "__init__.py", "budget.py", "client.py", "codex.py", "enrollment.py", "execution.py", "executor.py",
        "github.py", "grok.py", "macci.py", "polling.py", "project.py", "release.py", "server.py", "store.py",
        "service/base-agent.service", "service/com.layho.base-agent.plist",
    )),
)
ROOT = Path("/usr/local/libexec/base-agent")
GROK_MODULE = "deploy/agent_service/grok.py"
BUDGET_MODULE = "deploy/agent_service/budget.py"
PRE_BUDGET_FILES = tuple(name for name in FILES if name not in {BUDGET_MODULE, "app/github_budget.py"})
LEGACY_FILES = tuple(name for name in PRE_BUDGET_FILES if name != GROK_MODULE)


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


def activate(root, version, restart, verify):
    current = root / "current"
    def read_link(link):
        if link.is_symlink():
            target = link.readlink()
            if not re.fullmatch(r"[0-9a-f]{64}", str(target)):
                raise ValueError("existing runtime selection cannot be verified")
            directory = root / target
            inventory = FILES
            if not os.path.lexists(directory / BUDGET_MODULE):
                inventory = PRE_BUDGET_FILES if os.path.lexists(directory / GROK_MODULE) else LEGACY_FILES
            observed = artifact(directory, inventory)[0]
            if observed != str(target):
                raise ValueError("existing runtime selection cannot be verified")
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


def write_service_definition(path, payload):
    if path.is_symlink():
        raise ValueError("refusing to replace a symlinked service definition")
    fd, temporary = tempfile.mkstemp(prefix=".service-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o644)
        os.replace(temporary, path)
    except Exception:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def install(source, expected, host):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}", host):
        raise ValueError("invalid host identity")
    digest, files = artifact(source)
    if digest != expected:
        raise ValueError("release digest mismatch")
    if sys.platform == "darwin":
        unit = Path("/Library/LaunchDaemons/com.layho.base-agent.plist")
        socket = Path("/private/var/db/base-agent/socket/service.sock")
        definition = files["deploy/agent_service/service/com.layho.base-agent.plist"].replace(
            b"__HOST_ID__", host.encode(),
        )
        relative = "deploy/agent_service/service/com.layho.base-agent.plist"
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
    safe_directory(ROOT.parent)
    with installation(ROOT):
        stage(ROOT, digest, files)
        created = not unit.exists() and not unit.is_symlink()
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
            classify_service_definition(unit.read_bytes(), definition, previous_definition)
        if created:
            with unit.open("xb") as stream:
                stream.write(definition)
            unit.chmod(0o644)

        def restart():
            sync_service_definition(ROOT, unit, relative, host)
            if sys.platform == "darwin":
                loaded = subprocess.run(["/bin/launchctl", "print", domain], capture_output=True, timeout=10)
                if loaded.returncode == 0:
                    run("/bin/launchctl", "bootout", domain)
                run("/bin/launchctl", "bootstrap", "system", str(unit))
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
    args = parser.parse_args()
    if args.digest is None and args.host is None:
        print(artifact(args.source)[0])
        return
    if os.geteuid() or args.digest is None or args.host is None:
        parser.error("activation requires an authorized root operator and an exact digest/host")
    os.umask(0o022)
    try:
        install(args.source, args.digest, args.host)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        parser.exit(1, f"Agent Service installation failed: {error}\n")
    print(f"Verified Agent Service release {args.digest}")


if __name__ == "__main__":
    main()
