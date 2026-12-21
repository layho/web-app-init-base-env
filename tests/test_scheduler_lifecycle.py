import hashlib
import json
from pathlib import Path
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
import uuid
from unittest.mock import patch

import pytest

SOURCE = Path(__file__).resolve().parents[1] / "deploy/app-init"
sys.path.insert(0, str(SOURCE))
import scheduler_lifecycle as lifecycle
import upgrade_pr
import upgrade_scheduler as scheduler
sys.path.remove(str(SOURCE))


FORGE = "http://127.0.0.1:3000/api/v1"
REPO = "layho/lifecycle-probe"


@pytest.fixture
def env(tmp_path, monkeypatch):
    root = tmp_path / "scheduler"
    root.mkdir(mode=0o700)
    monkeypatch.setattr(scheduler, "ROOT", root)
    monkeypatch.setattr(upgrade_pr, "TOKEN_FILE", root / "github-token")
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setenv("APP_FORGE_BASE_URL", FORGE)
    return root


def identity(repo=REPO):
    canonical = upgrade_pr.canonical_forge_instance(FORGE)
    app_id = hashlib.sha256(
        f"app-init-lifecycle-v1\ngitea\n{canonical}\n{repo.lower()}".encode()
    ).hexdigest()
    return {"app_id": app_id, "provider": "gitea", "forge_instance": canonical,
            "repository": repo.lower(), "environment": "main"}


def register(root, ident, request_id=None):
    return lifecycle.register(root, ident, request_id or str(uuid.uuid4()), "create")


def phase_ids():
    return {action: str(uuid.uuid4()) for action in ("quiesce", "drain", "unregister", "restore")}


def teardown(root, ident, generation, operation_ids=None):
    ids = operation_ids or phase_ids()
    lifecycle.quiesce(root, ident, generation, ids["quiesce"])
    drained = lifecycle.drain(root, ident, generation, ids["drain"])
    assert drained["state"] == "drained"
    return lifecycle.unregister(root, ident, generation, ids["unregister"])


def test_fenced_drain_rechecks_exact_closed_pr_without_writing_scheduler_cache(env, monkeypatch):
    ident = identity()
    registered = register(env, ident)
    generation = registered["registration_generation"]
    ids = phase_ids()
    target = "a" * 40
    url = f"http://127.0.0.1:3000/{REPO}/pulls/21"
    branch = "base-upgrade/" + target
    observed = env / ("status-" + hashlib.sha256(REPO.encode()).hexdigest() + ".json")
    observed.write_text(json.dumps({"repository": REPO, "state": "draft_created", "target_sha": target, "pr_url": url}))
    observed.chmod(0o600)
    before = observed.read_bytes()
    remote = {"state": "OPEN", "open": []}

    def pulls(repository, *, state="open", branch=None):
        assert repository == REPO
        if state == "open":
            return remote["open"]
        assert state == "all" and branch == "base-upgrade/" + target
        return [{"number": 21, "url": url, "headRefName": branch, "baseRefName": "main", "state": remote["state"]}]

    monkeypatch.setattr(upgrade_pr, "pull_rows", pulls)
    lifecycle.quiesce(env, ident, generation, ids["quiesce"])
    pending = lifecycle.drain(env, ident, generation, ids["drain"])
    assert pending["state"] == "draining" and pending["scheduler"]["pending_upgrade_candidates"] == 1
    remote["state"] = "CLOSED"
    remote["open"] = [{"headRefName": "base-upgrade/another-target"}]
    pending = lifecycle.drain(env, ident, generation, ids["drain"])
    assert pending["state"] == "draining" and pending["scheduler"]["pending_upgrade_candidates"] == 1
    remote["open"] = []
    drained = lifecycle.drain(env, ident, generation, ids["drain"])
    assert drained["state"] == "drained" and drained["scheduler"]["pending_upgrade_candidates"] == 0
    assert observed.read_bytes() == before


def test_fenced_candidate_remains_unknown_if_forge_reply_does_not_match(env, monkeypatch):
    target = "a" * 40
    p = env / ("status-" + hashlib.sha256(REPO.encode()).hexdigest() + ".json")
    p.write_text(json.dumps({"repository": REPO, "state": "draft_created", "target_sha": target,
                             "pr_url": f"http://127.0.0.1:3000/{REPO}/pulls/21"}))
    p.chmod(0o600)
    monkeypatch.setattr(upgrade_pr, "pull_rows", lambda *args, **kwargs: [])
    assert lifecycle._pending_candidate_count(env, REPO) is None


