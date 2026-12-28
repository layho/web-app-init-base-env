"""Each application uses its own Git credential. The shared admin helper is refused."""

import os
from pathlib import Path

import pytest

from deploy.agent_service.project import Project, ProjectError, git_credential_args

ROOT = Path(__file__).resolve().parents[1]
SHARED = "/Users/_basepreview/.config/basepreview/gitea-git-credential"


def _helper(directory, project, body=None):
    path = directory / "apps" / (project + "-git-credential")
    path.parent.mkdir(parents=True, exist_ok=True)
    if body is None:
        body = "#!/bin/sh\nTOKEN_FILE=/srv/apps/%s-forge.token\ncat \"$TOKEN_FILE\"\n" % project
    path.write_text(body)
    os.chmod(path, 0o700)
    return path


def test_registered_helper_is_used(tmp_path, monkeypatch):
    path = _helper(tmp_path, "hunter")
    monkeypatch.setenv("BASE_PROJECT_GIT_CREDENTIAL_HELPER", str(path))
    args = git_credential_args("hunter", "preview")
    assert args[:3] == ("-c", "credential.helper=", "-c")
    assert args[3] == "credential.helper=!" + path.as_posix()
    assert SHARED not in " ".join(args)
    bridge = Project.__new__(Project)
    bridge.identity = {"project": "hunter", "environment": "preview"}
    assert bridge.credential_args() == args


def test_missing_or_cross_app_helper_is_refused(tmp_path, monkeypatch):
    monkeypatch.delenv("BASE_PROJECT_GIT_CREDENTIAL_HELPER", raising=False)
    with pytest.raises(ProjectError, match="not configured"):
        git_credential_args("hunter", "preview")
    other = _helper(tmp_path, "other")
    monkeypatch.setenv("BASE_PROJECT_GIT_CREDENTIAL_HELPER", str(other))
    with pytest.raises(ProjectError, match="not configured"):
        git_credential_args("hunter", "preview")
    with pytest.raises(ProjectError, match="not configured"):
        git_credential_args("hunter", "main")


def test_admin_token_helper_is_refused(tmp_path, monkeypatch):
    path = _helper(
        tmp_path, "hunter",
        "#!/bin/sh\nTOKEN_FILE=/srv/apps/hunter-forge.token\n"
        "TOKEN_FILE=/Users/_basepreview/.config/basepreview/agent-forge-token\n")
    monkeypatch.setenv("BASE_PROJECT_GIT_CREDENTIAL_HELPER", str(path))
    with pytest.raises(ProjectError, match="unsafe"):
        git_credential_args("hunter", "preview")
    os.chmod(path, 0o755)
    path.write_text("#!/bin/sh\nTOKEN_FILE=/srv/apps/hunter-forge.token\ncat \"$TOKEN_FILE\"\n")
    with pytest.raises(ProjectError, match="unsafe"):
        git_credential_args("hunter", "preview")


def test_bridge_source_has_no_shared_helper_path():
    source = (ROOT / "deploy/agent_service/project.py").read_text()
    assert SHARED not in source


def test_pytest_does_not_read_the_host_runtime_mode(monkeypatch):
    from deploy.agent_service.project import installed_runtime_mode
    monkeypatch.delenv("APP_RUNTIME_MODE_OVERRIDE", raising=False)
    assert installed_runtime_mode("layho/xz-ti-hunter") == ""
    monkeypatch.setenv("APP_RUNTIME_MODE_OVERRIDE", "single")
    assert installed_runtime_mode("layho/xz-ti-hunter") == "single"
    monkeypatch.setenv("APP_RUNTIME_MODE_OVERRIDE", "elsewhere")
    assert installed_runtime_mode("layho/xz-ti-hunter") == ""
