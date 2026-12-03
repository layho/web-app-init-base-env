import plistlib
from pathlib import Path

import pytest

from deploy.agent_service.install import (
    LEGACY_FILES, PRE_BUDGET_FILES, activate, artifact, classify_service_definition,
    select, service_definition, stage, sync_service_definition, write_service_definition,
)


def test_pinned_install_rolls_back_a_failed_health_check(tmp_path):
    source = Path(__file__).resolve().parents[1]
    before, files = artifact(source)
    first = stage(tmp_path, before, files)
    assert stage(tmp_path, before, files) == first
    current = tmp_path / "current"
    observations = []

    def restart():
        observations.append(str(current.readlink()))

    activate(tmp_path, before, restart, lambda sha: sha == before)
    assert observations == [before]
    activate(tmp_path, before, restart, lambda sha: sha == before)
    assert observations == [before]

    alternate = tmp_path / "alternate"
    alternate.mkdir()
    for name, body in files.items():
        dest = alternate / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(body + b"\n" if name.endswith("server.py") else body)
    after, files = artifact(alternate)
    stage(tmp_path, after, files)
    with pytest.raises(RuntimeError, match="new runtime"):
        activate(tmp_path, after, restart, lambda sha: sha == before)
    assert observations == [before, after, before]
    assert current.readlink() == Path(before)


@pytest.mark.parametrize("inventory", [LEGACY_FILES, PRE_BUDGET_FILES])
def test_new_installer_keeps_verified_older_rollback_targets(tmp_path, inventory):
    source = Path(__file__).resolve().parents[1]
    old, old_files = artifact(source, inventory)
    for name, body in old_files.items():
        destination = tmp_path / old / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(body)
    select(tmp_path, old)
    select(tmp_path, old, "known-good")
    new, new_files = artifact(source)
    stage(tmp_path, new, new_files)
    current = tmp_path / "current"
    restarts = []

    def restart():
        restarts.append(str(current.readlink()))

    with pytest.raises(RuntimeError, match="new runtime"):
        activate(tmp_path, new, restart, lambda version: version == old)
    assert current.readlink() == Path(old)
    assert restarts == [new, old]
    activate(tmp_path, new, restart, lambda version: version == new)
    assert current.readlink() == Path(new)
    assert (tmp_path / "known-good").readlink() == Path(new)


def test_socket_writer_migration_restores_the_previous_definition(tmp_path):
    source = Path(__file__).resolve().parents[1]
    new_digest, files = artifact(source)
    relative = "deploy/agent_service/service/com.layho.base-agent.plist"
    assert b"--socket-writer" in files[relative]
    assert b"<string>_basecodex</string>" in files[relative]
    old_files = dict(files)
    old_files[relative] = files[relative].replace(
        b"    <string>--socket-writer</string>\n    <string>_basecodex</string>\n",
        b"",
    )
    assert b"--socket-writer" not in old_files[relative]
    old_src = tmp_path / "old-src"
    for name, body in old_files.items():
        destination = old_src / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(body)
    old_digest, _ = artifact(old_src)
    root = tmp_path / "runtime"
    root.mkdir()
    stage(root, old_digest, old_files)
    stage(root, new_digest, files)
    select(root, old_digest)
    select(root, old_digest, "known-good")
    host = "macmini-office"
    unit = tmp_path / "com.layho.base-agent.plist"
    old_definition = service_definition(root, old_digest, relative, host)
    write_service_definition(unit, old_definition)
    new_definition = service_definition(root, new_digest, relative, host)
    assert classify_service_definition(unit.read_bytes(), new_definition, old_definition) == "migrate"
    assert classify_service_definition(new_definition, new_definition, old_definition) == "current"

    def restart():
        sync_service_definition(root, unit, relative, host)

    with pytest.raises(RuntimeError, match="new runtime"):
        activate(root, new_digest, restart, lambda version: version == old_digest)
    assert root.joinpath("current").readlink() == Path(old_digest)
    assert (root / "known-good").readlink() == Path(old_digest)
    assert unit.read_bytes() == old_definition
    assert b"--socket-writer" not in unit.read_bytes()

    activate(root, new_digest, restart, lambda version: version == new_digest)
    assert root.joinpath("current").readlink() == Path(new_digest)
    assert (root / "known-good").readlink() == Path(new_digest)
    assert unit.read_bytes() == new_definition
    args = plistlib.loads(unit.read_bytes())["ProgramArguments"]
    assert args[args.index("--socket") + 1].endswith("service.sock")
    assert args[args.index("--socket-writer") + 1] == "_basecodex"
    assert plistlib.loads(unit.read_bytes())["UserName"] == "_baseagent"
    assert "file_inherit" not in unit.read_bytes().decode()
