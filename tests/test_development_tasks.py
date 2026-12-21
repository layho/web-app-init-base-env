from datetime import datetime, timedelta, timezone
import builtins
import json
import os
from urllib.error import URLError

import pytest

from app import development_tasks
from scripts import sync_development_tasks


def test_issue_poll_schedule_uses_the_copied_public_schedule(monkeypatch):
    from app import agent_pool
    from app.issue_poll import schedule

    monkeypatch.setattr(agent_pool, "call", lambda *_args: {"sources": [
        {"kind": "gitea", "enabled": 1, "since": "2026-12-12T00:00:00Z"},
    ]})
    original_import = builtins.__import__

    def import_without_shared_polling(name, *args, **kwargs):
        if name in {"deploy.agent_service", "deploy.agent_service.polling"}:
            raise ModuleNotFoundError("shared poll runtime is not part of the application", name=name)
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", import_without_shared_polling)
    assert development_tasks.issue_poll_status() == schedule("gitea", "2026-12-12T00:00:00Z")


def test_active_refresh_starts_one_worker_and_releases_lock(monkeypatch, tmp_path):
    monkeypatch.setattr(development_tasks, "CACHE_PATH", tmp_path / "tasks.json")
    inherited = []

    def launch(args, *, pass_fds, **kwargs):
        assert args[-2:] == ["--active", str(pass_fds[0])]
        inherited.append(os.dup(pass_fds[0]))

    monkeypatch.setattr(sync_development_tasks.subprocess, "Popen", launch)
    assert sync_development_tasks.enqueue_active_refresh()["state"] == "queued"
    try:
        assert sync_development_tasks.enqueue_active_refresh()["state"] == "running"
        assert len(inherited) == 1
    finally:
        os.close(inherited.pop())

    def fail(*args, **kwargs):
        raise OSError("worker unavailable")

    monkeypatch.setattr(sync_development_tasks.subprocess, "Popen", fail)
    with pytest.raises(OSError, match="worker unavailable"):
        sync_development_tasks.enqueue_active_refresh()
    failure = sync_development_tasks.active_refresh_status()
    assert failure["state"] == "failed"
    assert failure["reason"] == "WorkerStartFailed"
    assert failure["first_failed_at"] == failure["updated_at"]
    monkeypatch.setattr(sync_development_tasks.subprocess, "Popen", launch)
    assert sync_development_tasks.enqueue_active_refresh()["state"] == "queued"
    os.close(inherited.pop())


def test_feedback_issue_projection_skips_legacy_github_numbers(monkeypatch, tmp_path):
    from app import feedback_progress, main
    from app.models import UserFeedback

    row = UserFeedback(id=19, github_issue_number=323)

    class Result:
        def all(self):
            return [row]

    class Session:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def scalars(self, _query):
            return Result()

    import app.db
    monkeypatch.setattr(app.db, "SessionLocal", Session)
    monkeypatch.setattr(feedback_progress, "load_cache", lambda: {
        "323": {"feedback_id": 19, "checked_at": datetime.now(timezone.utc).isoformat(),
                "legacy": True, "overall_status": "legacy_migration_record"},
    })
    requests = []
    monkeypatch.setattr(main, "gitea_issue_states", lambda numbers, include_status=False: (
        requests.append(list(numbers)) or {"states": {}, "stale": False}))
    previous = {"feedback_issue_states": {
        "stale": True, "states": {"323": {"state": "open"}},
        "sanitized_error": "ForgeIssueStatusUnavailable"}}
    result = sync_development_tasks.feedback_issue_state_projection(main, previous)
    assert requests == [[]]
    assert result["stale"] is False
    assert result["states"]["323"] == {"state": "open"}


def test_feedback_issue_projection_backoff_preserves_last_success(monkeypatch):
    from app import feedback_progress, main

    class Result:
        def all(self):
            return []

    class Session:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def scalars(self, _query):
            return Result()

    import app.db
    monkeypatch.setattr(app.db, "SessionLocal", Session)
    monkeypatch.setattr(feedback_progress, "load_cache", lambda: {})
    calls = []
    monkeypatch.setattr(main, "gitea_issue_states", lambda *_args, **_kwargs: (
        calls.append("attempt") or {
            "states": {}, "stale": True, "sanitized_error": "ForgeIssueStatusUnavailable"}))
    previous = {"feedback_issue_states": {
        "stale": False, "synced_at": "2026-12-10T00:00:00+00:00",
        "last_success_at": "2026-12-10T00:00:00+00:00", "states": {"42": {"state": "open"}}}}
    result = sync_development_tasks.feedback_issue_state_projection(main, previous)
    assert result["stale"] is True
    assert result["states"]["42"] == {"state": "open"}
    assert result["last_success_at"] == previous["feedback_issue_states"]["last_success_at"]
    assert result["consecutive_failures"] == 1
    assert result["next_retry_at"]
    deferred = sync_development_tasks.feedback_issue_state_projection(
        main, {"feedback_issue_states": result})
    assert calls == ["attempt"]
    assert deferred["consecutive_failures"] == 1

    retry_due = {**result, "next_retry_at": "2020-01-01T00:00:00+00:00"}
    monkeypatch.setattr(main, "gitea_issue_states", lambda *_args, **_kwargs: {
        "states": {"42": {"state": "closed"}}, "stale": False})
    recovered = sync_development_tasks.feedback_issue_state_projection(
        main, {"feedback_issue_states": retry_due})
    assert recovered["stale"] is False
    assert recovered["states"]["42"] == {"state": "closed"}
    assert recovered["consecutive_failures"] == 0
    assert recovered["next_retry_at"] is None


def test_feedback_issue_projection_persists_confirmed_missing_issue(monkeypatch):
    from app import feedback_progress, main
    from app.models import UserFeedback

    rows = [UserFeedback(id=19, github_issue_number=5),
            UserFeedback(id=23, github_issue_number=5),
            UserFeedback(id=31, github_issue_number=213)]

    class Result:
        def all(self):
            return rows

    class Session:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def scalars(self, _query):
            return Result()

    import app.db
    monkeypatch.setattr(app.db, "SessionLocal", Session)
    monkeypatch.setattr(sync_development_tasks.release_acceptance, "forge_provider", lambda: "gitea")
    cache = {}
    monkeypatch.setattr(feedback_progress, "load_cache", lambda: dict(cache))
    monkeypatch.setattr(feedback_progress, "save_cache", lambda value: cache.update(value))
    calls = []

    def first_sync(numbers, include_status=False):
        calls.append(list(numbers))
        return {"states": {"213": {"state": "open"}}, "stale": True,
                "missing_numbers": [5], "failed_numbers": {"5": "HTTP404"},
                "sanitized_error": "GiteaIssueStatusUnavailable (HTTP404)"}

    monkeypatch.setattr(main, "gitea_issue_states", first_sync)
    previous = {"feedback_issue_states": {
        "states": {"5": {"state": "open"}},
        "synced_at": "2020-01-01T00:00:00+00:00",
        "last_success_at": "2020-01-01T00:00:00+00:00"}}
    result = sync_development_tasks.feedback_issue_state_projection(main, previous)
    assert result["stale"] is False
    assert result["states"]["5"] == {"state": "open"}
    assert feedback_progress.feedback_details(cache, 19, 5)["legacy"] is True
    assert feedback_progress.feedback_details(cache, 23, 5)["legacy"] is True
    assert calls == [[5, 213]]

    def recovered(numbers, include_status=False):
        calls.append(list(numbers))
        return {"states": {"213": {"state": "closed"}}, "stale": False}

    monkeypatch.setattr(main, "gitea_issue_states", recovered)
    result = sync_development_tasks.feedback_issue_state_projection(
        main, {"feedback_issue_states": {**result, "synced_at": "2020-01-01T00:00:00+00:00"}})
    assert calls == [[5, 213], [213]]
    assert result["stale"] is False
    assert result["states"]["213"] == {"state": "closed"}


def test_recent_missing_pr_linked_issues_are_bounded_and_scoped():
    now = datetime(2026, 12, 11, 15, tzinfo=timezone.utc)
    snapshot = {"missing_linked_issue_refs": [
        {"issue_number": 5, "checked_at": (now - timedelta(minutes=1)).isoformat()},
        {"issue_number": 13, "checked_at": (now - timedelta(minutes=5)).isoformat()},
        {"issue_number": 42, "checked_at": (now + timedelta(seconds=1)).isoformat()},
        {"issue_number": "bad", "checked_at": now.isoformat()},
    ]}
    assert sync_development_tasks.recent_missing_linked_issues(snapshot, {5, 13, 42}, now) == {
        5: {"issue_number": 5, "checked_at": (now - timedelta(minutes=1)).isoformat()}}


