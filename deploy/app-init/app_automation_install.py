"""Root-only installer for one application's Agent development runtime.

Inputs are fixed files/values from app-init; this script never accepts a
browser/config path. It must run as root because the application workspace and
LaunchDaemons are host resources.
"""
import argparse
import errno
import json
import os
from pathlib import Path
import plistlib
import pwd
import re
import shutil
import subprocess
import sys
import tempfile
import time

RUNTIME = Path("/usr/local/libexec/base-agent/current")
PREVIEW = "/Users/_basepreview"
APPS = Path(PREVIEW) / ".config/basepreview/apps"
WORKSPACES = Path("/private/var/db/base-agent-workspaces")
AUTOMATION = Path("/private/var/db/base-agent-app-automation")
BASE_PREVIEW = pwd.getpwnam("_basepreview")
LAYHO = pwd.getpwnam("layho")
BASE_CODEX = pwd.getpwnam("_basecodex")


def run(command):
    result = subprocess.run(command, text=True, capture_output=True)
    if result.returncode:
        raise SystemExit("command failed: %s\n%s\n%s" % (command[0], result.stdout, result.stderr))
    return result


def private_file(path, content, owner=BASE_PREVIEW, mode=0o600):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.parent == AUTOMATION:
        os.chown(path.parent, 0, 0)
    try:
        current = path.lstat()
    except FileNotFoundError:
        current = None
    if current is not None and (not path.is_file() or path.is_symlink()):
        raise RuntimeError("refusing non-regular application credential path: " + str(path))

    # Do not truncate an existing credential in place. A same-directory
    # private staging file makes retries atomic and prevents a stale symlink
    # or partial write from redirecting/exposing the credential.
    fd = None
    staging = None
    try:
        fd, staging = tempfile.mkstemp(prefix="." + path.name + ".", suffix=".staging",
                                       dir=str(path.parent))
        os.fchmod(fd, mode)
        os.fchown(fd, owner.pw_uid, owner.pw_gid)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        fd = None
        os.replace(staging, path)
        staging = None
        parent_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(parent_fd)
        finally:
            os.close(parent_fd)
    except OSError as error:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if staging is not None:
            try:
                os.unlink(staging)
            except OSError:
                pass
        try:
            parent = path.parent.stat()
            parent_state = "uid=%s gid=%s mode=%04o" % (
                parent.st_uid, parent.st_gid, parent.st_mode & 0o777)
        except OSError:
            parent_state = "unavailable"
        message = "%s (installer_euid=%s parent=%s)" % (
            error.strerror, os.geteuid(), parent_state)
        if error.errno in {errno.EACCES, errno.EPERM}:
            raise PermissionError(error.errno, message, str(path)) from error
        raise OSError(error.errno, message, str(path)) from error


