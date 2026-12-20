"""Verify library tests: snapshot integrity, checks, gate resolution and evidence."""
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from app import verify
from app.verify import RuleResult, Snapshot, VerifyError, necessary_failures, run_check


def test_snapshot_integrity_and_rules():
    snapshot = Snapshot.load()
    assert snapshot.version == 1
    assert len(snapshot.rules) >= 4
    categories = {rule.category for rule in snapshot.rules}
    assert "platform" in categories and "history_regression" in categories


def test_tampered_snapshot_is_rejected(tmp_path):
    target = tmp_path / "snapshot.json"
    shutil.copy(verify.SNAPSHOT_PATH, target)
    data = json.loads(target.read_text())
    data["rules"][0]["necessity"] = "observation"  # candidate self-weakening
    target.write_text(json.dumps(data, indent=1))
    with pytest.raises(VerifyError, match="digest mismatch"):
        Snapshot.load(path=target)


def test_invalid_snapshot_shapes_are_rejected(tmp_path):
    target = tmp_path / "snapshot.json"
    target.write_text('{"version": 1, "rules": [{"id": "x", "unknown_field": 1}]}')
    with pytest.raises(VerifyError, match="digest mismatch|invalid rule"):
        Snapshot.load(path=target)


def test_platform_ps_sanity_check_passes():
    rule = next(rule for rule in Snapshot.load().rules if rule.check == "platform_ps_sanity")
    result = run_check(rule)
    assert result.state == "pass" and result.executed


def test_unknown_check_is_invalid():
    from app.verify import Rule
    result = run_check(Rule(id="R-X", category="platform", check="no_such_check"))
    assert result.state == "invalid"


def test_observation_noop_is_not_a_pass():
    snapshot = Snapshot.load()
    rule = next(item for item in snapshot.rules if item.id == "R-QG-E2E")
    assert rule.check == "noop" and rule.necessity == "observation"
    result = run_check(rule)
    assert result.state == "skip"
    assert result.executed is False
    assert "not a pass" in result.detail
    assert necessary_failures([result], snapshot) == []
    for item in snapshot.rules:
        if item.check != "noop":
            continue
        observed = run_check(item)
        assert observed.state == "skip" and observed.executed is False
        assert necessary_failures([observed], snapshot) == []


def test_necessary_failures_blocks_only_required_rules():
    snapshot = Snapshot.load()
    failed_required = RuleResult(rule="R-QG-PS", state="fail", detail="x")
    failed_observation = RuleResult(rule="R-QG-E2E", state="fail", detail="x")
    unknown_required = RuleResult(rule="R-QG-PS", state="unknown", detail="x")
    blockers = necessary_failures([failed_required, failed_observation, unknown_required], snapshot)
    assert [item.rule for item in blockers] == ["R-QG-PS", "R-QG-PS"]


def test_evidence_bindings_and_redactions():
    record = verify.evidence(
        {"host": "test-host", "project": "p", "environment": "preview",
         "head": "a" * 40, "base": "b" * 40, "rules_version": 1},
        [RuleResult(rule="R-QG-PS", state="pass")],
        rules_digest=verify.SNAPSHOT_DIGEST, duration=0.1, redactions=("host",))
    assert record["schema"] == 1
    assert "host" not in record
    assert record["head"] == "a" * 40
    assert record["rules_digest"] == verify.SNAPSHOT_DIGEST
    assert record["results"][0]["state"] == "pass"


def _make_base_repo(tmp_path, base_snapshot=None, base_verify=None):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@t"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "t"], check=True)
    (repo / "app").mkdir()
    shutil.copy(verify.SNAPSHOT_PATH, repo / "app" / "verify_rules_snapshot.json")
    shutil.copy(Path(verify.__file__), repo / "app" / "verify.py")
    # R-QG-PS runs inside the checked tree, so the platform adapter must exist there.
    shutil.copy(Path(verify.__file__).with_name("platform_adapter.py"), repo / "app" / "platform_adapter.py")
    if base_snapshot is not None:
        (repo / "app" / "verify_rules_snapshot.json").write_text(base_snapshot)
    if base_verify is not None:
        (repo / "app" / "verify.py").write_text(base_verify)
    subprocess.run(["git", "-C", str(repo), "add", "app"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "base"], check=True)
    return repo, subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()