def test_legacy_feedback_issue_404_is_cached_for_duplicate_rows(monkeypatch):
    from urllib.error import HTTPError
    from scripts import sync_feedback

    rows = [
        type("Feedback", (), {"id": 19, "github_issue_number": 5, "category": "bug",
                              "task_name": "old task", "version": "0.1"})(),
        type("Feedback", (), {"id": 23, "github_issue_number": 5, "category": "bug",
                              "task_name": "old task copy", "version": "0.1"})(),
    ]

    class Result:
        def all(self):
            return rows

    class Session:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def scalars(self, _query):
            return Result()

    cache = {}
    monkeypatch.setattr(sync_feedback, "REPO", "layho/web-app-init-base-env")
    monkeypatch.setattr(sync_feedback, "SessionLocal", Session)
    monkeypatch.setattr(sync_feedback, "feedback_token", lambda: "configured")
    monkeypatch.setattr(sync_feedback.feedback_progress, "load_cache", lambda: dict(cache))
    monkeypatch.setattr(sync_feedback.feedback_progress, "save_cache", lambda value: cache.update(value))
    monkeypatch.setattr(sync_feedback.release_acceptance, "forge_provider", lambda: "gitea")
    requests = []

    def missing(path):
        requests.append(path)
        raise HTTPError(path, 404, "Not Found", {}, None)

    monkeypatch.setattr(sync_feedback, "read_progress", missing)
    assert sync_feedback.refresh_progress() == 0
    assert requests == ["/repos/layho/web-app-init-base-env/issues/5"]
    assert cache["5"]["legacy"] is True
    assert sync_feedback.refresh_progress() == 0
    assert requests == ["/repos/layho/web-app-init-base-env/issues/5"]

ISSUE = {
    "number": 42,
    "title": "模块联调",
    "updated_at": "2026-11-21T11:00:00Z",
    "body": """## 开发进度
状态：开发中
更新说明：接口已通过测试。
- [x] 接口测试
- [ ] 浏览器验收

## 其他事项
- [x] 不计入进度
""",
}


def _stub_api_projection(monkeypatch):
    from app import api_query_snapshot, foundation_version, main, operations

    monkeypatch.setattr(api_query_snapshot, "identity", lambda repository=None: {
        "provider": "gitea", "instance": "http://gitea.test/api/v1",
        "repository": repository or "owner/repo", "environment": "main", "public_origin": ""})
    monkeypatch.setattr(main, "build_release_notes_projection", lambda *_args: {
        "acceptance": {"state": "unknown", "ready": False}})
    monkeypatch.setattr(sync_development_tasks, "feedback_issue_state_projection",
                        lambda *_args: {"states": {}, "stale": False})
    monkeypatch.setattr(sync_development_tasks, "agent_service_projection",
                        lambda *_args: ({"available": False, "stale": True},
                                        {"available": False, "stale": True}))
    monkeypatch.setattr(foundation_version, "refresh_if_due", lambda: {})
    monkeypatch.setattr(foundation_version, "snapshot", lambda: {"latest": None, "stale": True})
    monkeypatch.setattr(operations, "deploy_status", lambda _sha: {"state": "idle"})
    monkeypatch.setattr(operations, "check_available_update", lambda _sha: {"state": "current"})


def test_explicit_development_progress():
    parse = development_tasks.parse_issue
    repository = "owner/repo"
    task = parse(ISSUE, repository)
    assert task["status"] == "开发中"
    assert task["note"] == "接口已通过测试。"
    assert (task["completed_steps"], task["total_steps"]) == (1, 2)
    assert task["url"] == "https://github.com/owner/repo/issues/42"
    ordinary = parse({**ISSUE, "body": "ordinary issue"}, repository)
    assert ordinary["number"] == 42
    assert ordinary["status"] == "未记录开发状态"
    assert ordinary["completed_steps"] == ordinary["total_steps"] == 0
    assert parse({**ISSUE, "pull_request": {}}, repository) is None
    assert parse({**ISSUE, "title": "[APP-FEEDBACK #1] bug"}, repository)["origin"] == "feedback"
    assert parse({**ISSUE, "body": ISSUE["body"].replace("状态：开发中", "")}, repository)["status"] == "未记录开发状态"
    assert parse({**ISSUE, "state": "closed", "state_reason": "not_planned"}, repository)["status"] == "已关闭"


def test_sync_keeps_last_snapshot_on_github_failure(tmp_path, monkeypatch):
    cache = tmp_path / "development-tasks.json"
    monkeypatch.setattr(development_tasks, "CACHE_PATH", cache)
    calls = []

    def github(method, path):
        calls.append((method, path))
        return [ISSUE]

    monkeypatch.setattr(sync_development_tasks, "github", github)
    sync_development_tasks.sync()
    snapshot = development_tasks.snapshot()
    assert snapshot["tasks"][0]["number"] == 42
    assert snapshot["stale"] is False
    sync_development_tasks.sync()
    assert len(calls) == 1
    assert calls[0][0] == "GET" and "state=all" in calls[0][1]

    stale = {**snapshot, "synced_at": (datetime.now(timezone.utc) - timedelta(minutes=11)).isoformat()}
    cache.write_text(json.dumps(stale), encoding="utf-8")

    def offline(*args):
        raise URLError("unavailable")

    monkeypatch.setattr(sync_development_tasks, "github", offline)
    with pytest.raises(URLError):
        sync_development_tasks.sync()
    assert development_tasks.snapshot() == {**stale, "stale": True}


def test_unformatted_issue_is_visible_but_does_not_claim_progress():
    issue = {**ISSUE, "title": "Improve API", "body": "Please add an endpoint", "state": "open"}
    task = development_tasks.parse_issue(issue, "owner/repo")
    assert task["status"] == "未记录开发状态"
    assert task["note"] == ""
    assert task["total_steps"] == 0
    assert development_tasks.parse_issue({**issue, "state":"closed", "state_reason":"completed"}, "owner/repo")["status"] == "已完成"


def test_unified_tasks_include_merged_pr_without_issue():
    issue = development_tasks.parse_issue(ISSUE, "owner/repo")
    result = development_tasks.unified_tasks([issue], {"prs": [
        {"number":77,"title":"Manual PR actions","url":"https://github.com/owner/repo/pull/77",
         "head":"a"*40,"base":"b"*40,"test":{"state":"success","finished_at":"2026-11-23T04:26:55Z"},
         "merge_state":"merged","deployment":{"state":"unverified"},"merged_at":"2026-11-23T04:27:00Z"}
    ]})
    assert [x["key"] for x in result] == ["issue-42", "pr-77"]
    row = result[1]
    assert row["source"] == "pr" and row["pr_number"] == 77
    assert row["test_state"] == "success"
    assert row["merge_state"] == "merged"
    assert row["deployment_state"] == "unverified"
    assert row["delivery_status"] == "已合并 · 部署待核验"
    assert row["status"] != "已完成"
    assert row["url"].endswith("/pull/77")


def test_unified_tasks_do_not_treat_macci_success_as_release():
    prs = [
        {"number":71,"title":"Feedback center","url":"url", "test":{"state":"success"},
         "merge_state":"open","deployment":{"state":"not_merged"}},
        {"number":72,"title":"Draft","url":"url","test":{"state":"unknown"},
         "merge_state":"draft","deployment":{"state":"not_merged"}},
        {"number":73,"title":"Conflict","url":"url", "test":{"state":"success"},
         "merge_state":"draft","deployment":{"state":"not_merged"},
         "conflict":{"blocked":True}},
    ]
    tasks = development_tasks.unified_tasks([], {"prs": prs})
    assert tasks[0]["delivery_status"] == "测试通过 · 待合并"
    assert tasks[1]["status"] == "开发中"
    assert tasks[2]["status"] == "受阻"
    assert all(task["status"] != "已完成" for task in tasks)


def test_unified_tasks_disambiguate_same_number_for_issue_and_pr():
    issue = development_tasks.parse_issue({**ISSUE, "number":77}, "owner/repo")
    result = development_tasks.unified_tasks([issue], {"prs":[
        {"number":77,"title":"PR","test":{"state":"pending"},
         "merge_state":"open","deployment":{"state":"not_merged"}}
    ]})
    assert {x["key"] for x in result} == {"issue-77","pr-77"}
    assert len(result) == 2


def test_delivered_open_pr_no_longer_waits_for_test_receipt():
    prs = [{"number": 93, "title": "Delivered", "url": "url",
            "test": {"state": "unknown"}, "merge_state": "open",
            "delivered_preview": True, "deployment": {"state": "not_merged"}}]
    task = development_tasks.unified_tasks([], {"prs": prs})[0]
    assert task["delivery_status"] == "已交付 · 预览已包含"
    assert task["status"] == "待验收"


def test_unified_tasks_handles_missing_or_partial_tracking():
    issue = development_tasks.parse_issue(ISSUE, "owner/repo")
    assert len(development_tasks.unified_tasks([issue], {})) == 1
    row = development_tasks.unified_tasks([], {"prs":[{"number":80,"title":"Partial PR"}]})[0]
    assert row["delivery_status"] == "等待测试状态回执"
    assert row["deployment_state"] == "unverified"


def test_one_issue_can_have_multiple_prs_with_delivery_history():
    issue = development_tasks.parse_issue({
        **ISSUE, "body": ISSUE["body"] + "\n## 关联 PR\n- #81\n- #82\n",
        "assignees": [{"login": "developer-a"}]}, "owner/repo")
    prs = [
        {"number":81, "title":"Frontend", "owner":"a", "test":{"state":"success"},
         "merge_state":"merged","deployment":{"state":"deployed"}},
        {"number":82, "title":"Backend", "owner":"b", "test":{"state":"pending"},
         "merge_state":"open","deployment":{"state":"not_merged"}},
    ]
    result = development_tasks.unified_tasks([issue], {"prs":prs})
    assert len(result) == 1
    assert result[0]["pr_numbers"] == [81,82]
    assert result[0]["owner"] == "developer-a"
    assert result[0]["test_state"] == "pending"
    assert result[0]["merge_state"] == "open"
    assert len(result[0]["prs"]) == 2
    assert result[0]["delivery_status"] == "代码开发与合并中"