def test_identity_canonicalization_and_environment_scope(env, monkeypatch):
    monkeypatch.setenv("APP_FORGE_BASE_URL", "http://127.0.0.1/api/v1")
    normalized = lifecycle.make_identity(
        "GITEA", "HTTP://127.0.0.1:80//api//v1/", "Layho/Lifecycle-Probe", "main")
    assert normalized["forge_instance"] == "http://127.0.0.1/api/v1"
    assert normalized["repository"] == "layho/lifecycle-probe"
    expected = hashlib.sha256(
        b"app-init-lifecycle-v1\ngitea\nhttp://127.0.0.1/api/v1\nlayho/lifecycle-probe"
    ).hexdigest()
    assert normalized["app_id"] == expected
    with pytest.raises(lifecycle.LifecycleError, match="identity_mismatch"):
        lifecycle.make_identity("gitea", "http://user@127.0.0.1:3000/api/v1", REPO, "main")
    with pytest.raises(lifecycle.LifecycleError, match="unsupported_environment"):
        lifecycle.make_identity("gitea", FORGE, REPO, "preview")


def test_register_is_idempotent_and_generation_increments_after_removal(env):
    ident = identity()
    request_id = str(uuid.uuid4())
    first = lifecycle.register(env, ident, request_id, "create")
    again = lifecycle.register(env, ident, request_id, "create")
    assert first["registration_generation"] == again["registration_generation"] == 1
    assert again["code"] == "already_applied"
    assert upgrade_pr.persisted_auto_merge_repos("gitea") == {REPO}
    with pytest.raises(lifecycle.LifecycleError, match="registration_exists"):
        register(env, ident)
    with pytest.raises(lifecycle.LifecycleError, match="idempotency_payload_mismatch"):
        lifecycle.register(env, ident, request_id, "observe")

    ids = phase_ids()
    removed = teardown(env, ident, 1, ids)
    assert removed["state"] == "removed"
    assert removed["authorization"]["auto_merge"] == "revoked"
    assert lifecycle.unregister(env, ident, 1, ids["unregister"])["code"] == "already_applied"
    assert lifecycle.status(env, ident, generation=1, request_id=None)["operation_id"] == ids["unregister"]
    assert not upgrade_pr.persisted_auto_merge_repos("gitea")

    second = register(env, ident)
    assert second["registration_generation"] == 2
    with pytest.raises(lifecycle.LifecycleError, match="terminal"):
        lifecycle.quiesce(env, ident, 1, str(uuid.uuid4()))


def test_concurrent_replay_registers_exactly_one_generation(env):
    ident = identity()
    request_id = str(uuid.uuid4())
    with ThreadPoolExecutor(max_workers=8) as workers:
        results = list(workers.map(
            lambda _index: lifecycle.register(env, ident, request_id, "create"), range(16)))
    assert {result["registration_generation"] for result in results} == {1}
    assert {result["identity"]["app_id"] for result in results} == {ident["app_id"]}
    assert sum(result["state"] == "active" for result in results) == 16


def test_quiesce_persists_fence_while_action_busy_then_drains(env):
    ident = identity()
    created = register(env, ident)
    generation = created["registration_generation"]
    operation = str(uuid.uuid4())
    lock = lifecycle._safe_lock(env, lifecycle._action_lock_name(ident))
    try:
        result = lifecycle.quiesce(env, ident, generation, operation)
        assert result["state"] == "draining"
        assert result["code"] == "busy"
        assert result["scheduler"]["actions_in_flight"] == 1
        assert lifecycle.active_registrations(env) == []
        with lifecycle.mutation_guard(env, ident, generation) as allowed:
            assert allowed is False
        retry = lifecycle.quiesce(env, ident, generation, operation)
        assert retry["state"] == "draining"
        with pytest.raises(lifecycle.LifecycleError, match="operation_mismatch"):
            lifecycle.quiesce(env, ident, generation, str(uuid.uuid4()))
    finally:
        lock.close()
    drain_operation = str(uuid.uuid4())
    drained = lifecycle.drain(env, ident, generation, drain_operation)
    assert drained["state"] == "drained"
    assert drained["scheduler"]["actions_in_flight"] == 0


