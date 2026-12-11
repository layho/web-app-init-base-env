from types import SimpleNamespace

from app import feedback_tasks


def test_next_version_uses_current_patch(monkeypatch):
    monkeypatch.setattr(feedback_tasks, "current_version", lambda: "0.8.0")
    assert feedback_tasks.next_version() == "0.8.1"
    assert feedback_tasks.next_version("1.2.9") == "1.2.10"
    assert feedback_tasks.next_version("bad") is None


def test_task_identity_and_issue_title(monkeypatch):
    monkeypatch.setattr(feedback_tasks, "current_version", lambda: "0.8.0")
    assert feedback_tasks.task_identity("  新需求  ", True) == ("新需求", "0.8.1", True)
    assert feedback_tasks.task_identity("临时需求", False) == ("临时需求", None, False)
    entry = SimpleNamespace(id=7, category="suggestion", task_name="新需求", version="0.8.1")
    assert feedback_tasks.issue_title(entry) == "[V0.8.1] 新需求"
    temp = SimpleNamespace(id=8, category="suggestion", task_name="临时需求", version=None)
    assert feedback_tasks.issue_title(temp) == "临时需求"
    legacy = SimpleNamespace(id=9, category="bug", task_name=None, version=None)
    assert feedback_tasks.issue_title(legacy) == "[APP-FEEDBACK #9] bug"


def test_same_unaccepted_preview_target_is_reused_across_parallel_tasks(monkeypatch):
    monkeypatch.setattr(feedback_tasks, "current_version", lambda: "0.8.9")
    projection = {
        "version": "0.8.9", "acceptance": {"main_sha": "a" * 40},
        "versions_by_sha": {"a" * 40: "0.8.8"},
        "releases": [{"version": "0.8.9"}],
    }
    target = feedback_tasks.target_version_from_projection(projection)
    assert target == "0.8.9"
    assert feedback_tasks.task_identity("first repair", True, target_version=target)[1] == "0.8.9"
    assert feedback_tasks.task_identity("second repair", True, target_version=target)[1] == "0.8.9"


def test_task_target_advances_only_after_main_reaches_preview_version():
    projection = {
        "version": "0.8.9", "acceptance": {"main_sha": "b" * 40},
        "versions_by_sha": {"b" * 40: "0.8.9"},
        "releases": [{"version": "0.8.9"}],
    }
    assert feedback_tasks.target_version_from_projection(projection) == "0.8.10"
    projection["versions_by_sha"]["b" * 40] = "0.8.10"
    assert feedback_tasks.target_version_from_projection(projection) is None
    projection["versions_by_sha"]["b" * 40] = "0.8.9"
    projection["releases"][0]["version"] = "0.8.8"
    assert feedback_tasks.target_version_from_projection(projection) is None


def test_preview_feedback_identity_uses_fresh_release_projection(monkeypatch):
    from types import SimpleNamespace
    from app import main

    running = "c" * 40
    monkeypatch.setenv("APP_BASE_PREVIEW", "1")
    monkeypatch.setenv("APP_RUNNING_SHA", running)
    monkeypatch.setattr(main, "current_api_query_snapshot", lambda: {
        "running_sha": running,
        "module_statuses": {"release_notes": {"stale": False}},
        "release_notes": {
            "version": "0.8.9", "acceptance": {"main_sha": "a" * 40},
            "versions_by_sha": {"a" * 40: "0.8.8"},
            "releases": [{"version": "0.8.9"}],
        },
    })

    assert main.feedback_identity(SimpleNamespace(task_name="repair", version_enabled=True)) == (
        "repair", "0.8.9", True)
