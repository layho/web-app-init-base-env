"""Exercise the first HostOps switch and rollback without changing launchd."""

import json
import os
from pathlib import Path
import plistlib
from types import SimpleNamespace
import uuid

import pytest

from deploy.hostops import activate_probe_hostops as probe


@pytest.fixture
def host(tmp_path, monkeypatch):
    for constant in ("STATE", "MAINT_ROOT", "AGENT_ROOT", "IPC", "LAUNCH"):
        value = tmp_path / constant.lower()
        if constant != "IPC":
            value.mkdir()
        monkeypatch.setattr(probe, constant, value)
    for constant, path in {
        "TIMER": "timer", "UPGRADER": tmp_path / "upgrader", "INSTALLER": tmp_path / "installer",
        "REGISTRY": probe.STATE / "registry", "GRANTS": probe.STATE / "grants", "JOURNAL": probe.STATE / "joint",
        "LAUNCHERS": tuple(tmp_path / k for k in ("codex", "grok", "deepseek")),
    }.items():
        monkeypatch.setattr(probe, constant, path)
    optional = {probe.REGISTRY, probe.GRANTS, probe.STATE / "entry-release.json"}
    monkeypatch.setattr(probe, "OPTIONAL", optional)
    agent_unit = probe.LAUNCH / (probe.AGENT + ".plist")
    entry = probe.MAINT_ROOT / "maintenance.py"
    policy = probe.STATE / "policy.json"
    paths = {path: 0o600 for path in [probe.UPGRADER, probe.INSTALLER, agent_unit, entry, policy,
                                    *probe.LAUNCHERS, *optional]}
    monkeypatch.setattr(probe, "FILES", paths)
    before, after, approved = "a" * 64, "b" * 64, "c" * 64
    for name in ("current", "known-good"):
        (probe.AGENT_ROOT / name).symlink_to(before)
    for path in paths.keys() - optional:
        path.touch(mode=0o600)
        path.write_bytes(("before:" + path.name).encode())
    entry_sha = probe.digest(entry.read_bytes())
    policy.write_text(json.dumps({"version": 5, "trusted_digests": {
        "maintenance-entry": entry_sha, "agent-runtime": "d" * 64}}))
    original_files = {p: p.read_bytes() for p in paths.keys() - optional}
    jobs = set((*probe.EXECUTORS, probe.TIMER, probe.AGENT, probe.MAINTENANCE))
    original_jobs = jobs.copy()
    events = []
    options = {"fail": None, "frozen": False, "busy": False}
    installed = {"sha": before}
    row = [3, "gitea", "http://127.0.0.1:3000/api/v1", str(uuid.uuid4()), "active"]

    def inject(point):
        if options["fail"] == point:
            options["fail"] = None
            raise probe.Abort(point)

    def stop(label):
        jobs.discard(label)
        events.append(("stop", label))
        if label == probe.TIMER:
            inject("stop_timer")

    def start(label):
        if label == probe.AGENT:
            installed["sha"] = str((probe.AGENT_ROOT / "current").readlink())
        if label == probe.TIMER:
            inject("resume_timer")
        jobs.add(label)
        events.append(("start", label))

    def signal_agent(sig):
        options["frozen"] = sig == "SIGSTOP"
        events.append(("signal", sig))

    def state_query():
        return {"busy": options["frozen"] and options["busy"], "probe": row}

    def material(_directory, _approved, stage):
        for name in probe.BUNDLE:
            (stage / name).write_bytes(name.encode())
        return {"agent_runtime_sha256": after, "sha256": {
            name: probe.digest((stage / name).read_bytes()) for name in probe.BUNDLE}}

    def combined_agent(*args, **kwargs):
        assert options["frozen"] is False
        assert probe.TIMER not in jobs and not set(probe.EXECUTORS) & jobs
        for name in ("current", "known-good"):
            path = probe.AGENT_ROOT / name
            path.unlink()
            path.symlink_to(after)
        installed["sha"] = after
        agent_unit.write_bytes(b"new definition")
        inject("switch_agent")

    def auth(_stage, action, source):
        if action == "authorize-app-lifecycle":
            probe.REGISTRY.write_bytes(source.read_bytes())
            probe.IPC.mkdir(mode=0o700)
            (probe.IPC / "policy.lock").touch()
        else:
            probe.GRANTS.write_bytes(source.read_bytes())
            inject("authorize_probe")

    def maintenance(_source, _sha, _generation, *, agent_runtime, prior_agent_runtime):
        assert agent_runtime == after and prior_agent_runtime == before
        entry.write_bytes(b"new maintenance")
        (probe.STATE / "entry-release.json").write_text(json.dumps({"state": "applied"}))
        inject("switch_maintenance")

    def health(sha):
        assert installed["sha"] == sha

    helper = {"_protected_directory": lambda _path: None, "_verify_live_agent_release": health,
              "_policy_status": lambda: {"policy_version": 5, "entry_sha256": probe.digest(entry.read_bytes())},
              "stage_automation": lambda *_args: None, "change_entry": maintenance, "JOURNAL_LIMIT": 512 * 1024}
    installer = {"verified_generation": lambda *_args: {}, "artifact": lambda _source: (after, {})}
    upgrader = {"_busy": lambda: False, "_ensure_check": lambda *_args: None,
                "launcher_action": lambda *_args: before, "retarget_launcher": lambda *_args: b"new launcher",
                "_owner_pinned_predecessor": lambda *_args: True}
    read = probe.read
    monkeypatch.setattr(probe, "read", lambda path, limit, **kwargs: read(path, limit))
    monkeypatch.setattr(probe, "approved_material", material)
    monkeypatch.setattr(probe, "load", lambda _stage, name: {
        "install-maintenance-entry.py": helper, "install-agent.py": installer,
        "release-upgrade.py": upgrader}[name])
    monkeypatch.setattr(probe, "inspect_job", lambda label: "loaded" if label in jobs else None)
    monkeypatch.setattr(probe, "job_pid", lambda label: 123 if label in jobs and label != probe.TIMER else None)
    monkeypatch.setattr(probe, "command", lambda *args, **kwargs: (
        SimpleNamespace(returncode=0, stdout=b"T") if args[0] == "/bin/ps" else combined_agent(*args, **kwargs)))
    monkeypatch.setattr(probe, "stop", stop)
    monkeypatch.setattr(probe, "start", start)
    monkeypatch.setattr(probe, "signal_agent", signal_agent)
    monkeypatch.setattr(probe, "state_query", state_query)
    monkeypatch.setattr(probe, "appctl", auth)
    monkeypatch.setattr(probe, "profiles", lambda action, *_args, **_kw: inject("publish_profiles") if action == "write" else None)
    monkeypatch.setattr(probe, "probe_policy", lambda *_args: ({"applications": {probe.APP: {}}}, [], {}))
    monkeypatch.setattr(probe, "verify_scope", lambda *_args: inject("verify_probe"))
    monkeypatch.setattr(probe, "verify_delegations", lambda *_args: inject("read_delegations"))
    original_lstat = Path.lstat

    def lstat(path):
        info = original_lstat(path)
        fields = list(info)
        fields[4] = 0
        return os.stat_result(fields)

    monkeypatch.setattr(Path, "lstat", lstat)
    return SimpleNamespace(before=before, after=after, approved=approved, options=options, jobs=jobs, events=events,
                           original_jobs=original_jobs, original_files=original_files, optional=optional)


