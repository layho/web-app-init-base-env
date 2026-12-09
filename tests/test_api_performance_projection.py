"""GET-side contracts for generation-bound API projections."""
import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException, Response
from fastapi.testclient import TestClient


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


def test_paged_task_get_is_generation_bound_sorted_and_preserves_full_count(monkeypatch):
    from app import main
    from scripts import sync_development_tasks

    tasks = [{"number": n, "title": f"Task {n}", "status": "open"}
             for n in range(1, 10_001)]
    snapshot = {"tasks": tasks, "synced_at": "2026-12-12T00:00:00+00:00",
                "generation": "page-generation", "module_statuses": {"tasks": {
                    "state": "success", "stale": False}},
                "pr_tracking": {"prs": [], "stale": False}}
    monkeypatch.setattr(main, "current_api_query_snapshot", lambda: snapshot)
    monkeypatch.setattr(sync_development_tasks, "refresh_status", lambda: {"state": "success"})
    monkeypatch.setattr(sync_development_tasks, "active_refresh_status", lambda: {"state": "success"})

    first = main.list_development_tasks(Response(), limit=100)
    second = main.list_development_tasks(Response(), limit=100, offset=100,
                                         generation="page-generation")
    assert len(first["tasks"]) == len(second["tasks"]) == 100
    assert first["tasks"][0]["number"] == 10_000
    assert first["tasks"][-1]["number"] == 9_901
    assert second["tasks"][0]["number"] == 9_900
    assert first["total_tasks"] == 10_000
    assert first["next_offset"] == 100 and first["has_more"] is True
    assert second["offset"] == 100 and second["page_order"] == "number_desc"

    monkeypatch.setitem(main.app.dependency_overrides, main.authorize, lambda: None)
    with TestClient(main.app) as client:
        response = client.get("/api/v1/development-tasks?limit=100&offset=100&generation=page-generation")
    assert response.status_code == 200
    assert response.headers["x-snapshot-generation"] == "page-generation"
    assert len(response.json()["tasks"]) == 100

    with pytest.raises(HTTPException) as changed:
        main.list_development_tasks(Response(), limit=100, offset=100, generation="old-generation")
    assert changed.value.status_code == 409


def test_task_summary_counts_global_facets_and_ui_categories():
    from app.development_tasks import task_summary

    summary = task_summary([
        {"number": 1, "title": "[V0.8.9] active P1", "status": "开发中", "merge_state": "open", "owner": "alice"},
        {"number": 2, "title": "closed", "status": "已关闭"},
        {"number": 3, "title": "[V0.8.8] blocked P0", "status": "受阻", "owner": "bob"},
        {"number": 4, "title": "temporary", "status": "待验收", "merge_state": "merged", "deployment_state": "running"},
    ])
    assert summary == {"counts": {"tasks": 4, "active": 1, "review": 1,
                                   "done": 0, "blocked": 1},
                      "versions": ["V0.8.9", "V0.8.8", "临时任务"],
                      "owners": ["alice", "bob", "未指定"],
                      "urgencies": ["P0", "P1", "未标记"]}


def test_large_task_get_is_compressed_without_changing_snapshot_data(monkeypatch):
    from app import main
    from scripts import sync_development_tasks

    tasks = [{"number": n, "title": f"Historical task {n}", "status": "open"}
             for n in range(1, 1001)]
    snapshot = {"tasks": tasks, "synced_at": "2026-12-12T00:00:00+00:00",
                "generation": "gzip-test", "module_statuses": {"tasks": {
                    "state": "success", "stale": False}},
                "pr_tracking": {"prs": [], "stale": False}}
    monkeypatch.setattr(main, "current_api_query_snapshot", lambda: snapshot)
    monkeypatch.setattr(sync_development_tasks, "refresh_status", lambda: {"state": "success"})
    monkeypatch.setattr(sync_development_tasks, "active_refresh_status", lambda: {"state": "success"})
    monkeypatch.setitem(main.app.dependency_overrides, main.authorize, lambda: None)

    with TestClient(main.app) as client:
        response = client.get("/api/v1/development-tasks", headers={"Accept-Encoding": "gzip"})

    assert response.status_code == 200
    assert response.headers["content-encoding"] == "gzip"
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["tasks"] == tasks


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