def test_pr_explicit_issue_reference_links_and_preserves_unrelated():
    issue = development_tasks.parse_issue(ISSUE, "owner/repo")
    prs = [
        {"number":83,"title":"One", "linked_issues":[42], "test":{"state":"success"},
         "merge_state":"merged","deployment":{"state":"unverified"}},
        {"number":84,"title":"Other", "linked_issues":[99], "test":{"state":"success"},
         "merge_state":"merged","deployment":{"state":"running"}},
    ]
    result = development_tasks.unified_tasks([issue], {"prs":prs})
    assert len(result) == 2
    assert result[0]["pr_numbers"] == [83]
    assert result[1]["key"] == "pr-84"
    assert result[1]["delivery_status"] == "当前版本运行中 · 待验收确认"


def test_issue_body_pr_references_only_from_explicit_section():
    issue = development_tasks.parse_issue({**ISSUE,
      "body":"See #91\n\n## 关联 PR\n- #92\n- #92\n\n## Notes\n#93",
      "assignees":[]}, "owner/repo")
    assert issue["linked_prs"] == [92]
    assert issue["owner"] == "未指定"


def test_feedback_task_uses_shared_json_protocol():
    issue = {**ISSUE, "title": "[APP-FEEDBACK #2] bug", "state": "open", "body": ""}
    def receipt(number, status, timestamp, **fields):
        return {"id": number, "author_association": "OWNER",
                "user": {"login": "layho"}, "created_at": timestamp,
                "updated_at": timestamp,
                "body": "[APP_PROGRESS] " + json.dumps({"status": status, "agent": "Codex", **fields})}
    claim = receipt(1, "claimed", "2026-11-24T00:01:00Z")
    start = receipt(2, "in_progress", "2026-11-24T00:02:00Z")
    row = development_tasks.parse_issue(issue, "owner/repo", [start, claim])
    assert row["owner"] == "Codex"
    assert row["github_actor"] == "layho"
    assert row["claimed_at"] == "2026-11-24T00:01:00+00:00"
    assert row["development_started_at"] == "2026-11-24T00:02:00+00:00"
    assert row["status"] == "开发中"
    invalid = {**start, "body": "[APP_PROGRESS] status=in_progress\\nagent=Grok"}
    outsider = {**start, "author_association": "NONE"}
    row = development_tasks.parse_issue(issue, "owner/repo", [invalid, outsider])
    assert row["owner"] == "未指定"
    assert row["claimed_at"] is None
    assert row["development_started_at"] is None
    assert row["status"] == "未记录开发状态"


def test_unknown_deployment_is_not_success():
    issue = development_tasks.parse_issue(ISSUE, "owner/repo")
    rows = development_tasks.unified_tasks([issue], {"prs": [
        {"number": 81, "linked_issues": [42], "merge_state": "merged",
         "test": {"state": "success"}, "deployment": {"state": "unknown"}}
    ]})
    assert rows[0]["delivery_status"] == "代码已合并 · 部署待核验"


def test_force_issue_refresh_uses_verified_repository_and_bypasses_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(development_tasks, "CACHE_PATH", tmp_path / "tasks.json")
    calls = []
    def request(method, path):
        calls.append((method, path))
        assert method == "GET"
        assert path.startswith("/repos/owner/verified/")
        if "/comments?" in path:
            return [{"id": 1, "author_association": "OWNER",
                     "user": {"login": "owner"},
                     "created_at": "2026-11-24T00:00:00Z",
                     "updated_at": "2026-11-24T00:00:00Z",
                     "body": '[APP_PROGRESS] {"status":"claimed","agent":"Codex"}'}]
        return [{**ISSUE, "comments": 1}]
    sync_development_tasks.sync(force=True, repository="owner/verified", request=request)
    assert development_tasks.snapshot()["tasks"][0]["owner"] == "Codex"
    assert development_tasks.snapshot()["tasks"][0]["url"] == "https://github.com/owner/verified/issues/42"
    sync_development_tasks.sync(repository="owner/verified", request=request)
    assert len(calls) == 2
    sync_development_tasks.sync(force=True, repository="owner/verified", request=request)
    assert len(calls) == 4


def test_incremental_sync_reuses_only_unchanged_same_repo_rows(tmp_path, monkeypatch):
    monkeypatch.setattr(development_tasks, "CACHE_PATH", tmp_path / "tasks.json")
    calls = []
    issue = {**ISSUE, "comments": 1, "updated_at": "2026-11-24T00:00:00Z"}
    def request(method, path):
        calls.append(path)
        if "/comments?" in path:
            return [{"id": 1, "author_association": "OWNER",
                     "user": {"login": "owner"},
                     "created_at": "2026-11-24T00:00:00Z",
                     "updated_at": "2026-11-24T00:00:00Z",
                     "body": '[APP_PROGRESS] {"status":"claimed","agent":"Codex"}'}]
        return [issue]
    def run(repo):
        sync_development_tasks.sync(force=True, repository=repo, request=request, incremental=True)
    run("owner/one")
    assert len(calls) == 2
    run("owner/one")
    assert len(calls) == 3
    assert development_tasks.snapshot()["tasks"][0]["owner"] == "Codex"
    issue["updated_at"] = "2026-11-24T00:01:00Z"
    run("owner/one")
    assert len(calls) == 5
    run("owner/two")
    assert len(calls) == 7
    assert development_tasks.snapshot()["tasks"][0]["url"].startswith("https://github.com/owner/two/")


def test_enqueue_refresh_deduplicates_and_reports_spawn_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(development_tasks, "CACHE_PATH", tmp_path / "tasks.json")
    calls = []
    def spawn(*args, **kwargs):
        calls.append(args)
    monkeypatch.setattr(sync_development_tasks.subprocess, "Popen", spawn)
    assert sync_development_tasks.enqueue_refresh()["state"] == "queued"
    assert sync_development_tasks.enqueue_refresh()["state"] == "queued"
    assert len(calls) == 1
    sync_development_tasks.write_status({"state": "success"})
    def fail(*args, **kwargs):
        raise OSError("spawn failed")
    monkeypatch.setattr(sync_development_tasks.subprocess, "Popen", fail)
    assert sync_development_tasks.enqueue_refresh()["state"] == "failed"


def test_missing_issue_is_visible_and_not_misrepresented_as_independent_pr():
    rows = development_tasks.unified_tasks([], {"repository": "owner/repo", "prs": [
        {"number": 129, "linked_issues": [128], "merge_state": "draft",
         "test": {"state": "success"}}]})
    assert len(rows) == 1
    assert rows[0]["number"] == 128
    assert rows[0]["issue_missing"] is True
    assert rows[0]["owner"] == "待同步"
    assert rows[0]["pr_numbers"] == [129]
    assert rows[0]["delivery_status"] == "关联 Issue 待同步"


def test_removed_issue_referenced_only_by_closed_history_leaves_no_phantom_task():
    rows = development_tasks.unified_tasks([], {"repository": "owner/repo", "prs": [
        {"number": 33, "linked_issues": [5], "merge_state": "closed"}]})
    assert not any(row.get("issue_missing") for row in rows)
    rows = development_tasks.unified_tasks([], {"repository": "owner/repo", "prs": [
        {"number": 33, "linked_issues": [5], "merge_state": "closed"},
        {"number": 34, "linked_issues": [5], "merge_state": "open"}]})
    assert [row["issue_missing"] for row in rows if row.get("issue_missing")] == [True]


def test_unified_tasks_indexes_pr_issue_links_once(monkeypatch):
    original = development_tasks.pr_linked_issues
    calls = []

    def counted(pr):
        calls.append(pr["number"])
        return original(pr)

    monkeypatch.setattr(development_tasks, "pr_linked_issues", counted)
    issues = [{"number": n, "title": f"Issue {n}", "status": "待开发"}
              for n in range(1, 101)]
    prs = [{"number": 1000 + n, "linked_issues": [n + 1], "merge_state": "open"}
           for n in range(50)]

    rows = development_tasks.unified_tasks(issues, {"prs": prs})

    assert len(rows) == 100
    assert all(len(row["pr_numbers"]) == 1 for row in rows[:50])
    assert len(calls) == len(prs)


def test_token_health_uses_read_queries_and_sanitized_results(monkeypatch):
    from app import release_acceptance
    def request(method, path):
        assert method == "GET"
        if path == "/user":
            return {"login": "owner", "token": "secret"}
        if path == "/rate_limit":
            return {"resources": {"core": {"remaining": 123, "limit": 5000}}}
        if "/issues?" in path or "/pulls?" in path:
            return []
        return {"permissions": {"pull": True, "push": False}}
    def graphql(path, data):
        assert path == "/graphql"
        assert data["query"].startswith("query(")
        assert data["variables"] == {"owner":"owner", "name":"repo"}
        return {"data":{"repository":{"viewerPermission":"READ"}}}
    monkeypatch.setattr(release_acceptance, "github", graphql)
    result = sync_development_tasks.token_health("owner/repo", request)
    assert all(x["state"] == "ok" for x in result.values())
    assert result["rate_limit"]["remaining"] == 123
    assert result["graphql"]["permission"] == "READ"
    assert "secret" not in str(result)


def test_task_displays_exact_frontend_failure_even_if_issue_not_synced():
    rows = development_tasks.unified_tasks([], {"repository":"owner/repo", "prs":[
        {"number":129, "linked_issues":[128], "head":"a"*40, "merge_state":"draft",
         "test":{"state":"failure", "phase":"frontend-failed", "finished_at":"2026-11-24T12:09:38Z"}}]})
    assert rows[0]["number"] == 128
    assert rows[0]["test_state"] == "failure"
    assert rows[0]["test_failures"][0]["phase"] == "frontend-failed"
    assert rows[0]["test_failures"][0]["head"] == "a"*40


