"""Install the trusted macOS executor instances for the Agent Service.

The service supports one or more executors per host. Each instance runs the
same signed Agent Service release under ``_basecodex``, but carries its own
root-provisioned executor credential, provider home and provider CLI:

- ``codex``: the OpenAI Codex CLI and the existing ``~/.codex`` home;
- ``deepseek``: the same Codex CLI pinned to a DeepSeek Responses provider
  home (``codex-home``), with the API key read from a root-only file;
- ``grok``: the Grok CLI with its dedicated ``GROK_HOME``.

Each executor is an independent claimer for the same project grants, and the
Agent Service already treats provider quota cooldowns per account. When the
Codex account is cooling down, a pending execution therefore becomes
available to the DeepSeek/Grok executors; no separate scheduler is needed.

Run as root from a reviewed checkout after the Agent Service release is
installed. Launchers pin the currently selected release and stop if it moves.
"""
import argparse
import os
from pathlib import Path
import plistlib
import pwd
import re
import stat
import subprocess
import sys

RUNTIME = Path("/usr/local/libexec/base-agent")
ROOT = Path("/private/var/db/base-agent-executor")
SOCK = "/private/var/db/base-agent/socket/service.sock"
GUARDS = "/private/var/db/base-agent-guards"
WORKSPACES = Path("/private/var/db/base-agent-workspaces")
EXECUTOR_USER = "_basecodex"
ACCOUNT_HOME = Path("/Users/_basecodex")
SERVICE_USER = "_baseagent"
ENV_PATH = "/opt/homebrew/bin:/usr/bin:/bin"
UINT = re.compile(r"[A-Za-z0-9_-]{1,96}\Z")
DIGEST = re.compile(r"[0-9a-f]{64}\Z")

INSTANCES = {
    "codex": {
        "label": "com.layho.base-agent.executor.codex",
        "token_file": "executor-token",
        "vendor": "codex",
        "binary": Path("/opt/homebrew/bin/codex"),
        "home": Path("/Users/_basecodex"),
        "codex_home": Path("/Users/_basecodex/.codex"),
        "proxy": "http://127.0.0.1:7897",
        "no_quota": False,
    },
    "deepseek": {
        "label": "com.layho.base-agent.executor.deepseek",
        "token_file": "deepseek-token",
        "vendor": "codex",
        "binary": Path("/opt/homebrew/bin/codex"),
        "home": Path("/Users/_basecodex/deepseek"),
        "codex_home": Path("/Users/_basecodex/deepseek/.codex"),
        "proxy": None,
        "no_quota": True,
        "env_key": ("DEEPSEEK_API_KEY", ROOT / "deepseek-api-key"),
    },
    "grok": {
        "label": "com.layho.base-agent.executor.grok",
        "token_file": "grok-token",
        "vendor": "grok",
        "binary": Path("/opt/homebrew/bin/grok"),
        "home": Path("/Users/_basecodex"),
        "grok_home": Path("/Users/_basecodex/.grok"),
        "proxy": "http://127.0.0.1:7897",
        "no_quota": False,
    },
}

CHECK_SOURCE = '''"""Bounded post-turn check for trusted executor commits.

The trusted CI exact-candidate run is the authoritative gate. This local check
only ensures the agent left a committable, parseable change: every Python file
in the commit compiles and every changed JSON file is valid.
"""
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path.cwd()


def git(*args):
    return subprocess.check_output(
        ["/usr/bin/git", "-c", "core.hooksPath=/dev/null",
         "-c", "safe.directory=" + str(ROOT), *args],
        cwd=ROOT, text=True, timeout=30,
    ).strip()


def main():
    if len(git("rev-parse", "HEAD~1")) != 40:
        print("check: no parent commit", file=sys.stderr)
        return 1
    names = [item for item in git("diff", "--name-only", "HEAD~1", "HEAD").splitlines() if item]
    for name in names:
        path = ROOT / name
        if not path.is_file() or path.is_symlink():
            print("check: unsupported path " + name, file=sys.stderr)
            return 1
        if name.endswith(".py"):
            try:
                compile(path.read_text(encoding="utf-8"), name, "exec")
            except (OSError, SyntaxError, UnicodeError):
                print("check: python syntax failed " + name, file=sys.stderr)
                return 1
        elif name.endswith(".json"):
            try:
                json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                print("check: json invalid " + name, file=sys.stderr)
                return 1
    print("check: ok (" + str(len(names)) + " changed files)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''

LAUNCHER = '''import os, pwd, stat, re
from pathlib import Path
root = Path("/private/var/db/base-agent-executor")
runtime = Path("/usr/local/libexec/base-agent")
release = runtime / "__DIGEST__"
sock = "__SOCK__"
use_group = __SETGROUPS__
TOKEN_FILE = "__TOKEN_FILE__"
PROVIDER_ENV_NAME = __ENV_NAME__
PROVIDER_ENV_FILE = Path("__ENV_FILE__")

