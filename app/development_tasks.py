"""Local snapshot of GitHub Issues explicitly tracked as development tasks."""
from datetime import datetime, timedelta, timezone
import json
import re

from app.application_root import root as application_root
from app.feedback_progress import progress_from_comments
from app.pr_tracking import runtime_mode

CACHE_PATH = application_root(__file__) / "logs" / "development-tasks.json"


def task_category(task: dict) -> str:
    """Keep API page ordering and summary categories aligned with the task UI."""
    stage = task.get("delivery_status") or ""
    if task.get("status") == "已关闭" or (task.get("source") == "pr" and task.get("merge_state") == "closed"):
        return "closed"
    if task.get("published_in_main") is True:
        return "done"
    if task.get("delivered_preview") is True and runtime_mode() != "single":
        return "review"
    if task.get("status") == "已完成" or (task.get("source") == "pr" and stage == "用户验收通过 · 已正式发布"):
        return "done"
    if task.get("test_failures") or task.get("status") == "受阻" or re.search(r"冲突|失败|不通过", stage):
        return "blocked"
    if re.search(r"待验收确认|待正式发布", stage) or (
            task.get("status") == "待验收" and task.get("merge_state") == "merged"
            and task.get("deployment_state") == "running"):
        return "review"
    if stage == "关联代码已正式发布 · 需求待结项" or task.get("merge_state") == "merged":
        return "review"
    if task.get("test_state") == "pending" or any(
            isinstance(pr, dict) and isinstance(pr.get("test"), dict)
            and pr["test"].get("state") == "pending"
            and pr.get("merge_state") not in {"closed", "merged"}
            for pr in task.get("prs", [])):
        return "testing"
    if task.get("merge_state") in {"open", "draft"} or task.get("status") == "开发中":
        return "active"
    return "todo"


def task_summary(tasks: list[dict]) -> dict:
    """Compact, generation-local summary/facets for paged task responses."""
    counts = {"tasks": len(tasks), "active": 0, "review": 0, "done": 0, "blocked": 0}
    versions, owners, urgencies = set(), set(), set()
    for task in tasks:
        if not isinstance(task, dict):
            continue
        category = task_category(task)
        if category in {"testing", "active", "todo"}:
            counts["active"] += 1
        elif category in {"review", "done", "blocked"}:
            counts[category] += 1
        match = re.match(r"^\s*\[V(\d+\.\d+\.\d+)\]", str(task.get("title") or ""), re.I)
        versions.add("V" + match.group(1) if match else "临时任务")
        owner = task.get("owner")
        owners.add(owner if isinstance(owner, str) and owner.strip() not in ("", "未指定") else "未指定")
        urgency = re.search(r"\bP[0-3]\b", str(task.get("title") or ""), re.I)
        urgencies.add(urgency.group(0).upper() if urgency else "未标记")
    def version_key(value):
        match = re.fullmatch(r"V(\d+)\.(\d+)\.(\d+)", value)
        return (0, -int(match.group(1)), -int(match.group(2)), -int(match.group(3))) if match else (1, 0, 0, 0)
    return {"counts": counts, "versions": sorted(versions, key=version_key),
            "owners": sorted(owners), "urgencies": sorted(urgencies)}


def _issue_url(repository, number):
    from .forge_provider import issue_web_url
    return issue_web_url(repository, number)
REFRESH_INTERVAL = timedelta(seconds=60)


