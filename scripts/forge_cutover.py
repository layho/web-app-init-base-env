"""Plan and apply an exact, atomic fast-forward to an approved local Gitea repository."""

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from subprocess import DEVNULL, TimeoutExpired, run
import sys
from tempfile import TemporaryDirectory

from scripts.forge_migration import MigrationError, git, git_result, inventory


TARGET = re.compile(r"http://127\.0\.0\.1:3000/[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+\.git")
SHA = re.compile(r"[0-9a-f]{40}")
REF = re.compile(r"refs/heads/[A-Za-z0-9_./-]+|refs/tags/[A-Za-z0-9_./-]+")
ZERO = "0" * 40


def refname(ref):
    if not REF.fullmatch(ref) or len(ref) > 240:
        raise MigrationError("only explicit branch and tag refs may be transferred")
    return ref


def validate_change(source, ref, before, after):
    refname(ref)
    git(source, "check-ref-format", ref)
    if not SHA.fullmatch(after) or before is not None and not SHA.fullmatch(before):
        raise MigrationError("invalid or missing exact object")
    if before is not None and before != after and (
        ref.startswith("refs/tags/")
        or git_result(source, "merge-base", "--is-ancestor", before, after, allowed=(1,)).returncode
    ):
        raise MigrationError("target is not a fast-forward: " + ref)


def plan(source, target, url, refs):
    if not TARGET.fullmatch(url) or not refs or len(set(refs)) != len(refs):
        raise MigrationError("local Gitea target and unique explicit refs are required")
    old, new = inventory(source), inventory(target)
    if old["format"] != "sha1" or new["format"] != "sha1" or old["head"] != new["head"]:
        raise MigrationError("default branch or object format differs")
    records = {}
    for ref in sorted(refs):
        before, after = new["refs"].get(ref), old["refs"].get(ref)
        if after is None:
            raise MigrationError("explicit source ref is missing: " + refname(ref))
        validate_change(source, ref, before, after)
        records[ref] = {"before": before, "after": after}
    return {"schema": 1, "target": url, "default_ref": old["head"], "refs": records}


def pinned_plan(path, expected):
    content = path.read_bytes()
    if len(content) > 262144 or hashlib.sha256(content).hexdigest() != expected:
        raise MigrationError("plan SHA-256 mismatch")
    data = json.loads(content)
    if data["schema"] != 1 or not TARGET.fullmatch(data["target"]) or not data["refs"]:
        raise MigrationError("invalid pinned plan")
    return data


def read_credential(path, account):
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", account):
        raise MigrationError("invalid Gitea account")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, encoding="ascii") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise MigrationError("Gitea credential must be a private regular file")
        token = stream.read(129).strip()
    if not re.fullmatch(r"[a-fA-F0-9]{40}", token):
        raise MigrationError("invalid Gitea token")
    return "Authorization: Basic " + base64.b64encode(f"{account}:{token}".encode()).decode("ascii")


def guard(plan_path, digest, transport):
    """Git invokes this on the server-advertised old values before sending objects."""
    data = pinned_plan(plan_path, digest)
    expected = {ref: (row["after"], row["before"] or ZERO) for ref, row in data["refs"].items()
                if row["before"] != row["after"]}
    seen = {}
    for line in transport:
        _, new, ref, old = line.split()
        if ref in seen or expected.get(ref) != (new, old):
            raise MigrationError("target changed after preflight")
        seen[ref] = (new, old)
    if seen != expected:
        raise MigrationError("push does not match the approved plan")