def test_closed_unmerged_pr_not_active_failure_or_waiting_merge():
    issue = development_tasks.parse_issue({**ISSUE, "number":42}, "owner/repo")
    result = development_tasks.unified_tasks([issue], {"prs": [
        {"number":16,"linked_issues":[42],"merge_state":"closed","test":{"state":"failure","phase":"dependencies-failed"}}
    ]})[0]
    assert result["merge_state"] == "closed"
    assert result["delivery_status"] == "关联 PR 已关闭 · 待重新开发"
    assert result["test_failures"] == []
    assert result["historical_test_failures"][0]["number"] == 16

def test_active_snapshot_overlays_new_pr_without_waiting_for_history(tmp_path,monkeypatch):
    from app import pr_tracking
    import json
    from datetime import datetime,timezone
    monkeypatch.setattr(pr_tracking,"CACHE",tmp_path/"pr.json")
    monkeypatch.setattr(pr_tracking,"target",lambda:("owner/repo","main"))
    stamp=datetime.now(timezone.utc).isoformat()
    old={"repository":"owner/repo","branch":"main","synced_at":"2026-01-01T00:00:00Z",
         "prs":[{"number":129,"merge_state":"merged"}]}
    (tmp_path/"pr-active.json").write_text(json.dumps({"repository":"owner/repo","branch":"main",
         "synced_at":stamp,"prs":[{"number":132,"merge_state":"draft"}]}))
    result=pr_tracking.active_snapshot(old)
    assert [p["number"] for p in result["prs"]]==[132,129]
    assert result["active_synced_at"]==stamp
    assert result["history_synced_at"]==old["synced_at"]


def test_published_pr_is_complete_but_open_requirement_is_not_closed():
    pr={"number":81,"merge_state":"merged","published_in_main":True,"deployment":{"state":"unverified"},"test":{"state":"success"}}
    standalone=development_tasks.unified_tasks([],{"prs":[pr]})[0]
    assert standalone["status"]=="已完成"
    issue=development_tasks.parse_issue({**ISSUE,"state":"open"},"owner/repo")
    row=development_tasks.unified_tasks([issue],{"prs":[{**pr,"linked_issues":[42]}]})[0]
    assert row["delivery_status"]=="关联代码已正式发布 · 需求待结项"
    assert row["status"]!="已完成"

def test_blocked_issue_overrides_historical_published_pr():
    issue={**development_tasks.parse_issue(ISSUE,"owner/repo"),"status":"受阻"}
    row=development_tasks.unified_tasks([issue],{"prs":[{"number":81,"linked_issues":[42],"merge_state":"merged","published_in_main":True}]})[0]
    assert row["delivery_status"].startswith("受阻")

def test_closed_pr_with_old_conflict_is_not_active():
    assert development_tasks.pr_stage({"merge_state":"closed","conflict":{"blocked":True}})==("已关闭","已关闭")


def test_rate_limit_cooldown_shared_and_manual_refresh_respects_it(tmp_path, monkeypatch):
    monkeypatch.setattr(development_tasks, "CACHE_PATH", tmp_path / "tasks.json")
    reason = "GH-REST-429：GitHub 请求限流；建议等待 120 秒"
    held = sync_development_tasks.cooldown(reason)
    assert held["reason"] == reason
    assert sync_development_tasks.cooldown() == held
    assert sync_development_tasks.cooldown("GH-REST-403：请求被禁止") == held
    monkeypatch.setattr(sync_development_tasks.subprocess, "Popen", lambda *a, **k: pytest.fail("must not spawn"))
    status = sync_development_tasks.enqueue_refresh()
    assert status["state"] == "failed"
    assert status["phase"] == "rate_limit"
    assert "下次重试" in status["reason"]
    assert sync_development_tasks.run_refresh(force=True) == 1


def test_rate_limit_deadline_uses_reset_and_not_permission_errors():
    from datetime import datetime, timezone, timedelta
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    stamp = now + timedelta(minutes=10)
    assert sync_development_tasks.retry_deadline("GH-REST-403：GitHub API 主额度耗尽；恢复时间 " + stamp.isoformat(), now) == stamp + timedelta(seconds=5)
    assert sync_development_tasks.retry_deadline("GH-REST-403：请求被禁止", now) is None


def test_publication_history_reuses_only_proven_forward_ancestry():
    old, new, ancestor, unknown = ("a"*40, "b"*40, "c"*40, "d"*40)
    tracking = {"published_main_sha": old, "published_commits": {ancestor: True, unknown: False}}
    prs = [{"merge_state": "merged", "merge_sha": x} for x in (ancestor, unknown, new)]
    calls = []
    def request(method, path):
        assert method == "GET"
        calls.append(path)
        a = path.split("/")[-1].split("...")[0]
        return {"status": "ahead", "merge_base_commit": {"sha": a}}
    result = sync_development_tasks.publication_history(request, "owner/repo", new, tracking, prs)
    assert result == {ancestor: True, unknown: True, new: True}
    assert len(calls) == 2
    assert calls[0].endswith(old + "..." + new)
    assert calls[1].endswith(unknown + "..." + new)


def test_publication_history_rechecks_after_rewritten_main():
    old, new, ancestor = ("a"*40, "b"*40, "c"*40)
    tracking = {"published_main_sha": old, "published_commits": {ancestor: True}}
    calls = []
    def request(method, path):
        calls.append(path)
        return {"status": "diverged", "merge_base_commit": {"sha": "e"*40}}
    result = sync_development_tasks.publication_history(request, "owner/repo", new, tracking,
        [{"merge_state": "merged", "merge_sha": ancestor}])
    assert result == {ancestor: False}
    assert len(calls) == 2


def test_local_cooldown_does_not_extend_retry_deadline(tmp_path, monkeypatch):
    from app import pr_tracking, release_acceptance
    monkeypatch.setattr(development_tasks, "CACHE_PATH", tmp_path / "tasks.json")
    monkeypatch.setattr(pr_tracking, "target", lambda: ("owner/repo", "main"))
    monkeypatch.setattr(pr_tracking, "snapshot", lambda: {})
    reason = "GH-REST-429：GitHub 请求限流；建议等待 120 秒"
    def sync(**kwargs):
        sync_development_tasks.cooldown(reason)
        kwargs["request"]("GET", "/user")
    monkeypatch.setattr(sync_development_tasks, "sync", sync)
    monkeypatch.setattr(release_acceptance, "github", lambda *a, **k: pytest.fail("must not request during hold"))
    original = sync_development_tasks.cooldown
    calls = []
    def track(reason=None):
        if reason is not None:
            calls.append(reason)
        return original(reason)
    monkeypatch.setattr(sync_development_tasks, "cooldown", track)
    assert sync_development_tasks.run_refresh() == 1
    assert calls == [reason]
    assert "下次重试" in sync_development_tasks.refresh_status()["reason"]


def test_malformed_cooldown_record_is_ignored(tmp_path, monkeypatch):
    monkeypatch.setattr(development_tasks, "CACHE_PATH", tmp_path / "tasks.json")
    (tmp_path / "task-sync-cooldown.json").write_text(json.dumps({"retry_at": "2099-01-01T00:00:00+00:00"}))
    assert sync_development_tasks.cooldown() is None


@pytest.mark.parametrize("prior", ["failed", "interrupted", "running", "success"])
def test_refresh_recovers_despite_fresh_snapshot(tmp_path, monkeypatch, prior):
    from app import pr_tracking
    monkeypatch.setattr(development_tasks, "CACHE_PATH", tmp_path / "tasks.json")
    monkeypatch.setattr(pr_tracking, "CACHE", tmp_path / "prs.json")
    monkeypatch.setattr(pr_tracking, "target", lambda: ("owner/repo", "main"))
    stamp = datetime.now(timezone.utc).isoformat()
    snapshot = {"synced_at": stamp, "stale": False, "repository": "owner/repo", "tasks": []}
    monkeypatch.setattr(development_tasks, "snapshot", lambda: snapshot)
    monkeypatch.setattr(pr_tracking, "snapshot", lambda: {**snapshot, "prs": []})
    sync_development_tasks.write_status({"state": prior, "reason": "previous failure"})
    calls = []
    def collect_issues(**kwargs):
        calls.append(kwargs["incremental"])
        return {"tasks": []}
    monkeypatch.setattr(sync_development_tasks, "sync", collect_issues)
    def collect_no_prs(*_args, ref_shas=None, **_kwargs):
        ref_shas["preview"] = "a" * 40
        return []
    monkeypatch.setattr(pr_tracking, "collect", collect_no_prs)
    _stub_api_projection(monkeypatch)
    assert sync_development_tasks.run_refresh() == 0
    # The task snapshot is fresh, but the PR tracking cache is absent; sync it
    # instead of treating the status record alone as proof of a complete view.
    assert calls == [True]
    status = sync_development_tasks.refresh_status()
    assert status["state"] == "degraded"
    assert status["reason"] in {"PublicationEvidenceUnknown", "ReleaseEvidenceUnknown"}
    if prior != "success":
        assert status["recovery_from"] == prior
        assert status["previous_failure"] == "previous failure"