def test_verify_ready_uses_base_snapshot_not_candidate_edits(tmp_path, monkeypatch):
    from deploy.agent_service.project import verify_ready
    base_snapshot = json.dumps({
        "version": 1,
        "rules": [
            {"id": "R-QG-PS", "category": "platform", "check": "platform_ps_sanity",
             "necessity": "required", "cost": "cheap", "timeout": 20, "args": {}},
            {"id": "R-QG-E2E", "category": "full_chain", "check": "noop",
             "necessity": "observation", "cost": "expensive", "timeout": 10, "args": {}},
        ]})
    import hashlib
    expected_digest = hashlib.sha256(base_snapshot.encode()).hexdigest()
    base_verify = Path(verify.__file__).read_text().replace(
        'SNAPSHOT_DIGEST = "' + verify.SNAPSHOT_DIGEST + '"',
        'SNAPSHOT_DIGEST = "' + expected_digest + '"')
    repo, base = _make_base_repo(tmp_path, base_snapshot=base_snapshot, base_verify=base_verify)
    # Candidate weakens the working-tree snapshot: this must not affect the gate.
    candidate = {"version": 1, "rules": [
        {"id": "R-QG-NOOP", "category": "evidence", "check": "noop",
         "necessity": "required", "cost": "cheap", "timeout": 10, "args": {}}]}
    (repo / "app" / "verify_rules_snapshot.json").write_text(json.dumps(candidate, indent=1))
    record = verify_ready(repo, "a" * 40, base, "project-x", "preview")
    assert record["rules_digest"] == expected_digest
    assert record["project"] == "project-x"
    rule_ids = {row["rule"] for row in record["results"]}
    assert rule_ids == {"R-QG-PS", "R-QG-E2E"}  # base rules ran, not the weakened candidate set


def test_verify_ready_blocks_when_required_check_fails(tmp_path):
    from deploy.agent_service.project import ProjectError, verify_ready
    base_snapshot = json.dumps({
        "version": 1,
        "rules": [{"id": "R-QG-IMPOSSIBLE", "category": "platform", "check": "pytest",
                   "necessity": "required", "cost": "cheap", "timeout": 60,
                   "args": {"selection": ["tests/does_not_exist.py"]}}]})
    import hashlib
    digest = hashlib.sha256(base_snapshot.encode()).hexdigest()
    base_verify = Path(verify.__file__).read_text().replace(
        'SNAPSHOT_DIGEST = "' + verify.SNAPSHOT_DIGEST + '"',
        'SNAPSHOT_DIGEST = "' + digest + '"')
    repo, base = _make_base_repo(tmp_path, base_snapshot=base_snapshot, base_verify=base_verify)
    with pytest.raises(ProjectError, match="Quality Guard blocked Ready"):
        verify_ready(repo, "a" * 40, base, "project-x", "preview")


def test_runtime_rules_skip_without_installed_runtime(monkeypatch, tmp_path):
    import app.verify as verify
    monkeypatch.setattr(verify, "_runtime_present", lambda *a, **k: False)
    for check in ("runtime_maintenance", "runtime_agent_digest", "runtime_permissions"):
        rule = type("R", (), {"check": check, "args": {}, "timeout": 5, "id": "X"})()
        result = verify.run_check(rule)
        assert result.state == "skip" and "not installed" in result.detail


def test_unreadable_agent_policy_does_not_fail_the_candidate(monkeypatch):
    import app.verify as verify

    monkeypatch.setattr(verify, "_runtime_present", lambda *args, **kwargs: True)

    def denied(self, *args, **kwargs):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(verify.Path, "read_text", denied)
    state, detail, repair = verify._runtime_agent_digest()
    assert state == "skip"
    assert detail == "maintenance policy is not readable by this process"
    assert repair == ""


def test_missing_agent_policy_still_fails(tmp_path, monkeypatch):
    import app.verify as verify

    monkeypatch.setattr(verify, "_runtime_present", lambda *args, **kwargs: True)
    state, detail, repair = verify._runtime_agent_digest(tmp_path / "missing.json")
    assert state == "fail"
    assert "unreadable" in detail
    assert repair


def test_readable_agent_policy_still_rejects_a_different_runtime(tmp_path, monkeypatch):
    import app.verify as verify

    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps({"trusted_digests": {"agent-runtime": "a" * 64}}))
    link = tmp_path / "current"
    link.symlink_to("b" * 64)
    monkeypatch.setattr(verify, "_runtime_present", lambda *args, **kwargs: True)
    state, detail, repair = verify._runtime_agent_digest(policy, link)
    assert state == "fail" and "does not match" in detail
    assert repair


def test_missing_agent_runtime_link_still_fails_with_a_pinned_policy(tmp_path, monkeypatch):
    monkeypatch.setattr(verify, "_runtime_present", lambda: True)
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps({"trusted_digests": {"agent-runtime": "a" * 64}}))

    state, detail, repair = verify._runtime_agent_digest(policy, tmp_path / "current")

    assert state == "fail" and "does not match" in detail
    assert repair


def _write_release_tree(root):
    import app.verify as verify
    for name in verify._RELEASE_FILES:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"value = 1\n" if name.endswith(".py") else b"service\n")


def test_release_file_list_matches_installer():
    from deploy.agent_service.install import FILES
    import app.verify as verify
    assert verify._RELEASE_FILES == FILES


def test_installed_artifact_matches_installer(tmp_path):
    from deploy.agent_service.install import artifact
    import app.verify as verify
    _write_release_tree(tmp_path)
    assert verify._installed_artifact(tmp_path) == artifact(tmp_path)[0]


