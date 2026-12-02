"""Install one idle macOS Codex executor against the verified Agent Service release.

Run this file only from a root-owned, unwritable copy, with system Python -I.
The root process stays on the system interpreter. Homebrew Python starts only
after the process has dropped to the non-production executor account.
"""

import errno
import json
import os
import plistlib
import pwd
import re
import socket
import stat
import sqlite3
import subprocess
import sys
import time
from http import client as http_client
from pathlib import Path

BASE = Path("/private/var/db/base-agent")
ROOT = Path("/private/var/db/base-agent-executor")
SOCK = BASE / "socket/service.sock"
RUNTIME = Path("/usr/local/libexec/base-agent")
DIGEST = "0dd0f1b1ef68cfc700943500b468ccf3180cab60c4493b4ad810daef3fbe448c"
RELEASE = RUNTIME / DIGEST
LABEL = "com.layho.base-agent.executor.codex"
UNIT = Path("/Library/LaunchDaemons") / (LABEL + ".plist")
DOMAIN = "system/" + LABEL
AGENT = "codex-main"
EXECUTOR_NAME = "_basecodex"
SERVICE_NAME = "_baseagent"
SECRET_KEYS = ("state", "token", "config", "state_file", "preview_env", "preview_secret")
SECRET_PATHS = {
    "state": (BASE / "state", os.X_OK),
    "token": (BASE / "config/controller-token", os.R_OK),
    "config": (BASE / "config", os.X_OK),
    "state_file": (BASE / "state/state.sqlite3", os.R_OK),
    "preview_env": (Path("/Users/layho/web-app-init-base-env-preview/.env"), os.R_OK),
    "preview_secret": (Path("/Users/layho/web-app-init-base-env-preview/.base-preview.env"), os.R_OK),
}

LAUNCHER = r'''import os, pwd, stat, re, time, subprocess
from pathlib import Path
root = Path("/private/var/db/base-agent-executor")
runtime = Path("/usr/local/libexec/base-agent")
release = runtime / "__DIGEST__"
sock = "/private/var/db/base-agent/socket/service.sock"
reapply = __REAPPLY__
use_group = __SETGROUPS__
watch = __WATCH__

def fail(message):
    raise SystemExit(message)

def protected(path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        fail("unsafe protected directory")

def load_token():
    fd = os.open(root / "executor-token", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077 or info.st_nlink != 1:
            fail("unsafe executor credential")
        token = handle.read(80).strip()
    if not re.fullmatch(rb"[A-Za-z0-9_-]{43}", token):
        fail("invalid executor credential")
    return token

def apply_socket_ace():
    if not reapply:
        return
    listed = subprocess.run(["/bin/ls", "-le", sock], capture_output=True, text=True, timeout=10)
    if "user:_basecodex allow write" in listed.stdout:
        return
    result = subprocess.run(
        ["/bin/chmod", "+a", "user:_basecodex allow write", sock],
        capture_output=True, text=True, timeout=10,
    )
    if result.returncode:
        fail("socket access was not restored")

def drop_and_exec(token):
    user = pwd.getpwnam("_basecodex")
    service = pwd.getpwnam("_baseagent")
    if not 400 <= user.pw_uid <= 499 or user.pw_dir != "/Users/_basecodex" or user.pw_uid == service.pw_uid:
        fail("unexpected executor identity")
    read_fd, write_fd = os.pipe()
    os.write(write_fd, token)
    os.close(write_fd)
    os.set_inheritable(read_fd, True)
    os.setgroups([service.pw_gid] if use_group else [])
    os.setgid(user.pw_gid)
    os.setuid(user.pw_uid)
    os.umask(0o077)
    denied = (
        os.geteuid() == user.pw_uid
        and not os.access("/private/var/db/base-agent/config/controller-token", os.R_OK)
        and not os.access("/private/var/db/base-agent/state", os.X_OK)
    )
    if not denied:
        fail("executor isolation failed")
    os.chdir(release)
    binary = "/opt/homebrew/bin/python3"
    argv = [binary, "-B", "-s", "-m", "deploy.agent_service.executor",
            "--socket", sock, "--token-fd", str(read_fd),
            "--workspace-root", user.pw_dir, "--binary", "/opt/homebrew/bin/codex",
            "--home", user.pw_dir, "--codex-home", user.pw_dir + "/.codex", "--vendor", "codex"]
    if watch:
        argv.append("--watch")
    os.execve(binary, argv, {"HOME": user.pw_dir, "PATH": "/opt/homebrew/bin:/usr/bin:/bin", "LANG": "en_US.UTF-8"})

if os.geteuid() != 0 or (runtime / "current").resolve() != release:
    fail("runtime changed; operator review required")
for directory in (root, runtime, release):
    protected(directory)
if reapply:
    while True:
        apply_socket_ace()
        child = os.fork()
        if child == 0:
            try:
                drop_and_exec(load_token())
            except SystemExit as exc:
                os.write(2, str(exc.code or "executor failed").encode() + b"\n")
                os._exit(1)
            except BaseException:
                os._exit(1)
        os.waitpid(child, 0)
        time.sleep(5)
else:
    drop_and_exec(load_token())
'''


