import errno
import inspect
import shutil
import stat
import tempfile
from pathlib import Path

import pytest

from deploy.agent_service.executor import ServiceUnavailable, ipc_failure_label
from deploy.agent_service.install import (
    classify_service_definition, service_definition, write_service_definition,
)
from deploy.agent_service import macos_executor
from deploy.agent_service.macos_executor import (
    access_report, entries_added, launcher_settings, launcher_source, measure_directory_model, plan,
)


def probe(**overrides):
    value = {
        "model": "group", "uid": 498, "gid": 498, "groups": [499], "connect": False,
        "errno": "EACCES", "state": False, "token": False, "config": False,
        "state_file": False, "preview_env": False, "preview_secret": False,
    }
    value.update(overrides)
    return value


def test_ipc_failure_label_reports_errno_without_local_path():
    try:
        raise ServiceUnavailable("local") from PermissionError(
            errno.EACCES, "denied", "/private/var/db/base-agent/config/controller-token",
        )
    except ServiceUnavailable as error:
        label = ipc_failure_label(error)
    assert label == "EACCES"
    assert "controller" not in label
    assert ipc_failure_label(ServiceUnavailable("local")) == "unavailable"


def test_permission_plan_uses_group_before_adding_access():
    assert plan("group", set(), probe(connect=True, errno=None), 498, 499) == ("use", "group")
    assert plan("group", set(), probe(), 498, 499) == ("add-search",)
    assert plan("group", {"search"}, probe(), 498, 499) == ("switch-acl",)
    assert plan("acl", {"search"}, probe(model="acl", groups=[]), 498, 499) == ("stop", "EACCES")
    assert plan("group", {"socket-write"}, probe(connect=True, errno=None), 498, 499) == ("stop", "socket-write")


def test_permission_plan_rejects_secret_access_and_unmeasured_errors():
    assert plan("group", set(), probe(connect=True, state=True), 498, 499) == ("switch-acl",)
    assert plan("acl", set(), probe(model="acl", groups=[], state=True), 498, 499) == ("stop", "isolation")
    assert plan("group", set(), probe(errno="ENOENT"), 498, 499) == ("stop", "ENOENT")
    assert plan("group", set(), probe(uid=0), 498, 499) == ("stop", "identity")
    assert plan("acl", set(), probe(model="acl", groups=[499], connect=True, errno=None), 498, 499) == (
        "stop", "identity",
    )


def test_launcher_pins_release_and_does_not_replay_socket_acl():
    assert launcher_settings("group", set()) == {"setgroups": True}
    assert launcher_settings("acl", {"search"}) == {"setgroups": False}
    source = launcher_source(launcher_settings("acl", set()))
    assert "file_inherit" not in source
    assert "reapply" not in source
    assert "/bin/chmod" not in source
    assert "/bin/ls" not in source
    assert "use_group = False" in source
    assert "0dd0f1b1ef68cfc700943500b468ccf3180cab60c4493b4ad810daef3fbe448c" in source
    assert "runtime changed; operator review required" in source
    with pytest.raises(RuntimeError, match="socket inode"):
        launcher_settings("acl", {"socket-write"})
    module = inspect.getsource(macos_executor)
    assert "restart_survives" not in module
    assert "add-socket-write" not in module
    assert "add_socket_write" not in module


def test_directory_model_measures_recreation_denial_replacement_and_exit():
    short = Path(tempfile.mkdtemp(prefix="ba-t.", dir="/tmp"))
    try:
        measured = measure_directory_model(short / "p")
    finally:
        short.chmod(0o700)
        shutil.rmtree(short)
    report = access_report(measured)
    assert measured == {
        "recreated": True,
        "permission_denied": True,
        "replaced_object_refused": True,
        "recovered_after_exit": True,
    }
    assert report["directory_model"] == "measured"
    assert report["production_service"] == "not-measured"
    assert access_report({"recreated": True})["directory_model"] == "failed"
    assert access_report({"recreated": True})["production_service"] == "not-measured"
    with pytest.raises(RuntimeError, match="service path"):
        measure_directory_model(Path("/private/var/db/base-agent/socket/not-measured"))


def test_acl_rollback_records_only_new_entries():
    assert entries_added(["user:_baseagent allow search"], ["user:_baseagent allow search",
                                                            "user:_basecodex allow search"]) == [
        "user:_basecodex allow search",
    ]


def test_service_definition_migration_accepts_only_the_previous_approved_unit(tmp_path):
    assert classify_service_definition(b"new", b"new", b"old") == "current"
    assert classify_service_definition(b"old", b"new", b"old") == "migrate"
    with pytest.raises(ValueError, match="differs"):
        classify_service_definition(b"hand-edited", b"new", b"old")
    release = "a" * 64
    relative = "deploy/agent_service/service/com.layho.base-agent.plist"
    destination = tmp_path / release / relative
    destination.parent.mkdir(parents=True)
    destination.write_bytes(b"host=__HOST_ID__\n")
    assert service_definition(tmp_path, release, relative, "macmini-office") == b"host=macmini-office\n"
    unit = tmp_path / "unit"
    unit.write_bytes(b"old")
    write_service_definition(unit, b"new")
    assert unit.read_bytes() == b"new"
    assert stat.S_IMODE(unit.stat().st_mode) == 0o644
    link = tmp_path / "link"
    link.symlink_to(unit)
    with pytest.raises(ValueError, match="symlink"):
        write_service_definition(link, b"other")
