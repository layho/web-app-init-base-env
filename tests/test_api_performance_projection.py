"""GET-side contracts for generation-bound API projections."""
import json
from datetime import datetime, timedelta, timezone

from fastapi import Response


def _publish(tmp_path, monkeypatch, *, stale=False, identity=None):
    from app import api_query_snapshot, development_tasks, main

    folder = tmp_path / "logs"
    folder.mkdir()
    monkeypatch.setattr(development_tasks, "CACHE_PATH", folder / "development-tasks.json")
    expected = identity or {"provider": "gitea", "instance": "http://127.0.0.1:3000/api/v1",
                           "repository": "layho/web-app-init-base-env", "environment": "preview",
                           "public_origin": "https://base.layho.com"}
    monkeypatch.setattr(api_query_snapshot, "identity", lambda repository=None: expected)
    now = datetime.now(timezone.utc)
    payload = api_query_snapshot.write(folder, {
        **expected, "main_sha": "1" * 40, "preview_sha": "2" * 40,
        "running_sha": "2" * 40, "tasks": [{"number": 7}],
        "runtime_version": {"version": "0.8.9", "running_sha": "2" * 40,
                            "manual_update_available": True},
        "pr_tracking": {"prs": [{"number": 9}], "stale": False},
        "deploy_check": {"state": "current", "branch": "preview"},
        "deploy_status": {"state": "idle", "events": []},
        "capabilities": {"host_management": True, "application_agent": True,
                         "host_diagnostics": False, "available": True, "stale": False},
        "notification_stats": {"today": 3, "delivered": 2, "abnormal": 1,
                                "unread": 1, "available": True, "stale": False},
        "foundation_version": {"latest": {"version": "0.8.9", "sha": "1" * 40},
                               "stale": False},
        "issue_poll": {"state": "success"},
        "release_notes": {"version": "0.8.9", "running_sha": "2" * 40,
                           "versions_by_sha": {}, "releases": [{"version": "0.8.9"}],
                           "deployments": [], "candidate_mode": True,
                           "candidate_updates": {},
                           "acceptance": {"enabled": True, "state": "not_requested",
                                          "ready": True, "reason": ""}},
    })
    if stale:
        payload["synced_at"] = (now - timedelta(seconds=700)).isoformat()
        (folder / "api-query-snapshot.json").write_text(json.dumps(payload))
    return folder


def test_task_and_release_gets_read_one_local_generation_without_forge_or_git(tmp_path, monkeypatch):
    from app import main, pr_tracking, release_acceptance
    from scripts import sync_development_tasks

    _publish(tmp_path, monkeypatch)
    monkeypatch.setattr(sync_development_tasks, "refresh_status", lambda: {"state": "success"})
    monkeypatch.setattr(sync_development_tasks, "active_refresh_status", lambda: {"state": "success"})

    def forbidden(*_args, **_kwargs):
        raise AssertionError("ordinary GET attempted Forge/Git projection work")

    monkeypatch.setattr(release_acceptance, "api", forbidden)
    monkeypatch.setattr(release_acceptance, "ref", forbidden)
    monkeypatch.setattr(release_acceptance, "contains", forbidden)
    monkeypatch.setattr(pr_tracking, "project_snapshot", forbidden)
    monkeypatch.setattr(main.subprocess, "run", forbidden)
    monkeypatch.setattr("app.github_budget.local_core_window", forbidden)

    tasks = main.list_development_tasks(Response())
    notes = main.release_notes(Response())
    assert tasks["tasks"] == [{"number": 7}]
    assert tasks["pr_tracking"]["prs"] == [{"number": 9}]
    assert tasks["generation"] == notes["generation"]
    assert notes["acceptance"]["ready"] is True
    assert notes["snapshot_state"] == "ready"


def test_task_get_uses_persisted_retry_time_without_live_budget_probe(tmp_path, monkeypatch):
    from app import main
    from scripts import sync_development_tasks

    _publish(tmp_path, monkeypatch)
    retry_at = "2099-01-01T00:00:00+00:00"
    monkeypatch.setattr(sync_development_tasks, "refresh_status", lambda: {
        "state": "failed", "retry_at": retry_at})
    monkeypatch.setattr(sync_development_tasks, "active_refresh_status", lambda: {"state": "success"})
    monkeypatch.setattr("app.github_budget.local_core_window", lambda: (_ for _ in ()).throw(
        AssertionError("task GET probed live GitHub budget")))

    result = main.list_development_tasks(Response())

    assert result["github_retry_at"] == int(datetime.fromisoformat(retry_at).timestamp())
    assert result["sync_state"] == "failed"
    assert result["stale"] is True


def test_stale_release_snapshot_preserves_data_but_disables_acceptance(tmp_path, monkeypatch):
    from app import main

    _publish(tmp_path, monkeypatch, stale=True)
    result = main.release_notes(Response())
    assert result["releases"] == [{"version": "0.8.9"}]
    assert result["stale"] is True
    assert result["acceptance"]["ready"] is False
    assert "过期" in result["acceptance"]["reason"]


def test_identity_mismatch_returns_explicit_initialization_and_no_authority(tmp_path, monkeypatch):
    from app import api_query_snapshot, development_tasks, main

    _publish(tmp_path, monkeypatch)
    monkeypatch.setattr(api_query_snapshot, "identity", lambda repository=None: {
        "provider": "gitea", "instance": "http://other:3000/api/v1",
        "repository": "layho/web-app-init-base-env", "environment": "preview",
        "public_origin": "https://base.layho.com"})
    result = main.list_development_tasks(Response())
    assert result["snapshot_state"] == "initializing"
    assert result["tasks"] == []
    assert result["stale"] is True
    notes = main.release_notes(Response())
    assert notes["snapshot_state"] == "initializing"
    assert notes["acceptance"]["ready"] is False


