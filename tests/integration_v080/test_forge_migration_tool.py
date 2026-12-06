"""Migration operations against real independent bare repositories."""

import hashlib
import json
import os

import pytest

from scripts import forge_migration as tool


@pytest.fixture
def source(tmp_path):
    work, mirror = tmp_path / "work", tmp_path / "mirror.git"
    work.mkdir()
    tool.git(work, "init", "-b", "main")
    tool.git(work, "config", "user.name", "Fixture")
    tool.git(work, "config", "user.email", "fixture@example.invalid")
    (work / "app.txt").write_text("baseline")
    tool.git(work, "add", ".")
    tool.git(work, "commit", "-m", "baseline")
    tool.git(work, "tag", "-a", "v0.8.0", "-m", "fixture")
    tool.git(work, "checkout", "-b", "preview")
    (work / "app.txt").write_text("candidate")
    tool.git(work, "commit", "-am", "candidate")
    tool.git(work, "update-ref", "refs/pull/1/head", "HEAD")
    tool.git(work, "checkout", "main")
    tool.git(tmp_path, "clone", "--mirror", str(work), str(mirror))
    return mirror


def test_checked_backup_restores_every_ref_and_detects_drift(source, tmp_path, capsys):
    bundle, restored = tmp_path / "backup", tmp_path / "restored.git"
    record = tool.backup(source, bundle)
    assert {"refs/heads/main", "refs/heads/preview", "refs/pull/1/head",
            "refs/tags/v0.8.0"} == record["git"]["refs"].keys()
    assert record["git"]["head"] == "refs/heads/main"
    assert tool.verify(bundle) == record
    assert tool.restore(bundle, restored)["restored"]
    assert tool.compare(source, restored)["equal"]
    assert os.stat(bundle).st_mode & 0o077 == 0
    assert os.stat(bundle / tool.BUNDLE).st_mode & 0o077 == 0

    tool.git(restored, "update-ref", "-d", "refs/heads/preview")
    assert tool.main(["dry-run", str(source), str(restored)]) == 1
    output = json.loads(capsys.readouterr().out)
    assert output["different_refs"] == {
        "refs/heads/preview": {"source": record["git"]["refs"]["refs/heads/preview"], "target": None}
    }
    assert tool.inventory(source) == record["git"]
    with pytest.raises(FileExistsError):
        tool.restore(bundle, restored)


def test_restore_refuses_a_tampered_bundle_before_creating_destination(source, tmp_path):
    bundle, restored = tmp_path / "backup", tmp_path / "restored.git"
    tool.backup(source, bundle)
    with (bundle / tool.BUNDLE).open("ab") as stream:
        stream.write(b"tampered")
    with pytest.raises(tool.MigrationError, match="checksum"):
        tool.restore(bundle, restored)
    assert not restored.exists()


def test_ref_plan_classifies_safe_moves_and_refuses_unverified_overwrites(source, tmp_path, capsys):
    target = tmp_path / "target.git"
    tool.git(tmp_path, "clone", "--mirror", str(source), str(target))
    before = tool.inventory(source)
    main, preview = (before["refs"]["refs/heads/" + branch] for branch in ("main", "preview"))
    tool.git(target, "update-ref", "refs/heads/preview", main)
    tool.git(target, "update-ref", "refs/heads/retained", main)
    tool.git(target, "update-ref", "refs/tags/v0.8.0", main)
    tool.git(target, "update-ref", "-d", "refs/pull/1/head")
    tool.git(source, "update-ref", "refs/heads/new", preview)
    assert tool.main(["plan-refs", str(source), str(target)]) == 1
    result = json.loads(capsys.readouterr().out)
    assert {row["ref"]: row["action"] for row in result["actions"]} == {
        "refs/heads/new": "create", "refs/heads/preview": "fast_forward",
        "refs/heads/retained": "preserve_target", "refs/pull/1/head": "archive_only",
        "refs/tags/v0.8.0": "blocked_changed_tag",
    }
    assert tool.inventory(target)["refs"]["refs/heads/preview"] == main

    tool.git(target, "update-ref", "refs/heads/main", preview)
    result = tool.plan_refs(source, target)
    assert {row["ref"]: row["action"] for row in result["actions"]}["refs/heads/main"] == "blocked_divergent"