def parse_issue(issue: dict, repository: str, comments: list[dict] | None = None) -> dict | None:
    from .forge_provider import ForgeError, is_pull_request_row
    try:
        if is_pull_request_row(issue):
            return None
    except ForgeError:
        return None
    body = issue.get("body") or ""
    section = re.search(r"^## 开发进度[ \t]*\r?\n([\s\S]*?)(?=^#{1,2} |\Z)", body, re.MULTILINE)
    # All genuine issues are visible in the task list. The structured
    # progress block is optional; absent evidence must not imply development.
    progress = section[1] if section else ""
    status = re.search(r"^状态[：:]\s*(待开发|开发中|待验收|受阻|已完成)[ \t]*\r?$", progress, re.MULTILINE)
    note = re.search(r"^更新说明[：:][ \t]*([^\r\n]+)", progress, re.MULTILINE)
    checks = re.findall(r"^[ \t]*[-*] \[([ xX])\][ \t]+\S", progress, re.MULTILINE)
    number = issue["number"]
    state = status[1] if status else "未记录开发状态"
    if issue.get("state") == "closed":
        state = "已完成" if issue.get("state_reason") == "completed" else "已关闭"
    linked_section = re.search(r"^## 关联 PR[^\n]*\r?\n([\s\S]*?)(?=^#{1,2} |\Z)", body, re.MULTILINE)
    linked = sorted({int(n) for n in re.findall(r"(?<![A-Za-z0-9])#([1-9][0-9]{0,6})\b", linked_section[1])}) if linked_section else []
    assignees = issue.get("assignees") or []
    owner = ", ".join(u["login"] for u in assignees if isinstance(u, dict) and isinstance(u.get("login"), str))[:160]
    # Reuse the feedback protocol parser; never interpret a second wire format.
    receipt = progress_from_comments(comments or [])
    claim = receipt["developer_agent"]
    if claim:
        owner = claim
    elif receipt["developer_actor"]:
        owner = receipt["developer_actor"]
    claimed_at = receipt["claimed_at"]
    started_at = receipt["development_started_at"]
    if issue.get("state") != "closed":
        phase = receipt["overall_status"]
        state = {"claimed": "待开发", "in_progress": "开发中",
                 "development_finished": "开发中", "submitted": "开发中",
                 "ready_for_review": "待验收", "blocked": "受阻"}.get(phase, state)
    if receipt["developer_pr"]:
        linked = sorted(set(linked) | {receipt["developer_pr"]})
    return {
        "linked_prs": linked, "owner": owner or "未指定",
        "claimed_at": claimed_at, "development_started_at": started_at,
        "agent": claim, "github_actor": receipt["developer_actor"],
        "feedback_progress": receipt,
        "origin": "feedback" if (
            issue.get("title", "").startswith("[APP-FEEDBACK #")
            or ("Internal feedback ID:" in body and body.startswith("Source: "))
        ) else "issue",
        "number": number,
        "title": issue["title"],
        "url": _issue_url(repository, number),
        "status": state, "issue_state": issue.get("state"),
        "completed_steps": sum(mark != " " for mark in checks),
        "total_steps": len(checks),
        "updated_at": issue.get("updated_at"),
        "note": note[1].strip()[:320] if note else "",
    }


def snapshot() -> dict:
    try:
        with CACHE_PATH.open(encoding="utf-8") as stream:
            data = json.load(stream)
        synced_at = datetime.fromisoformat(data["synced_at"])
        if synced_at.tzinfo is None or not isinstance(data["tasks"], list):
            raise ValueError("Invalid task snapshot")
    except (OSError, ValueError, TypeError, KeyError):
        return {"synced_at": None, "stale": True, "tasks": []}
    return {**data, "stale": datetime.now(timezone.utc) - synced_at > 2 * REFRESH_INTERVAL}


def pr_linked_issues(pr: dict) -> list[int]:
    """Only explicit issue references; never guess from similar titles."""
    refs = pr.get("linked_issues") or []
    return sorted({int(n) for n in refs if type(n) is int and 0 < n <= 1000000})


def display_test_state(pr: dict) -> str:
    """Do not promote an explicit failed receipt check to a passed task."""
    test = pr.get("test") or {}
    state = test.get("state", "unknown")
    if test.get("delivery_evidence") is True and state == "success":
        # The PR is already contained in Preview; its successful receipt was
        # bound to the previous Preview base, which is still delivery truth.
        return "success"
    diagnostic = test.get("receipt_diagnostic")
    verified = (isinstance(diagnostic, dict)
                and diagnostic.get("source") in {"github_raw_statuses", "gitea_exact_candidate"}
                and diagnostic.get("matches") is True and diagnostic.get("reason") is None)
    if (pr.get("merge_state") in {"open", "draft"} and state == "success"
            and isinstance(diagnostic, dict) and not verified):
        return "unknown"
    return state