def test_runtime_sha_change_stales_only_runtime_bound_modules(tmp_path, monkeypatch):
    import os
    from app import api_query_snapshot, development_tasks

    folder = _publish(tmp_path, monkeypatch)
    api_query_snapshot.publish_runtime_state(folder, running_sha="3" * 40,
                                            version="0.8.8", pid=os.getpid())
    snapshot = api_query_snapshot.read_current()
    assert snapshot["runtime_sha_mismatch"] is True
    assert api_query_snapshot.module_status(snapshot, "release_notes")["sanitized_error"] == "RuntimeShaMismatch"
    assert api_query_snapshot.module_status(snapshot, "deployment")["stale"] is True
    assert api_query_snapshot.module_status(snapshot, "tasks")["stale"] is False
    assert api_query_snapshot.module_status(snapshot, "capabilities")["stale"] is False


def test_worker_failure_marks_only_its_module_family(tmp_path):
    from app import api_query_snapshot

    snapshot = {"module_statuses": {
        "tasks": {"state": "success", "stale": False},
        "capabilities": {"state": "success", "stale": False},
        "release_notes": {"state": "success", "stale": False},
    }}
    degraded = api_query_snapshot._mark_worker_failure(
        snapshot, {"state": "failed", "phase": "agent_capabilities"})
    assert api_query_snapshot.module_status(degraded, "capabilities")["stale"] is True
    assert api_query_snapshot.module_status(degraded, "tasks")["stale"] is False
    assert api_query_snapshot.module_status(degraded, "release_notes")["stale"] is False


def test_version_and_deploy_gets_are_snapshot_only(tmp_path, monkeypatch):
    from app import main, release_acceptance

    folder = _publish(tmp_path, monkeypatch)
    monkeypatch.setenv("APP_RUNNING_SHA", "2" * 40)
    monkeypatch.setattr(release_acceptance, "api", lambda *_a, **_k: (_ for _ in ()).throw(
        AssertionError("GET attempted Forge API")))
    monkeypatch.setattr(main.subprocess, "run", lambda *_a, **_k: (_ for _ in ()).throw(
        AssertionError("GET started a Git process")))

    deploy = main.deployment_status(Response())
    check = main.check_deploy_update(Response())
    info = main.project_info(Response())
    version = main.version(Response())
    assert deploy["state"] == "idle"
    assert check["state"] == "current"
    assert info["foundation_version"]["latest"]["version"] == "0.8.9"
    assert version["version"] == main.app.version
    assert folder.joinpath("api-query-snapshot.json").exists()


def test_version_reports_process_sha_when_fresh_snapshot_has_previous_deployment(tmp_path, monkeypatch):
    from app import main

    _publish(tmp_path, monkeypatch)
    current_sha = "f" * 40
    monkeypatch.setenv("APP_RUNNING_SHA", current_sha)

    result = main.version(Response())

    assert result["running_sha"] == current_sha
    assert result["manual_update_available"] is False
    assert result["stale"] is True


def test_capabilities_and_notification_stats_gets_do_not_probe_agent_services(tmp_path, monkeypatch):
    from app import agent_pool, main
    from scripts import sync_development_tasks

    _publish(tmp_path, monkeypatch)
    monkeypatch.setattr(sync_development_tasks, "refresh_status", lambda: {"state": "success"})
    monkeypatch.setattr(agent_pool.auth, "authorize_session", lambda *_a, **_k: "admin")

    def forbidden(*_args, **_kwargs):
        raise AssertionError("GET probed an Agent service")

    monkeypatch.setattr(agent_pool, "scope_available", forbidden)
    monkeypatch.setattr(agent_pool, "call", forbidden)
    capabilities = agent_pool.capabilities(None, Response(), None)
    stats = main.notifications_stats(Response())
    assert capabilities["application_agent"] is True
    assert capabilities["snapshot_state"] == "ready"
    assert stats["unread"] == 1
    assert stats["stale"] is False


def test_cold_capabilities_get_does_not_probe_host_configuration(monkeypatch):
    from app import agent_pool, api_query_snapshot

    monkeypatch.setattr(api_query_snapshot, "read_current", lambda: None)
    monkeypatch.setattr(agent_pool, "verify", lambda *_args: None)
    monkeypatch.setattr(agent_pool, "host_diagnostics_available", lambda: (_ for _ in ()).throw(
        AssertionError("cold GET read host configuration")))
    result = agent_pool.capabilities(object(), Response(), object())
    assert result["snapshot_state"] == "initializing"
    assert result["host_diagnostics"] is False


def test_agent_projection_failure_retains_last_values_and_marks_them_stale(monkeypatch):
    from app import agent_pool
    from scripts.sync_development_tasks import agent_service_projection

    old = {
        "capabilities": {"host_management": True, "application_agent": False,
                         "host_diagnostics": True, "stale": False},
        "notification_stats": {"today": 4, "delivered": 3, "abnormal": 1,
                                "unread": 2, "stale": False},
    }

    def unavailable(*_args, **_kwargs):
        raise OSError("service unavailable")

    monkeypatch.setattr(agent_pool, "scope_available", unavailable)
    monkeypatch.setattr(agent_pool, "call", unavailable)
    capabilities, stats = agent_service_projection(old)
    assert capabilities["host_management"] is True and capabilities["stale"] is True
    assert stats["unread"] == 2 and stats["stale"] is True
    assert capabilities["sanitized_error"] == "AgentCapabilitiesUnavailable"