def write_plist(label, payload, *, service_dir=Path("/Library/LaunchDaemons")):
    path = Path(service_dir) / (label + ".plist")
    expected = plistlib.dumps(payload)
    if path.is_file() and not path.is_symlink() and path.read_bytes() == expected:
        # Idempotent re-runs must not reboot a healthy service; verify that
        # launchd still has the exact app-scoped label loaded.
        active = subprocess.run(["launchctl", "print", "system/" + label],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if active.returncode == 0:
            return
    with path.open("wb") as stream:
        stream.write(expected)
    os.chmod(path, 0o644)
    os.chown(path, 0, 0)
    subprocess.run(["launchctl", "bootout", "system/" + label],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(1)
    boot = subprocess.run(["launchctl", "bootstrap", "system", str(path)],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if boot.returncode:
        subprocess.run(["launchctl", "kickstart", "-k", "system/" + label], check=True)


def chmod_acl(path):
    subprocess.run(["chmod", "+a", "user:_basecodex allow list,add_file,search,delete,"
                    "add_subdirectory,delete_child,file_inherit,directory_inherit", str(path)],
                   check=True)
    subprocess.run(["chmod", "+a", "user:_basepreview allow list,add_file,search,delete,"
                    "add_subdirectory,delete_child,file_inherit,directory_inherit", str(path)],
                   check=True)


def install(args):
    if os.geteuid() != 0:
        raise SystemExit("app automation installer must run as root; refusing partial installation")
    repository = args.repository
    project = args.project
    runtime = Path(args.runtime or RUNTIME)
    app_token = Path(args.app_token_file).read_text(encoding="ascii").strip()
    gitea_token = Path(args.gitea_token_file).read_text(encoding="ascii").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{20,300}", app_token):
        raise SystemExit("invalid application token")
    if not re.fullmatch(r"[A-Za-z0-9_-]{20,300}", gitea_token):
        raise SystemExit("invalid forge token")

    # Per-application credentials and git helper, readable only by the project
    # service account.
    APPS.mkdir(parents=True, exist_ok=True)
    os.chmod(APPS, 0o700); os.chown(APPS, BASE_PREVIEW.pw_uid, BASE_PREVIEW.pw_gid)
    token_path = APPS / (project + ".token")
    forge_path = APPS / (project + "-forge.token")
    helper_path = APPS / (project + "-git-credential")
    private_file(token_path, app_token + "\n")
    private_file(forge_path, gitea_token + "\n")
    helper = ("#!/bin/sh\ncase \"${1-}\" in\n  get)\n    TOKEN_FILE=%s\n"
              "    [ -r \"$TOKEN_FILE\" ] || exit 1\n"
              "    printf 'username=_basepreview\\n'\n"
              "    printf 'password=%%s\\n' \"$(cat \"$TOKEN_FILE\")\"\n"
              "    ;;\nesac\nexit 0\n" % forge_path)
    private_file(helper_path, helper, mode=0o700)

    # The shared project bridge helper is process-local: an installed app
    # service can point it at its own forge token without sharing the base
    # token or changing the pinned Agent runtime artifact.
    base_helper = Path(PREVIEW) / ".config/basepreview/gitea-git-credential"
    if base_helper.is_file():
        text = base_helper.read_text(encoding="utf-8")
        if "BASE_PROJECT_TOKEN_FILE" not in text:
            text = text.replace(
                "    TOKEN_FILE=/Users/_basepreview/.config/basepreview/agent-forge-token",
                "    TOKEN_FILE=${BASE_PROJECT_TOKEN_FILE:-/Users/_basepreview/.config/basepreview/agent-forge-token}")
            base_helper.write_text(text, encoding="utf-8")
            os.chmod(base_helper, 0o700)
            os.chown(base_helper, BASE_PREVIEW.pw_uid, BASE_PREVIEW.pw_gid)

    # The project bridge reads runtime_mode before it creates a workspace.
    # Grant that read on the Main checkout first, so a new app does not stop
    # in permission_denied. The coordinator repeats this for apps already
    # installed. The checkout ACL is non-recursive and does not change mode.
    checkout = Path(LAYHO.pw_dir) / "Projects" / "app-init" / repository.replace("/", "--")
    try:
        import app_coordinator
        app_coordinator.grant_bridge_checkout(checkout)
    except (ImportError, OSError):
        pass

    # Workspace must be visible to both the project bridge and executors.
    root = WORKSPACES / project
    preview = root / "preview"
    for path in (root, preview):
        path.mkdir(parents=True, exist_ok=True)
        os.chown(path, BASE_PREVIEW.pw_uid, BASE_PREVIEW.pw_gid)
        os.chmod(path, 0o700)
        chmod_acl(path)

    env = {"HOME": PREVIEW, "PATH": "/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin",
           "APP_FORGE_PROVIDER": "gitea",
           "APP_FORGE_BASE_URL": "http://127.0.0.1:3000/api/v1",
           "APP_FORGE_TOKEN_FILE": str(forge_path),
           "BASE_PROJECT_GIT_CREDENTIAL_HELPER": str(helper_path),
           "BASE_PROJECT_TOKEN_FILE": str(forge_path),
           "APP_VERIFY_PYTHON": "/usr/bin/python3",
           "NO_PROXY": "localhost,127.0.0.1,::1", "no_proxy": "localhost,127.0.0.1,::1",
           "LC_ALL": "C"}

    # Source poller: one process per application, same contract as the base poller.
    poll_label = "com.layho.base-agent.preview-poll." + project
    poll_payload = {
        "Label": poll_label,
        "ProgramArguments": [
            "/Library/Developer/CommandLineTools/usr/bin/python3", "-I", "-B", "-c",
            "import pathlib,runpy,sys;sys.path.insert(0,str(pathlib.Path.cwd().resolve()));"
            "runpy.run_module('deploy.agent_service.github',run_name='__main__')",
            "--socket", "/private/var/db/base-agent/socket/service.sock",
            "--application-token-file", str(token_path),
            "--github-token-file", str(forge_path),
        ],
        "EnvironmentVariables": env,
        "GroupName": "staff", "UserName": "_basepreview", "RunAtLoad": True,
        "StartInterval": 120, "Umask": 63,
        "WorkingDirectory": str(runtime),
        "StandardOutPath": str(Path(PREVIEW) / ".local/share/base-agent/poll-logs" / (project + ".out.log")),
        "StandardErrorPath": str(Path(PREVIEW) / ".local/share/base-agent/poll-logs" / (project + ".err.log")),
    }
    Path(PREVIEW, ".local/share/base-agent/poll-logs").mkdir(parents=True, exist_ok=True)
    write_plist(poll_label, poll_payload)

    project_label = "com.layho.base-agent.project." + project
    project_payload = {
        "Label": project_label,
        "ProgramArguments": [
            "/Library/Developer/CommandLineTools/usr/bin/python3", "-I", "-B", "-c",
            "import pathlib,runpy,sys;sys.path.insert(0,str(pathlib.Path.cwd().resolve()));"
            "runpy.run_module('deploy.agent_service.project',run_name='__main__')",
            "--socket", "/private/var/db/base-agent/socket/service.sock",
            "--token-file", str(token_path), "--repository", repository,
            "--workspaces", str(WORKSPACES), "--watch",
        ],
        "EnvironmentVariables": env,
        "GroupName": "staff", "UserName": "_basepreview", "RunAtLoad": True,
        "KeepAlive": True, "ThrottleInterval": 10,
        "WorkingDirectory": str(runtime),
        "StandardOutPath": str(Path(PREVIEW) / ".local/share/base-agent" / (project + "-project.out.log")),
        "StandardErrorPath": str(Path(PREVIEW) / ".local/share/base-agent" / (project + "-project.err.log")),
    }
    write_plist(project_label, project_payload)

    # Coordinator runs as the owner account and only advances exact tested
    # candidates. It has the merge implementation and forge credential copied.
    auto = AUTOMATION / project
    auto.mkdir(parents=True, exist_ok=True)
    os.chown(auto, LAYHO.pw_uid, LAYHO.pw_gid); os.chmod(auto, 0o700)
    coordinator = auto / "coordinator.py"
    coordinator.write_bytes((Path(__file__).with_name("app_coordinator.py")).read_bytes())
    os.chmod(coordinator, 0o700); os.chown(coordinator, LAYHO.pw_uid, LAYHO.pw_gid)
    lane = auto / "delivery_lane.py"
    lane.write_bytes((Path(__file__).with_name("delivery_lane.py")).read_bytes())
    os.chmod(lane, 0o600); os.chown(lane, LAYHO.pw_uid, LAYHO.pw_gid)
    merge_source = runtime / "deploy/macci/merge_refresh.py"
    if not merge_source.is_file():
        merge_source = Path(args.source_root) / "deploy/macci/merge_refresh.py"
    if not merge_source.is_file():
        raise SystemExit("merge_refresh.py not found")
    merge_target = auto / "merge_refresh.py"
    merge_target.write_bytes(merge_source.read_bytes())
    os.chmod(merge_target, 0o600); os.chown(merge_target, LAYHO.pw_uid, LAYHO.pw_gid)
    coord_token = auto / "gitea.token"
    private_file(coord_token, gitea_token + "\n", owner=LAYHO)
    coord_label = "com.layho.base-agent.app-coordinator." + project
    coord_payload = {
        "Label": coord_label,
        "ProgramArguments": ["/opt/homebrew/bin/python3", str(coordinator),
                             "--repository", repository,
                             "--web", "http://127.0.0.1:3000",
                             "--token-file", str(coord_token),
                             "--merge-refresh", str(merge_target)],
        "EnvironmentVariables": {"HOME": "/Users/layho", "PATH": "/opt/homebrew/bin:/usr/bin:/bin",
                                 "TZ": "UTC", "NO_PROXY": "localhost,127.0.0.1,::1",
                                 "no_proxy": "localhost,127.0.0.1,::1"},
        "GroupName": "staff", "UserName": "layho", "RunAtLoad": True,
        "KeepAlive": True, "ThrottleInterval": 10,
        "StandardOutPath": str(Path("/Users/layho/Library/Logs") / (project + "-coordinator.log")),
        "StandardErrorPath": str(Path("/Users/layho/Library/Logs") / (project + "-coordinator.err.log")),
    }
    write_plist(coord_label, coord_payload)
    for label in (poll_label, project_label, coord_label):
        active = subprocess.run(["launchctl", "print", "system/" + label],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if active.returncode:
            raise SystemExit("app automation service is not registered: " + label)
    print(json.dumps({"project": project, "repository": repository,
                      "services": [poll_label, project_label, coord_label]}, sort_keys=True))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--repository", required=True)
    parser.add_argument("--project", required=True)
    parser.add_argument("--app-token-file", required=True)
    parser.add_argument("--gitea-token-file", required=True)
    parser.add_argument("--runtime", default=str(RUNTIME))
    parser.add_argument("--source-root", default=str(Path(__file__).resolve().parents[2]))
    args = parser.parse_args()
    if os.geteuid() != 0:
        raise SystemExit("must run as root")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", args.project):
        raise SystemExit("invalid project id")
    install(args)


if __name__ == "__main__":
    main()
