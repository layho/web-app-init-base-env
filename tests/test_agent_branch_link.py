"""The agent/<task> branch is the public join. Numbers and titles are not."""
from app import agent_branch_link, development_tasks, feedback_delivery, pr_tracking

TASK = "55457d8b5ac04e9d97919a5eff67bfc5"
HEAD = "d" * 40
MERGE = "e" * 40
WHEN = "2026-12-29T06:40:12+00:00"


def _pull(number, branch, **extra):
    return {"number": number, "head_branch": branch, "head": HEAD, "title": "same title",
            "merge_state": "merged", "merge_sha": MERGE, "published_in_main": True,
            "merged_at": WHEN, "created_at": WHEN,
            "test": {"state": "success", "delivery_evidence": True, "finished_at": WHEN,
                     "actions_run": 832},
            "deployment": {"state": "running", "at": WHEN}, **extra}


def _activity():
    return [{"id": 148, "task": TASK, "checked_head": "a" * 40}]


def test_branch_join_fills_a_missing_pull_and_does_not_invent_a_merge():
    executions = {"44": {"external_id": "44", "execution": 148, "state": "completed", "pr": None}}
    linked = agent_branch_link.annotate_execution_branches(
        executions, [_pull(47, "agent/" + TASK), _pull(99, "feature/same-title")], _activity())
    assert linked["44"]["task"] == TASK
    assert linked["44"]["pr"] == 47
    assert linked["44"]["agent_pulls"] == [47]
    assert "head" not in linked["44"] or linked["44"]["head"] is None
    assert "merge" not in linked["44"] or linked["44"]["merge"] is None
    assert executions["44"]["pr"] is None


def test_recorded_pull_is_not_replaced_and_titles_do_not_link():
    executions = {"7": {"execution": 3, "pr": 11, "state": "completed"}}
    linked = agent_branch_link.annotate_execution_branches(
        executions, [_pull(47, "agent/" + TASK)], [{"id": 3, "task": TASK}])
    assert linked["7"]["pr"] == 11
    assert "agent_pulls" not in linked["7"]
    foreign = agent_branch_link.annotate_execution_branches(
        {"8": {"execution": 4, "state": "completed"}},
        [_pull(47, "agent/" + TASK)], [{"id": 4, "task": "../not-a-task"}])
    assert "pr" not in foreign["8"]


def test_several_pulls_on_one_task_branch_stay_a_list():
    first, second = _pull(47, "agent/" + TASK), _pull(48, "agent/" + TASK)
    linked = agent_branch_link.annotate_execution_branches(
        {"44": {"execution": 148, "state": "completed"}}, [second, first], _activity())
    assert linked["44"]["agent_pulls"] == [47, 48]
    assert "pr" not in linked["44"] or linked["44"].get("pr") is None


def test_issue_row_absorbs_the_branch_pull_and_single_runtime_says_deployed():
    pull = _pull(47, "agent/" + TASK)
    executions = agent_branch_link.annotate_execution_branches(
        {"44": {"execution": 148, "state": "completed", "agent": "codex-main"}}, [pull], _activity())
    issue = {"number": 44, "title": "same title", "status": "未记录开发状态", "linked_prs": []}
    rows = development_tasks.unified_tasks([issue], {"prs": [pull, _pull(99, "feature/other")]},
                                           executions, runtime="single")
    issue_row = next(row for row in rows if row["key"] == "issue-44")
    assert issue_row["pr_numbers"] == [47]
    assert issue_row["delivery_status"] == "当前版本运行中"
    assert issue_row["published_in_main"] is True
    assert all(row.get("key") != "pr-47" for row in rows)
    dual = development_tasks.unified_tasks(
        [{**issue, "linked_prs": [47]}], {"prs": [pull]})
    assert dual[0]["delivery_status"] == "关联代码已正式发布 · 需求待结项"


def test_delivery_timeline_uses_the_branch_receipt_and_the_exact_candidate_run():
    pull = _pull(47, "agent/" + TASK)
    executions = agent_branch_link.annotate_execution_branches(
        {"44": {"execution": 148, "state": "completed", "agent": "codex-main",
                "claimed_at": 1766995200}}, [pull], _activity())
    feedback = feedback_delivery.with_execution({
        "created_at": WHEN, "synced_at": WHEN, "github_issue_number": 44,
        "overall_status": "submitted"}, executions["44"])
    assert feedback["agent_task"] == TASK
    assert feedback.get("developer_pr") is None
    row = feedback_delivery.timeline(feedback, [pull])
    assert row["evidence"]["pr"] == 47
    assert row["evidence"]["actions_run"] == 832
    assert row["evidence"]["merge_sha"] == MERGE
    states = {step["key"]: step["state"] for step in row["steps"]}
    assert states["tests"] == states["merged"] == states["deployed"] == "complete"
    assert states["accepted"] == "pending"
    assert feedback_delivery.chain_surface(row)["phase_text"] == "已部署，等待用户验收"
    shown = feedback_delivery.present_single_runtime(row, "single")
    assert all(step["key"] != "accepted" for step in shown["steps"])
    assert feedback_delivery.chain_surface(shown, runtime="single")["phase_text"] == "已正式部署"
    unfinished = {"steps": [
        {"key": "tests", "state": "failed"},
        {"key": "deployed", "state": "pending"},
        {"key": "accepted", "state": "pending"},
    ], "current_stage": "failed"}
    kept = feedback_delivery.present_single_runtime(unfinished, "single")
    assert any(step["key"] == "accepted" and step["state"] == "pending" for step in kept["steps"])
    assert kept["current_stage"] == "failed"


def test_actions_run_number_reads_only_the_exact_candidate_description():
    description = ("run=832 job=exact-candidate head=" + "a" * 40 + " base=" + "b" * 40
                   + " merge=" + "c" * 40 + " tree=" + "d" * 40)
    assert pr_tracking.actions_run_number(description) == 832
    assert pr_tracking.actions_run_number("base=" + "a" * 40 + " merge=" + "b" * 40 + " passed") is None
    assert pr_tracking.actions_run_number("run=0 job=exact-candidate ") is None


def test_deployed_release_mark_does_not_rewrite_the_source_list_or_an_acceptance():
    releases = [{"version": "0.1.2", "acceptance_status": "pending", "acceptance_required": True}]
    marked = agent_branch_link.mark_deployed_release(
        {"version": "0.1.2", "releases": releases}, "update_ok")
    assert marked["releases"][0]["acceptance_status"] == "deployed"
    assert marked["releases"][0]["acceptance_required"] is False
    assert releases[0]["acceptance_status"] == "pending"
    accepted = [{"version": "0.1.2", "acceptance_status": "accepted"}]
    assert agent_branch_link.mark_deployed_release(
        {"version": "0.1.2", "releases": accepted}, "update_ok")["releases"] is accepted


def test_live_activity_is_not_called_while_a_test_is_running():
    assert agent_branch_link.execution_activity() == []