def apply(source, plan_path, digest, credential, account):
    data = pinned_plan(plan_path, digest)
    source_refs = inventory(source)
    if source_refs["head"] != data["default_ref"]:
        raise MigrationError("source default ref changed")
    for ref, row in data["refs"].items():
        if source_refs["refs"].get(ref) != row["after"]:
            raise MigrationError("source ref changed: " + refname(ref))
        validate_change(source, ref, row["before"], row["after"])
    authorization = read_credential(credential, account)

    with TemporaryDirectory(prefix="v080-cutover.") as path:
        stage = Path(path)
        git(stage, "init", "--bare", "--object-format=sha1")
        for index, (ref, row) in enumerate(data["refs"].items()):
            private_ref = f"refs/staged/{index}"
            git(stage, "-c", "protocol.file.allow=always", "fetch", "--no-tags", str(source.resolve()),
                f"{ref}:{private_ref}")
            if git(stage, "rev-parse", private_ref).strip() != row["after"]:
                raise MigrationError("source ref changed during staging")
        hooks = stage / "hooks"
        hook = hooks / "pre-push"
        hook.write_text('#!/bin/sh\nexec "$CUTOVER_PYTHON" "$CUTOVER_SCRIPT" _guard "$CUTOVER_PLAN" "$CUTOVER_DIGEST"\n')
        hook.chmod(0o700)
        # The guard runs as a direct Python script. Import this checkout only.
        env = {
            "PATH": "/usr/bin:/bin", "HOME": str(stage), "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.extraHeader", "GIT_CONFIG_VALUE_0": authorization,
            "CUTOVER_PYTHON": sys.executable, "CUTOVER_SCRIPT": str(Path(__file__).resolve()),
            "CUTOVER_PLAN": str(plan_path.resolve()), "CUTOVER_DIGEST": digest,
        }

        def remote(*args):
            return run(["/usr/bin/git", "-C", str(stage), "-c", "http.proxy=", "-c", "http.followRedirects=false",
                        "-c", "protocol.allow=never", "-c", "protocol.http.allow=always",
                        "-c", "core.hooksPath=" + str(hooks), *args],
                       stdin=DEVNULL, capture_output=True, text=True, env=env, timeout=180)

        def read_target():
            observed = remote("ls-remote", "--symref", data["target"], "HEAD", *data["refs"])
            if observed.returncode:
                raise MigrationError("could not read approved Gitea target")
            values = {}
            default = None
            for line in observed.stdout.splitlines():
                value, ref = line.split("\t")
                if ref == "HEAD" and value.startswith("ref: "):
                    default = value.removeprefix("ref: ")
                elif ref in data["refs"] and SHA.fullmatch(value) and ref not in values:
                    values[ref] = value
            if default != data["default_ref"]:
                raise MigrationError("remote default ref differs from the plan")
            return {ref: values.get(ref) for ref in data["refs"]}

        before = {ref: row["before"] for ref, row in data["refs"].items()}
        after = {ref: row["after"] for ref, row in data["refs"].items()}
        observed = read_target()
        if observed == after:
            return {"state": "already_applied", "refs": after}
        if observed != before:
            raise MigrationError("target refs differ from the approved preflight")
        updates = [f"{sha}:{ref}" for ref, sha in after.items() if before[ref] != sha]
        try:
            pushed = remote("push", "--atomic", "--porcelain", data["target"], *updates)
            observed = read_target()
        except (OSError, ValueError, TimeoutExpired, MigrationError) as error:
            raise MigrationError("push result unknown; reconcile before attempting another update") from error
        if observed == after:
            return {"state": "applied", "refs": after}
        if observed != before or pushed.returncode == 0:
            raise MigrationError("push result inconsistent; reconcile before attempting another update")
        raise MigrationError("atomic push rejected; approved old refs verified unchanged")


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] == "_guard":
        guard(Path(argv[1]), argv[2], sys.stdin)
        return 0
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    prepare = commands.add_parser("plan")
    prepare.add_argument("source", type=Path)
    prepare.add_argument("target", type=Path)
    prepare.add_argument("url")
    prepare.add_argument("manifest", type=Path)
    prepare.add_argument("refs", nargs="+")
    execute = commands.add_parser("apply")
    execute.add_argument("source", type=Path)
    execute.add_argument("manifest", type=Path)
    execute.add_argument("sha256")
    execute.add_argument("credential", type=Path)
    execute.add_argument("account")
    args = parser.parse_args(argv)
    try:
        if args.command == "apply":
            result = apply(args.source, args.manifest, args.sha256, args.credential, args.account)
        else:
            content = json.dumps(plan(args.source, args.target, args.url, args.refs), sort_keys=True).encode()
            fd = os.open(args.manifest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            result = {"sha256": hashlib.sha256(content).hexdigest(), "manifest": str(args.manifest)}
    except (MigrationError, OSError, ValueError, TypeError, KeyError, TimeoutExpired) as error:
        print("forge cutover: " + str(error), file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