def test_release_get_uses_durable_acceptance_receipt_when_projection_missed_it(tmp_path, monkeypatch):
    from app import main, release_acceptance

    _publish(tmp_path, monkeypatch)
    # The isolated projection above represents the versioned Preview
    # candidate; production's app.version is normally read from the exact
    # candidate tree assembled by Gitea Actions.
    monkeypatch.setattr(main.app, "version", "0.8.9")
    running = "2" * 40
    receipt_dir = tmp_path / "acceptance-receipts"
    receipt_dir.mkdir()
    monkeypatch.setattr(release_acceptance, "RECEIPTS", receipt_dir)
    monkeypatch.setenv("APP_BASE_PREVIEW", "1")
    monkeypatch.setenv("APP_PUBLIC_ORIGIN", "https://base.layho.com")
    monkeypatch.setenv("APP_GITHUB_TOKEN", "isolated-test-token")
    monkeypatch.setenv("APP_RUNNING_SHA", running)
    (receipt_dir / f"{running}.json").write_text(json.dumps({
        "decision": "accepted", "issue": 91,
        "at": (datetime.now(timezone.utc) + timedelta(seconds=1)).isoformat(),
    }))

    first = main.release_notes(Response())
    # Re-reading models a Web restart: state comes from the durable receipt,
    # not the old not_requested API snapshot or React component memory.
    second = main.release_notes(Response())
    for result in (first, second):
        assert result["acceptance"]["state"] == "queued"
        assert result["acceptance"]["decision"] == "accepted"
        assert result["acceptance"]["issue"] == 91
        assert result["acceptance"]["authorization_recorded"] is True
        assert result["acceptance"]["ready"] is False
        assert result["releases"][0]["acceptance_status"] == "accepted"


def test_release_get_does_not_carry_acceptance_across_runtime_sha_change(tmp_path, monkeypatch):
    from app import main, release_acceptance

    _publish(tmp_path, monkeypatch)
    monkeypatch.setenv("APP_RUNNING_SHA", "f" * 40)
    monkeypatch.setenv("APP_BASE_PREVIEW", "1")
    monkeypatch.setenv("APP_PUBLIC_ORIGIN", "https://base.layho.com")
    monkeypatch.setenv("APP_GITHUB_TOKEN", "isolated-test-token")
    monkeypatch.setattr(release_acceptance, "local_submission", lambda _sha: None)

    result = main.release_notes(Response())

    assert result["running_sha"] == "f" * 40
    assert result["snapshot_running_sha"] == "2" * 40
    assert result["acceptance"]["state"] == "unknown"
    assert result["acceptance"]["ready"] is False
    assert result["acceptance"]["snapshot_candidate_mismatch"] is True


def test_release_initialization_keeps_acceptance_after_restart_without_snapshot(tmp_path, monkeypatch):
    from app import main, release_acceptance

    running = "c" * 40
    receipt_dir = tmp_path / "acceptance-receipts"
    receipt_dir.mkdir()
    monkeypatch.setattr(release_acceptance, "RECEIPTS", receipt_dir)
    monkeypatch.setattr(main, "current_api_query_snapshot", lambda: None)
    monkeypatch.setenv("APP_BASE_PREVIEW", "1")
    monkeypatch.setenv("APP_PUBLIC_ORIGIN", "https://base.layho.com")
    monkeypatch.setenv("APP_GITHUB_TOKEN", "isolated-test-token")
    monkeypatch.setenv("APP_RUNNING_SHA", running)
    (receipt_dir / f"{running}.json").write_text(json.dumps({
        "decision": "accepted", "issue": 92,
        "at": datetime.now(timezone.utc).isoformat(),
    }))

    result = main.release_notes(Response())

    assert result["snapshot_state"] == "initializing"
    assert result["acceptance"]["state"] == "queued"
    assert result["acceptance"]["issue"] == 92
    assert result["acceptance"]["authorization_recorded"] is True


