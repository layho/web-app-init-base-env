"""Isolated W07 adapter entry.

Default deny is the absence of ``V060_JOINT_EXECUTE=isolated`` and a private
temporary root. The root is opened by file descriptor. This module does not
treat the text ``/tmp`` as proof of isolation.
"""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

from app.control_diagnostics.safe_io import UnsafePath, proc_fd_path, read_bounded, resolved_fd_path
from app.control_joint.root import temporary_root
from app.control_joint.safe_root import BoundRoot
from app.control_joint.w07_driver import IsolatedDeploy, public_line


def main(argv=None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    command = arguments[0] if arguments else "status"
    if os.environ.get("V060_JOINT_EXECUTE") != "isolated":
        print("BLOCKED: joint deploy adapter is not authorized", file=sys.stderr)
        return 2
    if command not in {"status", "plan", "record"}:
        print("BLOCKED: command is not in the isolated allowlist", file=sys.stderr)
        return 2
    caller = os.environ.get("V060_JOINT_CALLER") or "adapter"
    if command == "record" and caller not in {"adapter", "manage.sh"}:
        print("BLOCKED: caller is not in the isolated allowlist", file=sys.stderr)
        return 2
    checked = temporary_root()
    if not checked["ok"]:
        print("BLOCKED: " + checked["reason"], file=sys.stderr)
        return 2
    try:
        root = BoundRoot.open(checked["path"])
    except (UnsafePath, OSError):
        print("BLOCKED: control root is not a real temporary directory", file=sys.stderr)
        return 2
    try:
        if command == "status":
            return _status(root)
        child = root.mkdir("w07")
        try:
            drive = IsolatedDeploy(_checked_deploy_path(root.fd, child))
            try:
                if command == "plan":
                    result = drive.call("plan", "idem-w11-plan")
                    ok = result.state == "PLAN" and result.http == 200
                else:
                    result = drive.recover_unknown_switch()
                    ok = result.get("state") == "SAFE_FROZEN" and result.get("real_host") is False and result.get("switched_again") is False
            finally:
                drive.close()
        finally:
            os.close(child)
        if not ok:
            print("BLOCKED: isolated deploy machine did not reach a closed state", file=sys.stderr)
            return 2
        if command == "record":
            root.append_line("control-journal.tsv", public_line(result if isinstance(result, dict) else {"state": "PLAN", "code": None}, caller))
        sys.stdout.write(command + "\n")
        return 0
    except (UnsafePath, OSError):
        print("BLOCKED: isolated journal write was refused", file=sys.stderr)
        return 2
    finally:
        root.close()


def _checked_deploy_path(root_fd, child):
    """Reject unsafe pre-existing entries on both supported platforms.

    This is a preflight for a private, cooperating-user directory, not a
    defense against a malicious same-UID process changing paths afterwards.
    """
    info = os.fstat(child)
    location = Path(resolved_fd_path(child))
    if (info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700
            or location != Path(resolved_fd_path(root_fd)) / "w07"):
        raise UnsafePath("isolated deploy directory binding changed")

    def refuse_scan_error(error):
        raise UnsafePath("isolated deploy directory scan failed") from error

    for base, directories, files in os.walk(location, followlinks=False, onerror=refuse_scan_error):
        for name in directories + files:
            entry = (Path(base) / name).lstat()
            if (stat.S_ISLNK(entry.st_mode) or entry.st_uid != os.getuid()
                    or entry.st_mode & 0o022
                    or not (stat.S_ISDIR(entry.st_mode) or
                            (stat.S_ISREG(entry.st_mode) and entry.st_nlink == 1))):
                raise UnsafePath("unsafe isolated deploy entry")
    # Preserve the existing Linux descriptor-based path. On Darwin a native
    # path is needed because /dev/fd/N is not a traversable directory path.
    return location if sys.platform == "darwin" else Path(proc_fd_path(child))


def _status(root: BoundRoot) -> int:
    try:
        raw = read_bounded(root.fd, "control-journal.tsv", 262144)
    except FileNotFoundError:
        sys.stdout.write("journal-empty\n")
        return 0
    except UnsafePath:
        print("BLOCKED: control journal is not a private regular file", file=sys.stderr)
        return 2
    sys.stdout.buffer.write(raw)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
