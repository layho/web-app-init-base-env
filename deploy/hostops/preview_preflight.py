"""Read-only Preview host observations for the W07 deployment preflight."""

import argparse
from dataclasses import asdict, dataclass
from http.client import HTTPConnection, HTTPException
import json
from pathlib import Path
import re
import subprocess
import sys


@dataclass(frozen=True)
class PreviewObservation:
    service_active: bool
    listener_healthy: bool
    running_sha: str | None


def _read_loopback_json(port: int, path: str):
    connection = HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        if response.status != 200:
            return {}
        body = response.read(65537)
        if len(body) > 65536:
            return {}
        payload = json.loads(body)
        return payload if isinstance(payload, dict) else {}
    except (OSError, HTTPException, ValueError):
        return {}
    finally:
        connection.close()


def _service_active(platform: str, root: Path) -> bool:
    if platform == "darwin":
        command = ["/bin/launchctl", "print", "system/com.layho.basepreview.web"]
        expression = r"^\s*working directory = (.+)$"
        active = r"^\s*state = running$"
    elif platform == "linux":
        command = [
            "/usr/bin/systemctl", "show", "basepreview-web.service", "--no-pager",
            "--property=ActiveState", "--property=WorkingDirectory",
        ]
        expression = r"^WorkingDirectory=(.+)$"
        active = r"^ActiveState=active$"
    else:
        return False
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, check=True, timeout=3,
            env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
        )
    except (OSError, subprocess.SubprocessError):
        return False
    directories = re.findall(expression, result.stdout, re.MULTILINE)
    if not re.search(active, result.stdout, re.MULTILINE):
        return False
    if directories == [str(root)]:
        return True
    if platform != "darwin" or directories != ["/"]:
        return False
    # The protected wrapper starts in / and only enters the Preview checkout
    # after dropping its privileges. Check the live PID's actual cwd.
    args = re.search(r"^\s*arguments = \{([^}]+)\}", result.stdout, re.MULTILINE)
    pids = re.findall(r"^\s*pid = ([1-9][0-9]*)$", result.stdout, re.MULTILINE)
    if (not args or args[1].split() != [
            "/usr/bin/python3", "-I", "/private/etc/basepreview/observer/preview-observer.py", "start-macos",
    ] or len(pids) != 1):
        return False
    try:
        process = subprocess.run(
            ["/usr/sbin/lsof", "-nP", "-a", "-p", pids[0], "-d", "cwd", "-Fn"],
            capture_output=True, text=True, check=True, timeout=3,
            env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return re.findall(r"^n(.+)$", process.stdout, re.MULTILINE) == [str(root)]


def observe_preview(root: Path) -> PreviewObservation:
    """Probe the fixed Preview web service and local listener, without credentials."""
    if not _service_active(sys.platform, root.resolve(strict=True)):
        return PreviewObservation(False, False, None)
    version = _read_loopback_json(18000, "/api/version")
    health = _read_loopback_json(18000, "/api/health")
    sha = version.get("running_sha")
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
        sha = None
    return PreviewObservation(True, health.get("status") == "ok", sha)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path, help="expected Preview working directory")
    args = parser.parse_args()
    try:
        observation = observe_preview(args.root)
    except OSError:
        parser.error("Preview working directory is unavailable")
    print(json.dumps(asdict(observation)))
    return 0 if observation.listener_healthy and observation.running_sha else 1


if __name__ == "__main__":
    raise SystemExit(main())