def add_historical_pointer(source, tmp_path, pointer):
    work = tmp_path / "work"
    asset = work / "asset.bin"
    asset.write_bytes(pointer)
    tool.git(work, "add", asset.name)
    tool.git(work, "commit", "-m", "add historical asset")
    tool.git(work, "rm", asset.name)
    tool.git(work, "commit", "-m", "remove historical asset")
    tool.git(source, "fetch", str(work), "+refs/heads/main:refs/heads/main")


@pytest.fixture
def lfs_case(source, tmp_path):
    content = b"historical binary fixture\x00\x03"
    oid = hashlib.sha256(content).hexdigest()
    add_historical_pointer(source, tmp_path,
                           f"version https://git-lfs.github.com/spec/v1\noid sha256:{oid}\n"
                           f"size {len(content)}\n".encode())
    store = tmp_path / "lfs"
    relative = store.joinpath(oid[:2], oid[2:4], oid).relative_to(store)
    (store / relative).parent.mkdir(parents=True)
    (store / relative).write_bytes(content)
    return content, oid, store, relative


def test_lfs_archive_preserves_deleted_historical_binary(source, tmp_path, lfs_case, capsys):
    content, oid, store, relative = lfs_case
    archive, restored = tmp_path / "archive", tmp_path / "restored-lfs"
    assert tool.lfs_inventory(source)["objects"] == {oid: len(content)}
    assert tool.main(["lfs-backup", str(source), str(store), str(archive)]) == 0
    assert json.loads(capsys.readouterr().out) == {"objects": 1, "bytes": len(content)}
    assert tool.main(["lfs-restore", str(source), str(archive), str(restored)]) == 0
    assert (restored / relative).read_bytes() == content
    assert (restored / relative).stat().st_mode & 0o777 == 0o600
    with pytest.raises(FileExistsError):
        tool.lfs_restore(source, archive, restored)


def test_lfs_backup_rejects_missing_corrupt_and_symlink_objects(source, tmp_path, lfs_case):
    content, _oid, store, relative = lfs_case
    original = store / relative
    original.unlink()
    with pytest.raises(tool.MigrationError, match="unreadable"):
        tool.lfs_backup(source, store, tmp_path / "missing")
    assert not (tmp_path / "missing" / tool.MANIFEST).exists()

    original.write_bytes(b"x" * len(content))
    with pytest.raises(tool.MigrationError, match="SHA-256"):
        tool.lfs_backup(source, store, tmp_path / "corrupt")
    assert not (tmp_path / "corrupt" / "objects" / relative).exists()
    original.write_bytes(content + b"x")
    with pytest.raises(tool.MigrationError, match="size mismatch"):
        tool.lfs_backup(source, store, tmp_path / "size")

    backup_parent = original.parent.rename(tmp_path / "external")
    original.parent.symlink_to(backup_parent, target_is_directory=True)
    with pytest.raises(tool.MigrationError, match="unreadable"):
        tool.lfs_backup(source, store, tmp_path / "symlink")


def test_lfs_restore_rejects_incomplete_manifest_and_changed_bytes(source, tmp_path, lfs_case):
    content, _oid, store, relative = lfs_case
    archive, destination = tmp_path / "archive", tmp_path / "restore"
    tool.lfs_backup(source, store, archive)
    manifest = archive / tool.MANIFEST
    record = json.loads(manifest.read_text())
    manifest.write_text(json.dumps({**record, "objects": {}}))
    with pytest.raises(tool.MigrationError, match="does not match mirror"):
        tool.lfs_restore(source, archive, destination)
    assert not destination.exists()

    manifest.write_text(json.dumps(record))
    (archive / "objects" / relative).write_bytes(b"z" * len(content))
    with pytest.raises(tool.MigrationError, match="SHA-256"):
        tool.lfs_restore(source, archive, destination)
    assert not (destination / relative).exists()


