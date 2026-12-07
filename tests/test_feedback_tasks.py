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