@pytest.mark.parametrize("failure", [
    "stop_timer", "switch_agent", "authorize_probe", "read_delegations", "switch_maintenance", "verify_probe",
    "resume_timer", "publish_profiles",
])
def test_partial_switch_restores_config_services_and_schedule(host, tmp_path, failure):
    host.options["fail"] = failure
    with pytest.raises(probe.Abort, match=failure):
        probe.activate(tmp_path, host.approved, host.before)
    assert json.loads(probe.JOURNAL.read_bytes())["stage"] == "rolled_back"
    assert host.jobs == host.original_jobs and not host.options["frozen"]
    assert all(p.read_bytes() == before for p, before in host.original_files.items())
    assert all(not p.exists() for p in host.optional) and not probe.IPC.exists()
    assert probe.selection("current") == probe.selection("known-good") == host.before


def test_running_or_recently_claimed_task_is_never_interrupted(host, tmp_path):
    host.options["busy"] = True
    with pytest.raises(probe.Abort, match="active Agent execution"):
        probe.activate(tmp_path, host.approved, host.before)
    assert not any(kind == "stop" and label in probe.EXECUTORS for kind, label in host.events)
    assert host.jobs == host.original_jobs and not host.options["frozen"]
    assert probe.selection("current") == host.before


def test_success_enables_verified_release_before_reopening_task_admission(host, tmp_path):
    probe.activate(tmp_path, host.approved, host.before)
    assert json.loads(probe.JOURNAL.read_bytes())["stage"] == "complete"
    assert probe.selection("current") == probe.selection("known-good") == host.after
    assert host.jobs == host.original_jobs and not host.options["frozen"]
    assert host.events[-1] == ("signal", "SIGCONT")
    assert probe.REGISTRY.exists() and probe.GRANTS.exists()


