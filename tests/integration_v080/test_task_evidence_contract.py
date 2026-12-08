"""Issue association and task projection through production PR collection."""

import pytest

from app import development_tasks, pr_tracking


REPO = "fixture/suite"
HEAD, BASE, MERGE = "a" * 40, "b" * 40, "c" * 40
STAMP = "2026-12-06T04:05:06Z"


class AssociationDrift(AssertionError):
    """Repository-qualified Issue associations differ between refresh paths."""


def collected(monkeypatch, body, *, cached=None):
    calls = []
    listing = {
        "number": 42, "title": "Fixture delivery", "body": body, "state": "closed",
        "merged_at": STAMP, "updated_at": STAMP, "merge_commit_sha": MERGE,
        "base": {"ref": "preview", "sha": BASE},
        "head": {"ref": "topic", "sha": HEAD, "repo": {"full_name": REPO}},
        "user": {"login": "fixture"},
    }
    monkeypatch.setattr(pr_tracking, "log_summary", lambda *_: None)

    def github(method, path):
        assert method == "GET"
        assert path.startswith(f"/repos/{REPO}/")
        calls.append(path)
        if path.endswith("/branches/preview"):
            return {"commit": {"sha": BASE}}
        if path.endswith("/branches/main"):
            return {"commit": {"sha": BASE}}
        if path.endswith(f"/git/commits/{MERGE}"):
            return {"parents": [{"sha": BASE}, {"sha": HEAD}]}
        if path.endswith(f"/commits/{HEAD}/statuses?per_page=100"):
            return [{"context": pr_tracking.CONTEXT, "state": "success", "created_at": STAMP,
                     "creator": {"login": "fixture"}, "description": f"base={BASE} merge={MERGE} passed"}]
        raise AssertionError(path)

    result = pr_tracking.collect(github, repo=REPO, branch="preview", cached=cached, listings=[listing])
    assert len(result) == 1 and result[0]["test"]["state"] == "success"
    return result[0], calls


@pytest.mark.xfail(
    strict=True, raises=AssociationDrift,
    reason="#459: repository-qualified links must survive cached success and stay repository-scoped",
)
def test_cold_and_incremental_refresh_preserve_scoped_issue_association(monkeypatch):
    body = ("Issue: https://github.com/fixture/suite/issues/313\n"
            "Issue: https://github.com/fixture/other/issues/999")
    fresh, cold_calls = collected(monkeypatch, body)
    warm, warm_calls = collected(monkeypatch, body, cached={42: fresh})
    assert len(cold_calls) == 4
    assert warm_calls == [f"/repos/{REPO}/branches/preview", f"/repos/{REPO}/branches/main"]
    if (fresh["linked_issues"], warm["linked_issues"]) != ([313], [313]):
        raise AssociationDrift((fresh["linked_issues"], warm["linked_issues"]))


def test_one_pr_preserves_two_explicit_tasks_without_inventing_ownership(monkeypatch):
    pr, _ = collected(monkeypatch, "Refs #301\nRefs #313")
    tasks = [development_tasks.parse_issue({"number": number, "title": f"Package {number}", "body": "",
                                           "state": "open"}, REPO)
             for number in (301, 306, 313)]
    rows = development_tasks.unified_tasks(tasks, {"repository": REPO, "prs": [pr]})
    assert [row["key"] for row in rows] == ["issue-301", "issue-306", "issue-313"]
    assert [row["pr_numbers"] for row in rows] == [[42], [], [42]]
    assert all(row["owner"] == "未指定" and row["claimed_at"] is None for row in rows)
    assert all(row["status"] not in {"已完成", "已关闭"} for row in rows)
    assert rows[0]["delivery_state"] == rows[2]["delivery_state"] == "awaiting_deploy"
    assert rows[1]["delivery_state"] == "not_started"
