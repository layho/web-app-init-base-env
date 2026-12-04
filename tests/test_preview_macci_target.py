import json
import os
from pathlib import Path
import stat
from types import SimpleNamespace

import pytest

from app import preview_macci_target as target_module


def _root_owned_temp_ancestors(monkeypatch, parent, uid):
    original = Path.stat

    def fake_stat(path, *args, **kwargs):
        if path == parent:
            return original(path, *args, **kwargs)
        if path in parent.parents:
            return SimpleNamespace(st_uid=uid, st_mode=stat.S_IFDIR | 0o755)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", fake_stat)


def _write_target(path, **overrides):
    value = {
        "schema": 1,
        "repository": target_module.REPOSITORY,
        "environment": "preview",
        "host_id": "macmini-preview-01",
        "service_uid": 487,
        "reader_uid": os.getuid(),
        "checkout": "/Users/_basepreview/web-app-init-base-env-preview",
        "evidence_dir": "/Users/Shared/basepreview-macci-evidence",
        "result_dir": "/Users/Shared/basepreview-macci-results",
    }
    value.update(overrides)
    path.write_text(json.dumps(value))
    path.chmod(0o444)
    return value


def test_root_pinned_target_reader_uid_and_schema(tmp_path, monkeypatch):
    tmp_path.chmod(0o700)
    _root_owned_temp_ancestors(monkeypatch, tmp_path, os.getuid())
    path = tmp_path / "macci-target.json"
    # The dedicated Preview account is uid 487. The rejection must still hold there.
    expected = _write_target(path, service_uid=1 if os.getuid() != 1 else 2)
    host = tmp_path / "host-id"
    host.write_text(expected["host_id"] + "\n")
    host.chmod(0o444)

    assert target_module.read_target(config_path=path, root_uid=os.getuid()) == expected
    assert target_module.read_target(role="reader", config_path=path,
                                     root_uid=os.getuid()) == expected
    with pytest.raises(target_module.PreviewTargetError, match="service UID"):
        target_module.read_target(role="service", config_path=path, root_uid=os.getuid())


@pytest.mark.parametrize("overrides", [
    {"repository": "another/repo"},
    {"environment": "main"},
    {"host_id": "../other-host"},
    {"service_uid": True},
    {"checkout": "/Users/_basepreview/../layho"},
    {"evidence_dir": "/Users/Shared/../private"},
    {"result_dir": "/Users/Shared/../private"},
])
def test_root_pinned_target_rejects_scope_and_path_tampering(tmp_path, monkeypatch, overrides):
    tmp_path.chmod(0o700)
    _root_owned_temp_ancestors(monkeypatch, tmp_path, os.getuid())
    path = tmp_path / "macci-target.json"
    _write_target(path, **overrides)
    with pytest.raises(target_module.PreviewTargetError, match="fields"):
        target_module.read_target(config_path=path, root_uid=os.getuid())


def test_root_pinned_target_rejects_symlink_and_writable_pin(tmp_path, monkeypatch):
    tmp_path.chmod(0o700)
    _root_owned_temp_ancestors(monkeypatch, tmp_path, os.getuid())
    actual = tmp_path / "actual.json"
    _write_target(actual)
    link = tmp_path / "macci-target.json"
    link.symlink_to(actual)
    with pytest.raises(target_module.PreviewTargetError, match="unavailable"):
        target_module.read_target(config_path=link, root_uid=os.getuid())
    link.unlink()
    actual.chmod(0o644)
    with pytest.raises(target_module.PreviewTargetError, match="protected administrator file"):
        target_module.read_target(config_path=actual, root_uid=os.getuid())


def test_copied_target_is_rejected_on_another_host(tmp_path, monkeypatch):
    tmp_path.chmod(0o700)
    _root_owned_temp_ancestors(monkeypatch, tmp_path, os.getuid())
    path = tmp_path / "macci-target.json"
    _write_target(path)
    host = tmp_path / "host-id"
    host.write_text("another-preview-host\n")
    host.chmod(0o444)
    with pytest.raises(target_module.PreviewTargetError, match="another host"):
        target_module.read_target(config_path=path, root_uid=os.getuid())
