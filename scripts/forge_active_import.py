"""Import selected open GitHub issues and pulls into a drained Gitea target."""

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys

from app.forge_provider import ForgeError
from scripts.forge_migration import (
    MigrationError, archive_pages, archive_provider, write_metadata,
)


REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
SHA = re.compile(r"[0-9a-f]{40}")


def read_plan(path, approved_sha):
    with path.open("rb") as stream:
        content = stream.read(1024 * 1024 + 1)
    if len(content) > 1024 * 1024 or hashlib.sha256(content).hexdigest() != approved_sha:
        raise MigrationError("active import plan SHA-256 mismatch")
    plan = json.loads(content)
    if (not isinstance(plan, dict) or plan["schema"] != 1 or not REPO.fullmatch(plan["source"])
            or not REPO.fullmatch(plan["target"]) or not isinstance(plan["items"], list)
            or not 1 <= len(plan["items"]) <= 50):
        raise MigrationError("invalid active import plan")
    seen = set()
    for item in plan["items"]:
        kind, number = item["kind"], item["number"]
        if (kind not in ("issue", "pull") or type(number) is not int or number < 1
                or (kind, number) in seen or not isinstance(item["title"], str)
                or not item["title"].strip() or len(item["title"]) > 256 or not isinstance(item["body"], str)
                or len(item["body"]) > 65000 or "<!-- c4-import:" in item["body"]):
            raise MigrationError("invalid or duplicate source item")
        seen.add((kind, number))
        if kind == "pull":
            for side in ("head", "base"):
                branch, sha = item[side]["ref"], item[side]["sha"]
                if not isinstance(branch, str) or not branch or not SHA.fullmatch(sha):
                    raise MigrationError("pull requires exact source and base refs")
            if item["head"]["ref"] == item["base"]["ref"]:
                raise MigrationError("pull cannot target its own branch")
    return plan


def validate_destination(provider, row, item, body):
    if row.get("title") != item["title"] or row.get("body") != body or row.get("state") != "open":
        raise MigrationError("existing destination marker does not match the approved open item")
    if item["kind"] == "pull":
        snapshot = provider.archive_pull(row["number"])
        for side in ("head", "base"):
            if (snapshot[side].get("repository") != provider.binding.repository
                    or any(snapshot[side].get(key) != item[side][key] for key in ("ref", "sha"))):
                raise MigrationError("existing destination pull candidate differs from the approved refs")


def import_active(plan_file, approved_sha, config, token, output):
    plan = read_plan(plan_file, approved_sha)
    # The authorized maintenance window has one writer. This also fences
    # concurrent invocations against the same on-disk cutoff manifest.
    lock_path = plan_file.resolve().with_suffix(".import.lock")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "r+b") as lock:
        info = os.fstat(lock.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.geteuid():
            raise MigrationError("unsafe active import lock")
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        provider = archive_provider(config, token, output)
        if (provider.binding.kind != "gitea" or provider.binding.loopback_origin != "http://127.0.0.1:3000"
                or provider.binding.repository != plan["target"]):
            raise MigrationError("configured Gitea target differs from the approved local repository")
        return execute(plan, provider, output, approved_sha, lock_path.with_suffix(".pending"))


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def execute(plan, provider, output, approved_sha, pending_path):
    if pending_path.is_symlink():
        raise MigrationError("unsafe pending import record")
    pages = archive_pages(provider)
    provider.repository()
    mapping = {"schema": 1, "source": plan["source"], "target": plan["target"], "plan_sha256": approved_sha,
               "issues": {}, "pulls": {}}
    for item in plan["items"]:
        kind, number = item["kind"], item["number"]
        resource = "issues" if kind == "issue" else "pulls"
        marker = f"<!-- c4-import: github/{plan['source']}/{kind}/{number} -->"
        body = (item["body"] + "\n\n" if item["body"] else "") + marker

        def matching():
            return [row for row in pages(resource)
                    if isinstance(row.get("body"), str) and row["body"].endswith(marker)
                    and (kind != "issue" or row.get("pull_request") is None)]

        rows = matching()
        pending = {"plan": approved_sha, "resource": resource, "number": number}
        if not rows:
            if pending_path.exists() or pending_path.is_symlink():
                raise MigrationError("previous import result is unknown; reconcile destination before retrying")
            if kind == "pull":
                for side in ("head", "base"):
                    # Resolve branches on the bound destination before any PR write.
                    if provider.archive_branch(item[side]["ref"]) != item[side]["sha"]:
                        raise MigrationError("Gitea branch has drifted before pull import")
            write_metadata(pending_path, pending)
            sync_directory(pending_path.parent)
            try:
                if kind == "issue":
                    created = provider.create_issue_once(item["title"], body).identity[-1]
                else:
                    created = provider.create_pull_once(head=item["head"]["ref"], base=item["base"]["ref"],
                                                    title=item["title"], body=body)
            except ForgeError as error:
                if error.outcome in {"not_sent", "rejected"}:
                    pending_path.unlink()
                    sync_directory(pending_path.parent)
                raise
            rows = matching()
            if len(rows) != 1 or rows[0]["number"] != created:
                raise MigrationError("created item has not been verified; reconcile before retrying")
        if len(rows) != 1:
            raise MigrationError("multiple destination records share a source marker")
        validate_destination(provider, rows[0], item, body)
        if pending_path.exists() and json.loads(pending_path.read_text(encoding="utf-8")) == pending:
            pending_path.unlink()
            sync_directory(pending_path.parent)
        mapping[resource][str(number)] = rows[0]["number"]
    if pending_path.exists() or pending_path.is_symlink():
        raise MigrationError("unresolved import checkpoint")
    return {"issues": len(mapping["issues"]), "pulls": len(mapping["pulls"]),
            "mapping_sha256": write_metadata(output, mapping)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan", type=Path)
    parser.add_argument("sha256")
    parser.add_argument("config", type=Path)
    parser.add_argument("token_file", type=Path)
    parser.add_argument("new_mapping", type=Path)
    args = parser.parse_args(argv)
    try:
        result = import_active(args.plan, args.sha256, args.config, args.token_file, args.new_mapping)
    except ForgeError as error:
        print(f"active import: {error.code} ({error.outcome}); inspect destination markers before retrying",
              file=sys.stderr)
        return 2
    except (OSError, TypeError, KeyError, ValueError, MigrationError) as error:
        print("active import: " + str(error), file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