def _run_application_refresh(tmp_path, monkeypatch, refresh, registered=True):
    from app import foundation_version, pr_tracking
    monkeypatch.delenv("APP_BASE_PREVIEW", raising=False)
    monkeypatch.delenv("APP_FORGE_PROVIDER", raising=False)
    monkeypatch.setattr(development_tasks, "CACHE_PATH", tmp_path / "tasks.json")
    monkeypatch.setattr(pr_tracking, "CACHE", tmp_path / "prs.json")
    monkeypatch.setattr(pr_tracking, "target", lambda: ("owner/repo", "main"))
    stamp = datetime.now(timezone.utc).isoformat()
    snapshot = {"synced_at": stamp, "stale": False, "repository": "owner/repo", "tasks": []}
    monkeypatch.setattr(development_tasks, "snapshot", lambda: snapshot)
    monkeypatch.setattr(pr_tracking, "snapshot", lambda: {**snapshot, "prs": []})
    sync_development_tasks.write_status({"state": "failed", "reason": "previous failure"})
    monkeypatch.setattr(sync_development_tasks, "sync", lambda **kwargs: {"tasks": []})

    def collect_no_prs(*_args, ref_shas=None, **_kwargs):
        ref_shas["preview"] = "a" * 40
        return []

    monkeypatch.setattr(pr_tracking, "collect", collect_no_prs)
    _stub_api_projection(monkeypatch)
    monkeypatch.setattr(foundation_version, "registered_version",
                        lambda: {"version": "0.8.8", "sha": "a" * 40} if registered else None)
    monkeypatch.setattr(foundation_version, "refresh_if_due", refresh)
    return stamp


def test_application_worker_queries_version_without_preview_role(tmp_path, monkeypatch):
    from app import foundation_version
    calls = []

    def refresh():
        calls.append("queried")
        return {"source": "gitea_api"}

    stamp = _run_application_refresh(tmp_path, monkeypatch, refresh)
    monkeypatch.setattr(foundation_version, "snapshot", lambda: {
        "source": "gitea_api", "checked_at": stamp, "stale": False,
        "latest": {"version": "0.8.9", "sha": "b" * 40}})
    assert sync_development_tasks.run_refresh() == 0
    assert calls == ["queried"]
    assert sync_development_tasks.refresh_status()["phase"] == "version"
    saved = json.loads((tmp_path / "api-query-snapshot.json").read_text())
    assert saved["foundation_version"]["source"] == "gitea_api"
    assert saved["foundation_version"]["checked_at"] == stamp
    assert saved["module_statuses"]["version"]["stale"] is False


def test_failed_version_query_does_not_record_a_source(tmp_path, monkeypatch):
    from app import foundation_version
    from app.release_acceptance import AcceptanceError

    def refresh():
        raise AcceptanceError("GH-REST-503")

    _run_application_refresh(tmp_path, monkeypatch, refresh)
    monkeypatch.setattr(foundation_version, "snapshot", lambda: {
        "source": None, "checked_at": None, "stale": True, "latest": None})
    assert sync_development_tasks.run_refresh() == 0
    saved = json.loads((tmp_path / "api-query-snapshot.json").read_text())
    assert saved["foundation_version"]["source"] is None
    assert saved["foundation_version"]["checked_at"] is None
    version = saved["module_statuses"]["version"]
    assert version["stale"] is True
    assert version["sanitized_error"] == "VersionProjectionUnavailable"
    assert sync_development_tasks.refresh_status()["state"] != "failed"


def test_returned_probe_failure_degrades_the_version_module(tmp_path, monkeypatch):
    from app import foundation_version

    def failed():
        return {"source": None, "error": "http_error/http_error", "stale": True, "checked_at": None}

    _run_application_refresh(tmp_path, monkeypatch, failed)
    monkeypatch.setattr(foundation_version, "snapshot", lambda: {
        "source": None, "checked_at": None, "stale": True, "latest": None,
        "error": "http_error/http_error"})
    assert sync_development_tasks.run_refresh() == 0
    saved = json.loads((tmp_path / "api-query-snapshot.json").read_text())
    version = saved["module_statuses"]["version"]
    assert version["stale"] is True
    assert version["sanitized_error"] == "VersionProjectionUnavailable"
    assert saved["foundation_version"]["source"] is None
    assert sync_development_tasks.refresh_status()["state"] != "failed"


def test_probe_error_after_a_recorded_source_stays_degraded(tmp_path, monkeypatch):
    from app import foundation_version

    def later_failure():
        return {"source": "gitea_api", "error": "http_error/network_error", "stale": True,
                "checked_at": "2026-12-12T00:00:00+00:00"}

    _run_application_refresh(tmp_path, monkeypatch, later_failure)
    monkeypatch.setattr(foundation_version, "snapshot", lambda: {
        "source": "gitea_api", "checked_at": "2026-12-12T00:00:00+00:00", "stale": True,
        "latest": {"version": "0.8.9", "sha": "b" * 40}, "error": "http_error/network_error"})
    assert sync_development_tasks.run_refresh() == 0
    saved = json.loads((tmp_path / "api-query-snapshot.json").read_text())
    assert saved["module_statuses"]["version"]["stale"] is True
    assert saved["module_statuses"]["version"]["sanitized_error"] == "VersionProjectionUnavailable"
    assert saved["foundation_version"]["source"] == "gitea_api"
    assert sync_development_tasks.refresh_status()["state"] != "failed"


def test_unregistered_worker_does_not_probe_foundation_version(tmp_path, monkeypatch):
    from app import foundation_version
    calls = []
    _run_application_refresh(tmp_path, monkeypatch, lambda: calls.append("queried"), registered=False)
    monkeypatch.setattr(foundation_version, "snapshot", lambda: {
        "source": None, "checked_at": None, "stale": True, "latest": None})
    assert sync_development_tasks.run_refresh() == 0
    assert calls == []
    saved = json.loads((tmp_path / "api-query-snapshot.json").read_text())
    assert saved["foundation_version"]["source"] is None
    assert saved["module_statuses"]["version"]["stale"] is False


