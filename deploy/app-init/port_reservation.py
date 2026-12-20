"""Port reservation registry for dual environments (W10-C).

Ports are reserved explicitly and atomically, never assumed from a plan
offset: a reservation is an exclusive file plus a bind probe so a planned
port that is already listening (or reserved by another application) is
reported as such instead of being claimed. Reservations are advisory state
owned by the maintenance root and always released with their application.
"""
from __future__ import annotations

import json
import os
import re
import socket
import stat
from pathlib import Path

PORT_MIN = 1024
PORT_MAX = 65535


class PortError(RuntimeError):
    pass


def registry(root):
    return Path(root) / "port-reservations"


def _entry(root, port):
    return registry(root) / f"{int(port)}.json"


def _private_directory(path):
    """Create or tighten one owned registry directory without following links."""
    path = Path(path)
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as error:
        raise PortError("unsafe reservation directory") from error
    try:
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise PortError("unsafe reservation directory")
        if info.st_mode & 0o077:
            os.fchmod(fd, 0o700)
        info = os.fstat(fd)
        if info.st_mode & 0o077:
            raise PortError("reservation directory permissions are not private")
    finally:
        os.close(fd)
    return path


def occupied(port):
    """True when something is already listening on the port."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind(("127.0.0.1", int(port)))
            return False
    except OSError:
        return True


def reservation(root, port):
    try:
        raw = _entry(root, port).read_bytes()
    except OSError:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


def reservation_matches(entry, app_label, environment):
    if not isinstance(entry, dict) or entry.get("environment") != environment:
        return False
    owner = entry.get("app")
    if owner == app_label:
        return True
    # Older Preview resume used the launchd label as the owner. Accept only
    # this exact alias of the generated application label on a Preview port.
    return (environment == "preview" and bool(re.fullmatch(r"com\.appinit\.[0-9a-f]{12}", app_label))
            and owner == app_label + ".preview")


def reserve(root, port, app_label, environment, *, now=None):
    """Atomically reserve one port for one application environment."""
    port = int(port)
    if not PORT_MIN <= port <= PORT_MAX:
        raise PortError("port out of range")
    if not isinstance(app_label, str) or not app_label:
        raise PortError("invalid application label")
    if environment not in ("main", "preview"):
        raise PortError("invalid environment")
    _private_directory(root)
    directory = _private_directory(registry(root))
    existing = reservation(root, port)
    if existing is not None:
        if reservation_matches(existing, app_label, environment):
            return existing
        raise PortError(f"port {port} is reserved by {existing.get('app')}/{existing.get('environment')}")
    if occupied(port):
        raise PortError(f"port {port} is already listening")
    payload = {"port": port, "app": app_label, "environment": environment,
               "reserved_at": int(now if now is not None else __import__("time").time())}
    staged = directory / f".{port}.staging"
    staged.write_text(json.dumps(payload, sort_keys=True))
    os.chmod(staged, 0o600)
    try:
        os.link(staged, _entry(root, port))
    except FileExistsError:
        staged.unlink(missing_ok=True)
        raise PortError(f"port {port} was reserved concurrently") from None
    finally:
        staged.unlink(missing_ok=True)
    return payload


def release(root, port, app_label, *, environment=None):
    existing = reservation(root, port)
    if existing is None:
        return False
    owned = (existing.get("app") == app_label if environment is None
             else reservation_matches(existing, app_label, environment))
    if not owned:
        raise PortError("refusing to release another application's reservation")
    _entry(root, port).unlink(missing_ok=True)
    return True


def inventory(root):
    directory = registry(root)
    if not directory.is_dir():
        return []
    items = []
    for path in sorted(directory.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            data = dict(data)
            data["listening"] = occupied(data.get("port", 0))
            items.append(data)
    return items