def fail(message):
    raise SystemExit(message)

def protected(path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        fail("unsafe protected directory")

def root_file(name, limit, exact_mode=None):
    path = root / name
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        mode = stat.S_IMODE(info.st_mode)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1
                or info.st_size > limit or mode & 0o077
                or (exact_mode is not None and mode != exact_mode)):
            fail("unsafe executor credential")
        return handle.read(limit + 1)

def load_token():
    raw = root_file(TOKEN_FILE, 80).strip()
    if not re.fullmatch(rb"[A-Za-z0-9_-]{43}", raw):
        fail("invalid executor credential")
    return raw

def load_provider_env():
    if PROVIDER_ENV_NAME is None:
        return {}
    raw = root_file(PROVIDER_ENV_FILE.name, 512).strip()
    if not re.fullmatch(rb"[A-Za-z0-9._-]{8,400}", raw):
        fail("invalid provider credential")
    return {PROVIDER_ENV_NAME: raw.decode("ascii")}

def drop_and_exec(token, provider_env):
    user = pwd.getpwnam("__EXECUTOR_USER__")
    service = pwd.getpwnam("__SERVICE_USER__")
    if not 400 <= user.pw_uid <= 499 or user.pw_dir != "__ACCOUNT_HOME__" or user.pw_uid == service.pw_uid:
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
            "--workspace-root", "__WORKSPACES__",
            "--binary", "__PROVIDER_BINARY__",
            "--home", "__PROVIDER_HOME__", "__PROVIDER_ARG__", "__PROVIDER_HOME_DIR__",
            "--vendor", "__VENDOR__",
            "--execution-guards", "__GUARDS__"__EXTRA_ARGS__]
    argv += ["--watch", "--check-command", "/usr/bin/python3", "-I", "__CHECK__"]
    env = {"HOME": "__PROVIDER_HOME__", "PATH": "__ENV_PATH__", "LANG": "en_US.UTF-8"}
    env.update(provider_env)
    os.execve(binary, argv, env)

if os.geteuid() != 0 or (runtime / "current").resolve() != release:
    fail("runtime changed; operator review required")
for directory in (root, runtime, release):
    protected(directory)