@pytest.mark.parametrize("legacy", [False, True])
def test_policy_lag_does_not_fail_a_self_consistent_generation(tmp_path, monkeypatch, legacy):
    import app.verify as verify

    generation = tmp_path / "generation"
    _write_release_tree(generation)
    module = generation / "deploy/agent_service/hostops_lifecycle.py"
    if legacy:
        module.unlink()
    digest = verify._installed_artifact(generation)
    named = tmp_path / digest
    generation.rename(named)
    link = tmp_path / "current"
    link.symlink_to(digest)
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps({"trusted_digests": {"agent-runtime": "a" * 64}}))
    monkeypatch.setattr(verify, "_runtime_present", lambda *args, **kwargs: True)
    state, detail, repair = verify._runtime_agent_digest(policy, link)
    assert state == "skip"
    assert "has not been synchronized" in detail
    assert repair == ""
    if not legacy:
        (named / "deploy/agent_service/hostops_lifecycle.py").unlink()
        assert verify._runtime_agent_digest(policy, link)[0] == "fail"


def test_inconsistent_generation_still_fails_when_policy_differs(tmp_path, monkeypatch):
    import app.verify as verify

    generation = tmp_path / ("b" * 64)
    _write_release_tree(generation)
    link = tmp_path / "current"
    link.symlink_to("b" * 64)
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps({"trusted_digests": {"agent-runtime": "a" * 64}}))
    monkeypatch.setattr(verify, "_runtime_present", lambda *args, **kwargs: True)
    state, detail, repair = verify._runtime_agent_digest(policy, link)
    assert state == "fail" and "does not match" in detail
    assert repair


def test_readable_agent_policy_accepts_the_pinned_runtime(tmp_path, monkeypatch):
    import app.verify as verify

    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps({"trusted_digests": {"agent-runtime": "a" * 64}}))
    link = tmp_path / "current"
    link.symlink_to("a" * 64)
    monkeypatch.setattr(verify, "_runtime_present", lambda *args, **kwargs: True)
    state, detail, repair = verify._runtime_agent_digest(policy, link)
    assert state == "pass"
    assert repair == ""


def test_runtime_permissions_reflect_real_state(tmp_path):
    import app.verify as verify
    state_root = tmp_path / "state"
    state_root.mkdir(mode=0o700)
    state, detail, repair = verify._runtime_permissions(state_root)
    # The test process is not root, so the real state root is not root-owned.
    if os.getuid() == 0:
        assert state == "pass"
    else:
        assert state == "fail" and "root-owned" in detail
    (state_root / "x").write_text("x")
    os.chmod(state_root, 0o755)
    state, detail, _ = verify._runtime_permissions(state_root)
    assert state == "fail" and ("root-owned" in detail or "accessible" in detail)


def test_quality_guard_reads_the_commit_when_the_worktree_file_is_private(tmp_path):
    from deploy.agent_service.project import verify_ready
    base_snapshot = json.dumps({
        "version": 1,
        "rules": [{"id": "R-QG-FILE", "category": "platform", "check": "pytest",
                   "necessity": "required", "cost": "cheap", "timeout": 60,
                   "args": {"selection": ["tests/test_ok.py"]}}]})
    import hashlib
    digest = hashlib.sha256(base_snapshot.encode()).hexdigest()
    base_verify = Path(verify.__file__).read_text().replace(
        'SNAPSHOT_DIGEST = "' + verify.SNAPSHOT_DIGEST + '"',
        'SNAPSHOT_DIGEST = "' + digest + '"')
    repo, base = _make_base_repo(tmp_path, base_snapshot=base_snapshot, base_verify=base_verify)
    tests = repo / "tests"
    tests.mkdir()
    target = tests / "test_ok.py"
    target.write_text("def test_ok():\n    assert True\n")
    subprocess.run(["git", "-C", str(repo), "add", "tests"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "test"], check=True)
    head = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    os.chmod(target, 0)
    record = verify_ready(repo, head, base, "project-x", "preview")
    assert record["project"] == "project-x"
    os.chmod(target, 0o644)


def test_checked_tree_rejects_a_symlink(tmp_path):
    from deploy.agent_service.project import ProjectError, _extract_checked_tree
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@t"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "t"], check=True)
    (repo / "target").write_text("x")
    (repo / "link").symlink_to("target")
    subprocess.run(["git", "-C", str(repo), "add", "target", "link"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "link"], check=True)
    head = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    with pytest.raises(ProjectError, match="checked tree archive is unsafe"):
        _extract_checked_tree(repo, head, tmp_path / "out")


def test_watch_detail_redacts_long_secrets():
    from deploy.agent_service.project import _watch_detail
    detail = _watch_detail(RuntimeError("Quality Guard blocked Ready: path " + "a" * 40))
    assert "Quality Guard blocked Ready" in detail
    assert "a" * 40 not in detail
    assert "[redacted]" in detail
    assert len(detail) <= 180


def test_archive_name_rejects_escape_paths():
    from deploy.agent_service.project import _archive_name_is_safe
    assert _archive_name_is_safe("app/verify.py")
    assert _archive_name_is_safe(".gitea/workflows/delivery-ci.yml")
    assert not _archive_name_is_safe("../secret")
    assert not _archive_name_is_safe("/etc/passwd")
    assert not _archive_name_is_safe("")
    assert not _archive_name_is_safe(".")
    assert not _archive_name_is_safe("a\nb")