def test_each_lifecycle_phase_has_its_own_idempotency_key(env):
    ident = identity("layho/phase-id-probe")
    created = register(env, ident)
    generation = created["registration_generation"]
    ids = phase_ids()

    first_quiesce = lifecycle.quiesce(env, ident, generation, ids["quiesce"])
    replay_quiesce = lifecycle.quiesce(env, ident, generation, ids["quiesce"])
    assert replay_quiesce["operation_ids"]["quiesce"] == ids["quiesce"]
    assert first_quiesce["operation_id"] == replay_quiesce["operation_id"] == ids["quiesce"]
    with pytest.raises(lifecycle.LifecycleError, match="idempotency_payload_mismatch"):
        lifecycle.drain(env, ident, generation, ids["quiesce"])

    first_drain = lifecycle.drain(env, ident, generation, ids["drain"])
    replay_drain = lifecycle.drain(env, ident, generation, ids["drain"])
    assert first_drain["state"] == replay_drain["state"] == "drained"
    assert replay_drain["operation_ids"] == {
        "quiesce": ids["quiesce"], "drain": ids["drain"]}
    with pytest.raises(lifecycle.LifecycleError, match="operation_mismatch"):
        lifecycle.drain(env, ident, generation, str(uuid.uuid4()))

    first_unregister = lifecycle.unregister(env, ident, generation, ids["unregister"])
    replay_unregister = lifecycle.unregister(env, ident, generation, ids["unregister"])
    assert first_unregister["state"] == replay_unregister["state"] == "removed"
    assert replay_unregister["code"] == "already_applied"
    assert first_unregister["operation_id"] == ids["unregister"]
    assert {record["action"] for record in lifecycle.status(
        env, ident, generation=generation)["operation_history"].values()} == {
            "quiesce", "drain", "unregister"}


def test_mutating_scheduler_path_is_fenced_after_quiesce(env, tmp_path, monkeypatch):
    ident = identity()
    created = register(env, ident)
    operation = str(uuid.uuid4())
    lifecycle.quiesce(env, ident, created["registration_generation"], operation)
    monkeypatch.setattr(scheduler.delivery_lane, "LOCK_ROOT", tmp_path / "locks")
    with patch.object(scheduler.upgrade, "remote_ref", return_value="a" * 40), \
            patch.object(scheduler, "open_upgrades", return_value=[]), \
            patch.object(scheduler.upgrade, "coordinate") as create:
        result = scheduler.tick_app(
            REPO, {"mode": "create"}, "b" * 40,
            lifecycle_context={"identity": ident,
                               "registration_generation": created["registration_generation"]})
    assert result["state"] == "quiescing"
    create.assert_not_called()


def test_restore_same_generation_before_tombstone_and_refuse_after(env):
    ident = identity()
    created = register(env, ident)
    generation = created["registration_generation"]
    operation = str(uuid.uuid4())
    restore_operation = str(uuid.uuid4())
    lifecycle.quiesce(env, ident, generation, operation)
    restored = lifecycle.restore(env, ident, generation, restore_operation)
    assert restored["state"] == "active"
    assert restored["registration_generation"] == generation
    assert upgrade_pr.persisted_auto_merge_repos("gitea") == {REPO}
    assert lifecycle.restore(env, ident, generation, restore_operation)["code"] == "already_applied"
    with pytest.raises(lifecycle.LifecycleError, match="operation_cancelled"):
        lifecycle.quiesce(env, ident, generation, operation)

    teardown(env, ident, generation)
    with pytest.raises(lifecycle.LifecycleError, match="terminal"):
        lifecycle.restore(env, ident, generation, restore_operation)


