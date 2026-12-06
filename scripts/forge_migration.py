"""Read, back up and verify Git data before moving a repository's authority."""

import argparse
from contextlib import ExitStack, contextmanager
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import re
import stat
import sys
from tempfile import NamedTemporaryFile, TemporaryFile

from app.platform_adapter import CommandFailure, run


BUNDLE = "repository.bundle"
MANIFEST = "manifest.json"
OBJECT_ID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
LFS_POINTER = re.compile(
    rb"version https://(?:git-lfs|hawser)\.github\.com/spec/v1\n"
    rb"(?:ext-[a-z0-9.-]+ [^\x00\r\n]+\n)*"
    rb"oid sha256:([a-f0-9]{64})\nsize (0|[1-9][0-9]{0,18})\n"
)


class MigrationError(RuntimeError):
    pass


def git(folder, *args):
    return git_result(folder, *args).stdout


def git_result(folder, *args, allowed=(), input_file=None, text=True):
    command = ["git", "-c", "core.hooksPath=/dev/null", "-C", str(folder), *args]
    env = {key: os.environ[key] for key in ("PATH", "HOME", "TMPDIR") if key in os.environ}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0",
               GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1", LANG="C")
    try:
        options = {"stdin": input_file} if input_file is not None else {}
        result = run(command, env=env, timeout=240, check=False, text=text, **options)
    except CommandFailure:
        raise MigrationError("git operation failed: " + args[0]) from None
    if result.returncode != 0 and result.returncode not in allowed:
        raise MigrationError("git operation failed: " + args[0])
    return result


def refs_from(text):
    refs = {}
    for line in text.splitlines():
        sha, separator, ref = line.partition(" ")
        if ref == "HEAD":
            continue
        if not separator or not ref.startswith("refs/") or not OBJECT_ID.fullmatch(sha) or ref in refs:
            raise MigrationError("invalid or ambiguous ref inventory")
        refs[ref] = sha
    return refs


def inventory(repo):
    if git(repo, "rev-parse", "--is-bare-repository").strip() != "true":
        raise MigrationError("requires an independent bare mirror")
    if git(repo, "rev-parse", "--is-shallow-repository").strip() != "false":
        raise MigrationError("shallow mirror cannot prove complete history")
    if (repo / "objects/info/alternates").exists() or any((repo / "objects/pack").glob("*.promisor")):
        raise MigrationError("mirror must contain its own complete objects")
    return {
        "head": git(repo, "symbolic-ref", "HEAD").strip(),
        "format": git(repo, "rev-parse", "--show-object-format").strip(),
        "refs": refs_from(git(repo, "for-each-ref", "--format=%(objectname) %(refname)", "refs/")),
    }


def checksum(file):
    with file.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def compare(source, target):
    old, new = inventory(source), inventory(target)
    diffs = {
        ref: {"source": old["refs"].get(ref), "target": new["refs"].get(ref)}
        for ref in sorted(old["refs"].keys() | new["refs"].keys())
        if old["refs"].get(ref) != new["refs"].get(ref)
    }
    return {"equal": old == new, "source_head": old["head"], "target_head": new["head"],
            "source_format": old["format"], "target_format": new["format"], "different_refs": diffs}


def plan_refs(source, target):
    """Classify ref drift offline; never prepare a force push or rewrite a tag."""
    result = compare(source, target)
    changes = []
    same_format = result["source_format"] == result["target_format"]
    for ref, versions in result["different_refs"].items():
        wanted, current = versions["source"], versions["target"]
        if wanted is None:
            action = "preserve_target"
        elif not ref.startswith(("refs/heads/", "refs/tags/")):
            action = "archive_only"
        elif not same_format:
            action = "blocked_object_format"
        elif current is None:
            action = "create"
        elif ref.startswith("refs/tags/"):
            action = "blocked_changed_tag"
        elif git_result(source, "cat-file", "-e", current + "^{commit}", allowed=(128,)).returncode != 0:
            action = "blocked_unverified_ancestry"
        elif git_result(source, "merge-base", "--is-ancestor", current, wanted, allowed=(1,)).returncode == 0:
            action = "fast_forward"
        else:
            action = "blocked_divergent"
        changes.append({"ref": ref, **versions, "action": action})
    return {"equal": result["equal"], "source_head": result["source_head"], "target_head": result["target_head"],
            "same_object_format": same_format, "actions": changes,
            "blocked": (not same_format or result["source_head"] != result["target_head"]
                        or any(row["action"].startswith("blocked_") for row in changes))}