drop_and_exec(load_token(), load_provider_env())
'''


def _secret_file(path):
    try:
        info = path.lstat()
    except OSError:
        return False
    return (stat.S_ISREG(info.st_mode) and info.st_uid == 0 and info.st_nlink == 1
            and not stat.S_IMODE(info.st_mode) & 0o077 and info.st_size <= 512)


def validate_instance(name, spec):
    if name not in INSTANCES:
        raise ValueError("unknown executor instance")
    user = pwd.getpwnam(EXECUTOR_USER)
    service = pwd.getpwnam(SERVICE_USER)
    if user.pw_uid == service.pw_uid or not 400 <= user.pw_uid <= 499:
        raise ValueError("unexpected executor identity")
    if str(spec["home"]) != user.pw_dir and not str(spec["home"]).startswith(user.pw_dir + "/"):
        raise ValueError("executor home must be inside the executor account")
    for field in ("home", "codex_home", "grok_home"):
        path = spec.get(field)
        if path is not None:
            info = path.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != user.pw_uid or stat.S_IMODE(info.st_mode) & 0o077:
                raise ValueError(f"unsafe or missing {field}")
    binary = spec["binary"]
    try:
        resolved = binary.resolve(strict=True)
        info = resolved.stat()
    except OSError:
        raise ValueError("provider binary is missing") from None
    if not stat.S_ISREG(info.st_mode) or not os.access(resolved, os.X_OK):
        raise ValueError("provider binary is missing")
    if not _secret_file(ROOT / spec["token_file"]):
        raise ValueError("root-owned executor credential is missing")
    env = spec.get("env_key")
    if env is not None and not _secret_file(env[1]):
        raise ValueError("root-owned provider credential is missing")
    if not WORKSPACES.is_dir():
        raise ValueError("workspace root is missing")


def launcher_source(name, digest):
    if name not in INSTANCES or not DIGEST.fullmatch(digest):
        raise ValueError("invalid executor instance or release digest")
    spec = INSTANCES[name]
    if spec["vendor"] == "codex":
        provider_arg = "--codex-home"
        provider_home = spec["codex_home"]
    else:
        provider_arg = "--grok-home"
        provider_home = spec["grok_home"]
    env = spec.get("env_key")
    extra = []
    if spec.get("proxy"):
        extra.append(',\n            "--provider-proxy", "%s"' % spec["proxy"])
    if spec.get("no_quota"):
        extra.append(',\n            "--no-quota"')
    extra_text = "".join(extra)
    return (LAUNCHER
            .replace("__DIGEST__", digest)
            .replace("__SOCK__", SOCK)
            .replace("__SETGROUPS__", "False")
            .replace("__TOKEN_FILE__", spec["token_file"])
            .replace("__ENV_NAME__", repr(env[0]) if env else "None")
            .replace("__ENV_FILE__", str(env[1]) if env else "/nonexistent")
            .replace("__EXECUTOR_USER__", EXECUTOR_USER)
            .replace("__SERVICE_USER__", SERVICE_USER)
            .replace("__ACCOUNT_HOME__", str(ACCOUNT_HOME))
            .replace("__EXECUTOR_HOME__", str(spec["home"]))
            .replace("__WORKSPACES__", str(WORKSPACES))
            .replace("__PROVIDER_BINARY__", str(spec["binary"]))
            .replace("__PROVIDER_HOME__", str(spec["home"]))
            .replace("__PROVIDER_ARG__", provider_arg)
            .replace("__PROVIDER_HOME_DIR__", str(provider_home))
            .replace("__VENDOR__", spec["vendor"])
            .replace("__GUARDS__", GUARDS)
            .replace("__CHECK__", str(RUNTIME / digest / "check.py"))
            .replace("__ENV_PATH__", ENV_PATH)
            .replace("__EXTRA_ARGS__", extra_text))


def plist_source(name, digest):
    spec = INSTANCES[name]
    launcher = ROOT / ("launcher.%s.py" % name if name != "codex" else "launcher.py")
    log = ROOT / ("service.%s.log" % name if name != "codex" else "service.out.log")
    err = ROOT / ("service.%s.err.log" % name if name != "codex" else "service.err.log")
    return {
        "Label": spec["label"],
        "ProgramArguments": ["/usr/bin/python3", "-I", str(launcher)],
        "KeepAlive": True,
        "RunAtLoad": True,
        "ThrottleInterval": 10,
        "WorkingDirectory": "/",
        "StandardOutPath": str(log),
        "StandardErrorPath": str(err),
    }


def current_digest():
    target = (RUNTIME / "current").resolve(strict=True)
    name = target.name
    if not DIGEST.fullmatch(name) or target != RUNTIME / name:
        raise ValueError("runtime selection is not a digest generation")
    return name


def install(name, digest):
    if os.geteuid() != 0:
        raise ValueError("executor installation requires root")
    spec = INSTANCES[name]
    validate_instance(name, spec)
    checkpoint = RUNTIME / digest / "check.py"
    fd = os.open(checkpoint, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o555)
    try:
        os.write(fd, CHECK_SOURCE.encode())
        os.fchmod(fd, 0o555)
    finally:
        os.close(fd)
    source = launcher_source(name, digest)
    compile(source, "launcher." + name, "exec")
    launcher = ROOT / ("launcher.%s.py" % name if name != "codex" else "launcher.py")
    unit = Path("/Library/LaunchDaemons") / (spec["label"] + ".plist")
    definition = plistlib.dumps(plist_source(name, digest), sort_keys=False)
    subprocess.run(["/bin/launchctl", "bootout", "system/" + spec["label"]],
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    fd = os.open(launcher, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o500)
    try:
        os.write(fd, source.encode())
        os.fchmod(fd, 0o500)
    finally:
        os.close(fd)
    fd = os.open(unit, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    try:
        os.write(fd, definition)
        os.fchmod(fd, 0o644)
    finally:
        os.close(fd)
    import time
    for attempt in range(3):
        result = subprocess.run(["/bin/launchctl", "bootstrap", "system", str(unit)],
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if result.returncode == 0:
            break
        time.sleep(1.0 + attempt)
    if result.returncode != 0:
        raise ValueError("launchctl bootstrap failed: " + result.stderr.decode("utf-8", "replace")[-200:])
    print("installed executor %s (%s) -> %s" % (name, spec["vendor"], spec["label"]))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--instance", choices=("codex", "deepseek", "grok", "all"), required=True)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if args.dry_run:
        digest = current_digest()
        for name in (INSTANCES if args.instance == "all" else (args.instance,)):
            print("#", name)
            print(launcher_source(name, digest))
            print(plistlib.dumps(plist_source(name, digest), sort_keys=False).decode())
        return 0
    digest = current_digest()
    for name in (INSTANCES if args.instance == "all" else (args.instance,)):
        install(name, digest)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
