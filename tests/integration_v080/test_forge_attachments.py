"""Archive isolated attachment bytes and refuse incomplete evidence."""

import hashlib
import json

import pytest

from scripts import forge_attachments as tool


@pytest.fixture
def attachment(tmp_path):
    source = tmp_path / "downloads"
    source.mkdir()
    manifest = tmp_path / "manifest.json"
    data = b"attachment\x00\x01"
    row = {"id": "asset-18", "origin": "fixture/test/issue/7/asset/18", "size": len(data),
           "sha256": hashlib.sha256(data).hexdigest()}
    manifest.write_text(json.dumps({"schema": 1, "attachments": [row]}))
    (source / row["id"]).write_bytes(data)
    return manifest, source, row, data


def test_archive_restores_binary_and_refuses_overwrite(attachment, tmp_path, capsys):
    manifest, source, row, data = attachment
    archive, restored = tmp_path / "archive", tmp_path / "restored"
    assert tool.main(["backup", *map(str, (manifest, source, archive))]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["bytes"] == len(data) and summary["attachments"] == 1
    assert tool.main(["restore", str(archive), str(restored), summary["manifest_sha256"]]) == 0
    assert (restored / row["id"]).read_bytes() == data
    assert (restored / row["id"]).stat().st_mode & 0o777 == 0o600
    with pytest.raises(FileExistsError):
        tool.restore(archive, restored, summary["manifest_sha256"])


def test_refuses_edited_manifest_and_equal_length_tampering(attachment, tmp_path):
    manifest, source, row, data = attachment
    archive, restored = tmp_path / "archive", tmp_path / "restored"
    summary = tool.backup(manifest, source, archive)
    digest = summary["manifest_sha256"]
    saved = (archive / tool.MANIFEST).read_bytes()
    (archive / tool.MANIFEST).write_text('{"schema":1,"attachments":[]}')
    with pytest.raises(ValueError, match="manifest SHA-256"):
        tool.restore(archive, restored, digest)
    assert not restored.exists()
    (archive / tool.MANIFEST).write_bytes(saved)
    (archive / "objects" / row["id"]).write_bytes(b"x" * len(data))
    with pytest.raises(ValueError, match="failed SHA-256"):
        tool.restore(archive, restored, digest)
    assert not (restored / row["id"]).exists()


def test_refuses_symlink_to_file_outside_staging(attachment, tmp_path):
    manifest, source, row, _ = attachment
    file = source / row["id"]
    outside = file.rename(tmp_path / "outside")
    file.symlink_to(outside)
    output = tmp_path / "archive"
    with pytest.raises(OSError):
        tool.backup(manifest, source, output)
    assert not (output / tool.MANIFEST).exists()