def test_darwin_rollback_preserves_service_access_to_release_links(host):
    import sys

    if sys.platform != "darwin":
        pytest.skip("Darwin applies umask to symbolic links")
    old_mask = os.umask(0o077)
    try:
        for name in ("current", "known-good"):
            link = probe.AGENT_ROOT / name
            link.unlink()
            link.symlink_to(host.before)
            assert (link.lstat().st_mode & 0o777) == 0o700
        record = {"stage": "rolled_back", "selection": {"current": host.before, "known-good": host.before}}
        probe.repair_reverted_selections(record, host.before)
        for name in record["selection"]:
            assert (probe.AGENT_ROOT / name).lstat().st_mode & 0o777 == 0o755
            assert probe.selection(name) == host.before
        assert os.umask(old_mask) == 0o077
    finally:
        os.umask(old_mask)


@pytest.mark.parametrize("body, expected", [
    ({"error": "hostops_delegation_unavailable"}, "HTTP 503, hostops_delegation_unavailable"),
    ({"error": "synthetic secret payload"}, "HTTP 503)"),
])
def test_bridge_failure_reports_only_machine_readable_reason(monkeypatch, body, expected):
    response = SimpleNamespace(status=503, read=lambda _limit: json.dumps(body).encode())
    connection = SimpleNamespace(request=lambda *_args: None, getresponse=lambda: response, close=lambda: None)
    monkeypatch.setattr(probe, "agent_connection", lambda: connection)
    with pytest.raises(probe.Abort) as error:
        probe.send_probe("synthetic", {}, 200)
    assert expected in str(error.value)
    assert "synthetic secret payload" not in str(error.value)


def test_probe_resource_paths_match_maintenance_when_launch_account_has_no_login_home(monkeypatch):
    import runpy

    source = Path(__file__).resolve().parents[1] / "deploy/app-init/maintenance.py"
    helper = runpy.run_path(str(source))
    monkeypatch.setattr(probe.pwd, "getpwnam", lambda account: SimpleNamespace(pw_dir="/var/empty"))
    locations = probe.probe_resource_locations()
    for role, suffix in helper["LIFECYCLE_AGENT_FILE_SUFFIXES"].items():
        assert locations[role] == (helper["LIFECYCLE_AGENT_FILES"] / (probe.PROJECT + suffix),
                                   "_basepreview", False)
    for role, suffix in helper["LIFECYCLE_AGENT_LOG_SUFFIXES"].items():
        base = helper["LIFECYCLE_AGENT_LOGS"]
        if role.startswith("agent-poll"):
            base /= "poll-logs"
        assert locations[role] == (base / (probe.PROJECT + suffix), "_basepreview", False)


def test_probe_policy_still_rejects_a_redirected_credential(tmp_path, monkeypatch):
    real = tmp_path.resolve() / "credential"
    real.write_text("synthetic content")
    link = real.with_name("redirected")
    link.symlink_to(real)
    monkeypatch.setattr(probe, "probe_resource_locations", lambda: {
        "agent-app-token": (link, "_basepreview", False)})
    monkeypatch.setattr(probe.pwd, "getpwnam", lambda account: SimpleNamespace(pw_uid=501))
    row = [3, "gitea", "http://127.0.0.1:3000/api/v1", str(uuid.uuid4()), "active"]
    with pytest.raises(probe.Abort, match="Probe path changed type: agent-app-token"):
        probe.probe_policy(row, "a" * 64)


