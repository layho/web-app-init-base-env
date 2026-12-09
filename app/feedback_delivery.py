"""Evidence-based feedback delivery timeline.

Do not confuse background polling with an AI task actually running.  Events
shown here are derived only from persisted feedback, trusted issue milestones,
exact PR/MacCI records and locally verified deployment events.
"""
from datetime import datetime, timezone
import re

STAGES = ("submitted", "synced", "claimed", "coding", "pr", "tests", "merged", "deployed", "accepted")
LABELS = {
    "submitted": "反馈提交", "synced": "同步 Gitea", "claimed": "领取任务",
    "coding": "开始开发", "pr": "提交修复 PR", "tests": "Gitea Actions 测试",
    "merged": "合并代码", "deployed": "部署验证", "accepted": "用户验收",
}
SHA = re.compile(r"[0-9a-f]{40}\Z")


def valid_sha(value):
    return isinstance(value, str) and SHA.fullmatch(value) is not None


def observed_time(value):
    if type(value) is not int or not 0 < value < 253402300800:
        return None
    return datetime.fromtimestamp(value, timezone.utc).isoformat()


def with_execution(feedback, execution):
    if not execution:
        return feedback
    result = dict(feedback)
    for field in ("developer_agent", "developer_actor"):
        result[field] = execution.get("agent") or result.get(field)
    result["claimed_at"] = observed_time(execution.get("claimed_at")) or result.get("claimed_at")
    result["development_started_at"] = observed_time(execution.get("started_at")) or result.get("development_started_at")
    # The host currently records claim and checked events. Keep the actual
    # coding-start timestamp empty when there is no matching receipt.
    if type(execution.get("pr")) is int and valid_sha(execution.get("head")) and valid_sha(execution.get("merge")):
        result.update(developer_pr=execution["pr"], delivered_sha=execution["head"],
                      managed_merge=execution["merge"])
    from app.agent_branch_link import task_id
    if task_id(execution.get("task")):
        result["agent_task"] = execution["task"]
    result["managed_execution"] = {"id": execution.get("execution"), "state": execution.get("state")}
    return result