def backup(repo, destination):
    original = inventory(repo)
    if not original["refs"] or original["head"] not in original["refs"]:
        raise MigrationError("mirror has no usable default branch")
    git(repo, "fsck", "--full", "--no-dangling")
    destination.mkdir(mode=0o700)
    bundle = (destination / BUNDLE).resolve()
    git(repo, "bundle", "create", str(bundle), "--all")
    bundle.chmod(0o600)
    if (refs_from(git(repo, "bundle", "list-heads", str(bundle))) != original["refs"]
            or inventory(repo) != original):
        raise MigrationError("source refs moved during backup; incomplete backup has no manifest")
    record = {"schema": 1, "git": original, "bundle_sha256": checksum(bundle)}
    with (destination / MANIFEST).open("x", encoding="utf-8") as stream:
        os.fchmod(stream.fileno(), 0o600)
        json.dump(record, stream, sort_keys=True, indent=2)
        stream.write("\n")
    return record


def verify(directory):
    bundle = directory / BUNDLE
    manifest = directory / MANIFEST
    if not directory.is_dir() or any(path.is_symlink() or not path.is_file() for path in (bundle, manifest)):
        raise MigrationError("backup bundle and manifest must be regular files")
    record = json.loads(manifest.read_text(encoding="utf-8"))
    if not isinstance(record, dict) or record.get("schema") != 1 or checksum(bundle) != record.get("bundle_sha256"):
        raise MigrationError("backup checksum or schema mismatch")
    saved = record.get("git")
    if (not isinstance(saved, dict) or not isinstance(saved.get("refs"), dict)
            or saved.get("format") not in {"sha1", "sha256"} or not isinstance(saved.get("head"), str)
            or not saved["head"].startswith("refs/heads/") or saved["head"] not in saved["refs"]
            or refs_from(git(directory, "bundle", "list-heads", str(bundle.resolve()))) != saved["refs"]):
        raise MigrationError("backup ref inventory mismatch")
    return record


def restore(directory, destination):
    record = verify(directory)
    saved = record["git"]
    destination.mkdir(mode=0o700)
    git(destination, "init", "--bare", "--object-format=" + saved["format"])
    bundle = str((directory / BUNDLE).resolve())
    git(destination, "bundle", "verify", bundle)
    git(destination, "fetch", "--no-tags", bundle, "refs/*:refs/*")
    git(destination, "symbolic-ref", "HEAD", saved["head"])
    git(destination, "fsck", "--full", "--no-dangling")
    if inventory(destination) != saved:
        raise MigrationError("restored refs differ from the backup inventory")
    return {"restored": True, "refs": len(saved["refs"]), "bundle_sha256": record["bundle_sha256"]}


def objects_batch(repo, objects, mode):
    with TemporaryFile() as stream:
        for oid in objects:
            if not OBJECT_ID.fullmatch(oid):
                raise MigrationError("invalid object ID in mirror inventory")
            stream.write(oid.encode("ascii") + b"\n")
        stream.seek(0)
        return git_result(repo, "cat-file", mode, input_file=stream, text=False).stdout


def lfs_inventory(repo):
    """Read every reachable small Git blob without executing repository filters."""
    snapshot = inventory(repo)
    objects = git(repo, "rev-list", "--objects", "--all", "--no-object-names").splitlines()
    listed = objects_batch(repo, objects, "--batch-check")
    small = []
    for row in listed.decode("ascii").splitlines():
        fields = row.split()
        if len(fields) != 3 or not fields[2].isdecimal():
            raise MigrationError("mirror contains a missing or invalid Git object")
        oid, kind, size = fields
        if kind == "blob" and 0 < int(size) < 1024:
            small.append(oid)
    result = {}
    for start in range(0, len(small), 512):
        group = small[start:start + 512]
        data = BytesIO(objects_batch(repo, group, "--batch"))
        for oid in group:
            fields = data.readline().split()
            if (len(fields) != 3 or fields[0] != oid.encode("ascii") or fields[1] != b"blob"
                    or not fields[2].isdigit() or not 0 < int(fields[2]) < 1024):
                raise MigrationError("invalid Git blob stream")
            size = int(fields[2])
            payload = data.read(size)
            if len(payload) != size or data.read(1) != b"\n":
                raise MigrationError("truncated Git blob stream")
            if payload.startswith((b"version https://git-lfs.github.com/spec/",
                                   b"version https://hawser.github.com/spec/")):
                pointer = LFS_POINTER.fullmatch(payload)
                if not pointer:
                    raise MigrationError("invalid or unsupported LFS pointer")
                digest, length = pointer[1].decode("ascii"), int(pointer[2])
                if digest in result and result[digest] != length:
                    raise MigrationError("conflicting LFS lengths for the same object")
                result[digest] = length
        if data.read(1):
            raise MigrationError("unexpected Git blob stream excess")
    if inventory(repo) != snapshot:
        raise MigrationError("mirror refs moved during LFS inventory")
    return {"schema": 1, "git": snapshot, "objects": dict(sorted(result.items()))}


