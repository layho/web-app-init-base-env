"""Join an Agent execution to the pull opened on its task branch.

The branch ``agent/<task>`` is the execution task id already returned by
``execution/activity``. Titles and issue numbers are not used. A pull number
already recorded on the execution is left as it is. Checked heads and merge
SHAs are not invented.
"""
import os
import re

_TASK = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}\Z")
_PULL = 1_000_000


def task_id(value):
    if isinstance(value, str) and _TASK.fullmatch(value):
        return value
    return None


def task_branch(value):
    task = task_id(value)
    return "agent/" + task if task else None


def _pull_number(value):
    return type(value) is int and not isinstance(value, bool) and 0 < value <= _PULL


def pulls_for_task(prs, task):
    branch = task_branch(task)
    if branch is None or not isinstance(prs, list):
        return []
    found = []
    for row in prs:
        if not isinstance(row, dict) or not _pull_number(row.get("number")):
            continue
        if row.get("head_branch") == branch:
            found.append(row["number"])
    return sorted(set(found))


def activity_tasks(activity):
    """Map execution id to task id. The first row for an id wins."""
    rows = activity.get("executions") if isinstance(activity, dict) else activity
    found = {}
    if not isinstance(rows, list):
        return found
    for row in rows:
        if not isinstance(row, dict) or not task_id(row.get("task")):
            continue
        ident = row.get("id")
        if type(ident) is int and not isinstance(ident, bool) and ident > 0:
            found.setdefault(ident, row["task"])
    return found


def annotate_execution_branches(executions, prs, activity):
    """Copy execution rows and fill the task branch when no pull is recorded."""
    if not isinstance(executions, dict):
        return {}
    tasks = activity_tasks(activity)
    result = {}
    for key, row in executions.items():
        if not isinstance(row, dict):
            result[key] = row
            continue
        copied = dict(row)
        ident = copied.get("execution")
        task = tasks.get(ident) if type(ident) is int and not isinstance(ident, bool) else None
        if task_id(task):
            copied["task"] = task
            if not _pull_number(copied.get("pr")):
                numbers = pulls_for_task(prs, task)
                if numbers:
                    copied["agent_pulls"] = numbers
                if len(numbers) == 1:
                    copied["pr"] = numbers[0]
        result[key] = copied
    return result


def execution_activity():
    """Read execution/activity. Tests do not call the live Agent socket."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return []
    try:
        from fastapi import HTTPException
        from app import agent_pool
        payload = agent_pool.call("application", "execution/activity")
    except (HTTPException, OSError, ValueError, TypeError, KeyError):
        return []
    if not isinstance(payload, dict):
        return []
    rows = payload.get("executions")
    return rows if isinstance(rows, list) else []


def annotate_from_activity(executions, prs, activity=None):
    if activity is None:
        activity = execution_activity()
    return annotate_execution_branches(executions, prs, activity)


def mark_deployed_release(result, deploy_state):
    """Show a single-runtime release as deployed without rewriting the note file.

    An accepted note stays accepted. The caller's list is not mutated.
    """
    if deploy_state not in {"update_ok", "update_no_change"} or not isinstance(result, dict):
        return result
    releases = result.get("releases")
    if (not isinstance(releases, list) or not releases or not isinstance(releases[0], dict)
            or releases[0].get("version") != result.get("version")):
        return result
    if releases[0].get("acceptance_status") == "accepted":
        return result
    copied = dict(result)
    copied["releases"] = [{**releases[0], "acceptance_status": "deployed",
                           "acceptance_required": False}, *releases[1:]]
    return copied