def timeline(feedback, prs=None):
    """Return stages with grounded event times and conservative statuses."""
    prs = prs or []
    # Keep exact submitted SHA as the primary milestone. Other PRs are shown
    # only when they explicitly reference this Issue; no title-based guessing.
    issue = feedback.get("github_issue_number")
    primary_number = feedback.get("developer_pr")
    from app.agent_branch_link import task_branch
    branch = task_branch(feedback.get("agent_task"))
    related = [row for row in prs if isinstance(row, dict) and (
        (type(row.get("number")) is int and row["number"] == primary_number)
        or (type(issue) is int and issue in (row.get("linked_issues") or []))
        or (branch is not None and row.get("head_branch") == branch))]
    related = sorted({row["number"]: row for row in related
                      if type(row.get("number")) is int and row["number"] > 0}.values(),
                     key=lambda row: row["number"])
    def owns_exact_success(row):
        test = row.get("test") or {}
        if test.get("state") != "success":
            return False
        if test.get("delivery_evidence") is True:
            return True
        diagnostic = test.get("receipt_diagnostic")
        return isinstance(diagnostic, dict) and diagnostic.get("matches") is True

    def contains_receipt(row):
        # Ancestry is recorded when the snapshot is synced. A deployed SHA is
        # not itself proof that this head still contains the submitted receipt.
        heads = row.get("contains_receipt_heads")
        return isinstance(heads, list) and feedback.get("delivered_sha") in heads

    def head_matches(row):
        return (valid_sha(feedback.get("delivered_sha"))
                and row.get("head") == feedback["delivered_sha"]
                and (not feedback.get("managed_merge")
                     or row.get("merge_state") == "merged"
                     or row.get("merge_sha") == feedback["managed_merge"]
                     # A direct Preview delivery leaves the forge PR open;
                     # the checked merge is already in Preview/Main.
                     or row.get("delivered_preview") is True
                     or row.get("published_in_main") is True))

    linked = next((row for row in related if primary_number == row.get("number")
                   and (head_matches(row) or (contains_receipt(row) and owns_exact_success(row)))), None)
    direct_delivery = False
    if linked is None:
        # Preview is advanced by an exact tested direct push, not by a forge
        # merge. Use that PR only when this feedback has no receipt head to
        # compare. A newer head must bring its own exact-candidate success.
        delivered = next((row for row in related
                          if row.get("delivered_preview") or row.get("published_in_main")), None)
        if delivered is not None and not (type(primary_number) is int and valid_sha(feedback.get("delivered_sha"))):
            linked = delivered
            primary_number = delivered["number"]
            direct_delivery = True
    primary = next((row for row in related if row.get("number") == primary_number), None)
    has_receipt = type(primary_number) is int and primary_number > 0 and (
        valid_sha(feedback.get("delivered_sha")) or direct_delivery)
    if linked:
        diagnostic = "verified"
    elif not has_receipt:
        diagnostic = "awaiting_receipt"
    elif primary is None:
        diagnostic = "awaiting_pr_sync"
    else:
        diagnostic = "head_mismatch"
    tested = linked.get("test", {}) if linked else {}
    # Current PR failure is independent diagnostic evidence. Never use a
    # mismatched HEAD to complete the submitted candidate's milestones.
    failures = [{"number": row["number"], "head": row.get("head"),
                 "phase": (row.get("test") or {}).get("phase"),
                 "at": (row.get("test") or {}).get("finished_at")}
                for row in related if (row.get("test") or {}).get("state") in {"failure", "error"}]
    deployment = linked.get("deployment", {}) if linked else {}
    acceptance = linked.get("acceptance") or {} if linked else {}
    decision = acceptance.get("decision")
    events = {
        "submitted": feedback.get("created_at"),
        "synced": feedback.get("synced_at") if feedback.get("github_issue_number") else None,
        "claimed": feedback.get("claimed_at"),
        "coding": feedback.get("development_started_at"),
        "pr": (linked.get("created_at") or feedback.get("development_submitted_at")) if linked else None,
        "tests": tested.get("finished_at") if tested.get("state") == "success" else None,
        "merged": linked.get("merged_at") if linked and linked.get("merge_state") == "merged" else None,
        "deployed": deployment.get("at") if deployment.get("state") in ("running", "deployed") else None,
        # An explicit trusted accepted milestone is necessary; a closed
        # GitHub issue or deployed SHA must never masquerade as user acceptance.
        "accepted": acceptance.get("at") if decision == "accepted" else feedback.get("accepted_at") if feedback.get("overall_status") == "accepted" and decision != "rejected" else None,
    }
    if linked is not None and (linked.get("delivered_preview") or linked.get("published_in_main")):
        delivery_at = (linked.get("observed_at") or linked.get("created_at")
                       or feedback.get("development_submitted_at") or feedback.get("progress_synced_at"))
        if not events["pr"]:
            events["pr"] = linked.get("created_at") or delivery_at
        # An unknown or borrowed test stays pending. Delivery does not pass it.
        if not events["tests"] and tested.get("state") == "success":
            events["tests"] = tested.get("finished_at") or delivery_at
        if not events["merged"]:
            events["merged"] = linked.get("merged_at") or delivery_at
        if not events["deployed"] and deployment.get("state") in {"running", "deployed"}:
            events["deployed"] = deployment.get("at") or delivery_at
    steps = []
    stages = (*STAGES, "published") if linked and linked.get("release_acceptance_enabled") else STAGES
    published_at = acceptance.get("published_at") if isinstance(acceptance, dict) else None
    if (decision == "accepted" and linked and linked.get("published_in_main")
            and not isinstance(published_at, str)):
        # Main publication is already proven by ancestry; older acceptance
        # receipts may predate the separate published_at field.
        published_at = acceptance.get("at") if isinstance(acceptance, dict) else None
        published_at = published_at or linked.get("merged_at") or linked.get("observed_at")
    events["published"] = published_at if decision == "accepted" else None
    for code in stages:
        at = events[code]
        state = "complete" if isinstance(at, str) and at else "pending"
        if code == "tests" and linked and tested.get("state") in ("failure", "error"):
            state = "failed"
            at = tested.get("finished_at")
        if code == "deployed" and deployment.get("state") == "failed":
            state = "failed"
            at = deployment.get("at")
        if code == "accepted" and decision == "rejected":
            state, at = "failed", acceptance.get("at")
        steps.append({"key": code, "label": LABELS.get(code, "正式发布"), "state": state, "at": at})
    # Missing historical milestones must stay explicitly unverified, without
    # hiding a real later PR or MacCI event behind "waiting to start coding".
    # No date is inferred and no milestone is marked completed by implication.
    last_verified = max((i for i, row in enumerate(steps)
                         if row["state"] == "complete"), default=-1)
    for i, row in enumerate(steps):
        if i < last_verified and row["state"] == "pending":
            row["state"] = "unrecorded"
    if decision == "rejected":
        phase = "rejected"
    elif feedback.get("overall_status") == "blocked":
        phase = "blocked"
    elif any(x["state"] == "failed" for x in steps):
        phase = "failed"
    else:
        phase = next((x["key"] for x in steps if x["state"] == "pending"), "complete")
    # An owner-authored GitHub execution receipt is a declared executor
    # status, not an independent platform heartbeat. Expire stale "started"
    # evidence rather than silently claiming ongoing activity.
    receipt = feedback.get("executor_receipt")
    actor = {"name": None, "reported_actor": feedback.get("developer_actor"),
             "mode": "unverified", "running": None, "last_run_at": None,
             "next_run_at": None, "schedule_source": None}
    if isinstance(receipt, dict):
        at = receipt.get("last_event_at")
        try:
            when = datetime.fromisoformat(at) if isinstance(at, str) else None
            age = (datetime.now(timezone.utc) - when).total_seconds() if when and when.tzinfo else None
        except ValueError:
            age = None
        state = receipt.get("state")
        actor.update(name=receipt.get("executor"), mode="github_execution_receipt",
                     running=True if state == "started" and age is not None and 0 <= age <= 900 else
                     False if state in ("finished", "failed", "queued") else None,
                     last_run_at=at if state in ("started", "finished", "failed") else None,
                     next_run_at=receipt.get("next_run_at"),
                     schedule_source="GitHub Issue OWNER execution receipt")
    managed = feedback.get("managed_execution")
    if isinstance(managed, dict) and feedback.get("developer_agent"):
        actor.update(name=feedback["developer_agent"], mode="managed_execution",
                     running=None, schedule_source=None)
    return {
        "steps": steps, "current_stage": phase,
        "developer_agent": feedback.get("developer_agent"), "developer_actor": feedback.get("developer_actor"),
        "test_failures": failures,
        "release_acceptance": acceptance,
        "submission_diagnostic": diagnostic,
        "reported_pr": primary_number if has_receipt else None,
        "reported_head": (linked.get("head") if direct_delivery and linked else
                          feedback.get("delivered_sha") if has_receipt else None),
        "observed_head": primary.get("head") if primary else None,
        "executor": actor,
        "evidence": _evidence(feedback, linked, related),
        "last_verified_at": feedback.get("progress_synced_at"),
        "stale": bool(feedback.get("progress_stale")),
        "managed_execution": managed,
    }


