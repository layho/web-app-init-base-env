"""Optional app-init connection with an application-scoped host grant."""

from pathlib import Path
import os
import stat
import sys

from .client import RequestError, ServiceUnavailable, request

DEFAULT_SOCKET = Path("/private/var/db/base-agent/socket/service.sock" if sys.platform == "darwin"
                      else "/run/base-agent/service.sock")


def discover(meta, grant_file, socket=DEFAULT_SOCKET):
    """Return the authoritative registration for an existing host-issued grant."""
    if not socket.exists():
        return "unavailable", None
    try:
        details = grant_file.lstat()
    except FileNotFoundError:
        return "not_configured", None
    except OSError:
        return "invalid_grant", None
    if (not stat.S_ISREG(details.st_mode) or details.st_uid != os.geteuid()
            or details.st_mode & 0o077 or details.st_size > 80):
        return "invalid_grant", None
    try:
        token = grant_file.read_text(encoding="ascii").strip()
        identity = request(socket, "/v1/enroll", token=token, data={
            "repository": meta["repository"], "environment": meta.get("environment", "standalone"),
        })
    except ServiceUnavailable:
        return "unavailable", None
    except RequestError as error:
        return ("registration_mismatch" if error.status == 409 else "invalid_grant"), None
    except (OSError, UnicodeError):
        return "invalid_grant", None
    # Current app-init installs standalone applications. Explicit environment
    # metadata can opt into a registered dual-environment deployment later.
    if (identity["repository"] != meta["repository"].lower()
            or identity["environment"] != meta.get("environment", "standalone")):
        return "registration_mismatch", None
    return "registered", identity