def failure_delivery_label(pr: dict, *, stale: bool = False) -> str:
    """A verified current failure report on GitHub is the delivery evidence."""
    test = pr.get("test") or {}
    if not stale and pr.get("merge_state") in {"open", "draft"} and test.get("state") in {"failure", "error"}:
        report = test.get("failure_report")
        if isinstance(report, dict) and isinstance(report.get("run_id"), str) and re.fullmatch(r"[0-9a-f]{32}", report["run_id"]):
            return "测试回执已发 · 等待修复"
    return "测试未通过"


def pr_stage(pr: dict) -> tuple[str, str]:
    test = pr.get("test") or {}
    merge = pr.get("merge_state") or "unknown"
    deploy = (pr.get("deployment") or {}).get("state") or "unverified"
    if merge == "closed":
        return "已关闭", "已关闭"
    if pr.get("published_in_main"):
        return "代码已正式发布 · 历史 PR 记录", "已完成"
    if merge == "merged" and pr.get("published_in_main"):
        return "代码已正式发布", "已完成"
    if merge in {"open", "draft"} and pr.get("delivered_preview") and runtime_mode() != "single":
        return "已交付 · 预览已包含", "待验收"
    if (pr.get("conflict") or {}).get("blocked"):
        return "合并冲突", "受阻"
    if merge == "draft" and test.get("state") in {"failure","error"}:
        return failure_delivery_label(pr), "受阻"
    if merge == "draft":
        return "等待开发确认", "开发中"
    if merge == "merged":
        if deploy == "running":
            if runtime_mode() == "single":
                return "当前版本运行中", "已完成"
            return "当前版本运行中 · 待验收确认", "待验收"
        if deploy == "deployed":
            if runtime_mode() == "single":
                return "已有部署记录", "已完成"
            return "已有部署记录 · 待验收确认", "待验收"
        if deploy == "failed":
            return "部署失败", "受阻"
        # Preview containing the merge is not a running deployment. The
        # feedback chain already says the merge is waiting for that deploy.
        if pr.get("delivered_preview"):
            if (runtime_mode() != "single"
                    and (pr.get("deployment") or {}).get("blocked_reason") == "preview_environment_absent"):
                return "已合并，等待部署 · 预览环境未安装", "待部署"
            return "已合并，等待部署", "待部署"
        return "已合并 · 部署待核验", "待验收"
    if test.get("state") in {"failure", "error"}:
        return failure_delivery_label(pr), "受阻"
    if test.get("state") == "pending":
        return "测试进行中", "开发中"
    if test.get("state") == "success":
        if display_test_state(pr) != "success":
            diagnostic = test.get("receipt_diagnostic")
            if isinstance(diagnostic, dict) and diagnostic.get("source") == "gitea_exact_candidate":
                return "精确候选回执待核实", "开发中"
            return "历史测试回执待核实", "开发中"
        return "测试通过 · 待合并", "待验收"
    return "等待测试状态回执", "开发中"


def delivery_state(pr):
    """Separate delivery progress from the narrower local deployment evidence."""
    merge = pr.get("merge_state")
    deploy = (pr.get("deployment") or {}).get("state")
    accepted = (pr.get("acceptance") or {}).get("decision")
    if merge == "closed":
        return "closed"
    if pr.get("published_in_main"):
        return "published"
    if merge != "merged":
        if pr.get("delivered_preview"):
            return "delivered_preview"
        return "not_merged" if merge in {"open", "draft"} else "unverified"
    if accepted == "rejected":
        return "rejected"
    if deploy == "failed":
        return "failed"
    if accepted == "accepted":
        return "awaiting_main"
    if deploy in {"running", "deployed"}:
        return "awaiting_acceptance" if pr.get("release_acceptance_enabled") else deploy
    return "awaiting_deploy"


def aggregate_delivery(prs, linked):
    states = {delivery_state(pr) for pr in prs}
    if not states:
        return "closed" if linked else "not_started"
    if len(states) == 1:
        return next(iter(states))
    for state in ("failed", "rejected", "not_merged", "unverified", "delivered_preview",
                  "awaiting_deploy", "awaiting_acceptance", "awaiting_main"):
        if state in states:
            return state
    return "deployed" if states <= {"deployed", "running"} else "mixed"


