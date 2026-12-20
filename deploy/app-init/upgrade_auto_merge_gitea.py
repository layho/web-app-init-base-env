"""Fail-closed auto-merge for explicitly allowlisted Gitea application upgrades.

Only a scheduler-created draft PR whose exact candidate was tested by Gitea
Actions and whose changed paths are all covered by the scheduler report can be
readied and merged. It never force-pushes, rewrites, or merges a stale head.
"""
import json
import re
from urllib.error import HTTPError, URLError
from urllib.request import Request, build_opener, ProxyHandler
import upgrade_pr as upgrade

APPROVED_REPOS = frozenset({"layho/xz-ti-hunter"})
CONTEXT = "delivery-ci/exact-candidate"
FILE_STATUSES = {"added", "modified", "changed"}
MAX_BODY = 400_000
_ANCESTOR_WALK = 256
last_reason = "not_checked"
_page_total = None


def approved_repos():
    """Historical Hunter seed plus app-init grants. The seed cannot be revoked."""
    return frozenset(APPROVED_REPOS) | upgrade.persisted_auto_merge_repos("gitea")


def deny(reason):
    global last_reason
    last_reason = reason
    return False


def api(repo, path, *, method="GET", payload=None):
    global _page_total
    _page_total = None
    if not re.fullmatch(
            r"/pulls/[1-9][0-9]*(?:/merge)?"
            r"|/pulls/[1-9][0-9]*/files(?:\?limit=50&page=[1-8])?"
            r"|/issues/[1-9][0-9]*/comments"
            r"|/commits/[0-9a-f]{40}/statuses(?:\?limit=50&page=[1-8])?"
            r"|/git/commits/[0-9a-f]{40}"
            r"|/branches/main"
            r"|/compare/[0-9a-f]{40}\.\.\.[0-9a-f]{40}", path):
        raise ValueError("Unsupported Gitea auto-merge endpoint")
    if "/compare/" in path and method != "GET":
        raise ValueError("Unsupported Gitea auto-merge endpoint")
    if "/files" in path and method != "GET":
        raise ValueError("Unsupported Gitea auto-merge endpoint")
    if path.endswith("/comments") and method != "POST":
        raise ValueError("Unsupported Gitea auto-merge endpoint")
    if path.endswith("/merge") and method != "POST":
        raise ValueError("Unsupported Gitea auto-merge endpoint")
    base = upgrade.forge_settings()[1]
    data = None if payload is None else json.dumps(payload).encode()
    request = Request(base + "/repos/" + repo + path, data=data, method=method,
                      headers={"Authorization": "token " + upgrade.read_token(),
                               "Accept": "application/json", "Content-Type": "application/json",
                               "User-Agent": "foundation-upgrade-auto-merge"})
    opener = build_opener(ProxyHandler({}), upgrade.NoRedirect())
    try:
        with opener.open(request, timeout=20) as response:
            header = response.headers.get("X-Total-Count")
            if isinstance(header, str) and header.isdigit():
                _page_total = int(header)
            raw = response.read(8 * 1024 * 1024 + 1)
            if len(raw) > 8 * 1024 * 1024:
                raise ValueError("Oversized Gitea response")
            return json.loads(raw) if raw else {}
    except HTTPError as error:
        deny("http_" + str(error.code))
        raise ValueError("Gitea auto-merge API unavailable") from None
    except (URLError, OSError, ValueError, UnicodeError, json.JSONDecodeError):
        deny("transport_or_response")
        raise ValueError("Gitea auto-merge API unavailable") from None


