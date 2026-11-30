"""Read the administrator-pinned Preview/MacCI cross-UID target contract."""
import argparse
import json
import os
from pathlib import Path
import re
import stat
import sys
import time


CONFIG = Path("/etc/basepreview/macci-target.json")
REPOSITORY = "layho/web-app-init-base-env"
ROOT_UID = 0


class PreviewTargetError(ValueError):
    pass


def _canonical_absolute(value):
    return (isinstance(value, str) and value.startswith("/")
            and ".." not in Path(value).parts and str(Path(value)) == value)


def _read_protected(path, owner, limit):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != owner
                or info.st_nlink != 1 or info.st_mode & 0o222 or info.st_size > limit):
            raise PreviewTargetError("Preview MacCI target must be a protected administrator file")
        return stream.read(limit + 1)


def read_target(*, role=None, config_path=None, root_uid=None):
    """Read a root-owned immutable target file; never accept request overrides."""
    path = Path(config_path or CONFIG)
    root_uid = ROOT_UID if root_uid is None else root_uid
    try:
        parent = path.parent.resolve(strict=True)
        for directory in (parent, *parent.parents):
            info = directory.stat()
            if info.st_uid != root_uid or info.st_mode & 0o022:
                raise PreviewTargetError("Preview MacCI target directory is not administrator-controlled")
        raw = _read_protected(parent / path.name, root_uid, 4096)
    except PreviewTargetError:
        raise
    except (OSError, ValueError) as exc:
        raise PreviewTargetError("Preview MacCI target is unavailable") from exc
    if len(raw) > 4096:
        raise PreviewTargetError("Preview MacCI target exceeds its size limit")
    try:
        data = json.loads(raw)
    except (UnicodeError, ValueError) as exc:
        raise PreviewTargetError("Preview MacCI target is invalid") from exc
    fields = {"schema", "repository", "environment", "host_id", "service_uid",
              "reader_uid", "checkout", "evidence_dir", "result_dir"}
    if (not isinstance(data, dict) or set(data) != fields or type(data["schema"]) is not int
            or data["schema"] != 1 or data["repository"] != REPOSITORY
            or data["environment"] != "preview"
            or not isinstance(data["host_id"], str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}", data["host_id"])
            or type(data["service_uid"]) is not int or data["service_uid"] <= 0
            or type(data["reader_uid"]) is not int or data["reader_uid"] <= 0
            or not _canonical_absolute(data["checkout"])
            or not _canonical_absolute(data["evidence_dir"])
            or not _canonical_absolute(data["result_dir"])):
        raise PreviewTargetError("Preview MacCI target fields are invalid")
    try:
        local_host_id = _read_protected(parent / "host-id", root_uid, 97).decode("ascii").strip()
    except (OSError, ValueError) as exc:
        raise PreviewTargetError("Local Preview host identity is unavailable") from exc
    if local_host_id != data["host_id"]:
        raise PreviewTargetError("Preview MacCI target is bound to another host")
    if role == "service" and os.getuid() != data["service_uid"]:
        raise PreviewTargetError("Preview MacCI target is bound to another service UID")
    if role == "reader" and os.getuid() != data["reader_uid"]:
        raise PreviewTargetError("Preview MacCI target is bound to another reader UID")
    if role not in (None, "service", "reader"):
        raise PreviewTargetError("Unknown Preview MacCI target role")
    return data


def checked_evidence_dir(data):
    path = Path(data["evidence_dir"])
    try:
        if path.resolve(strict=True) != path:
            raise PreviewTargetError("Preview evidence path must not use symlinks")
        info = path.lstat()
    except PreviewTargetError:
        raise
    except OSError as exc:
        raise PreviewTargetError("Preview evidence directory is unavailable") from exc
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != data["service_uid"]
            or info.st_mode & 0o022):
        raise PreviewTargetError("Preview evidence directory ownership is unsafe")
    return path


def checked_result_dir(data):
    path = Path(data["result_dir"])
    try:
        if path.resolve(strict=True) != path:
            raise PreviewTargetError("MacCI result path must not use symlinks")
        info = path.lstat()
    except PreviewTargetError:
        raise
    except OSError as exc:
        raise PreviewTargetError("MacCI result directory is unavailable") from exc
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != data["reader_uid"]
            or info.st_mode & 0o022):
        raise PreviewTargetError("MacCI result directory ownership is unsafe")
    return path


def rollback_observer_status():
    if os.getenv("APP_BASE_PREVIEW") != "1":
        return None
    try:
        target = read_target(role="service")
        if Path(target["checkout"]) != Path(__file__).resolve().parents[1]:
            return {"state": "unavailable", "checked_at": None}
        directory = (Path("/private/etc/basepreview/observer-state") if sys.platform == "darwin"
                     else Path("/run/basepreview-observer"))
        for part in (directory, *directory.parents):
            info = part.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
                return {"state": "unavailable", "checked_at": None}
        status = json.loads(_read_protected(directory / "status.json", 0, 1024))
        if (type(status["schema"]) is not int or status["schema"] != 1
                or status["host_id"] != target["host_id"] or type(status["checked_at"]) is not int
                or not 0 <= time.time() - status["checked_at"] <= 30
                or status["state"] not in {"busy", "probe-failed", "unverified", "verified"}):
            return {"state": "unavailable", "checked_at": None}
        return {"state": status["state"], "checked_at": status["checked_at"]}
    except (OSError, ValueError, TypeError, KeyError):
        return {"state": "unavailable", "checked_at": None}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--print-evidence-log", metavar="CHECKOUT")
    args = parser.parse_args(argv)
    if not args.print_evidence_log:
        parser.error("--print-evidence-log is required")
    target = read_target(role="service")
    checkout = Path(args.print_evidence_log).resolve(strict=True)
    if checkout != Path(target["checkout"]) or Path.cwd().resolve() != checkout:
        raise SystemExit("Preview MacCI target checkout mismatch")
    print(checked_evidence_dir(target) / "operations.tsv")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