def test_failures(prs):
    return [{"number": p["number"], "head": p.get("head"),
             "phase": (p.get("test") or {}).get("phase"),
             "at": (p.get("test") or {}).get("finished_at")}
            for p in prs if (p.get("test") or {}).get("state") in {"failure", "error"}]


def unclaimed_reason(task: dict, activity) -> str | None:
    """Why an open task has no claim yet. None means it is already moving."""
    if task.get("status") in {"已完成", "已关闭"}:
        return None
    state = activity.get("state") if isinstance(activity, dict) else None
    if state in {"leased", "started", "completed"}:
        return None
    if state == "pending":
        reason = activity.get("hold_reason") if isinstance(activity, dict) else None
        return reason if isinstance(reason, str) and reason else "awaiting_claim"
    if state in {"failed", "stopped"}:
        return None
    owner = task.get("owner")
    # Only tasks the existing poll is expected to admit. Other issues stay quiet.
    if owner in (None, "", "未指定") and (
        task.get("origin") == "feedback" or task.get("status") == "待开发"
    ):
        return "not_queued"
    return None


def issue_poll_status():
    """Last Gitea or GitHub issue poll visible to this application."""
    from fastapi import HTTPException

    from . import agent_pool
    from .issue_poll import schedule
    try:
        payload = agent_pool.call("application", "sources")
    except HTTPException:
        return None
    sources = payload.get("sources") if isinstance(payload, dict) else None
    if not isinstance(sources, list):
        return None
    tracked = [row for row in sources if isinstance(row, dict)
               and row.get("kind") in {"github", "gitea"} and row.get("enabled", 1) != 0]
    if not tracked:
        return None
    kind = "gitea" if any(row.get("kind") == "gitea" for row in tracked) else "github"
    stamps = [row.get("since") for row in tracked if isinstance(row.get("since"), str)]
    return schedule(kind, max(stamps) if stamps else None)