def _report(pr, repo, app_sha, head, target_sha):
    def reject(reason):
        deny(reason)
        return None, reason

    body = pr.get("body")
    if not isinstance(body, str) or len(body) > MAX_BODY or "\n\n" not in body:
        return reject("upgrade_report_missing")
    try:
        report = json.loads(body.split("\n\n", 1)[1])
        changes = report["changes"]
        target = report["target"]
        if (report.get("schema") != 1 or report.get("blocked") is not False
                or report.get("app_sha") != app_sha or target.get("sha") != target_sha
                or target.get("repository") != upgrade.FOUNDATION
                or not isinstance(changes, list) or len(changes) > 100):
            return reject("upgrade_report_mismatch")
        expected = {".app-init.json"}
        for change in changes:
            if (not isinstance(change, dict) or change.get("action") not in {"add", "replace", "merge"}
                    or not isinstance(change.get("path"), str)):
                return reject("upgrade_change_invalid")
            expected.add(change["path"])
    except (TypeError, ValueError, KeyError):
        return reject("upgrade_report_invalid")
    files = _pull_files(repo, pr["number"])
    if (files is None or len(files) > 100
            or not expected.issubset({item.get("filename") for item in files if isinstance(item, dict)})
            or not {item.get("filename") for item in files if isinstance(item, dict)}.issubset(expected | {"app/project_info.json"})
            or any(item.get("status") not in FILE_STATUSES for item in files if isinstance(item, dict))):
        return reject("file_scope_mismatch")
    return expected, None


def _context_rows(statuses):
    if not isinstance(statuses, list):
        return None
    return [item for item in statuses if isinstance(item, dict) and item.get("context") == CONTEXT]


def _state_of(row):
    value = row.get("status")
    if not isinstance(value, str):
        value = row.get("state")
    return value if isinstance(value, str) else ""


def _pull_files(repo, number):
    def fetch(page):
        global _page_total
        _page_total = None
        body = api(repo, "/pulls/" + str(number) + "/files?limit=50&page=" + str(page))
        return body, _page_total

    return upgrade.complete_pages(fetch)


def _all_statuses(repo, head):
    def fetch(page):
        global _page_total
        _page_total = None
        body = api(repo, "/commits/" + head + "/statuses?limit=50&page=" + str(page))
        return body, _page_total

    return upgrade.complete_pages(fetch)


def _receipt(repo, head, app_sha):
    statuses = _all_statuses(repo, head)
    if statuses is None:
        return deny("status_response_invalid")
    rows = _context_rows(statuses)
    row = upgrade.latest_status(rows)
    if row is False:
        return deny("status_response_invalid")
    if not isinstance(row, dict) or _state_of(row) != "success":
        return deny("exact_candidate_not_success")
    match = re.search(r"\bhead=([0-9a-f]{40}) base=([0-9a-f]{40}) merge=([0-9a-f]{40}) tree=([0-9a-f]{40})",
                      row.get("description") or "")
    if not match or match.group(1) != head or match.group(2) != app_sha:
        return deny("exact_candidate_binding_mismatch")
    # The exact-candidate receipt already binds head/base/merge/tree. Gitea does
    # not retain CI-only merge commits, so fetchable commit verification is not
    # possible here; the trusted status context and exact head/base are required.
    return True


def _history_contains(latest, target_sha):
    """Follow parents from official main. An unfinished walk is not ancestry."""
    pending = [latest]
    seen = set()
    while pending and len(seen) < _ANCESTOR_WALK:
        current = pending.pop(0)
        if current in seen or not upgrade.SHA.fullmatch(current):
            continue
        seen.add(current)
        if current == target_sha:
            return True
        commit = api(upgrade.FOUNDATION, "/git/commits/" + current)
        parents = commit.get("parents") if isinstance(commit, dict) else None
        if not isinstance(parents, list):
            return False
        for item in parents:
            sha = item.get("sha") if isinstance(item, dict) else None
            if isinstance(sha, str) and upgrade.SHA.fullmatch(sha) and sha not in seen:
                pending.append(sha)
    return False