def test_recovery_respects_live_worker_lock(tmp_path, monkeypatch):
    import fcntl
    monkeypatch.setattr(development_tasks, "CACHE_PATH", tmp_path / "tasks.json")
    sync_development_tasks.write_status({"state": "running"})
    monkeypatch.setattr(sync_development_tasks, "sync", lambda **kw: pytest.fail("duplicate worker"))
    with (tmp_path / "task-sync.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert sync_development_tasks.run_refresh() == 0
    assert sync_development_tasks.refresh_status()["state"] == "running"


@pytest.mark.parametrize("origin", ["queued", "expired_queue", "manual_cooldown", "spawn_failure", "explicit_force"])
def test_force_request_survives_cooldown_and_recovery(tmp_path, monkeypatch, origin):
    from app import pr_tracking
    monkeypatch.setattr(development_tasks, "CACHE_PATH", tmp_path / "tasks.json")
    monkeypatch.setattr(pr_tracking, "CACHE", tmp_path / "prs.json")
    monkeypatch.setattr(pr_tracking, "target", lambda: ("owner/repo", "main"))
    stamp = datetime.now(timezone.utc).isoformat()
    snapshot = {"synced_at": stamp, "stale": False, "repository": "owner/repo", "tasks": []}
    monkeypatch.setattr(development_tasks, "snapshot", lambda: snapshot)
    monkeypatch.setattr(pr_tracking, "snapshot", lambda: {**snapshot, "prs": []})
    hold = {"reason": "rate limit", "retry_at": stamp}
    monkeypatch.setattr(sync_development_tasks, "cooldown", lambda *a: hold)
    if origin == "queued":
        sync_development_tasks.write_status({"state": "queued"})
    elif origin == "expired_queue":
        (tmp_path / "task-sync-status.json").write_text(json.dumps({
            "state": "queued", "updated_at": (datetime.now(timezone.utc) - timedelta(minutes=16)).isoformat()
        }))
    elif origin == "manual_cooldown":
        assert sync_development_tasks.enqueue_refresh()["force_requested"] is True
    elif origin == "spawn_failure":
        monkeypatch.setattr(sync_development_tasks, "cooldown", lambda *a: None)
        def fail_spawn(*a, **kw):
            raise OSError("spawn failed")
        monkeypatch.setattr(sync_development_tasks.subprocess, "Popen", fail_spawn)
        assert sync_development_tasks.enqueue_refresh()["force_requested"] is True
        monkeypatch.setattr(sync_development_tasks, "cooldown", lambda *a: hold)
    assert sync_development_tasks.run_refresh(force=origin == "explicit_force") == 1
    assert sync_development_tasks.refresh_status()["force_requested"] is True
    monkeypatch.setattr(sync_development_tasks, "cooldown", lambda *a: None)
    calls = []
    def health(*args):
        calls.append("health")
        return {}
    def collect_issues(**kwargs):
        calls.append(kwargs["incremental"])
        return {"tasks": []}
    monkeypatch.setattr(sync_development_tasks, "token_health", health)
    monkeypatch.setattr(sync_development_tasks, "sync", collect_issues)
    def collect_no_prs(*_args, ref_shas=None, **_kwargs):
        ref_shas["preview"] = "a" * 40
        return []
    monkeypatch.setattr(pr_tracking, "collect", collect_no_prs)
    monkeypatch.setattr(pr_tracking, "list_updated_prs", lambda *_args, **_kwargs: [])
    _stub_api_projection(monkeypatch)
    assert sync_development_tasks.run_refresh() == 0
    assert calls == ["health", False]
    assert sync_development_tasks.refresh_status()["force_requested"] is False
    second_result = sync_development_tasks.run_refresh()
    assert second_result == 0, sync_development_tasks.refresh_status()
    # A recovered forced refresh consumes the queued force exactly once;
    # the following scheduled retry uses the incremental path.
    assert calls == ["health", False, True]


def test_unverified_receipt_success_is_not_a_passed_active_task():
    pr = {"number": 81, "merge_state": "open", "test": {"state": "success",
          "receipt_diagnostic": {"source": "github_raw_statuses", "matches": False,
                                 "reason": "test_receipt_creator_missing"}}}
    row = development_tasks.unified_tasks([], {"prs": [pr]})[0]
    assert row["test_state"] == "unknown"
    assert row["delivery_status"] == "历史测试回执待核实"
    assert row["prs"][0]["test"]["state"] == "success"
    issue = development_tasks.parse_issue(ISSUE, "owner/repo")
    linked = development_tasks.unified_tasks([issue], {"prs": [{**pr, "linked_issues": [42]}]})[0]
    assert linked["test_state"] is None
    assert development_tasks.display_test_state({**pr, "merge_state": "merged"}) == "success"
    pr["test"]["receipt_diagnostic"] = {"source": "github_raw_statuses", "matches": True, "reason": None}
    assert development_tasks.unified_tasks([], {"prs": [pr]})[0]["test_state"] == "success"
    verified = {"number": 183, "merge_state": "open", "test": {"state": "success",
        "receipt_diagnostic": {"source": "gitea_exact_candidate", "matches": True, "reason": None}}}
    row = development_tasks.unified_tasks([], {"prs": [verified]})[0]
    assert row["test_state"] == "success"
    assert row["delivery_status"] == "测试通过 · 待合并"
    assert row["status"] == "待验收"
    stale = {"number": 184, "merge_state": "open", "test": {"state": "success",
        "receipt_diagnostic": {"source": "gitea_exact_candidate", "matches": False,
                               "reason": "test_receipt_candidate_mismatch"}}}
    row = development_tasks.unified_tasks([], {"prs": [stale]})[0]
    assert row["test_state"] == "unknown"
    assert row["delivery_status"] == "精确候选回执待核实"
    foreign = {"merge_state": "open", "test": {"state": "success",
        "receipt_diagnostic": {"source": "other", "matches": True, "reason": None}}}
    assert development_tasks.display_test_state(foreign) == "unknown"
    assert development_tasks.display_test_state({"merge_state": "open", "test": {"state": "success"}}) == "success"


def test_current_failure_report_marks_waiting_repair_without_claiming_agent_received():
    pr = {"number": 259, "merge_state": "open", "head": "a"*40,
          "test": {"state": "failure", "phase": "pytest-failed",
                   "failure_report": {"run_id": "b"*32, "failures": []}}}
    label = "测试回执已发 · 等待修复"
    row = development_tasks.unified_tasks([], {"prs": [pr]})[0]
    assert row["delivery_status"] == label
    assert row["status"] == "受阻"
    assert row["test_state"] == "failure"
    issue = {"number": 258, "status": "开发中", "linked_prs": [259]}
    row = development_tasks.unified_tasks([issue], {"prs": [pr]})[0]
    assert row["delivery_status"] == label
    assert development_tasks.unified_tasks([], {"prs": [pr], "stale": True})[0]["delivery_status"] != label
    missing = {**pr, "test": {"state": "failure"}}
    assert development_tasks.unified_tasks([], {"prs": [missing]})[0]["delivery_status"] != label
    new_head = {**pr, "head": "c"*40, "test": {"state": "pending"}}
    assert development_tasks.unified_tasks([], {"prs": [new_head]})[0]["delivery_status"] == "测试进行中"
    closed = {**pr, "merge_state": "closed"}
    assert development_tasks.unified_tasks([], {"prs": [closed]})[0]["delivery_status"] == "已关闭"


def test_delivery_state_prioritizes_publication_and_real_acceptance():
    base = {"number": 259, "merge_state": "merged", "release_acceptance_enabled": True,
            "deployment": {"state": "unverified"}}
    assert development_tasks.delivery_state(base) == "awaiting_deploy"
    assert development_tasks.delivery_state({**base, "published_in_main": True}) == "published"
    deployed = {**base, "deployment": {"state": "running"}}
    assert development_tasks.delivery_state(deployed) == "awaiting_acceptance"
    accepted = {**deployed, "acceptance": {"decision": "accepted"}}
    assert development_tasks.delivery_state(accepted) == "awaiting_main"
    rejected = {**deployed, "acceptance": {"decision": "rejected"}}
    assert development_tasks.delivery_state(rejected) == "rejected"
    assert development_tasks.delivery_state({**deployed, "deployment":{"state":"failed"}}) == "failed"
    rows = development_tasks.unified_tasks([], {"prs": [{**base, "published_in_main": True}]})
    assert rows[0]["delivery_state"] == "published"
    assert rows[0]["prs"][0]["delivery_state"] == "published"
    issue = {"number": 42, "status": "开发中", "linked_prs": [259]}
    row = development_tasks.unified_tasks([issue], {"prs": [accepted]})[0]
    assert row["delivery_state"] == "awaiting_main"


def test_history_completion_cannot_remove_new_pr_or_overwrite_newer_head(tmp_path, monkeypatch):
    from app import pr_tracking
    monkeypatch.setattr(pr_tracking, "CACHE", tmp_path / "pr.json")
    monkeypatch.setattr(pr_tracking, "target", lambda: ("owner/repo", "main"))
    now = datetime.now(timezone.utc)
    old = (now-timedelta(seconds=40)).isoformat()
    newer = (now-timedelta(seconds=20)).isoformat()
    history = {"repository":"owner/repo","branch":"main","synced_at":now.isoformat(),
               "scan_started_at":old,"prs":[
                   {"number":1,"merge_state":"merged","observed_at":old},
                   {"number":2,"merge_state":"open","head":"a"*40,"observed_at":old,
                    "github_updated_at":old,"test":{"state":"failure"}},
                   {"number":3,"merge_state":"merged","observed_at":now.isoformat(),
                    "github_updated_at":now.isoformat()},
               ]}
    active = {"repository":"owner/repo","branch":"main","synced_at":newer,"prs":[
        {"number":2,"merge_state":"open","head":"b"*40,"observed_at":newer,
         "github_updated_at":newer,"test":{"state":"pending"}},
        {"number":3,"merge_state":"open","observed_at":newer,"github_updated_at":newer},
        {"number":4,"merge_state":"draft","observed_at":newer},
    ]}
    (tmp_path/"pr-active.json").write_text(json.dumps(active))
    result=pr_tracking.active_snapshot(history)
    rows={p["number"]:p for p in result["prs"]}
    assert set(rows)=={1,2,3,4}
    assert rows[2]["head"]=="b"*40 and rows[2]["test"]["state"]=="pending"
    assert rows[3]["merge_state"]=="merged"


def test_issue_delta_retains_absent_records_and_preserves_watermark_on_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(development_tasks,"CACHE_PATH",tmp_path/"tasks.json")
    repo="owner/repo"
    initial={**ISSUE,"number":42,"comments":0}
    new={**ISSUE,"number":43,"comments":0}
    sync_development_tasks.sync(force=True,repository=repo,request=lambda *a:[initial],incremental=True)
    before=development_tasks.snapshot()
    def request(method,path):
        assert "since=" in path
        return [new]
    sync_development_tasks.sync(force=True,repository=repo,request=request,incremental=True)
    after=development_tasks.snapshot()
    assert {row["number"] for row in after["tasks"]}=={42,43}
    assert after["last_full_at"]==before["last_full_at"]
    with pytest.raises(OSError):
        sync_development_tasks.sync(force=True,repository=repo,request=lambda *a: (_ for _ in ()).throw(OSError("offline")),incremental=True)
    assert development_tasks.snapshot()["scan_started_at"]==after["scan_started_at"]
    assert {row["number"] for row in development_tasks.snapshot()["tasks"]}=={42,43}


def test_active_sync_failure_is_durable_and_keeps_existing_snapshot(tmp_path, monkeypatch):
    from app import pr_tracking
    monkeypatch.setattr(development_tasks,"CACHE_PATH",tmp_path/"tasks.json")
    monkeypatch.setattr(pr_tracking,"target",lambda:("owner/repo","main"))
    monkeypatch.setattr(sync_development_tasks,"cooldown",lambda *a:None)
    path=tmp_path/"pr-active.json"
    saved={"repository":"owner/repo","branch":"main",
           "synced_at":(datetime.now(timezone.utc)-timedelta(minutes=1)).isoformat(),
           "prs":[{"number":265,"merge_state":"open"}]}
    path.write_text(json.dumps(saved))
    def fail(*args, **kwargs):
        raise OSError("private detail")
    monkeypatch.setattr(sync_development_tasks.release_acceptance,"github",fail)
    assert sync_development_tasks.refresh_active()==1
    result=sync_development_tasks.active_refresh_status()
    assert result["state"]=="failed" and result["reason"]=="OSError"
    assert json.loads(path.read_text())==saved
    sync_development_tasks.write_active_status("success")
    assert sync_development_tasks.active_refresh_status()["state"]=="success"


def test_pr_delta_stops_at_overlap_cutoff():
    from app import pr_tracking
    now=datetime.now(timezone.utc)
    calls=[]
    def request(method,path):
        calls.append(path)
        return [{"number":2,"updated_at":now.isoformat()},
                {"number":1,"updated_at":(now-timedelta(minutes=5)).isoformat()}]
    assert [p["number"] for p in pr_tracking.list_updated_prs(request,"/repos/owner/repo",now-timedelta(minutes=2))]==[2]
    assert len(calls)==1 and "sort=updated" in calls[0]


def test_named_closed_pull_missing_from_delta_is_collected_once():
    """A completed execution can name a closed PR the watermark no longer lists."""
    calls = []
    collected = []

    def request(method, path):
        calls.append(path)
        if path == "/repos/owner/repo/pulls/35":
            return {"number": 35, "state": "closed", "title": "测试"}
        raise AssertionError(path)

    def collect(request, repo, branch, *, cached=None, listings=None, ref_shas=None):
        collected.append([row["number"] for row in listings])
        return [{"number": 35, "merge_state": "merged", "head": "d" * 40,
                 "observed_at": datetime.now(timezone.utc).isoformat()}]

    present = [{"number": 36, "merge_state": "merged"}]
    tasks = [{"number": 34, "title": "另有 #99 但没有关联", "linked_prs": []}]
    executions = {
        "34": {"external_id": "34", "state": "completed", "pr": 35, "head": "b" * 40},
        "40": {"external_id": "40", "state": "completed", "pr": "41"},
    }
    original_collect = sync_development_tasks.pr_tracking.collect
    sync_development_tasks.pr_tracking.collect = collect
    try:
        recovered = sync_development_tasks.recover_named_pulls(
            request, "owner/repo", "main", present, tasks, executions)
    finally:
        sync_development_tasks.pr_tracking.collect = original_collect
    assert calls == ["/repos/owner/repo/pulls/35"]
    assert collected == [[35]]
    assert {row["number"] for row in recovered} == {35, 36}
    calls.clear()
    again = sync_development_tasks.recover_named_pulls(
        request, "owner/repo", "main", recovered, tasks, executions)
    assert calls == []
    assert {row["number"] for row in again} == {35, 36}


def test_issue_link_recovers_a_pull_and_unreferenced_numbers_stay_unread():
    calls = []

    def request(method, path):
        calls.append(path)
        number = int(path.rsplit("/", 1)[-1])
        if number == 35:
            raise sync_development_tasks.release_acceptance.AcceptanceError("GH-REST-404：gone")
        return {"number": number, "state": "closed"}

    def collect(request, repo, branch, *, cached=None, listings=None, ref_shas=None):
        assert [row["number"] for row in listings] == [12]
        return [{"number": 12, "merge_state": "merged"}]

    tasks = [{"number": 7, "linked_prs": [12, 35, 0, "8"]}]
    original_collect = sync_development_tasks.pr_tracking.collect
    sync_development_tasks.pr_tracking.collect = collect
    attempted = set()
    try:
        recovered = sync_development_tasks.recover_named_pulls(
            request, "owner/repo", "main", [], tasks, {}, attempted=attempted)
        sync_development_tasks.recover_named_pulls(
            request, "owner/repo", "main", recovered, tasks, {}, attempted=attempted)
    finally:
        sync_development_tasks.pr_tracking.collect = original_collect
    assert calls == ["/repos/owner/repo/pulls/12", "/repos/owner/repo/pulls/35"]
    assert [row["number"] for row in recovered] == [12]


def test_refresh_joins_an_execution_pull_the_listing_omitted(tmp_path, monkeypatch):
    from app import feedback_queue, foundation_version, pr_tracking, release_acceptance
    monkeypatch.setattr(development_tasks, "CACHE_PATH", tmp_path / "tasks.json")
    monkeypatch.setattr(pr_tracking, "CACHE", tmp_path / "prs.json")
    monkeypatch.setattr(pr_tracking, "target", lambda: ("owner/repo", "main"))
    monkeypatch.setattr(development_tasks, "snapshot", lambda: {
        "synced_at": datetime.now(timezone.utc).isoformat(), "stale": False,
        "repository": "owner/repo", "tasks": []})
    sync_development_tasks.write_status({"state": "failed", "reason": "previous"})
    monkeypatch.setattr(sync_development_tasks, "sync", lambda **kwargs: {"tasks": [
        {"number": 34, "title": "测试", "status": "未记录开发状态", "linked_prs": []}]})
    monkeypatch.setattr(sync_development_tasks, "cooldown", lambda *_args: None)
    seen = []

    def collect(request, repo, branch, *, cached=None, listings=None, ref_shas=None):
        if listings is None:
            ref_shas["preview"] = "a" * 40
            ref_shas["main"] = "b" * 40
            seen.append("listing")
            return [{"number": 36, "merge_state": "merged", "title": "已收录"}]
        seen.append(tuple(row["number"] for row in listings))
        return [{"number": row["number"], "merge_state": "merged", "title": row.get("title", "")}
                for row in listings]

    def github(path, data=None, *, consumer="delivery"):
        seen.append(path)
        if path == "/repos/owner/repo/pulls/35":
            return {"number": 35, "state": "closed", "title": "测试"}
        if path.startswith("/repos/owner/repo/contents/"):
            raise release_acceptance.AcceptanceError("GH-REST-404：missing note")
        raise AssertionError(path)

    monkeypatch.setattr(pr_tracking, "collect", collect)
    monkeypatch.setattr(release_acceptance, "github", github)
    monkeypatch.setattr(feedback_queue, "execution_evidence", lambda: {
        "34": {"external_id": "34", "state": "completed", "pr": 35}})
    _stub_api_projection(monkeypatch)
    monkeypatch.setattr(foundation_version, "registered_version", lambda: None)
    assert sync_development_tasks.run_refresh() == 0
    assert seen[0] == "listing"
    assert seen.index("/repos/owner/repo/pulls/35") < seen.index((35,))
    saved = json.loads((tmp_path / "api-query-snapshot.json").read_text())
    task = next(row for row in saved["tasks"] if row["number"] == 34)
    assert task["pr_numbers"] == [35]
    assert task["delivery_status"] != "Agent 已完成开发 · 等待提交 PR"
    assert 35 in {row["number"] for row in saved["pr_tracking"]["prs"]}
    assert 99 not in seen


def test_named_pull_recovery_is_capped_and_continues_on_the_next_scan():
    assert sync_development_tasks.missing_named_pulls(
        [{"linked_prs": list(range(1, 40))}], {}, [], limit=30) == list(range(1, 31))
    assert sync_development_tasks.missing_named_pulls(
        [{"linked_prs": list(range(1, 40))}], {},
        [{"number": n} for n in range(1, 31)]) == list(range(31, 40))
    # A recorded miss is removed before the cap, so it cannot block a later number.
    assert sync_development_tasks.missing_named_pulls(
        [{"linked_prs": list(range(1, 40))}], {}, [],
        skipped=set(range(1, 31)), limit=30) == list(range(31, 40))
    assert sync_development_tasks.missing_named_pulls(
        [{"title": "PR #35", "linked_prs": []}], {"1": {"pr": None}}, []) == []
    assert sync_development_tasks.missing_named_pulls(
        [{"linked_prs": [True, False]}], {"1": {"pr": True}}, []) == []
    now = datetime.now(timezone.utc)
    fresh = {"missing_named_pulls": [
        {"pull_number": number, "reason": "missing", "checked_at": now.isoformat()}
        for number in range(1, 31)]}
    kept = sync_development_tasks.recent_missing_named_pulls(fresh, now)
    assert sync_development_tasks.missing_named_pulls(
        [{"linked_prs": list(range(1, 40))}], {}, [], skipped=set(kept)) == list(range(31, 40))
    expired = {"missing_named_pulls": [
        {"pull_number": 1, "reason": "rejected",
         "checked_at": (now - timedelta(minutes=16)).isoformat()}]}
    assert sync_development_tasks.recent_missing_named_pulls(expired, now) == {}


def test_one_rejected_named_pull_does_not_drop_the_rest_or_stop_the_scan():
    def request(method, path):
        number = int(path.rsplit("/", 1)[-1])
        return {"number": number, "state": "closed"}

    def collect(request, repo, branch, *, cached=None, listings=None, ref_shas=None):
        numbers = [row["number"] for row in listings]
        if 35 in numbers:
            raise ValueError("merge commit unavailable")
        return [{"number": number, "merge_state": "merged"} for number in numbers]

    misses = []
    original = sync_development_tasks.pr_tracking.collect
    sync_development_tasks.pr_tracking.collect = collect
    try:
        recovered = sync_development_tasks.recover_named_pulls(
            request, "owner/repo", "main", [],
            [{"number": 7, "linked_prs": [12, 35]}], {}, misses=misses)
    finally:
        sync_development_tasks.pr_tracking.collect = original
    assert [row["number"] for row in recovered] == [12]
    assert [(row["pull_number"], row["reason"]) for row in misses] == [(35, "rejected")]

    def forbidden(request, repo, branch, *, cached=None, listings=None, ref_shas=None):
        raise sync_development_tasks.release_acceptance.AcceptanceError("GH-REST-403：请求被禁止")

    denied = []
    sync_development_tasks.pr_tracking.collect = forbidden
    try:
        with pytest.raises(sync_development_tasks.release_acceptance.AcceptanceError):
            sync_development_tasks.recover_named_pulls(
                request, "owner/repo", "main", [], [{"linked_prs": [9]}], {}, misses=denied)
    finally:
        sync_development_tasks.pr_tracking.collect = original
    assert denied == []


def test_stale_open_pr_does_not_claim_waiting_for_test():
    pr = {"number": 327, "merge_state": "open", "test": {"state": "unknown"}}
    row = development_tasks.unified_tasks([], {"prs": [pr], "stale": True})[0]
    assert row["delivery_status"] == "测试及交付状态同步异常 · 待核实"
    assert row["test_state"] == "unknown"


def test_issue_url_follows_the_configured_forge(monkeypatch):
    from app.forge_provider import issue_web_url
    monkeypatch.delenv("APP_FORGE_PROVIDER", raising=False)
    monkeypatch.delenv("APP_FORGE_BASE_URL", raising=False)
    assert issue_web_url("a/b", 5) == "https://github.com/a/b/issues/5"
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setenv("APP_FORGE_BASE_URL", "http://127.0.0.1:3000/api/v1")
    assert issue_web_url("a/b", 5) == "http://127.0.0.1:3000/a/b/issues/5"


def test_null_pull_request_issue_is_a_task():
    from app import development_tasks
    task = development_tasks.parse_issue(
        {"number": 5, "state": "open", "pull_request": None, "title": "任务",
         "body": "", "labels": []}, "a/b")
    assert task is not None and task["number"] == 5
    assert development_tasks.parse_issue(
        {"number": 6, "state": "open", "pull_request": {"url": "x"}, "title": "PR",
         "body": "", "labels": []}, "a/b") is None


def test_git_remote_url_follows_the_forge(monkeypatch):
    from app.forge_provider import git_remote_url
    monkeypatch.delenv("APP_FORGE_PROVIDER", raising=False)
    monkeypatch.delenv("APP_FORGE_BASE_URL", raising=False)
    assert git_remote_url("a/b") == "https://github.com/a/b.git"
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setenv("APP_FORGE_BASE_URL", "http://127.0.0.1:3000/api/v1")
    assert git_remote_url("a/b") == "http://127.0.0.1:3000/a/b.git"
    with pytest.raises(ValueError):
        git_remote_url("../../etc")


def test_upgrade_source_url_is_provider_aware(monkeypatch):
    import importlib, sys
    sys.path.insert(0, "deploy/app-init")
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setenv("APP_FORGE_BASE_URL", "http://127.0.0.1:3000/api/v1")
    import upgrade_pr
    importlib.reload(upgrade_pr)
    assert upgrade_pr.SOURCE_URL == "http://127.0.0.1:3000/layho/web-app-init-base-env.git"
    monkeypatch.delenv("APP_FORGE_PROVIDER")
    monkeypatch.delenv("APP_FORGE_BASE_URL")
    importlib.reload(upgrade_pr)
    assert upgrade_pr.SOURCE_URL == "https://github.com/layho/web-app-init-base-env.git"


def test_published_open_pr_is_done_not_active():
    pr = {"number": 93, "merge_state": "open", "published_in_main": True,
          "delivered_preview": True, "test": {"state": "unknown"},
          "delivery_state": "published"}
    assert development_tasks.pr_stage(pr) == ("代码已正式发布 · 历史 PR 记录", "已完成")
    assert development_tasks.delivery_state(pr) == "published"
    row = development_tasks.unified_tasks([], {"prs": [pr]})[0]
    assert row["status"] == "已完成"
    assert row["published_in_main"] is True
    assert row["delivery_state"] == "published"


def test_delivered_but_not_published_open_pr_is_review_not_active():
    pr = {"number": 94, "merge_state": "open", "delivered_preview": True,
          "test": {"state": "unknown"}}
    assert development_tasks.pr_stage(pr) == ("已交付 · 预览已包含", "待验收")
    assert development_tasks.delivery_state(pr) == "delivered_preview"
    row = development_tasks.unified_tasks([], {"prs": [pr]})[0]
    assert row["delivered_preview"] is True
    assert row["delivery_state"] == "delivered_preview"


def test_delivered_pr_success_with_stale_receipt_is_not_hidden():
    pr = {"number": 114, "head": "a" * 40, "merge_state": "open",
          "delivered_preview": True, "published_in_main": False,
          "test": {"state": "success", "delivery_evidence": True,
                   "receipt_diagnostic": {"source": "gitea_exact_candidate",
                                          "reason": "test_candidate_invalid",
                                          "matches": False}}}
    from app import development_tasks
    assert development_tasks.display_test_state(pr) == "success"


def test_unclaimed_task_names_the_queue_or_the_existing_hold():
    issue = {"number": 1, "title": "待领", "owner": "未指定", "status": "待开发", "linked_prs": []}
    waiting = development_tasks.unified_tasks([issue], {"prs": []})[0]
    assert waiting["unclaimed_reason"] == "not_queued"
    plain = {"number": 2, "title": "普通议题", "owner": "未指定", "status": "未记录开发状态", "linked_prs": []}
    assert development_tasks.unified_tasks([plain], {"prs": []})[0]["unclaimed_reason"] is None
    held = development_tasks.unified_tasks(
        [issue], {"prs": []}, {"1": {"state": "pending", "hold_reason": "dependency_wait"}},
    )[0]
    assert held["unclaimed_reason"] == "dependency_wait"
    assert held["delivery_status"] == "待开发"
    claimed = development_tasks.unified_tasks(
        [issue], {"prs": []}, {"1": {"agent": "deepseek-main", "state": "leased"}},
    )[0]
    assert claimed["unclaimed_reason"] is None


def test_unified_tasks_show_agent_execution_before_pr_exists():
    issue = {"number": 122, "title": "[V0.8.3] App-init", "owner": "未指定",
             "status": "未记录开发状态", "linked_prs": []}
    completed = development_tasks.unified_tasks([issue], {"prs": []},
                                                {"122": {"agent": "deepseek-main", "state": "completed"}})[0]
    assert completed["owner"] == "deepseek-main"
    assert completed["executor_state"] == "completed"
    assert completed["status"] == "开发完成"
    assert completed["delivery_status"] == "Agent 已完成开发 · 等待提交 PR"
    started = development_tasks.unified_tasks([issue], {"prs": []},
                                              {"122": {"agent": "deepseek-main", "state": "started"}})[0]
    assert started["status"] == "开发中"
    assert started["delivery_status"] == "Agent 正在执行"


def test_merged_preview_delivery_is_not_waiting_for_deploy():
    pr = {"number": 35, "title": "测试", "merge_state": "merged",
          "delivered_preview": True, "deployment": {"state": "unverified"},
          "test": {"state": "success", "delivery_evidence": True}}
    assert development_tasks.pr_stage(pr) == ("已合并，等待部署", "待部署")
    issue = {"number": 34, "title": "测试", "status": "开发中", "linked_prs": [35]}
    row = development_tasks.unified_tasks([issue], {"prs": [pr]})[0]
    assert row["pr_numbers"] == [35]
    assert row["delivery_status"] == "已合并，等待部署"
    blocked = {**pr, "deployment": {"state": "unverified", "blocked_reason": "preview_environment_absent"}}
    assert development_tasks.pr_stage(blocked)[0] == "已合并，等待部署 · 预览环境未安装"
    blocked_row = development_tasks.unified_tasks(
        [issue], {"prs": [blocked]})[0]
    assert blocked_row["delivery_status"] == "已合并，等待部署 · 预览环境未安装"


def test_open_running_preview_is_not_still_in_development():
    pr = {"number": 93, "title": "Delivered", "merge_state": "open",
          "delivered_preview": True, "deployment": {"state": "running"},
          "test": {"state": "success"}}
    issue = {"number": 34, "title": "测试", "status": "开发中", "linked_prs": [93]}
    row = development_tasks.unified_tasks([issue], {"prs": [pr]})[0]
    assert row["delivery_status"] == "已交付 · 预览已包含"


def test_merged_and_deployed_preview_stays_ready_for_acceptance():
    pr = {"number": 35, "title": "测试", "merge_state": "merged",
          "delivered_preview": True, "deployment": {"state": "deployed"},
          "test": {"state": "success"}}
    assert development_tasks.pr_stage(pr)[0] == "已有部署记录 · 待验收确认"
    issue = {"number": 34, "title": "测试", "status": "开发中", "linked_prs": [35]}
    row = development_tasks.unified_tasks([issue], {"prs": [pr]})[0]
    assert row["delivery_status"] == "代码已部署 · 待验收确认"


@pytest.mark.parametrize("state", ["queued", "blocked", "published", "unknown"])
def test_release_status_is_independent_of_unknown_historical_ancestry(tmp_path, monkeypatch, state):
    from app import main, pr_tracking
    _run_application_refresh(tmp_path, monkeypatch, lambda: {"source": "gitea_api"})
    monkeypatch.setattr(pr_tracking, "project_snapshot", lambda data, **kwargs: {
        **data, "projection_stale": True})
    monkeypatch.setattr(main, "build_release_notes_projection", lambda *args: {
        "acceptance": {"state": state, "issue": 240, "ready": False}})
    assert sync_development_tasks.run_refresh() == 0
    snapshot = json.loads((tmp_path / "api-query-snapshot.json").read_text())
    statuses = snapshot["module_statuses"]
    assert statuses["pr_tracking"]["sanitized_error"] == "PublicationEvidenceUnknown"
    assert statuses["release_notes"]["stale"] == (state == "unknown")
    assert snapshot["release_notes"]["acceptance"]["state"] == state


def test_single_runtime_hides_preview_acceptance_labels(monkeypatch):
    monkeypatch.setattr(development_tasks, "runtime_mode", lambda: "single")
    running = {"merge_state": "merged", "delivered_preview": True,
               "deployment": {"state": "running"}}
    assert development_tasks.pr_stage(running) == ("当前版本运行中", "已完成")
    absent = {"merge_state": "merged", "delivered_preview": True,
              "deployment": {"state": "unverified", "blocked_reason": "preview_environment_absent"}}
    assert development_tasks.pr_stage(absent)[0] == "已合并，等待部署"
    assert "预览环境未安装" not in development_tasks.pr_stage(absent)[0]
