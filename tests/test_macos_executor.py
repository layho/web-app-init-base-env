import errno
import hashlib
import inspect
import json
import os
import pwd
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path

import pytest

from deploy.agent_service.executor import ServiceUnavailable, ipc_failure_label
from deploy.agent_service.install import (
    artifact, classify_service_definition, service_definition, write_service_definition,
)
from deploy.agent_service import macos_executor
from deploy.agent_service.macos_executor import (
    DIGEST, INSTALLER_DIGEST, access_report, entries_added, launcher_settings, launcher_source,
    measure_directory_model, drop_privileges, measure_for_install, plan, require_migrated_definition,
    require_operator,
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
    assert plan("group", set(), probe(groups=[12, 61, 100, 498, 701]), 498, 499) == ("add-user-search",)
    assert plan(
        "group", set(), probe(connect=True, errno=None, groups=[12, 61, 100, 498, 701]), 498, 499,
    ) == ("use", "acl")
    assert plan(
        "group", {"search"}, probe(groups=[12, 61, 100, 498, 701]), 498, 499,
    ) == ("stop", "EACCES")
    assert plan(
        "group", set(), probe(connect=True, state=True, groups=[12, 61, 100, 498, 701]), 498, 499,
    ) == ("stop", "isolation")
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
    assert DIGEST in source
    assert "runtime changed; operator review required" in source
    # Both checked-in review pins must match their complete release bytes.
    root = Path(__file__).resolve().parents[1]
    assert DIGEST == artifact(root)[0]
    assert INSTALLER_DIGEST == hashlib.sha256((root / "deploy/agent_service/install.py").read_bytes()).hexdigest()
    user_search = inspect.getsource(macos_executor.add_user_search)
    assert "allow search" in user_search
    assert "allow write" not in user_search
    assert "group_search" not in user_search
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
    assert measured["uid"] == os.geteuid()
    assert measured["gid"] == os.getegid()
    assert measured["uid"] > 0
    assert {key: measured[key] for key in (
        "recreated", "permission_denied", "replaced_object_refused", "recovered_after_exit",
    )} == {
        "recreated": True,
        "permission_denied": True,
        "replaced_object_refused": True,
        "recovered_after_exit": True,
    }
    assert report["directory_model"] == "measured"
    assert report["production_service"] == "not-measured"
    assert report["uid"] == os.geteuid()
    assert access_report({"recreated": True})["directory_model"] == "failed"
    assert access_report({
        "recreated": True, "permission_denied": True, "replaced_object_refused": True,
        "recovered_after_exit": True, "uid": 0, "gid": 0,
    })["directory_model"] == "failed"
    with pytest.raises(RuntimeError, match="service path"):
        measure_directory_model(Path("/private/var/db/base-agent/socket/not-measured"))


def test_root_measurement_stops_before_creating_a_directory(monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 0)

    def forbid(*_args, **_kwargs):
        raise AssertionError("root measurement created a directory")

    monkeypatch.setattr(tempfile, "mkdtemp", forbid)
    with pytest.raises(RuntimeError, match="root"):
        measure_directory_model(Path("/tmp/ba-root-check/unused"))
    with pytest.raises(RuntimeError, match="identity"):
        require_operator(pwd.getpwuid(0))
    assert "measure_directory_model(" not in inspect.getsource(macos_executor.install)
    assert "measure_for_install(operator)" in inspect.getsource(macos_executor.install)


def test_root_drop_clears_groups_and_rejects_a_process_that_stays_root(monkeypatch):
    seen = []
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(os, "getegid", lambda: 0)
    monkeypatch.setattr(os, "setgroups", lambda groups: seen.append(("setgroups", tuple(groups))))
    monkeypatch.setattr(os, "setgid", lambda gid: seen.append(("setgid", gid)))
    monkeypatch.setattr(os, "setuid", lambda uid: seen.append(("setuid", uid)))
    accounts = {
        "_baseagent": pwd.struct_passwd(("_baseagent", "x", 499, 499, "", "/var/empty", "/usr/bin/false")),
        "_basecodex": pwd.struct_passwd(("_basecodex", "x", 498, 498, "", "/var/empty", "/usr/bin/false")),
    }
    monkeypatch.setattr(pwd, "getpwnam", lambda name: accounts[name])
    user = pwd.struct_passwd(("layho", "x", 501, 20, "layho", "/Users/layho", "/bin/zsh"))
    with pytest.raises(RuntimeError, match="identity"):
        drop_privileges(user)
    assert seen[:3] == [("setgroups", ()), ("setgid", user.pw_gid), ("setuid", user.pw_uid)]


def test_missing_service_account_stops_before_measurement(monkeypatch):
    def missing(name):
        raise KeyError(name)

    monkeypatch.setattr(pwd, "getpwnam", missing)

    def forbid(*_args, **_kwargs):
        raise AssertionError("measurement created a directory")

    monkeypatch.setattr(tempfile, "mkdtemp", forbid)
    user = pwd.struct_passwd(("layho", "x", 501, 20, "layho", "/Users/layho", "/bin/zsh"))
    with pytest.raises(RuntimeError, match="identity"):
        require_operator(user)
    with pytest.raises(RuntimeError, match="identity"):
        measure_for_install(user)


@pytest.mark.skipif(pwd.getpwuid(os.geteuid()).pw_name != "layho", reason="host operator measurement")
def test_install_measurement_runs_in_a_dropped_child():
    completed = subprocess.run(
        ["/usr/bin/python3", "-I", "-c",
         "import json, os, pwd, sys\n"
         "sys.path.insert(0, sys.argv[1])\n"
         "from deploy.agent_service.macos_executor import measure_for_install\n"
         "print(json.dumps(measure_for_install(pwd.getpwuid(os.geteuid()))))\n",
         str(Path(__file__).resolve().parents[1])],
        check=False, capture_output=True, text=True, timeout=30,
    )
    assert completed.returncode == 0, completed.stderr
    report = json.loads(completed.stdout)
    assert report["directory_model"] == "measured"
    assert report["production_service"] == "not-measured"
    assert report["uid"] == os.geteuid()
    assert report["gid"] == os.getegid()
    assert report["uid"] > 0
    assert report["permission_denied"] is True


def test_acl_rollback_records_only_new_entries():
    assert entries_added(["user:_baseagent allow search"], ["user:_baseagent allow search",
                                                            "user:_basecodex allow search"]) == [
        "user:_basecodex allow search",
    ]


def test_migrated_definition_accepts_only_the_rendered_socket_writer(tmp_path):
    import plistlib
    root = Path(__file__).resolve().parents[1]
    relative = "deploy/agent_service/service/com.layho.base-agent.plist"
    template = (root / relative).read_bytes()
    release = tmp_path / ("b" * 64)
    destination = release / relative
    destination.parent.mkdir(parents=True)
    destination.write_bytes(template)
    rendered = template.replace(b"__HOST_ID__", b"macmini-office")
    require_migrated_definition(release, rendered)
    from deploy.agent_service.install import public_preview_definition
    protected = public_preview_definition(rendered)
    require_migrated_definition(release, protected, public_preview_definition)
    protected_args = plistlib.loads(protected)["ProgramArguments"]
    protected_writers = tuple(
        protected_args[index + 1] for index, item in enumerate(protected_args) if item == "--socket-writer")
    assert protected_writers == ("_basecodex", "_basepreview", "layho")
    assert protected_writers[0] == "_basecodex"
    with pytest.raises(RuntimeError, match="migrated"):
        require_migrated_definition(release, protected.replace(b"_basepreview", b"_untrusted"),
                                    public_preview_definition)
    args = plistlib.loads(rendered)["ProgramArguments"]
    assert args[args.index("--socket-writer") + 1] == "_basecodex"
    assert "file_inherit" not in rendered.decode()
    with pytest.raises(RuntimeError, match="migrated"):
        require_migrated_definition(release, rendered.replace(b"_basecodex", b"_baseagent"))
    with pytest.raises(RuntimeError, match="migrated"):
        require_migrated_definition(release, rendered + b"\n")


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