def official_foundation_target(target_sha):
    """True when the candidate is current official main or a proved ancestor.

    A compare with total_commits == 0 and no merge base also happens for
    unrelated histories, so that field alone is not ancestry.
    """
    if not isinstance(target_sha, str) or not upgrade.SHA.fullmatch(target_sha):
        return False
    latest = upgrade.remote_ref(upgrade.SOURCE_URL, "refs/heads/main")
    if latest == target_sha:
        return True
    if not isinstance(latest, str) or not upgrade.SHA.fullmatch(latest):
        raise ValueError("Official foundation main unavailable")
    comparison = api(upgrade.FOUNDATION, "/compare/" + latest + "..." + target_sha)
    total = comparison.get("total_commits") if isinstance(comparison, dict) else None
    if type(total) is not int:
        raise ValueError("Invalid foundation compare")
    if total != 0:
        return False
    base = comparison.get("merge_base_commit") if isinstance(comparison, dict) else None
    if base is None and isinstance(comparison, dict) and "merge_base_commit" not in comparison:
        return _history_contains(latest, target_sha)
    base_sha = base.get("sha") if isinstance(base, dict) else None
    if not isinstance(base_sha, str) or not upgrade.SHA.fullmatch(base_sha):
        return False
    return base_sha == target_sha


def _auto_draft(pr):
    """A human Ready transition is never treated as a scheduler draft."""
    if not isinstance(pr, dict) or pr.get("draft") is False:
        return False
    if pr.get("draft") is True:
        return True
    title = pr.get("title") if isinstance(pr.get("title"), str) else ""
    return re.match(r"(?i)^wip\s*[:：]", title) is not None


def candidate_head(repo, number):
    """Current PR head, or None when the pull identity is not usable."""
    if type(number) is not int or number <= 0:
        return None
    pr = api(repo, "/pulls/" + str(number))
    head = (pr.get("head") or {}).get("sha") if isinstance(pr, dict) else None
    if not isinstance(head, str) or not upgrade.SHA.fullmatch(head):
        return None
    return head


def _status_decision(repo, head):
    """absent, terminal, keep, or None when the status list is not complete."""
    statuses = _all_statuses(repo, head)
    if statuses is None:
        return None
    rows = _context_rows(statuses)
    if rows is None:
        return None
    latest = upgrade.latest_status(rows)
    if latest is False:
        return None
    if latest is None:
        return "absent"
    if _state_of(latest) in {"failure", "error"}:
        return "terminal"
    return "keep"


def _stale_draft(repo, number, app_sha, target_sha):
    """Head of one auto-generated older draft, or None when it must be kept."""
    pr = api(repo, "/pulls/" + str(number))
    if (not isinstance(pr, dict) or pr.get("state") != "open" or pr.get("merged") is True
            or not _auto_draft(pr)):
        deny("not_replacable_draft")
        return None
    head = (pr.get("head") or {}).get("sha", "")
    ref = (pr.get("head") or {}).get("ref", "")
    match = re.fullmatch(r"base-upgrade/([0-9a-f]{40})", ref or "")
    if (not isinstance(head, str) or not upgrade.SHA.fullmatch(head) or not match
            or match.group(1) == target_sha or (pr.get("base") or {}).get("sha") != app_sha):
        deny("not_a_stale_target")
        return None
    source = api(repo, "/git/commits/" + head)
    parents = source.get("parents", []) if isinstance(source, dict) else None
    if (not isinstance(parents, list)
            or [item.get("sha") for item in parents if isinstance(item, dict)] != [app_sha]):
        deny("human_commit_present")
        return None
    files = _pull_files(repo, number)
    if (files is None or len(files) > 100 or not files
            or any(not isinstance(item, dict) or item.get("status") not in FILE_STATUSES
                   or not isinstance(item.get("filename"), str) or ".." in item.get("filename")
                   for item in files)):
        deny("file_scope_not_auto")
        return None
    return head


