"""Back up and restore attachment bytes downloaded into a private staging directory."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
from tempfile import NamedTemporaryFile


IDENTIFIER = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,95}")
SHA256 = re.compile(r"[a-f0-9]{64}")
ORIGIN = re.compile(r"[A-Za-z0-9:/_.-]{1,512}")
MANIFEST = "manifest.json"


def load_manifest(path, *, expected=None):
    with path.open("rb") as stream:
        payload = stream.read(4 * 1024 * 1024 + 1)
    if len(payload) > 4 * 1024 * 1024:
        raise ValueError("attachment manifest exceeds size limit")
    if expected is not None and hashlib.sha256(payload).hexdigest() != expected:
        raise ValueError("attachment archive manifest SHA-256 mismatch")
    record = json.loads(payload)
    if not isinstance(record, dict) or record.get("schema") != 1 or not isinstance(record.get("attachments"), list):
        raise ValueError("invalid attachment manifest")
    if len(record["attachments"]) > 4096:
        raise ValueError("too many attachments for one archive")
    seen = set()
    attachments = []
    for row in record["attachments"]:
        if not isinstance(row, dict):
            raise ValueError("invalid attachment record")
        ident, size, digest = (row.get(key) for key in ("id", "size", "sha256"))
        origin = row.get("origin")
        if (not isinstance(ident, str) or not IDENTIFIER.fullmatch(ident) or ident in seen
                or type(size) is not int or size < 0
                or not isinstance(origin, str) or not ORIGIN.fullmatch(origin)
                or (expected is not None or digest is not None)
                and (not isinstance(digest, str) or not SHA256.fullmatch(digest))):
            raise ValueError("invalid or duplicate attachment identity, length or digest")
        seen.add(ident)
        attachments.append({"id": ident, "origin": origin, "size": size, "sha256": digest})
    return attachments


def copy_attachments(source, destination, attachments):
    destination.mkdir(mode=0o700)
    root = os.open(source, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for item in attachments:
            ident, size = item["id"], item["size"]
            fd = os.open(ident, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root)
            with os.fdopen(fd, "rb") as stream, NamedTemporaryFile(dir=destination) as target:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_size != size:
                    raise ValueError(f"attachment {ident} is not a regular file of the declared size")
                h = hashlib.sha256()
                remaining = size
                while remaining:
                    data = stream.read(min(remaining, 1024 * 1024))
                    if not data:
                        raise ValueError(f"attachment {ident} was truncated")
                    h.update(data)
                    target.write(data)
                    remaining -= len(data)
                digest = h.hexdigest()
                if stream.read(1) or item["sha256"] not in (None, digest):
                    raise ValueError(f"attachment {ident} failed SHA-256 or length verification")
                target.flush()
                os.fsync(target.fileno())
                os.link(target.name, destination / ident)
                item["sha256"] = digest
    finally:
        os.close(root)


def backup(manifest, source, archive):
    attachments = load_manifest(manifest)
    archive.mkdir(mode=0o700)
    copy_attachments(source, archive / "objects", attachments)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=archive) as target:
        json.dump({"schema": 1, "attachments": attachments}, target, sort_keys=True)
        target.flush()
        os.fsync(target.fileno())
        os.link(target.name, archive / MANIFEST)
    return summary(attachments) | {"manifest_sha256": hashlib.sha256((archive / MANIFEST).read_bytes()).hexdigest()}


def restore(archive, destination, expected_sha256):
    manifest = archive / MANIFEST
    if not stat.S_ISREG(manifest.lstat().st_mode):
        raise ValueError("attachment archive requires a regular manifest")
    if not SHA256.fullmatch(expected_sha256):
        raise ValueError("invalid expected manifest SHA-256")
    attachments = load_manifest(manifest, expected=expected_sha256)
    copy_attachments(archive / "objects", destination, attachments)
    return summary(attachments)


def summary(attachments):
    return {"attachments": len(attachments), "bytes": sum(row["size"] for row in attachments)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, fields in (("backup", ("manifest", "source", "archive")),
                         ("restore", ("archive", "destination", "expected_sha256"))):
        command = commands.add_parser(name)
        command.set_defaults(fields=fields)
        for field in fields:
            command.add_argument(field, type=str if field == "expected_sha256" else Path)
    args = parser.parse_args(argv)
    action = backup if args.command == "backup" else restore
    try:
        result = action(*(getattr(args, field) for field in args.fields))
    except (ValueError, OSError) as error:
        print("attachment archive: " + str(error), file=sys.stderr)
        return 2
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