@contextmanager
def open_lfs_object(store, oid):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as stack:
        root = os.open(store, flags)
        stack.callback(os.close, root)
        for part in (oid[:2], oid[2:4]):
            root = os.open(part, flags, dir_fd=root)
            stack.callback(os.close, root)
        fd = os.open(oid, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise MigrationError("LFS object must be a regular file")
            yield stream, info.st_size


def copy_lfs_objects(source_store, destination_store, objects):
    destination_store.mkdir(mode=0o700)
    for oid, size in objects.items():
        digest = hashlib.sha256()
        destination = destination_store / oid[:2] / oid[2:4] / oid
        destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            with open_lfs_object(source_store, oid) as (source, actual_size):
                if actual_size != size:
                    raise MigrationError("LFS object size mismatch: " + oid)
                with NamedTemporaryFile(dir=destination.parent) as target:
                    remaining = size
                    while remaining:
                        data = source.read(min(remaining, 1024 * 1024))
                        if not data:
                            raise MigrationError("LFS object truncated: " + oid)
                        target.write(data)
                        digest.update(data)
                        remaining -= len(data)
                    if source.read(1) or digest.hexdigest() != oid:
                        raise MigrationError("LFS object SHA-256 mismatch: " + oid)
                    target.flush()
                    os.link(target.name, destination)
        except OSError:
            raise MigrationError("LFS object unreadable: " + oid) from None


def lfs_backup(repo, store, directory):
    record = lfs_inventory(repo)
    directory.mkdir(mode=0o700)
    copy_lfs_objects(store, directory / "objects", record["objects"])
    if inventory(repo) != record["git"]:
        raise MigrationError("mirror refs moved during LFS backup")
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory) as stream:
        json.dump(record, stream, sort_keys=True)
        stream.flush()
        os.link(stream.name, directory / MANIFEST)
    return {"objects": len(record["objects"]), "bytes": sum(record["objects"].values())}


def lfs_restore(repo, directory, destination):
    manifest = directory / MANIFEST
    if manifest.is_symlink() or not manifest.is_file():
        raise MigrationError("LFS archive requires a complete manifest")
    record = json.loads(manifest.read_text(encoding="utf-8"))
    expected = lfs_inventory(repo)
    if record != expected or any(type(size) is not int for size in record["objects"].values()):
        raise MigrationError("LFS archive manifest does not match mirror")
    objects = expected["objects"]
    copy_lfs_objects(directory / "objects", destination, objects)
    if inventory(repo) != expected["git"]:
        raise MigrationError("mirror refs moved during LFS restore")
    return {"restored": True, "objects": len(objects), "bytes": sum(objects.values())}


def archive_provider(config, token_file, output):
    from app.forge_provider import Binding, Credential, ForgeProvider

    if output.exists() or output.is_symlink():
        raise MigrationError("metadata archive already exists")
    binding = Binding(**json.loads(config.read_text(encoding="utf-8")))
    fd = os.open(token_file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, encoding="utf-8") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_mode & 0o077 or not 1 <= info.st_size <= 1024):
            raise MigrationError("unsafe metadata credential file")
        token = stream.read().strip()
    return ForgeProvider(binding, Credential(binding, token), consumer="core")


def archive_source(binding):
    return {key: getattr(binding, key) for key in ("instance", "repository", "environment", "kind")}


def archive_pages(provider):
    requests = 0

    def pages(resource, subject=None):
        nonlocal requests
        rows = []
        seen = set()
        for page in range(1, 101):
            requests += 1
            if requests > 500:
                raise MigrationError("archive request budget exhausted")
            batch, more = provider.archive_page(resource, page, subject=subject)
            for row in batch:
                key = row.get("number") if resource in {"issues", "pulls"} else row.get("id")
                if type(key) is not int or key <= 0 or key in seen:
                    raise MigrationError("archive paging returned invalid or repeated record IDs")
                seen.add(key)
            rows.extend(batch)
            if not more:
                return rows
        raise MigrationError("archive page limit exhausted")

    return pages


def write_metadata(output, archive):
    # Publish a private file atomically only after all paginated reads complete.
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=output.parent) as stream:
        json.dump(archive, stream, ensure_ascii=False, sort_keys=True)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
        os.link(stream.name, output)
    return checksum(output)