def safe_replace(repo, row, app_sha, target_sha, reason):
    deny("not_checked")
    number = row.get("number")
    if repo not in approved_repos() or not upgrade.is_gitea():
        return deny("repo_not_approved")
    if type(number) is not int or number <= 0:
        return deny("invalid_pr_number")
    head = _stale_draft(repo, number, app_sha, target_sha)
    if head is None:
        return False
    decision = _status_decision(repo, head)
    if decision is None:
        return deny("status_response_invalid")
    if decision == "keep":
        return deny("tested_or_in_flight")
    if _status_decision(repo, head) != decision:
        return deny("status_changed")
    confirmed = _stale_draft(repo, number, app_sha, target_sha)
    if confirmed != head:
        if confirmed is not None:
            return deny("replace_preflight_changed")
        return False
    closed = api(repo, "/pulls/" + str(number), method="PATCH", payload={"state": "closed"})
    if not isinstance(closed, dict) or closed.get("state") != "closed":
        return deny("close_not_confirmed")
    comment = ("自动升级对账：该草稿目标已过期，精确候选未通过或尚未测试，且提交仍是调度器的单次生成。"
               "由升级调度器关闭此候选，下一轮再规划最新正式版本。不复用本候选的测试结果。关闭原因："
               + str(reason)[:120])
    try:
        api(repo, "/issues/" + str(number) + "/comments", method="POST", payload={"body": comment})
    except ValueError:
        pass
    deny("replaced")
    return True


def _exact_success(repo, head):
    """True, False, or None when the exact-candidate list cannot be read.

    Several rows that do not identify a newest one are unreadable. An older
    success still counts: this function must not retire that candidate.
    """
    statuses = _all_statuses(repo, head)
    if statuses is None:
        return None
    rows = _context_rows(statuses)
    if rows is None or upgrade.latest_status(rows) is False:
        return None
    return any(_state_of(row) == "success" for row in rows)


def _protected_files_only(files):
    if not isinstance(files, list) or not files or len(files) > 100:
        return False
    protected = upgrade.planner.PROTECTED
    for item in files:
        if not isinstance(item, dict) or item.get("status") not in FILE_STATUSES:
            return False
        name = item.get("filename")
        if not isinstance(name, str) or not name or name.startswith("/") or ".." in name:
            return False
        if name not in protected:
            return False
    return True


def _retire_protected_conflict(repo, pr, number, head):
    """Close an unmergeable draft that only touches protected files.

    A successful exact-candidate is never discarded here. An unreadable status
    list is not treated as a failure. The caller does not open a replacement
    for the same application and target.
    """
    if pr.get("mergeable") is not False or not _auto_draft(pr):
        return False
    success = _exact_success(repo, head)
    if success is not False:
        return False
    files = _pull_files(repo, number)
    if not _protected_files_only(files):
        return False
    closed = api(repo, "/pulls/" + str(number), method="PATCH", payload={"state": "closed"})
    if not isinstance(closed, dict) or closed.get("state") != "closed":
        return deny("close_not_confirmed")
    comment = ("自动升级对账：该草稿只修改受保护文件，无法合并，且没有成功的精确候选。"
               "由升级调度器关闭此候选。不复用测试结果，也不为同一基线和目标重复创建。")
    try:
        api(repo, "/issues/" + str(number) + "/comments", method="POST", payload={"body": comment})
    except ValueError:
        pass
    deny("protected_conflict_retired")
    return True


