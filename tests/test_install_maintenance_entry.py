"""Exercise the protected upgrade transaction without changing system services."""
import base64
import json
import os
import stat
import subprocess

import pytest

from deploy.hostops import install_maintenance_entry as installer


@pytest.fixture
def installed(tmp_path, monkeypatch):
    runtime = tmp_path / "runtime"
    state = tmp_path / "state"
    runtime.mkdir()
    state.mkdir()
    entry = runtime / "maintenance.py"
    entry.write_bytes(b"previous = True\n")
    policy = state / "policy.json"
    document = {"version": 5, "authorized_uids": [0, 501], "actions": ["diagnostics"],
                "trusted_digests": {"maintenance-entry": installer._hash(entry.read_bytes()),
                                    "maintenance": "a" * 64}}
    policy.write_text(json.dumps(document))
    candidate = tmp_path / "candidate.py"
    candidate.write_bytes(b"candidate = True\n")
    monkeypatch.setattr(installer.os, "geteuid", lambda: 0)
    monkeypatch.setattr(installer, "_protected_directory", lambda path: None)
    read = installer._read
    monkeypatch.setattr(installer, "_read", lambda path, limit, **kw: read(path, limit))
    return runtime, state, entry, policy, candidate


def test_upgrade_preserves_existing_authorization_and_records_runtime_identity(installed):
    runtime, state, entry, policy, candidate = installed
    digest = installer._hash(candidate.read_bytes())
    old_policy = json.loads(policy.read_bytes())
    receipt = []
    def activate(expected, revision, **kwargs):
        assert installer._hash(entry.read_bytes()) == expected
        assert json.loads(policy.read_bytes())["trusted_digests"]["maintenance-entry"] == expected
        receipt.append((expected, revision))
    result = installer.change_entry(candidate, digest, 8, runtime=runtime, state=state, activate=activate,
                                    status=lambda: {"policy_version": 5})
    assert result == {"state": "applied", "generation": 8, "entry_sha256": digest}
    old_policy["trusted_digests"]["maintenance-entry"] = digest
    assert json.loads(policy.read_bytes()) == old_policy
    assert receipt == [(digest, 5)]
    assert json.loads((state / "entry-release.json").read_bytes())["state"] == "applied"
    with pytest.raises(installer.ReleaseError, match="generation must advance"):
        installer.change_entry(candidate, digest, 8, runtime=runtime, state=state, activate=activate)


def test_wrong_digest_never_changes_installed_entry(installed):
    runtime, state, entry, policy, candidate = installed
    before = entry.read_bytes(), policy.read_bytes()
    with pytest.raises(installer.ReleaseError, match="approved entry"):
        installer.change_entry(candidate, "0" * 64, 1, runtime=runtime, state=state)
    assert (entry.read_bytes(), policy.read_bytes()) == before
    assert not (state / "entry-release.json").exists()


def test_activation_failure_restores_old_bytes_and_preserves_receipt(installed):
    runtime, state, entry, policy, candidate = installed
    before = entry.read_bytes(), policy.read_bytes()
    approved = installer._hash(candidate.read_bytes())
    def activate(expected, revision, *, legacy=False):
        if expected == approved:
            raise subprocess.TimeoutExpired("launchctl", 1)
        assert legacy and expected == installer._hash(before[0])
    with pytest.raises(installer.ReleaseError, match="prior trusted entry restored"):
        installer.change_entry(candidate, approved, 2, runtime=runtime, state=state, activate=activate,
                               status=lambda: {"policy_version": 5})
    assert (entry.read_bytes(), policy.read_bytes()) == before
    assert json.loads((state / "entry-release.json").read_bytes())["state"] == "rolled_back"


def test_pending_upgrade_can_be_reverted_without_using_candidate_code(installed):
    runtime, state, entry, policy, candidate = installed
    before = entry.read_bytes(), policy.read_bytes()
    approved = installer._hash(candidate.read_bytes())
    def interrupt(*_args, **_kwargs):
        raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        installer.change_entry(candidate, approved, 3, runtime=runtime, state=state, activate=interrupt,
                               status=lambda: {"policy_version": 5})
    assert json.loads((state / "entry-release.json").read_bytes())["state"] == "pending"
    with pytest.raises(installer.ReleaseError, match="indeterminate"):
        installer.change_entry(candidate, approved, 4, runtime=runtime, state=state, activate=interrupt)
    installer.change_entry(runtime=runtime, state=state, activate=lambda *_a, **_kw: None)
    assert (entry.read_bytes(), policy.read_bytes()) == before


def test_maintenance_only_upgrade_and_rollback_preserve_the_agent_release_hold(installed):
    runtime, state, entry, policy, candidate = installed
    configuration = json.loads(policy.read_bytes())
    configuration["trusted_digests"]["agent-runtime"] = "b" * 64
    policy.write_text(json.dumps(configuration))
    paired_release = state / "entry-release.json"
    paired_release.write_text('{"state":"applied","candidate_agent_runtime":"' + "b" * 64 + '"}')
    original_receipt = paired_release.read_bytes()
    original_entry = entry.read_bytes()
    verified = []
    verify = verified.append
    activate = lambda *args, **kwargs: None
    installer.change_entry(candidate, installer._hash(candidate.read_bytes()), 1, runtime=runtime, state=state,
                           activate=activate, status=lambda: {"policy_version": 5},
                           verify_agent=verify, maintenance_only=True)
    assert verified == ["b" * 64]
    assert paired_release.read_bytes() == original_receipt
    installer.change_entry(runtime=runtime, state=state, activate=activate, maintenance_only=True)
    assert paired_release.read_bytes() == original_receipt
    assert entry.read_bytes() == original_entry


