from pathlib import Path

import pytest

from deploy.agent_service.install import LEGACY_FILES, PRE_BUDGET_FILES, activate, artifact, select, stage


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