def archive_metadata(config, token_file, output):
    from app.forge_provider import ForgeError

    provider = archive_provider(config, token_file, output)
    pages = archive_pages(provider)
    try:
        provider.repository()
        raw_issues = pages("issues")
        pulls = pages("pulls")
        pr_numbers = {row["number"] for row in pulls}
        issues = [row for row in raw_issues if row["number"] not in pr_numbers and row.get("pull_request") is None]
        comments = {number: pages("comments", number)
                    for number in sorted({row["number"] for row in raw_issues} | pr_numbers)}
        heads = {row["head"]["sha"] for row in pulls if isinstance(row.get("head"), dict)
                 and isinstance(row["head"].get("sha"), str) and OBJECT_ID.fullmatch(row["head"]["sha"])}
        statuses = {sha: pages("statuses", sha) for sha in sorted(heads)}
        archive = {"schema": 1, "source": archive_source(provider.binding),
                   "issues": issues, "pulls": pulls, "comments": comments, "statuses_by_pull_head": statuses,
                   "labels": pages("labels"), "releases": pages("releases"),
                   "not_archived": ["attachment bytes", "LFS objects", "review threads",
                                    "statuses on non-PR commits", "runtime leases and outboxes"]}
    except ForgeError as error:
        raise MigrationError("forge metadata input failed: " + error.code) from None
    return {"issues": len(issues), "pulls": len(pulls), "comments": sum(map(len, comments.values())),
            "status_heads": len(statuses), "sha256": write_metadata(output, archive),
            "not_archived": archive["not_archived"]}


def archive_reviews(config, token_file, output, pull):
    from app.forge_provider import ForgeError

    provider = archive_provider(config, token_file, output)
    pages = archive_pages(provider)
    try:
        provider.repository()
        initial = provider.archive_pull(pull)
        reviews = pages("reviews", pull)
        comments = {}
        comment_ids = set()
        for review in reviews:
            review_id = review["id"]
            rows = pages("review_comments", (pull, review_id))
            for row in rows:
                if row.get("pull_request_review_id", review_id) != review_id or row["id"] in comment_ids:
                    raise MigrationError("review comment identity does not match its collection")
                comment_ids.add(row["id"])
            comments[review_id] = rows
        if provider.archive_pull(pull) != initial or pages("reviews", pull) != reviews:
            raise MigrationError("pull or review list changed during archive")
    except ForgeError as error:
        raise MigrationError("forge review archive failed: " + error.code) from None
    archive = {"schema": 1, "source": archive_source(provider.binding), "pull": initial,
               "reviews": reviews, "comments_by_review": comments}
    return {"pull": pull, "reviews": len(reviews), "comments": len(comment_ids),
            "sha256": write_metadata(output, archive)}


METADATA_FIELDS = {
    "issues": ("title", "body", "state"),
    "pulls": ("title", "body", "state"),
    "comments": ("body",),
    "labels": ("name", "description", "color"),
    "releases": ("tag_name", "name", "body", "draft", "prerelease"),
}


def metadata_rows(document, collection):
    key = "number" if collection in {"issues", "pulls"} else "id"
    if collection == "comments":
        pairs = ((row, int(parent)) for parent, comments in document[collection].items() for row in comments)
    else:
        pairs = ((row, None) for row in document[collection])
    result = {}
    for row, parent in pairs:
        identifier = row[key]
        if type(identifier) is not int or identifier <= 0 or identifier in result:
            raise MigrationError("metadata has invalid or duplicate record IDs")
        result[identifier] = (row, parent)
    return result


def pull_side(record, side):
    value = record.get(side) or {}
    ref, sha = value.get("ref"), value.get("sha")
    if not isinstance(ref, str) or not ref or not isinstance(sha, str) or not OBJECT_ID.fullmatch(sha):
        return None
    return ref, sha


def status_signatures(rows, kind, actors=None):
    field = "status" if kind == "gitea" else "state"
    result = []
    for row in rows:
        actor = (row.get("creator") or {}).get("login")
        if actors is not None:
            actor = actors.get(actor)
        context, state, description = row.get("context"), row.get(field), row.get("description")
        if (not isinstance(actor, str) or not actor or not isinstance(context, str) or not context
                or state not in {"pending", "success", "failure", "error"}
                or description is not None and not isinstance(description, str)):
            return None
        result.append((actor, context, state, description or ""))
    return result


