from pathlib import Path

import pytest

from deploy.agent_service.install import activate, artifact, stage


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
