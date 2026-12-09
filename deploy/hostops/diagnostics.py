"""HostOps phase 1: local, read-only, bounded diagnostics.

No network listener, credentials, shell, or service mutation. Transport and
installation are separate reviewed phases.
"""
import argparse
import json
import os
import platform
import re
import shutil
import stat
import subprocess
from datetime import datetime, timezone

SERVICES = {
    "web": "com.layho.basepreview.web",
    "tunnel": "com.cloudflare.cloudflared",
    "macci.preview": "com.layho.delivery.preview-merge",
    "macci.publish": "com.layho.delivery.main-publish",
    "macci.receipts": "com.layho.delivery.receipts",
}
# The second name is the retired launchd label. Inventory accepts either so a
# rename does not report a running coordinator as missing.
SERVICE_ALIASES = {
    "macci.preview": ("com.layho.delivery.preview-merge", "com.layho.macci-preview-merge"),
    "macci.publish": ("com.layho.delivery.main-publish", "com.layho.macci-main-publish"),
    "macci.receipts": ("com.layho.delivery.receipts", "com.layho.macci-receipt-delivery"),
}
# runtime.status reads the staff status files from the poller and project bridge.
# It does not start a service, call sudo, or accept a path.
OPERATIONS = frozenset({"host.health", "service.inventory", "agent.snapshot", "runtime.status"})
_STATUS_DROP = {"text", "body", "token", "password", "secret", "authorization",
                "cookie", "note", "prompt", "progress", "progress_summary",
                "summary", "repair", "instruction"}
_STATUS_MAX = 48_000


def health():
    try:
        total, used, free = shutil.disk_usage(os.path.expanduser("~"))
        disk = {"total_bytes": total, "used_bytes": used, "free_bytes": free}
    except OSError:
        disk = None
    return {
        "system": platform.system(),
        "architecture": platform.machine(),
        "disk": disk,
        "cpu_percent": None,
        "memory_percent": None,
    }


def services():
    if platform.system() != "Darwin":
        return [{"service_id": key, "state": "unsupported"} for key in SERVICES]
    # launchctl list returns a compact PID/status/label table. Do not expose
    # launchctl print output (which may include process environment values).
    try:
        result = subprocess.run(
            ["/bin/launchctl", "list"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, timeout=5, check=False,
            env={"PATH": "/usr/bin:/bin", "HOME": os.path.expanduser("~")},
        )
        if result.returncode != 0 or len(result.stdout) > 262144:
            raise ValueError("inventory unavailable")
    except (OSError, subprocess.SubprocessError, ValueError):
        return [{"service_id": key, "state": "unknown"} for key in SERVICES]
    alias_of = {}
    for key, label in SERVICES.items():
        for name in SERVICE_ALIASES.get(key, (label,)):
            alias_of.setdefault(name, key)
    rows = {}
    for line in result.stdout.splitlines():
        fields = line.split()
        if len(fields) == 3 and fields[2] in alias_of:
            pid, status, label = fields
            if re.fullmatch(r"(?:-|[0-9]{1,10})", pid) and re.fullmatch(r"-?[0-9]{1,10}", status):
                key = alias_of[label]
                # Prefer the current label when the retired plist is also loaded.
                if key not in rows or label == SERVICES[key]:
                    rows[key] = (pid, int(status))
    output = []
    for key, label in SERVICES.items():
        row = rows.get(key)
        if row is None:
            state = "not_visible"
        elif row[0] != "-":
            state = "running"
        elif row[1] == 0:
            state = "loaded_idle"
        else:
            state = "last_exit_failed"
        output.append({"service_id": key, "state": state,
                       "last_exit_code": row[1] if row else None})
    return output


def _status_root():
    raw = os.environ.get("APP_RUNTIME_STATUS_DIR", "").strip()
    return raw or "/Users/Shared/base-agent-runtime-status"


def _redact_status(value, depth=0):
    # Match the writer: repository, handoff, documents, then the sha256 field.
    if depth > 8:
        return None
    if isinstance(value, dict):
        cleaned = {}
        for key, item in value.items():
            if not isinstance(key, str) or key.lower() in _STATUS_DROP:
                continue
            cleaned[key] = _redact_status(item, depth + 1)
        return cleaned
    if isinstance(value, list):
        return [_redact_status(item, depth + 1) for item in value[:40]]
    if isinstance(value, str):
        return value if len(value) <= 240 else None
    if type(value) is int or type(value) is bool or value is None:
        return value
    return None


def _read_status_document(path):
    try:
        info = os.lstat(path)
    except OSError:
        return None
    mode = stat.S_IMODE(info.st_mode)
    if (not stat.S_ISREG(info.st_mode) or mode & 0o007 or not mode & 0o040
            or info.st_size > _STATUS_MAX):
        return None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        data = os.read(fd, _STATUS_MAX + 1)
    finally:
        os.close(fd)
    if len(data) > _STATUS_MAX:
        return None
    try:
        parsed = json.loads(data.decode("ascii"))
    except (UnicodeError, json.JSONDecodeError):
        return None
    parsed = _redact_status(parsed)
    if not isinstance(parsed, dict) or parsed.get("schema") != 1:
        return None
    return parsed


def runtime_status():
    """Read poll.json and project.json. Missing files stay unavailable."""
    root = _status_root()
    empty = {"available": False, "poll": None, "project": None}
    try:
        if not os.path.isabs(root):
            return empty
        info = os.lstat(root)
    except OSError:
        return empty
    if not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) & 0o002:
        return empty
    if not os.access(root, os.R_OK | os.X_OK):
        return empty
    return {
        "available": True,
        "poll": _read_status_document(os.path.join(root, "poll.json")),
        "project": _read_status_document(os.path.join(root, "project.json")),
    }


def execute(operation, parameters):
    if not isinstance(operation, str) or operation not in OPERATIONS:
        raise ValueError("unsupported operation")
    if not isinstance(parameters, dict) or parameters:
        raise ValueError("operation accepts no parameters")
    if operation == "host.health":
        payload = health()
    elif operation == "service.inventory":
        payload = services()
    elif operation == "runtime.status":
        payload = runtime_status()
    else:
        payload = {"health": health(), "services": services(),
                   "capabilities": sorted(OPERATIONS), "transport": "local_only"}
    return {"schema": 1, "operation": operation,
            "observed_at": datetime.now(timezone.utc).isoformat(),
            "result": payload}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=sorted(OPERATIONS))
    args = parser.parse_args()
    print(json.dumps(execute(args.operation, {}), ensure_ascii=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