def secrets_denied(probe):
    try:
        return all(probe[key] is False for key in SECRET_KEYS)
    except KeyError:
        return False


def plan(model, steps, probe, executor_uid, service_gid):
    """Choose the next allowlisted permission change from one dropped-privilege probe."""
    if probe.get("error"):
        return ("stop", str(probe["error"]))
    if probe.get("uid") != executor_uid:
        return ("stop", "identity")
    if model == "acl" and service_gid in (probe.get("groups") or []):
        return ("stop", "identity")
    if probe.get("connect") is True and secrets_denied(probe):
        return ("use", model)
    if not secrets_denied(probe):
        if model == "group" and not steps:
            return ("switch-acl",)
        return ("stop", "isolation")
    if probe.get("errno") != "EACCES":
        return ("stop", probe.get("errno") or "unavailable")
    if "search" not in steps:
        return ("add-search",)
    if "socket-write" not in steps:
        return ("add-socket-write",)
    if model == "group":
        return ("switch-acl",)
    return ("stop", "EACCES")


def launcher_settings(model, steps):
    # Directory file_inherit also grants write on the socket lock, so a restarted
    # service gets its socket ACE from the root launcher instead of an inherited ACL.
    reapply = "socket-write" in steps
    return {"reapply": reapply, "setgroups": model == "group", "watch": not reapply}


def entries_added(before, after):
    return [item for item in after if item not in before]


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def run(args, check=True):
    return subprocess.run(args, check=check, capture_output=True, text=True, timeout=20)


def protected_script():
    path = Path(__file__).resolve()
    info = path.lstat()
    require(
        stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022,
        "installer must be a root-owned unwritable file",
    )


def acl_entries(path):
    completed = run(["/bin/ls", "-lde", str(path)])
    entries = []
    for line in completed.stdout.splitlines():
        text = line.strip()
        if text[:1].isdigit() and ": " in text:
            entries.append(text.split(": ", 1)[1])
    return entries


def add_ace(path, ace, added):
    current = acl_entries(path)
    if ace in current:
        return
    run(["/bin/chmod", "+a", ace, str(path)])
    new = entries_added(current, acl_entries(path))
    if not new:
        raise RuntimeError("socket access change was not applied")
    added.setdefault(str(path), []).extend(new)


def restore_modes(changed):
    errors = []
    for path, mode in reversed(changed):
        try:
            os.chmod(path, mode)
        except OSError:
            errors.append("mode")
    return errors


def remove_aces(added):
    errors = []
    for path, entries in added.items():
        for entry in reversed(entries):
            if run(["/bin/chmod", "-a", entry, path], check=False).returncode:
                errors.append("acl")
    return errors