def promote(repo, row, app_sha, target_sha):
    deny("not_checked")
    if repo not in approved_repos() or not upgrade.is_gitea():
        return deny("repo_not_approved")
    if not official_foundation_target(target_sha):
        return deny("foundation_target_unverified")
    number = row.get("number")
    if type(number) is not int or number <= 0:
        return deny("invalid_pr_number")
    pr = api(repo, "/pulls/" + str(number))
    head_obj, base_obj = pr.get("head") or {}, pr.get("base") or {}
    head = head_obj.get("sha")
    # The application queue retargets an upgrade onto Preview and then publishes
    # both branches. Later ticks must leave that request queued instead of
    # opening a review because its base is no longer Main.
    title = pr.get("title") if isinstance(pr.get("title"), str) else ""
    if (pr.get("state") == "open" and pr.get("merged") is not True and pr.get("draft") is False
            and re.match(r"(?i)^wip\s*[:：]", title) is None
            and base_obj.get("ref") == "preview"
            and base_obj.get("repo", {}).get("full_name") == repo
            and head_obj.get("repo", {}).get("full_name") == repo
            and head_obj.get("ref") == "base-upgrade/" + target_sha
            and isinstance(head, str) and upgrade.SHA.fullmatch(head)):
        # A terminal failure must leave this queue. Staying queued would keep
        # the open request in front of every later upgrade and never open a repair.
        if _status_decision(repo, head) == "terminal":
            return deny("exact_candidate_not_success")
        deny("queued")
        return "queued"
    if (pr.get("state") != "open" or pr.get("merged") is True
            or base_obj.get("ref") != "main" or base_obj.get("sha") != app_sha
            or base_obj.get("repo", {}).get("full_name") != repo
            or head_obj.get("repo", {}).get("full_name") != repo
            or head_obj.get("ref") != "base-upgrade/" + target_sha
            or not isinstance(head, str) or not upgrade.SHA.fullmatch(head)):
        return deny("pr_identity_mismatch")
    if api(repo, "/branches/main").get("commit", {}).get("id") != app_sha:
        return deny("app_main_changed")
    # Only the scheduler's single generated commit may be auto-merged.
    source = api(repo, "/git/commits/" + head)
    if [item.get("sha") for item in source.get("parents", [])] != [app_sha]:
        return deny("human_commit_present")
    paths, problem = _report(pr, repo, app_sha, head, target_sha)
    if paths is None or problem:
        return False
    if not _receipt(repo, head, app_sha):
        if _retire_protected_conflict(repo, pr, number, head):
            return "retired"
        return False
    # Gitea reports a scheduler draft as not mergeable before it looks for
    # conflicts. Mark that draft ready, then read the flag again. A PR that is
    # already ready and still not mergeable is a real conflict: leave it open.
    title = pr.get("title") if isinstance(pr.get("title"), str) else ""
    wip = re.match(r"(?i)^wip\s*[:：]", title) is not None
    if pr.get("draft") is True or wip:
        payload = {}
        if wip:
            stripped = re.sub(r"(?i)^wip\s*[:：]\s*", "", title).strip()
            if not stripped:
                return deny("ready_title_invalid")
            payload["title"] = stripped
        if pr.get("draft") is True:
            payload["draft"] = False
        updated = api(repo, "/pulls/" + str(number), method="PATCH", payload=payload)
        if not isinstance(updated, dict):
            return deny("ready_not_confirmed")
        pr = api(repo, "/pulls/" + str(number))
        if (not isinstance(pr, dict)
                or ("title" in payload and pr.get("title") != payload["title"])
                or (payload.get("draft") is False and pr.get("draft") is not False)):
            return deny("ready_not_confirmed")
    if pr.get("mergeable") is not True:
        return deny("merge_not_ready")
    if pr.get("head", {}).get("sha") != head or pr.get("base", {}).get("sha") != app_sha:
        return deny("ready_ref_changed")
    # Re-read immediately before queueing; the receipt and head must still bind.
    fresh = api(repo, "/pulls/" + str(number))
    if (not isinstance(fresh, dict) or fresh.get("state") != "open" or fresh.get("merged") is True
            or fresh.get("head", {}).get("sha") != head or fresh.get("base", {}).get("sha") != app_sha
            or fresh.get("mergeable") is not True):
        return deny("preflight_changed")
    # Validated upgrades enter the application delivery queue. The queue
    # fast-forwards Preview, then Main. This function must not merge Main.
    deny("queued")
    return "queued"