def test_partial_revoke_is_resumable_and_other_app_is_untouched(env, monkeypatch):
    first_identity = identity("layho/first-probe")
    second_identity = identity("layho/second-probe")
    first = register(env, first_identity)
    second = register(env, second_identity)
    assert upgrade_pr.persisted_auto_merge_repos("gitea") == {
        "layho/first-probe", "layho/second-probe"}
    ids = phase_ids()
    lifecycle.quiesce(env, first_identity, 1, ids["quiesce"])
    lifecycle.drain(env, first_identity, 1, ids["drain"])
    revoke = upgrade_pr.set_lifecycle_auto_merge
    calls = 0

    def fail_once(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("simulated interrupted authorization write")
        return revoke(*args, **kwargs)

    monkeypatch.setattr(upgrade_pr, "set_lifecycle_auto_merge", fail_once)
    with pytest.raises(lifecycle.LifecycleError, match="partial_failure"):
        lifecycle.unregister(env, first_identity, 1, ids["unregister"])
    assert lifecycle.status(env, first_identity, generation=1)["state"] == "unregister_failed"
    assert upgrade_pr.persisted_auto_merge_repos("gitea") == {
        "layho/first-probe", "layho/second-probe"}
    monkeypatch.setattr(upgrade_pr, "set_lifecycle_auto_merge", revoke)
    result = lifecycle.unregister(env, first_identity, 1, ids["unregister"])
    assert result["state"] == "removed"
    assert upgrade_pr.persisted_auto_merge_repos("gitea") == {"layho/second-probe"}
    assert [row["identity"]["repository"] for row in lifecycle.active_registrations(env)] == [
        "layho/second-probe"]
    assert second["registration_generation"] == 1


def test_uninstall_requires_drained_and_stale_or_wrong_identity_never_mutates(env):
    ident = identity()
    created = register(env, ident)
    op_id = str(uuid.uuid4())
    with pytest.raises(lifecycle.LifecycleError, match="not_drained"):
        lifecycle.unregister(env, ident, 1, op_id)
    with pytest.raises(lifecycle.LifecycleError, match="stale_generation"):
        lifecycle.quiesce(env, ident, 2, op_id)
    wrong = identity("layho/other-app")
    with pytest.raises(lifecycle.LifecycleError, match="not_found"):
        lifecycle.status(env, wrong, generation=1)
    assert upgrade_pr.persisted_auto_merge_repos("gitea") == {REPO}


def test_observe_registration_never_receives_auto_merge_grant(env):
    ident = identity("layho/observe-only")
    result = lifecycle.register(env, ident, str(uuid.uuid4()), "observe")
    assert result["state"] == "active"
    assert result["authorization"]["auto_merge"] == "not_applicable"
    assert "layho/observe-only" not in upgrade_pr.persisted_auto_merge_repos("gitea")
    removed = teardown(env, ident, 1)
    assert removed["authorization"]["auto_merge"] == "not_applicable"


def test_register_refuses_preexisting_legacy_merge_grant(env):
    ident = identity("layho/legacy-grant-probe")
    upgrade_pr.grant_auto_merge(ident["repository"], forge="gitea")
    with pytest.raises(lifecycle.LifecycleError, match="legacy_registration_conflict"):
        lifecycle.register(env, ident, str(uuid.uuid4()), "create",
                           legacy_repositories=upgrade_pr.persisted_auto_merge_repos("gitea", FORGE))
    assert upgrade_pr.persisted_auto_merge_repos("gitea", FORGE) == {ident["repository"]}


def test_legacy_register_cannot_grant_before_lifecycle_conflict(env):
    ident = identity("layho/lifecycle-conflict-probe")
    register(env, ident)
    with patch.object(scheduler.upgrade, "grant_auto_merge") as grant:
        with pytest.raises(ValueError, match="generation-bound lifecycle"):
            scheduler.register(ident["repository"], "create", authorize_merge=True)
    grant.assert_not_called()
    assert upgrade_pr.persisted_auto_merge_repos("gitea", FORGE) == {ident["repository"]}


def test_old_forge_identity_can_be_revoked_after_runtime_forge_switch(env, monkeypatch):
    ident = identity("layho/forge-switch-probe")
    register(env, ident)
    monkeypatch.setenv("APP_FORGE_BASE_URL", "http://127.0.0.1:3001/api/v1")
    assert lifecycle.active_registrations(env) == []
    result = teardown(env, ident, 1)
    assert result["state"] == "removed"
    assert result["identity"] == ident


def test_scheduler_registration_replay_excludes_its_own_generation_grant(env, monkeypatch):
    ident = identity()
    request_id = str(uuid.uuid4())
    monkeypatch.setattr(sys, "argv", ["scheduler", "lifecycle", "register",
        "--app-id", ident["app_id"], "--provider", "gitea", "--forge-instance", FORGE,
        "--repo", REPO, "--environment", "main", "--registration-request-id", request_id,
        "--mode", "create"])
    assert scheduler.main() == 0
    assert scheduler.main() == 0
    assert lifecycle.status(env, ident, request_id=request_id)["registration_generation"] == 1