def group_search(path, service_gid, changed):
    info = path.lstat()
    mode = stat.S_IMODE(info.st_mode)
    if info.st_gid != service_gid or mode & 0o010 or mode & 0o067:
        return False
    os.chmod(path, mode | 0o010)
    changed.append((str(path), mode))
    return True


def launcher_source(settings):
    source = (LAUNCHER
              .replace("__DIGEST__", DIGEST)
              .replace("__REAPPLY__", "True" if settings["reapply"] else "False")
              .replace("__SETGROUPS__", "True" if settings["setgroups"] else "False")
              .replace("__WATCH__", "True" if settings["watch"] else "False"))
    compile(source, "launcher.py", "exec")
    return source


def loaded():
    return run(["/bin/launchctl", "print", DOMAIN], check=False).returncode == 0


def private_file(path, uid, mode):
    info = path.lstat()
    require(
        stat.S_ISREG(info.st_mode) and info.st_uid == uid and info.st_nlink == 1
        and stat.S_IMODE(info.st_mode) == mode,
        "unsafe private file",
    )


def write_private(path, body, mode):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    with os.fdopen(fd, "wb") as handle:
        os.fchmod(handle.fileno(), mode)
        handle.write(body)
        handle.flush()
        os.fsync(handle.fileno())


def retain(path):
    if not path.exists():
        return
    candidate = path.with_name(path.name + ".retained")
    suffix = 1
    while candidate.exists():
        candidate = path.with_name(path.name + ".retained-" + str(suffix))
        suffix += 1
    path.rename(candidate)


class Connection(http_client.HTTPConnection):
    def __init__(self):
        super().__init__("localhost", timeout=10)

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(10)
        self.sock.connect(str(SOCK))


def api(controller, route, data=None):
    connection = Connection()
    try:
        connection.request(
            "GET" if data is None else "POST", "/v1/" + route,
            None if data is None else json.dumps(data),
            {"Authorization": "Bearer " + controller, "Content-Type": "application/json"},
        )
        reply = connection.getresponse()
        value = json.loads(reply.read(1024 * 1024))
        require(reply.status == 200, "API " + route + " HTTP " + str(reply.status))
        return value
    finally:
        connection.close()


def presence(agent):
    database = BASE / "state/state.sqlite3"
    with sqlite3.connect("file:" + str(database) + "?mode=ro", uri=True, timeout=5) as db:
        row = db.execute("SELECT seen FROM executor_presence WHERE agent=?", (agent,)).fetchone()
    return row[0] if row else 0


def run_probe(model, executor, service):
    info = SOCK.lstat()
    if model == "group":
        os.setgroups([service.pw_gid])
    else:
        os.setgroups([])
    os.setgid(executor.pw_gid)
    os.setuid(executor.pw_uid)
    report = {
        "model": model, "uid": os.geteuid(), "gid": os.getegid(),
        "groups": sorted(set(os.getgroups())),
        "socket_mode": oct(stat.S_IMODE(info.st_mode)),
        "socket_uid": info.st_uid, "socket_gid": info.st_gid,
        "connect": False, "errno": None,
    }
    for key, (path, bit) in SECRET_PATHS.items():
        report[key] = bool(os.access(path, bit))
    probe = socket.socket(socket.AF_UNIX)
    probe.settimeout(3)
    try:
        probe.connect(str(SOCK))
        report["connect"] = True
    except OSError as exc:
        report["errno"] = errno.errorcode.get(exc.errno or 0, "unavailable")
    finally:
        probe.close()
    print(json.dumps(report, sort_keys=True), flush=True)


def probe(model):
    completed = run([
        "/usr/bin/python3", "-I", str(Path(__file__).resolve()), "--probe", model,
    ], check=False)
    if completed.returncode or not completed.stdout.strip():
        return {"model": model, "error": "probe", "status": completed.returncode}
    try:
        return json.loads(completed.stdout.strip().splitlines()[-1])
    except ValueError:
        return {"model": model, "error": "probe"}