def test_old_snapshot_cannot_replace_durable_acceptance_with_blocked_state(monkeypatch):
    from app import main, release_acceptance

    running = "d" * 40
    monkeypatch.setattr(release_acceptance, "local_submission", lambda _sha: {
        "state": "queued", "issue": 93, "accepted_at": "2026-12-11T12:00:00+00:00",
        "authorization_recorded": True,
    })
    old = main.reconcile_local_acceptance({
        "state": "blocked", "issue": 93, "enabled": True, "ready": False,
    }, running, running, "2026-12-11T11:59:00+00:00")
    assert old["state"] == "queued"
    assert old["decision"] == "accepted"
    assert old["authorization_recorded"] is True

    fresh = main.reconcile_local_acceptance({
        "state": "blocked", "issue": 93, "enabled": True, "ready": False,
    }, running, running, "2026-12-11T12:01:00+00:00")
    assert fresh["state"] == "blocked"
    assert fresh["decision"] == "accepted"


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
        snapshot, {"state": "failed", "phase": "agent_capabilities",
                   "started_at": "2026-12-11T23:59:00+00:00",
                   "updated_at": "2026-12-12T00:00:00+00:00"})
    assert api_query_snapshot.module_status(degraded, "capabilities")["stale"] is True
    assert api_query_snapshot.module_status(degraded, "tasks")["stale"] is False
    assert api_query_snapshot.module_status(degraded, "release_notes")["stale"] is False
    assert api_query_snapshot.module_status(degraded, "capabilities")["consecutive_failures"] == 1
    assert api_query_snapshot.module_status(degraded, "capabilities")["last_failure_at"] == "2026-12-12T00:00:00+00:00"
    again = api_query_snapshot._mark_worker_failure(
        degraded, {"state": "failed", "phase": "agent_capabilities",
                  "started_at": "2026-12-11T23:59:00+00:00",
                  "updated_at": "2026-12-12T00:00:00+00:00"})
    assert api_query_snapshot.module_status(again, "capabilities")["consecutive_failures"] == 1


def test_global_projection_health_includes_every_module_without_contaminating_peers():
    from app.api_query_snapshot import MODULE_NAMES, projection_health

    statuses = {name: {"state": "success", "stale": False} for name in MODULE_NAMES}
    statuses["capabilities"] = {"state": "degraded", "stale": True,
                                 "sanitized_error": "AgentCapabilitiesUnavailable"}
    degraded, error = projection_health(statuses)
    assert degraded is True
    assert error == "AgentCapabilitiesUnavailable"
    assert statuses["tasks"]["state"] == "success" and statuses["tasks"]["stale"] is False
    assert statuses["release_notes"]["state"] == "success" and statuses["release_notes"]["stale"] is False

    missing, reason = projection_health({"tasks": {"state": "success", "stale": False}})
    assert missing is True
    assert reason == "ModuleProjectionDegraded"

    malformed = {name: {"state": "success", "stale": False} for name in MODULE_NAMES}
    malformed["feedback_issue_states"] = {"state": "success", "stale": "false"}
    assert projection_health(malformed) == (True, "ModuleProjectionDegraded")


def test_module_projection_failure_counters_preserve_last_success_and_recover():
    from app.api_query_snapshot import module_projection_status

    prior = {"state": "degraded", "stale": True,
             "last_attempt_at": "2026-12-12T00:00:00+00:00",
             "last_success_at": "2026-12-11T23:55:00+00:00",
             "last_failure_at": "2026-12-12T00:00:00+00:00",
             "consecutive_failures": 2, "next_retry_at": None,
             "sanitized_error": "AgentCapabilitiesUnavailable"}
    failed = module_projection_status(stale=True, error=None,
        attempt_at="2026-12-12T00:01:00+00:00", success_at="2026-12-12T00:01:05+00:00",
        previous=prior, retry_at="2026-12-12T00:06:00+00:00")
    assert failed["state"] == "degraded" and failed["stale"] is True
    assert failed["last_success_at"] == prior["last_success_at"]
    assert failed["last_failure_at"] == "2026-12-12T00:01:00+00:00"
    assert failed["consecutive_failures"] == 3
    assert failed["next_retry_at"] == "2026-12-12T00:06:00+00:00"
    assert failed["sanitized_error"] == "ModuleProjectionUnavailable"

    recovered = module_projection_status(stale=False, error=None,
        attempt_at="2026-12-12T00:06:00+00:00", success_at="2026-12-12T00:06:04+00:00",
        previous=failed)
    assert recovered["state"] == "success" and recovered["stale"] is False
    assert recovered["last_success_at"] == "2026-12-12T00:06:04+00:00"
    assert recovered["last_failure_at"] == failed["last_failure_at"]
    assert recovered["consecutive_failures"] == 0
    assert recovered["next_retry_at"] is None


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
