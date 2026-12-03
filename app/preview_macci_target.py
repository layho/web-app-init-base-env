"""Read the administrator-pinned Preview/MacCI cross-UID target contract."""
import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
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
            return "unavailable"
        directory = (Path("/private/etc/basepreview/observer-state") if sys.platform == "darwin"
                     else Path("/run/basepreview-observer"))
        for part in (directory, *directory.parents):
            info = part.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
                return "unavailable"
        status = json.loads(_read_protected(directory / "status.json", 0, 1024))
        if (type(status["schema"]) is not int or status["schema"] != 1
                or status["host_id"] != target["host_id"] or type(status["checked_at"]) is not int
                or not 0 <= time.time() - status["checked_at"] <= 30
                or status["state"] not in {"busy", "probe-failed", "unverified", "verified"}):
            return "unavailable"
        return status["state"]
    except (OSError, ValueError, TypeError, KeyError):
        return "unavailable"


def stage_frontend(checkout, sha, target):
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise PreviewTargetError("invalid frontend candidate SHA")
    fields = subprocess.check_output(
        ["/usr/bin/git", "-C", str(checkout), "show", "-s", "--format=%H %P %T", sha],
        text=True, timeout=15,
    ).split()
    if len(fields) != 4 or fields[0] != sha:
        raise PreviewTargetError("candidate must be the exact integration commit")
    merge, base, head, tree = fields
    expected = {"merge": merge, "base": base, "head": head, "tree": tree}
    owner = target["reader_uid"]
    results = checked_result_dir(target)
    directory = results / "frontend" / sha
    for part in (directory.parent, directory):
        info = part.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != owner or info.st_mode & 0o022:
            raise PreviewTargetError("unsafe MacCI frontend artifact directory")

    def read_asset(path, cap):
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as source:
            info = os.fstat(source.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != owner or info.st_mode & 0o022
                    or info.st_nlink != 1 or info.st_size > cap):
                raise PreviewTargetError("unsafe MacCI frontend artifact file")
            data = source.read(cap + 1)
        if len(data) > cap:
            raise PreviewTargetError("oversize MacCI frontend artifact file")
        return data

    manifest = json.loads(read_asset(directory / "manifest.json", 131072))
    if not isinstance(manifest, dict) or set(manifest) != {"candidate", "files"} or manifest["candidate"] != expected:
        raise PreviewTargetError("MacCI frontend artifact does not match the candidate")
    files = manifest["files"]
    if (not isinstance(files, dict) or not 2 <= len(files) <= 512
            or not {"index.html", "build-sha.txt"} <= files.keys()):
        raise PreviewTargetError("invalid MacCI frontend manifest")
    output = checkout / "frontend"
    if output.resolve(strict=True) != output or os.path.lexists(output / "dist.next"):
        raise PreviewTargetError("frontend staging directory is unavailable")
    left = 32 * 1024 * 1024
    with TemporaryDirectory(prefix=".dist-", dir=output) as folder:
        staged = Path(folder) / "frontend"
        staged.mkdir(mode=0o700)
        for name, digest in files.items():
            relative = PurePosixPath(name)
            if (relative.is_absolute() or not relative.parts or str(relative) != name
                    or any(part.startswith(".") for part in relative.parts)
                    or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)):
                raise PreviewTargetError("invalid MacCI asset path or digest")
            source = directory / "dist" / name
            if source.parent.resolve(strict=True) != source.parent:
                raise PreviewTargetError("MacCI asset path uses a symlink")
            data = read_asset(source, left)
            left -= len(data)
            if hashlib.sha256(data).hexdigest() != digest:
                raise PreviewTargetError("MacCI asset digest mismatch")
            if name == "build-sha.txt" and data != (sha + "\n").encode("ascii"):
                raise PreviewTargetError("wrong MacCI frontend version marker")
            destination = staged / name
            destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with destination.open("xb") as stream:
                stream.write(data)
        staged.rename(output / "dist.next")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--print-evidence-log", metavar="CHECKOUT")
    action.add_argument("--stage-frontend", nargs=2, metavar=("CHECKOUT", "SHA"))
    args = parser.parse_args(argv)
    target = read_target(role="service")
    checkout = Path(args.print_evidence_log or args.stage_frontend[0]).resolve(strict=True)
    if checkout != Path(target["checkout"]) or Path.cwd().resolve() != checkout:
        raise SystemExit("Preview MacCI target checkout mismatch")
    if args.stage_frontend:
        stage_frontend(checkout, args.stage_frontend[1], target)
    else:
        print(checked_evidence_dir(target) / "operations.tsv")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