def add_search(service_gid, added, changed):
    group_search(SOCK.parent, service_gid, changed)
    add_ace(BASE, "user:_basecodex allow search", added)
    add_ace(SOCK.parent, "user:_basecodex allow search", added)


def add_socket_write(added):
    add_ace(SOCK, "user:_basecodex allow write", added)


def install():
    protected_script()
    require(os.geteuid() == 0 and os.uname().sysname == "Darwin", "authorized Mac operator required")
    require(os.environ.get("SUDO_USER") == "layho", "authorized Mac operator required")
    executor = pwd.getpwnam(EXECUTOR_NAME)
    service = pwd.getpwnam(SERVICE_NAME)
    require(400 <= executor.pw_uid <= 499 and executor.pw_dir == "/Users/_basecodex", "unexpected identity")
    require(executor.pw_uid != service.pw_uid, "unexpected identity")
    require((RUNTIME / "current").resolve() == RELEASE and (RUNTIME / "known-good").resolve() == RELEASE,
            "unexpected release")
    require(not UNIT.exists() and not loaded(), "existing executor service; review first")
    for directory in (Path("/private/var/db"), Path("/Library/LaunchDaemons"), RUNTIME, RELEASE):
        info = directory.lstat()
        require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022,
                "unsafe parent")
    for directory in (Path(executor.pw_dir), Path(executor.pw_dir) / ".codex"):
        info = directory.lstat()
        require(stat.S_ISDIR(info.st_mode) and info.st_uid == executor.pw_uid
                and stat.S_IMODE(info.st_mode) == 0o700, "unsafe executor home")
    info = SOCK.lstat()
    require(stat.S_ISSOCK(info.st_mode) and info.st_uid == service.pw_uid and info.st_gid == service.pw_gid,
            "unexpected socket identity")
    private_file(BASE / "config/controller-token", service.pw_uid, 0o600)
    if ROOT.exists():
        root_info = ROOT.lstat()
        require(stat.S_ISDIR(root_info.st_mode) and not ROOT.is_symlink() and root_info.st_uid == 0
                and stat.S_IMODE(root_info.st_mode) == 0o700, "unexpected executor directory")
        require(not (ROOT / "executor-token").exists(), "existing executor credential file; review first")
    controller = (BASE / "config/controller-token").read_text(encoding="ascii").strip()
    pool = api(controller, "pool")
    require(not pool["applications"] and not pool["grants"] and not pool["sources"],
            "applications already configured; stop")
    agent = next(item for item in pool["agents"] if item["id"] == AGENT)
    require(not agent["enabled"] and agent["vendor"] == "codex", "unexpected agent state")
    with sqlite3.connect("file:" + str(BASE / "state/state.sqlite3") + "?mode=ro", uri=True, timeout=5) as db:
        require(not db.execute("SELECT 1 FROM executor_credentials WHERE agent=?", (AGENT,)).fetchone(),
                "existing credential")
        require(not db.execute("SELECT 1 FROM executions WHERE state IN ('pending','leased')").fetchone(),
                "existing executions")
    config = {key: agent[key] for key in ("vendor", "account", "model", "effort")}
    config["agent"] = AGENT

    added, changed, probes = {}, [], []
    model, steps = "group", set()
    chosen = None
    try:
        for _ in range(6):
            observed = probe(model)
            probes.append({key: observed.get(key) for key in (
                "model", "uid", "gid", "groups", "connect", "errno", "error", "socket_mode",
                "socket_uid", "socket_gid", *SECRET_KEYS,
            )})
            action = plan(model, steps, observed, executor.pw_uid, service.pw_gid)
            if action[0] == "use":
                chosen = model
                break
            if action[0] == "add-search":
                add_search(service.pw_gid, added, changed)
                steps.add("search")
            elif action[0] == "add-socket-write":
                add_socket_write(added)
                steps.add("socket-write")
            elif action[0] == "switch-acl":
                model = "acl"
            else:
                break
    except BaseException:
        remove_aces(added)
        restore_modes(changed)
        raise
    report = {
        "release": DIGEST, "model": chosen, "steps": sorted(steps), "probes": probes,
        "restart_survives": bool(chosen) and "socket-write" not in steps,
    }
    if chosen is None:
        report["result"] = "FAIL"
        report["cleanup"] = remove_aces(added) + restore_modes(changed)
        print(json.dumps(report, sort_keys=True), flush=True)
        raise RuntimeError("no isolated IPC path")

    settings = launcher_settings(chosen, steps)
    source = launcher_source(settings)
    os.umask(0o077)
    if not ROOT.exists():
        ROOT.mkdir(mode=0o700)
    provisioned = False
    try:
        token = api(controller, "execution/credential", {"agent": AGENT, "enabled": True})["token"]
        require(isinstance(token, str) and re.fullmatch(r"[A-Za-z0-9_-]{43}", token), "invalid issued token")
        provisioned = True
        retain(ROOT / "launcher.py")
        write_private(ROOT / "executor-token", (token + "\n").encode(), 0o600)
        write_private(ROOT / "launcher.py", source.encode(), 0o500)
        plist = {
            "Label": LABEL,
            "ProgramArguments": ["/usr/bin/python3", "-I", str(ROOT / "launcher.py")],
            "WorkingDirectory": "/", "RunAtLoad": True, "KeepAlive": True, "ThrottleInterval": 10,
            "StandardOutPath": str(ROOT / "service.out.log"),
            "StandardErrorPath": str(ROOT / "service.err.log"),
        }
        write_private(UNIT, plistlib.dumps(plist), 0o644)
        run(["/usr/bin/plutil", "-lint", str(UNIT)])
        old = presence(AGENT)
        api(controller, "resources", dict(config, enabled=True))
        run(["/bin/launchctl", "bootstrap", "system", str(UNIT)])
        for _ in range(30):
            time.sleep(1)
            if presence(AGENT) > old and loaded():
                break
        else:
            raise RuntimeError("no new executor heartbeat")
        require(not api(controller, "pool")["grants"], "unexpected grant")
        final = probe(chosen)
        probes.append({key: final.get(key) for key in ("model", "connect", "errno", *SECRET_KEYS)})
        require(final.get("connect") is True and secrets_denied(final), "executor isolation failed after start")
        report.update(result="PASS", probes=probes, grants=0)
        print(json.dumps(report, sort_keys=True), flush=True)
        print("PASS: persistent Codex idle executor; no project grants")
    except BaseException:
        errors = []
        if provisioned:
            for route, data in (
                ("resources", dict(config, enabled=False)),
                ("execution/credential", {"agent": AGENT, "enabled": False}),
            ):
                try:
                    api(controller, route, data)
                except Exception:
                    errors.append(route)
            if loaded():
                run(["/bin/launchctl", "bootout", DOMAIN], check=False)
            if loaded():
                errors.append("executor still loaded")
            elif UNIT.exists():
                UNIT.unlink()
            token_path = ROOT / "executor-token"
            if token_path.exists():
                token_path.unlink()
        errors.extend(remove_aces(added))
        errors.extend(restore_modes(changed))
        report.update(result="FAIL", cleanup=errors)
        print(json.dumps(report, sort_keys=True), flush=True)
        raise


def main(argv):
    if argv[:1] == ["--probe"]:
        protected_script()
        require(len(argv) == 2 and argv[1] in {"group", "acl"}, "unknown probe")
        run_probe(argv[1], pwd.getpwnam(EXECUTOR_NAME), pwd.getpwnam(SERVICE_NAME))
        return
    try:
        install()
    except RuntimeError as error:
        raise SystemExit("Agent Service executor installation failed: " + str(error)) from None
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError, KeyError):
        raise SystemExit("Agent Service executor installation failed") from None


if __name__ == "__main__":
    main(sys.argv[1:])