def test_lfs_inventory_blocks_unrecognized_pointer_format(source, tmp_path):
    add_historical_pointer(source, tmp_path, b"version https://git-lfs.github.com/spec/v2\n")
    with pytest.raises(tool.MigrationError, match="unsupported LFS pointer"):
        tool.lfs_inventory(source)


def test_metadata_archive_preserves_comments_and_ids_in_private_file(tmp_path, monkeypatch):
    from app import forge_provider

    sha = "a" * 40
    config = tmp_path / "binding.json"
    config.write_text(json.dumps({
        "instance": "fixture", "kind": "gitea", "repository": "fixture/sample", "environment": "preview",
        "credential_ref": "fixture-token", "web_origin": "https://git.example.invalid",
    }))
    token = tmp_path / "credential"
    token.write_text("synthetic")
    token.chmod(0o600)
    monkeypatch.setattr(forge_provider.ForgeProvider, "repository", lambda self: None)

    def archive_page(self, resource, page, *, subject=None):
        assert page == 1
        result = {
            "issues": [{"number": 1, "user": {"login": "fixture-author"}}, {"number": 2, "pull_request": {}}],
            "pulls": [{"number": 2, "head": {"sha": sha}}],
            "comments": [{"id": 100 + subject}] if isinstance(subject, int) else [],
            "statuses": [{"id": 5, "status": "success"}],
        }
        return result.get(resource, []), False

    monkeypatch.setattr(forge_provider.ForgeProvider, "archive_page", archive_page)
    path = tmp_path / "archive.json"
    result = tool.archive_metadata(config, token, path)
    data = json.loads(path.read_text())
    assert result["issues"] == result["pulls"] == 1 and result["status_heads"] == 1
    assert data["issues"][0]["user"]["login"] == "fixture-author"
    assert data["comments"] == {"1": [{"id": 101}], "2": [{"id": 102}]}
    assert data["statuses_by_pull_head"][sha][0]["status"] == "success"
    assert os.stat(path).st_mode & 0o077 == 0
    assert "synthetic" not in path.read_text()
    with pytest.raises(tool.MigrationError, match="already exists"):
        tool.archive_metadata(config, token, path)


@pytest.mark.parametrize("change", [None, "pull", "reviews", "foreign_comment"])
def test_review_archive_binds_pull_and_inline_comments(tmp_path, monkeypatch, change):
    from app import forge_provider

    config, token, path = (tmp_path / name for name in ("binding.json", "token", "review.json"))
    config.write_text(json.dumps({
        "instance": "fixture", "kind": "gitea", "repository": "fixture/sample", "environment": "preview",
        "credential_ref": "fixture-token", "web_origin": "https://git.example.invalid",
    }))
    token.write_text("synthetic")
    token.chmod(0o600)
    monkeypatch.setattr(forge_provider.ForgeProvider, "repository", lambda self: None)

    pull = {"number": 3, "head": {"sha": "a" * 40}, "base": {"sha": "b" * 40}}
    snapshots = iter((pull, {**pull, "head": {"sha": "c" * 40}} if change == "pull" else pull))
    monkeypatch.setattr(forge_provider.ForgeProvider, "archive_pull", lambda self, number: next(snapshots))
    summaries = iter(([{"id": 20}], [] if change == "reviews" else [{"id": 20}]))
    comment = {"id": 90, "pull_request_review_id": 21 if change == "foreign_comment" else 20,
               "path": "app.txt", "in_reply_to_id": 89, "body": "Historical line note"}

    def archive_page(self, resource, page, *, subject=None):
        assert page == 1
        if resource == "reviews":
            assert subject == 3
            return next(summaries), False
        assert (resource, subject) == ("review_comments", (3, 20))
        return [comment], False

    monkeypatch.setattr(forge_provider.ForgeProvider, "archive_page", archive_page)
    if change:
        with pytest.raises(tool.MigrationError, match="changed during archive|identity does not match"):
            tool.archive_reviews(config, token, path, 3)
        assert not path.exists()
    else:
        result = tool.archive_reviews(config, token, path, 3)
        data = json.loads(path.read_text())
        assert (result["reviews"], result["comments"], result["sha256"]) == (1, 1, tool.checksum(path))
        assert data["pull"] == pull and data["comments_by_review"] == {"20": [comment]}
        assert path.stat().st_mode & 0o777 == 0o600