def unified_tasks(issue_tasks: list[dict], tracking: dict, executions: dict | None = None, *, runtime: str = "") -> list[dict]:
    """Issue is primary; each PR belongs to an explicit Issue or its own record.

    ``executions`` maps external feedback/Issue numbers to Agent execution
    evidence so an Issue row shows who claimed it and what stage it reached
    before any PR exists.

    Links come from an explicit PR body phrase, an Issue '关联 PR' section,
    or the execution's ``agent/<task>`` branch. Do not infer a link from a
    title or from a bare number.
    """
    prs = [p for p in (tracking.get("prs", []) if isinstance(tracking, dict) else [])
           if isinstance(p, dict) and type(p.get("number")) is int and p["number"] > 0]
    by_number = {p["number"]: p for p in prs}
    # Parse each PR's explicit Issue links once. Task snapshots can contain
    # thousands of Issues; rescanning every PR for every task made this join
    # quadratic in the number of tasks and PRs.
    prs_by_issue: dict[int, list[dict]] = {}
    for pr in prs:
        for issue_number in pr_linked_issues(pr):
            prs_by_issue.setdefault(issue_number, []).append(pr)
    real_issues = [t for t in issue_tasks if isinstance(t, dict)
                   and type(t.get("number")) is int and t["number"] > 0]
    known_issue_numbers = {t["number"] for t in real_issues}
    # An explicit reference must remain visible even when the Issue cache
    # is older than the PR cache. These placeholders are not Issue evidence.
    missing = sorted(prs_by_issue.keys() - known_issue_numbers)
    repo = tracking.get("repository") if isinstance(tracking, dict) else None
    if isinstance(repo, str) and re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        for n in missing:
            referencing = prs_by_issue[n]
            if referencing and all(p.get("merge_state") == "closed" for p in referencing):
                # A closed historical attempt must not leave a phantom task
                # behind after its Issue is intentionally removed.
                continue
            real_issues.append({"number": n, "title": "关联 Issue 待同步",
                "url": _issue_url(repo, n), "owner": "待同步",
                "status": "待同步", "issue_missing": True, "completed_steps": 0,
                "total_steps": 0, "updated_at": None, "note": "PR 已存在，Issue 尚未核实"})
    attached: set[int] = set()
    result = []
    for task in real_issues:
        number = task["number"]
        activity = (executions or {}).get(str(number)) if isinstance(executions, dict) else None
        executor_agent = activity.get("agent") if isinstance(activity, dict) else None
        executor_state = activity.get("state") if isinstance(activity, dict) else None
        referenced = set(task.get("linked_prs") or [])
        # The Agent candidate receipt binds the tested PR to this task even
        # when the forge Issue/PR does not carry a textual back-reference.
        if isinstance(activity, dict) and type(activity.get("pr")) is int and not isinstance(activity.get("pr"), bool):
            referenced.add(activity["pr"])
        if isinstance(activity, dict):
            for pull_number in activity.get("agent_pulls") or []:
                if type(pull_number) is int and not isinstance(pull_number, bool) and 0 < pull_number <= 1000000:
                    referenced.add(pull_number)
        referenced |= {p["number"] for p in prs_by_issue.get(number, ())}
        linked = [by_number[n] for n in sorted(referenced) if n in by_number]
        attached.update(p["number"] for p in linked)
        # Closed, unmerged attempts remain in the drawer but no longer
        # participate in active delivery gates.
        active = [p for p in linked if p.get("merge_state") != "closed"]
        tests = [display_test_state(p) for p in active]
        merges = [p.get("merge_state", "unknown") for p in active]
        deploys = [(p.get("deployment") or {}).get("state", "unverified") for p in active]
        if task.get("issue_missing"):
            stage = "关联 Issue 待同步"
        elif not active and activity and task.get("status") not in {"已完成", "已关闭"}:
            if executor_state in {"leased", "started"}:
                stage, task = "Agent 正在执行", {**task, "status": "开发中"}
            elif executor_state == "completed":
                stage, task = "Agent 已完成开发 · 等待提交 PR", {**task, "status": "开发完成"}
            elif executor_state in {"failed", "stopped"}:
                stage, task = "Agent 执行未完成 · 待重新调度", {**task, "status": "受阻"}
            elif executor_state == "pending":
                stage = task.get("status") or "待开发"
            else:
                stage = task.get("status", "未记录开发状态")
        elif task.get("status") in {"已完成", "已关闭"}:
            stage = task["status"]
        elif task.get("status") == "受阻":
            stage = "受阻 · " + (task.get("feedback_progress", {}).get("developer_reply") or task.get("note") or "待处理")[:160]
        elif linked and not active:
            stage = "关联 PR 已关闭 · 待重新开发"
        elif not linked:
            stage = task.get("status", "未记录开发状态")
        elif active and all(p.get("published_in_main") for p in active):
            if runtime == "single":
                stage = ("当前版本运行中"
                         if all((p.get("deployment") or {}).get("state") == "running" for p in active)
                         else "已完成 · 已正式发布")
            else:
                stage = ("已完成 · 已正式发布"
                         if all((p.get("acceptance") or {}).get("decision") == "accepted" for p in active)
                         else "关联代码已正式发布 · 需求待结项")
        elif (active and all(p.get("delivered_preview") for p in active)
              and not all(p.get("merge_state") == "merged" for p in active)):
            stage = "代码开发与合并中" if runtime_mode() == "single" else "已交付 · 预览已包含"
        elif any((p.get("conflict") or {}).get("blocked") for p in active):
            stage = "关联代码存在冲突"
        elif any(x in {"failure", "error"} for x in tests):
            stage = ("测试回执已发 · 等待修复" if any(failure_delivery_label(p, stale=bool(tracking.get("stale"))) == "测试回执已发 · 等待修复" for p in active) else "关联代码测试失败")
        elif any(x != "merged" for x in merges):
            stage = "代码开发与合并中"
        elif any(x == "failed" for x in deploys):
            stage = "部署失败"
        elif any(x not in {"running", "deployed"} for x in deploys):
            merged_delivery = (all(p.get("merge_state") == "merged" for p in active)
                               and all(p.get("delivered_preview") for p in active))
            if merged_delivery and runtime_mode() != "single" and any(
                    (p.get("deployment") or {}).get("blocked_reason") == "preview_environment_absent"
                    for p in active):
                stage = "已合并，等待部署 · 预览环境未安装"
            elif merged_delivery:
                stage = "已合并，等待部署"
            else:
                stage = "代码已合并 · 部署待核验"
        elif active and all((p.get("acceptance") or {}).get("decision") == "accepted" for p in active):
            stage = ("用户验收通过 · 已正式发布"
                     if all((p.get("published_in_main") or (p.get("acceptance") or {}).get("published_at")) for p in active)
                     else "用户验收通过 · 待正式发布")
        elif any((p.get("acceptance") or {}).get("decision") == "rejected" for p in active):
            stage = "验收不通过 · 待修复"
        else:
            stage = "代码已部署" if runtime_mode() == "single" else "代码已部署 · 待验收确认"
        result.append({
            **task, "key": "issue-" + str(number), "source": "issue",
            "pr_number": None, "pr_numbers": [p["number"] for p in linked],
            "prs": [pr_detail(p) for p in linked],
            "owner": (task.get("owner") if task.get("owner") not in (None, "", "未指定")
                      else executor_agent or "未指定"),
            "unclaimed_reason": unclaimed_reason(task, activity),
            "executor_agent": executor_agent, "executor_state": executor_state,
            "delivery_status": stage,
            "test_failures": test_failures(active),
            "historical_test_failures": test_failures([p for p in linked if p.get("merge_state") == "closed"]),
            "test_state": "failure" if any(x in {"failure", "error"} for x in tests) else "pending" if "pending" in tests else
                          "success" if tests and all(x == "success" for x in tests) else None,
            "merge_state": "merged" if merges and all(x == "merged" for x in merges) else
                           "draft" if "draft" in merges else "open" if merges else "closed" if linked else None,
            "delivery_state": aggregate_delivery(active, linked),
            "deployment_state": "running" if deploys and all(x == "running" for x in deploys) else
                                "unverified" if deploys else None,
            "delivered_preview": bool(active) and all(p.get("delivered_preview") is True for p in active),
            "published_in_main": bool(active) and all(p.get("published_in_main") is True for p in active),
        })
    for pr in prs:
        if pr["number"] in attached:
            continue
        stage, status = pr_stage(pr)
        if tracking.get("stale"):
            if stage == "测试回执已发 · 等待修复":
                stage = "测试未通过"
            elif pr.get("merge_state") in {"open", "draft"} and not (pr.get("conflict") or {}).get("blocked"):
                stage = "测试及交付状态同步异常 · 待核实"
        test = pr.get("test") or {}
        deploy = (pr.get("deployment") or {}).get("state") or "unverified"
        result.append({
            "key": "pr-" + str(pr["number"]), "source": "pr",
            "number": pr["number"], "pr_number": pr["number"],
            "pr_numbers": [pr["number"]], "prs": [pr_detail(pr)],
            "owner": pr.get("owner") or "未指定",
            "title": str(pr.get("title") or "")[:300], "url": pr.get("url") or "",
            "status": status, "delivery_status": stage,
            "completed_steps": 0, "total_steps": 0,
            "updated_at": pr.get("merged_at") or test.get("finished_at") or test.get("started_at"),
            "note": stage, "test_state": display_test_state(pr),
            "test_failures": test_failures([pr]) if pr.get("merge_state") != "closed" else [],
            "historical_test_failures": test_failures([pr]) if pr.get("merge_state") == "closed" else [],
            "merge_state": pr.get("merge_state", "unknown"),
            "delivery_state": delivery_state(pr),
            "deployment_state": deploy, "head": pr.get("head"), "base": pr.get("base"),
            "delivered_preview": pr.get("delivered_preview") is True,
            "published_in_main": pr.get("published_in_main") is True,
        })
    return result


def pr_detail(pr: dict) -> dict:
    """Structured evidence for the task's delivery drawer, including history."""
    return {"delivery_state": delivery_state(pr), **{key: pr.get(key) for key in
            ("number", "title", "url", "owner", "head", "base", "test",
             "merge_state", "merge_sha", "merged_at", "deployment", "conflict",
             "linked_issues", "review_state", "reviewed_at", "accepted_at", "acceptance",
             "published_in_main", "delivered_preview")}}