def compare_metadata(source, target, identity_map):
    """Check an explicit mapping without publishing it or replaying messages."""
    old, new, mapping = [json.loads(path.read_text(encoding="utf-8")) for path in (source, target, identity_map)]
    if (old["schema"] != 1 or new["schema"] != 1 or mapping["schema"] != 1
            or old["source"] != mapping["source"] or new["source"] != mapping["target"]):
        raise MigrationError("metadata map endpoints do not match the archives")
    actors = mapping["actors"]
    records = mapping["records"]
    if (not isinstance(actors, dict) or not isinstance(records, dict)
            or any(not isinstance(target_actor, str) or not target_actor for target_actor in actors.values())):
        raise MigrationError("metadata map must contain explicit actors and record mappings")
    differences = []
    for collection, fields in METADATA_FIELDS.items():
        old_rows = metadata_rows(old, collection)
        new_rows = metadata_rows(new, collection)
        links = records.get(collection, {})
        if (not isinstance(links, dict) or any(type(target_id) is not int or target_id <= 0 for target_id in links.values())
                or len(set(links.values())) != len(links)):
            raise MigrationError("metadata map record targets must be unique positive IDs")
        for source_id, (old_row, parent) in old_rows.items():
            target_id = links.get(str(source_id))
            if target_id not in new_rows:
                differences.append({"kind": collection, "source_id": source_id, "fields": ["target_mapping"]})
                continue
            new_row, target_parent = new_rows[target_id]
            changed = [name for name in fields if old_row.get(name) != new_row.get(name)]
            if collection == "pulls" and old_row.get("state") == "open":
                for side in ("head", "base"):
                    old_side = pull_side(old_row, side)
                    if old_side is None or old_side != pull_side(new_row, side):
                        changed.append(side)
            for account_key in ("user", "author"):
                author = (old_row.get(account_key) or {}).get("login")
                if author is not None and (
                    author not in actors or actors[author] != (new_row.get(account_key) or {}).get("login")
                ):
                    changed.append(account_key)
            if collection == "comments":
                parent_id = str(parent)
                mapped_parent = records.get("issues", {}).get(parent_id, records.get("pulls", {}).get(parent_id))
                if target_parent != mapped_parent:
                    changed.append("parent")
            if changed:
                differences.append({"kind": collection, "source_id": source_id, "fields": changed})
        if stale_links := sorted(set(links) - {str(identifier) for identifier in old_rows}):
            differences.append({"kind": collection, "stale_source_ids": stale_links})
        if unexplained := sorted(new_rows.keys() - set(links.values())):
            differences.append({"kind": collection, "unmapped_target_ids": unexplained})
    old_statuses, new_statuses = (archive["statuses_by_pull_head"] for archive in (old, new))
    for sha in sorted(old_statuses.keys() | new_statuses.keys()):
        if not OBJECT_ID.fullmatch(sha):
            raise MigrationError("invalid status head in archive")
        before = status_signatures(old_statuses.get(sha, []), old["source"]["kind"], actors)
        after = status_signatures(new_statuses.get(sha, []), new["source"]["kind"])
        if before is None or after is None or before != after:
            differences.append({"kind": "statuses", "head": sha, "fields": ["receipt_evidence"]})
    return {"equal": not differences, "differences": differences,
            "not_compared": ["statuses on non-PR commits", "binary attachments", "LFS objects",
                             "review threads", "runtime state"]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, action, paths in (
        ("inventory", inventory, ("mirror",)),
        ("dry-run", compare, ("source", "target")),
        ("plan-refs", plan_refs, ("source", "target")),
        ("backup", backup, ("mirror", "directory")),
        ("verify", verify, ("directory",)),
        ("restore", restore, ("directory", "new_bare_repository")),
        ("lfs-inventory", lfs_inventory, ("mirror",)),
        ("lfs-backup", lfs_backup, ("mirror", "object_store", "new_archive")),
        ("lfs-restore", lfs_restore, ("mirror", "archive", "new_object_store")),
        ("metadata", archive_metadata, ("binding_json", "token_file", "new_archive")),
        ("review-metadata", archive_reviews, ("binding_json", "token_file", "new_archive", "pull")),
        ("metadata-dry-run", compare_metadata, ("source_archive", "target_archive", "identity_map")),
    ):
        command = commands.add_parser(name)
        for path in paths:
            command.add_argument(path, type=int if path == "pull" else Path)
        command.set_defaults(action=action, paths=paths)
    args = parser.parse_args(argv)
    try:
        result = args.action(*(getattr(args, name) for name in args.paths))
    except (MigrationError, OSError, TypeError, ValueError, KeyError, AttributeError) as error:
        print(f"migration: {error}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    needs_attention = (
        args.command in {"dry-run", "metadata-dry-run"} and not result["equal"]
        or args.command == "plan-refs" and result["blocked"]
    )
    return int(needs_attention)


if __name__ == "__main__":
    raise SystemExit(main())