def test_trusted_release_acl_rejects_write_grants():
    assert installer._readonly_acl("mode details\n 0: user:_basepreview allow list,search,readattr,readextattr")
    assert not installer._readonly_acl("mode details\n 0: user:_basepreview allow add_file,delete_child")
    assert not installer._readonly_acl("mode details\nunexpected ACL line")


def test_automation_material_is_digest_bound_and_never_runs_the_bundled_programs(installed, monkeypatch):
    runtime, state, entry, policy, source = installed
    original = os.fstat

    def root_file(fd):
        values = list(original(fd))
        values[4] = 0
        return os.stat_result(values)

    monkeypatch.setattr(installer.os, "fstat", root_file)
    raw = b"raise RuntimeError('staging must not execute this program')\n"
    document = {"schema": 1, "files": {name: base64.b64encode(raw).decode("ascii")
                                       for name in installer.AUTOMATION_FILES}}
    material = json.dumps(document).encode("ascii")
    source.write_bytes(material)
    expected = installer._hash(material)
    previous_umask = os.umask(0o077)
    try:
        assert installer.stage_automation(source, expected, runtime=runtime) == {
            "state": "staged", "automation_sha256": expected}
    finally:
        os.umask(previous_umask)
    parent = runtime / "automation-material"
    target = parent / expected
    assert stat.S_IMODE(parent.stat().st_mode) == 0o711
    assert stat.S_IMODE(target.stat().st_mode) == 0o755
    assert stat.S_IMODE((target / "app_coordinator.py").stat().st_mode) == 0o644
    assert (target / "app_coordinator.py").read_bytes() == raw
    assert entry.read_bytes() == b"previous = True\n"
    assert not (state / "entry-release.json").exists()
    parent.chmod(0o700)
    target.chmod(0o700)
    unrelated = parent / ("e" * 64)
    unrelated.mkdir(mode=0o700)
    assert installer.stage_automation(source, expected, runtime=runtime)["state"] == "staged"
    assert stat.S_IMODE(parent.stat().st_mode) == 0o711
    assert stat.S_IMODE(target.stat().st_mode) == 0o755
    assert stat.S_IMODE(unrelated.stat().st_mode) == 0o700
    parent.chmod(0o700)
    target.chmod(0o700)
    (target / "delivery_lane.py").write_bytes(b"changed = True\n")
    with pytest.raises(installer.ReleaseError, match="differs from the approved bundle"):
        installer.stage_automation(source, expected, runtime=runtime)
    assert stat.S_IMODE(parent.stat().st_mode) == stat.S_IMODE(target.stat().st_mode) == 0o700
    assert (target / "delivery_lane.py").read_bytes() == b"changed = True\n"


def test_staging_rejects_an_unapproved_hash_or_a_noncanonical_inventory(installed):
    runtime, _, _, _, source = installed
    source.write_text(json.dumps({"schema": 1, "files": {"../foreign.py": "YWJj"}}))
    with pytest.raises(installer.ReleaseError, match="differs from the approved artifact"):
        installer.stage_automation(source, "0" * 64, runtime=runtime)
    with pytest.raises(installer.ReleaseError, match="fixed inventory"):
        installer.stage_automation(source, installer._hash(source.read_bytes()), runtime=runtime)
    assert not (runtime / "automation-material").exists()


def test_lifecycle_entry_upgrade_can_pin_only_the_approved_live_agent_release(installed):
    runtime, state, entry, policy, candidate = installed
    prior = (entry.read_bytes(), policy.read_bytes())
    release = "b" * 64
    expected = installer._hash(candidate.read_bytes())

    def refuse(_):
        raise installer.ReleaseError("release is not live")

    with pytest.raises(installer.ReleaseError, match="not live"):
        installer.change_entry(candidate, expected, 2, runtime=runtime, state=state, agent_runtime=release,
                               verify_agent=refuse)
    assert (entry.read_bytes(), policy.read_bytes()) == prior
    verified = []
    result = installer.change_entry(
        candidate, expected, 2, runtime=runtime, state=state, agent_runtime=release,
        verify_agent=verified.append, activate=lambda *a, **kw: None, status=lambda: {"policy_version": 5})
    assert verified == [release] and result["agent_runtime_sha256"] == release
    pins = json.loads(policy.read_bytes())["trusted_digests"]
    assert pins["agent-runtime"] == release and pins["maintenance-entry"] == expected
    installer.change_entry(runtime=runtime, state=state, activate=lambda *a, **kw: None)
    assert (entry.read_bytes(), policy.read_bytes()) == prior


def test_lifecycle_entry_rollback_refuses_to_overwrite_an_external_agent_pin(installed):
    runtime, state, entry, policy, candidate = installed
    expected = installer._hash(candidate.read_bytes())
    installer.change_entry(
        candidate, expected, 2, runtime=runtime, state=state, agent_runtime="b" * 64,
        verify_agent=lambda _: None, activate=lambda *a, **kw: None, status=lambda: {"policy_version": 5})
    updated = json.loads(policy.read_bytes())
    updated["trusted_digests"]["agent-runtime"] = "c" * 64
    policy.write_text(json.dumps(updated))

    with pytest.raises(installer.ReleaseError, match="changed outside"):
        installer.change_entry(runtime=runtime, state=state, activate=lambda *a, **kw: None)
    assert entry.read_bytes() == candidate.read_bytes()
    assert json.loads(policy.read_bytes()) == updated