def _evidence(feedback, linked, related):
    evidence = {"issue": feedback.get("github_issue_number"),
                "pr": linked.get("number") if linked else None,
                "related_prs": [{"number": row["number"], "head_sha": row.get("head"),
                                 "test_state": (row.get("test") or {}).get("state"),
                                 "merge_state": row.get("merge_state")}
                                for row in related],
                "head_sha": linked.get("head") if linked else None,
                "merge_sha": linked.get("merge_sha") if linked else None}
    run = (linked.get("test") or {}).get("actions_run") if isinstance(linked, dict) else None
    if type(run) is int and not isinstance(run, bool) and 0 < run <= 1_000_000_000:
        evidence["actions_run"] = run
    return evidence


def present_single_runtime(delivery, runtime):
    """Drop the acceptance wait on a single runtime once deploy evidence exists.

    A rejected acceptance stays visible. Dual-runtime timelines are unchanged.
    """
    if runtime != "single" or not isinstance(delivery, dict):
        return delivery
    raw = delivery.get("steps") or []
    deployed = next((step for step in raw if isinstance(step, dict) and step.get("key") == "deployed"), None)
    deployed_ok = isinstance(deployed, dict) and deployed.get("state") == "complete"
    steps = []
    for step in raw:
        # A failed or unfinished chain still shows that closing the issue is
        # not acceptance. Hide the wait only after deploy evidence exists.
        if (deployed_ok and isinstance(step, dict) and step.get("key") == "accepted"
                and step.get("state") != "failed"):
            continue
        steps.append(step)
    result = {**delivery, "steps": steps}
    if result.get("current_stage") in {"accepted", "published"} and deployed_ok:
        result["current_stage"] = "complete"
    return result


def chain_surface(delivery, runtime=""):
    """List labels for one timeline. Failure and rejection outrank waiting text.

    A completed earlier step must not hide a failed test, a failed deploy, or
    a rejected acceptance. Closing the forge issue is not an input here.
    """
    if not isinstance(delivery, dict):
        return {}
    steps = {}
    for item in delivery.get("steps") or []:
        if isinstance(item, dict) and isinstance(item.get("key"), str):
            steps[item["key"]] = item.get("state")
    stage = delivery.get("current_stage")
    phase = trigger = None
    if stage == "blocked":
        phase, trigger = "需处理阻塞", "等待阻塞解除后再继续"
    elif stage == "rejected" or steps.get("accepted") == "failed":
        phase, trigger = "验收不通过 · 待修复", "等待修复后重新验收"
    elif steps.get("deployed") == "failed":
        phase, trigger = "部署失败", "等待部署恢复"
    elif steps.get("tests") == "failed":
        phase, trigger = "测试失败 · 等待修复", "等待修复后重新测试"
    elif stage == "failed":
        phase, trigger = "测试或部署失败", "等待失败处理"
    elif steps.get("published") == "complete" or (
            steps.get("accepted") == "complete" and "published" not in steps):
        phase, trigger = "已验收并正式发布", "—（已完成）"
    elif steps.get("accepted") == "complete":
        phase, trigger = "已验收，等待正式发布", "等待正式发布"
    elif steps.get("deployed") == "complete":
        if runtime == "single":
            phase, trigger = "已正式部署", "—（已完成）"
        else:
            phase, trigger = "已部署，等待用户验收", "等待用户验收"
    elif steps.get("merged") == "complete":
        phase, trigger = "已合并，等待部署", "等待部署"
    elif steps.get("tests") == "complete":
        phase, trigger = "测试通过，等待合并", "等待合并"
    elif steps.get("pr") == "complete":
        phase, trigger = "PR 已提交，等待测试", "等待 CI"
    elif stage == "complete":
        phase, trigger = "交付链路已完成", "—（已完成）"
    if phase is None:
        return {}
    return {"phase_text": phase, "next_trigger_label": trigger}