def test_metadata_dry_run_requires_bound_number_actor_and_comment_parent(tmp_path, capsys):
    source_id = {"kind": "github", "instance": "old", "repository": "fixture/sample", "environment": "preview"}
    target_id = {"kind": "gitea", "instance": "new", "repository": "fixture/sample", "environment": "preview"}
    old = tmp_path / "old.json"
    new = tmp_path / "new.json"
    mapping = tmp_path / "map.json"

    def catalog(identity, number, comment, actor, *, comment_parent=None):
        row = {"user": {"login": actor}, "body": "same payload"}
        return {"schema": 1, "source": identity, "issues": [{**row, "number": number, "title": "Fixture",
                                                              "state": "open"}],
                "comments": {str(comment_parent or number): [{**row, "id": comment}]},
                "pulls": [], "labels": [], "releases": [], "statuses_by_pull_head": {}}

    old.write_text(json.dumps(catalog(source_id, 2, 100, "old-user")))
    new.write_text(json.dumps(catalog(target_id, 7, 900, "new-user")))
    bindings = {"schema": 1, "source": source_id, "target": target_id, "actors": {"old-user": "new-user"},
                "records": {"issues": {"2": 7}, "comments": {"100": 900}}}
    mapping.write_text(json.dumps(bindings))
    assert tool.main(["metadata-dry-run", str(old), str(new), str(mapping)]) == 0
    assert json.loads(capsys.readouterr().out)["equal"] is True

    new.write_text(json.dumps(catalog(target_id, 7, 900, "wrong-user", comment_parent=8)))
    assert tool.main(["metadata-dry-run", str(old), str(new), str(mapping)]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["differences"] == [
        {"kind": "issues", "source_id": 2, "fields": ["user"]},
        {"kind": "comments", "source_id": 100, "fields": ["user", "parent"]},
    ]
    assert "same payload" not in str(result)

    bindings["target"] = {**target_id, "instance": "wrong-target"}
    mapping.write_text(json.dumps(bindings))
    with pytest.raises(tool.MigrationError, match="endpoints"):
        tool.compare_metadata(old, new, mapping)


def test_metadata_refuses_displaced_open_pull_and_foreign_receipt(tmp_path):
    old, new, mapping = (tmp_path / name for name in ("github.json", "gitea.json", "map.json"))
    source = {"kind": "github", "instance": "github", "repository": "fixture/sample", "environment": "preview"}
    target = {**source, "kind": "gitea", "instance": "gitea"}
    head, base = "a" * 40, "b" * 40

    def archive(identity, number, ref, state_key, author):
        return {"schema": 1, "source": identity, "issues": [], "comments": {}, "labels": [], "releases": [],
                "pulls": [{"number": number, "state": "open", "head": {"ref": "topic", "sha": head},
                           "base": {"ref": "preview", "sha": ref}}],
                "statuses_by_pull_head": {head: [
                    {state_key: "success", "context": "fixture/test", "description": "isolated",
                     "creator": {"login": author}},
                ]}}

    old.write_text(json.dumps(archive(source, 3, base, "state", "source-ci")))
    new.write_text(json.dumps(archive(target, 6, base, "status", "target-ci")))
    mapping.write_text(json.dumps({"schema": 1, "source": source, "target": target,
                                   "records": {"pulls": {"3": 6}}, "actors": {"source-ci": "target-ci"}}))
    assert tool.compare_metadata(old, new, mapping)["equal"]

    new.write_text(json.dumps(archive(target, 6, "c" * 40, "status", "different-ci")))
    result = tool.compare_metadata(old, new, mapping)
    assert result["differences"] == [
        {"kind": "pulls", "source_id": 3, "fields": ["base"]},
        {"kind": "statuses", "head": head, "fields": ["receipt_evidence"]},
    ]