def test_only_probe_bindings_pass_the_existing_root_registry_and_grant_validators(tmp_path, monkeypatch):
    import runpy
    import time

    source = Path(__file__).resolve().parents[1] / "deploy/app-init/maintenance.py"
    helper = runpy.run_path(str(source))
    identities = {"layho": SimpleNamespace(pw_uid=501, pw_dir="/Users/layho"),
                  "_baseagent": SimpleNamespace(pw_uid=499, pw_dir="/private/var/empty")}
    monkeypatch.setattr(probe.pwd, "getpwnam", identities.__getitem__)
    monkeypatch.setattr(probe, "LAUNCH", tmp_path)
    monkeypatch.setattr(probe, "probe_resource_locations", lambda: {
        "agent-workspace": (tmp_path / "absent", "_basepreview", True)})
    read = probe.read
    monkeypatch.setattr(probe, "read", lambda path, size, **_kw: read(path, size))
    for env in probe.PORTS:
        label = "com.appinit." + probe.APP[:12] + (".preview" if env == "preview" else "")
        for role in probe.WEB_ROLES:
            unit = label + "." + role
            (tmp_path / (unit + ".plist")).write_bytes(plistlib.dumps({"Label": unit, "UserName": "layho"}))
    for role, unit in probe.AGENT_ROLES.items():
        account = "layho" if role == "agent-coordinator" else "_basepreview"
        (tmp_path / (unit + ".plist")).write_bytes(plistlib.dumps({"Label": unit, "UserName": account}))
    row = [3, "gitea", "http://127.0.0.1:3000/api/v1", str(uuid.uuid4()), "active"]
    policy, grants, files = probe.probe_policy(row, "a" * 64)
    assert "runtime" not in policy["applications"][probe.APP]["environments"]["preview"]["automation"]
    assert helper["_validate_lifecycle_registry"](policy) == policy
    assert helper["_validated_controller_delegations"](grants, policy, int(time.time())) == grants
    assert set(policy["applications"]) == {probe.APP}
    assert {entry["repository"] for entry in grants} == {probe.REPO}
    assert len(files) == 9


def test_interrupted_transaction_can_recover_with_the_same_approved_material(host, tmp_path, monkeypatch):
    restore = probe.restore
    host.options["fail"] = "switch_agent"

    def interrupted(*_args):
        raise SystemExit("interrupted before rollback")

    monkeypatch.setattr(probe, "restore", interrupted)
    with pytest.raises(SystemExit, match="interrupted"):
        probe.activate(tmp_path, host.approved, host.before)
    assert json.loads(probe.JOURNAL.read_bytes())["stage"] == "switch_agent"
    with pytest.raises(probe.Abort, match="incomplete"):
        probe.activate(tmp_path, "d" * 64, host.before, recover=True)
    monkeypatch.setattr(probe, "restore", restore)
    probe.activate(tmp_path, host.approved, host.before, recover=True)
    assert host.jobs == host.original_jobs
    assert probe.selection("current") == host.before
    assert all(path.read_bytes() == content for path, content in host.original_files.items())


def test_candidate_files_are_verified_before_staging_their_bytes(tmp_path):
    directory = tmp_path / "material"
    stage = tmp_path / "stage"
    directory.mkdir()
    stage.mkdir()
    manifest = {"sha256": {name: "0" * 64 for name in probe.BUNDLE},
                "agent_source": {"app/__init__.py": "0" * 64}}
    raw = probe.encoded(manifest)
    (directory / "manifest.json").write_bytes(raw)
    with pytest.raises(probe.Abort, match="manifest digest"):
        probe.approved_material(directory, "a" * 64, stage)
    for name in probe.BUNDLE:
        (directory / name).write_bytes(b"untrusted input")
    with pytest.raises(probe.Abort, match="candidate file digest differs"):
        probe.approved_material(directory, probe.digest(raw), stage)
    assert not list(stage.iterdir())


def test_candidate_bundle_preserves_an_empty_python_package_file(tmp_path):
    directory = tmp_path / "material"
    stage = tmp_path / "stage"
    directory.mkdir()
    stage.mkdir()
    init = directory / "agent-source/app/__init__.py"
    init.parent.mkdir(parents=True)
    init.touch()
    for name in probe.BUNDLE:
        (directory / name).write_bytes(b"approved")
    inventory = {"app/__init__.py": probe.digest(b"")}
    manifest = {"sha256": {name: probe.digest(b"approved") for name in probe.BUNDLE},
                "agent_source": inventory, "agent_runtime_sha256": probe.digest(
                    json.dumps(inventory, sort_keys=True, separators=(",", ":")).encode())}
    raw = probe.encoded(manifest)
    (directory / "manifest.json").write_bytes(raw)
    assert probe.approved_material(directory, probe.digest(raw), stage) == manifest
    assert (stage / "agent-source/app/__init__.py").read_bytes() == b""


def test_root_children_hold_the_joint_lock_but_nonroot_workers_do_not_inherit_it(tmp_path, monkeypatch):
    calls = []
    def run(*args, **kw):
        calls.append(kw)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(probe.subprocess, "run", run)
    lock = tmp_path / "lock"
    with lock.open("w") as descriptor:
        monkeypatch.setattr(probe, "TRANSACTION_FD", descriptor.fileno())
        probe.command("/bin/launchctl", "print", "system/base-agent")
        probe.command("/usr/bin/python3", "-IB", "-c", "pass", user=501)
        assert calls[0]["pass_fds"] == (descriptor.fileno(),)
        assert "pass_fds" not in calls[1]
