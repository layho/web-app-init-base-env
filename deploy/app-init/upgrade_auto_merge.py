"""Fail-closed auto-merge for explicitly approved Panel foundation upgrade PRs.

No production calls, secrets or deploy actions. Only trusted MacCI exact-candidate
success and clean three-way planner actions can authorize a downstream merge.
"""
import json
import re
from urllib.request import Request, build_opener, ProxyHandler
from urllib.error import HTTPError, URLError
import delivery_lane
import upgrade_pr as upgrade

APPROVED_REPOS = {"layho/macmini-office-app-panel"}
CONTEXT = "macmini/isolated-tests-v1"


def approved_repos():
    """Historical Panel seed plus app-init grants. The seed cannot be revoked."""
    return set(APPROVED_REPOS) | set(upgrade.persisted_auto_merge_repos("github"))
OWNER = "layho"
MAX_BODY = 180_000
# Process-local, allowlisted diagnostics; scheduler is single-threaded under its tick lock.
last_reason = 'not_checked'

def deny(reason):
    global last_reason
    last_reason = reason
    return None



MAX_RESPONSE = 1024 * 1024
FILES_RESPONSE = 8 * 1024 * 1024


def api(path, *, method="GET", payload=None):
    if not re.fullmatch(r"/repos/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/(?:pulls/[1-9][0-9]*(?:/files|/merge)?|issues/[1-9][0-9]*/comments|commits/[0-9a-f]{40}/statuses|git/commits/[0-9a-f]{40}|branches/main|compare/[0-9a-f]{40}\.\.\.[0-9a-f]{40}(?:\?per_page=[1-9][0-9]?)?)", path):
        raise ValueError("Unsupported auto-merge endpoint")
    data = None if payload is None else json.dumps(payload).encode()
    token = upgrade.read_token()
    req = Request("https://api.github.com" + path, data=data, method=method,
                  headers={"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json",
                           "Content-Type": "application/json", "User-Agent": "foundation-upgrade-auto-merge"})
    try:
        opener = build_opener(ProxyHandler({}), upgrade.NoRedirect())
        with upgrade.github_open(req, lambda outbound: opener.open(outbound, timeout=12), critical=True) as response:
            # PR file lists carry the patches and legitimately approach
            # several megabytes for a foundation upgrade; every other endpoint
            # keeps the strict 1MB bound.
            limit = FILES_RESPONSE if re.search(r"/pulls/[1-9][0-9]*/files$", path) else MAX_RESPONSE
            result = response.read(limit + 1)
            if len(result) > limit:
                raise ValueError("Oversized API response")
            return json.loads(result)
    except HTTPError as exc:
        deny("rest_http_" + str(exc.code))
        raise ValueError("GitHub auto-merge API unavailable") from None
    except (URLError, OSError, UnicodeError, json.JSONDecodeError):
        deny("rest_transport_or_response")
        raise ValueError("GitHub auto-merge API unavailable") from None



def official_foundation_target(target_sha):
    """A pending upgrade may safely complete after foundation main advances.

    Only trusted immutable ancestors of current official main are eligible.
    This prevents an older in-flight PR from blocking all later releases.
    """
    if not isinstance(target_sha, str) or not upgrade.SHA.fullmatch(target_sha):
        return False
    latest = upgrade.remote_ref(upgrade.SOURCE_URL, "refs/heads/main")
    if latest == target_sha:
        return True
    if not isinstance(latest, str) or not upgrade.SHA.fullmatch(latest):
        return False
    # The compare response includes every commit/file between the two refs and
    # can exceed the bounded API response limit for an old pending target; the
    # ancestry facts we need (status and merge base) do not, so keep the commit
    # list truncated.
    comparison = api("/repos/" + upgrade.FOUNDATION + "/compare/" + target_sha
                     + "..." + latest + "?per_page=1")
    return (isinstance(comparison, dict)
            and comparison.get("status") == "ahead"
            and (comparison.get("merge_base_commit") or {}).get("sha") == target_sha)



def validated_upgrade(repo, number, app_sha, foundation_sha, *, require_macci):
    """Shared fail-closed validation for upgrade PR admission and promotion.

    With require_macci=True this is the promotion gate: only trusted MacCI
    exact-candidate success authorizes a merge. With require_macci=False it is
    the controlled test-admission gate (W05): a fully validated auto-upgrade
    Draft may be marked Ready so the normal test lane can run it. Ordinary
    development Drafts never pass either gate.
    """
    if repo not in approved_repos() or not upgrade.SHA.fullmatch(app_sha) or not upgrade.SHA.fullmatch(foundation_sha):
        return deny("scope_or_sha_invalid")
    prefix = "/repos/" + repo
    pr = api(prefix + "/pulls/" + str(number))
    if (not isinstance(pr, dict) or pr.get("state") != "open" or pr.get("merged")
            or pr.get("draft") not in {True, False}):
        return deny("pr_not_open")
    head, base = pr.get("head") or {}, pr.get("base") or {}
    if (pr.get("user", {}).get("login") != OWNER or pr.get("author_association") != "OWNER"
            or head.get("repo", {}).get("full_name") != repo or base.get("repo", {}).get("full_name") != repo
            or base.get("ref") != "main" or base.get("sha") != app_sha
            or not isinstance(head.get("sha"), str) or not upgrade.SHA.fullmatch(head["sha"])
            or pr.get("mergeable") is not True or pr.get("mergeable_state") != "clean"):
        return deny("pr_identity_or_mergeability")
    if head.get("ref") != "base-upgrade/" + foundation_sha:
        return deny("branch_target_mismatch")
    # The scheduler creates exactly one commit on the observed app main.
    # Any manual follow-up commit (even if tests pass) requires human review.
    source = api(prefix + "/git/commits/" + head["sha"])
    if [parent.get("sha") for parent in source.get("parents", [])] != [app_sha]:
        return deny("source_parent_mismatch")
    body = pr.get("body")
    if not isinstance(body, str) or len(body) > MAX_BODY or "\n\n" not in body:
        return deny("upgrade_report_missing")
    try:
        report = json.loads(body.split("\n\n", 1)[1])
        changes = report["changes"]
        target = report["target"]
        if (report.get("schema") != 1 or report.get("blocked") is not False
                or report.get("app_sha") != app_sha or target["sha"] != foundation_sha
                or target.get("repository") != upgrade.FOUNDATION or not isinstance(changes, list)
                or len(changes) > 100):
            return deny("upgrade_report_mismatch")
        expected = {".app-init.json"}
        for change in changes:
            if (not isinstance(change, dict) or change.get("action") not in {"add", "replace", "merge"}
                    or not isinstance(change.get("path"), str)):
                return deny("upgrade_change_invalid")
            expected.add(change["path"])
        files = api(prefix + "/pulls/" + str(number) + "/files")
        if (not isinstance(files, list) or len(files) > 100 or not len(expected) <= len(files) <= len(expected) + 1
                or any(item.get("status") not in {"added", "modified"} for item in files)
                or not expected.issubset({item["filename"] for item in files})
                or not {item["filename"] for item in files}.issubset(expected | {"app/project_info.json"})):
            return deny("file_scope_mismatch")
    except (TypeError, ValueError, KeyError, IndexError):
        return deny("upgrade_report_invalid")
    if not require_macci:
        return head["sha"]
    statuses = api(prefix + "/commits/" + head["sha"] + "/statuses")
    if not isinstance(statuses, list):
        return deny("status_response_invalid")
    current = next((s for s in statuses if s.get("context") == CONTEXT), None)
    if (not current or current.get("creator", {}).get("login") != OWNER
            or current.get("state") != "success"):
        return deny("macci_not_success_or_untrusted")
    match = re.fullmatch(r"base=([0-9a-f]{40}) merge=([0-9a-f]{40}) passed", current.get("description", ""))
    if not match or match[1] != app_sha:
        return deny("macci_base_mismatch")
    tested = api(prefix + "/git/commits/" + match[2])
    if [p.get("sha") for p in tested.get("parents", [])] != [app_sha, head["sha"]]:
        return deny("macci_merge_parents_mismatch")
    return head["sha"]


def admission_gate(repo, number, app_sha, foundation_sha):
    """Pre-test admission for auto-upgrade Drafts (W05).

    Same identity/report/file-scope checks as promotion, without requiring a
    trusted MacCI receipt. Returns the exact head for a controlled Ready
    transition; every failed check records a deny() reason.
    """
    return validated_upgrade(repo, number, app_sha, foundation_sha, require_macci=False)


def admit(repo, row, app_sha, target_sha):
    """Controlled Ready transition for a validated auto-upgrade Draft (W05).

    The Draft hold is removed only after every identity/report/file-scope gate
    passes and only for the exact scheduler-generated head. MacCI then runs the
    normal test lane; merge still requires the trusted exact receipt.
    """
    deny("not_checked")
    number = row.get("number")
    if type(number) is not int or number <= 0:
        return bool(deny("invalid_pr_number"))
    head = admission_gate(repo, number, app_sha, target_sha)
    if head is None:
        return False
    preflight = api("/repos/" + repo + "/pulls/" + str(number))
    if preflight.get("draft") is False:
        deny("already_ready")
        return True  # already admitted; the normal lane is responsible
    if preflight.get("draft") is not True:
        return bool(deny("invalid_draft_state"))
    # Re-validate under the exact same gate before the write, like promote().
    if (api("/repos/" + repo + "/branches/main")["commit"]["sha"] != app_sha
            or admission_gate(repo, number, app_sha, target_sha) != head):
        if last_reason == "not_checked":
            deny("preflight_changed")
        return False
    if not graphql_ready(preflight.get("node_id")):
        if last_reason == "not_checked":
            deny("graphql_ready_failed")
        return False
    deny("admitted")
    return True


def upgrade_statuses(repo, head):
    """Bounded read of the isolated-tests context for one exact head."""
    if not upgrade.SHA.fullmatch(head):
        return None
    rows = api("/repos/" + repo + "/commits/" + head + "/statuses")
    if not isinstance(rows, list):
        return None
    return [row for row in rows if isinstance(row, dict) and row.get("context") == CONTEXT]


def safe_replace(repo, row, app_sha, target_sha, reason):
    """Close a stale auto-upgrade Draft that was never tested or edited (W05).

    Only the scheduler-generated single commit with no MacCI statuses and an
    older target may be closed; any in-flight test, human commit or Ready
    transition keeps the PR for review. The PR body records the replacement.
    """
    deny("not_checked")
    number = row.get("number")
    if type(number) is not int or number <= 0:
        return bool(deny("invalid_pr_number"))
    prefix = "/repos/" + repo
    pr = api(prefix + "/pulls/" + str(number))
    if (not isinstance(pr, dict) or pr.get("state") != "open" or pr.get("merged")
            or pr.get("draft") is not True):
        return bool(deny("not_replacable_draft"))
    head = (pr.get("head") or {}).get("sha", "")
    if not isinstance(head, str) or not upgrade.SHA.fullmatch(head):
        return bool(deny("invalid_head"))
    ref = (pr.get("head") or {}).get("ref", "")
    match = re.fullmatch(r"base-upgrade/([0-9a-f]{40})", ref or "")
    if (not match or match.group(1) == target_sha
            or (pr.get("base") or {}).get("sha") != app_sha):
        return bool(deny("not_a_stale_target"))
    source = api(prefix + "/git/commits/" + head)
    if [parent.get("sha") for parent in source.get("parents", [])] != [app_sha]:
        return bool(deny("human_commit_present"))
    statuses = upgrade_statuses(repo, head)
    if statuses is None:
        return bool(deny("status_response_invalid"))
    # In-flight or successful attempts are never replaced: pending/unknown
    # means a test may be running, success belongs to the promote path. Only
    # terminal failures of an older target are safe to re-plan. A head that
    # was never tested has no statuses and remains replaceable.
    if statuses:
        if any(row.get("state") in {"pending", "success", "unknown"} for row in statuses):
            return bool(deny("tested_or_in_flight"))
        if not any(row.get("state") in {"failure", "error"} for row in statuses):
            return bool(deny("tested_or_in_flight"))
    comment = ("自动升级对账：该 Draft 目标已过期且从未进入测试、无人工修改，"
               "由升级调度器安全关闭并重新规划最新目标。关闭原因：" + reason[:120])
    api(prefix + "/issues/" + str(number) + "/comments", method="POST", payload={"body": comment})
    closed = api(prefix + "/pulls/" + str(number), method="PATCH", payload={"state": "closed"})
    if not isinstance(closed, dict) or closed.get("state") != "closed":
        return bool(deny("close_not_confirmed"))
    deny("replaced")
    return True


def promotion_gate(repo, number, app_sha, foundation_sha):
    """No writes. Return exact PR head only when all test/scope gates pass."""
    return validated_upgrade(repo, number, app_sha, foundation_sha, require_macci=True)


def _main_only_action(repo, head, app_sha):
    """Queue decision for a repository whose only published branch is Main.

    Preview in the shared facts is the current Main baseline. The tested merge
    is the candidate. publish_preview here means fast-forward that only branch.
    """
    statuses = api("/repos/" + repo + "/commits/" + head + "/statuses")
    if not isinstance(statuses, list):
        return ""
    current = next((item for item in statuses if isinstance(item, dict) and item.get("context") == CONTEXT), None)
    description = current.get("description") if isinstance(current, dict) else ""
    match = re.fullmatch(r"base=([0-9a-f]{40}) merge=([0-9a-f]{40}) passed", description or "")
    if match is None or match[1] != app_sha:
        return ""
    return delivery_lane.queue_action({
        "policy": "auto_main",
        "preview": app_sha, "main": app_sha, "head": head,
        "base_ref": "preview", "upgrade": True, "ever_tested": True,
        "contains_main": True, "contains_preview": True,
        "receipt_head": head, "receipt_base": app_sha, "receipt_merge": match[2],
        "computed_merge": match[2], "preview_conflict": False, "recovery_conflict": False,
        "main_can_fast_forward": True, "acceptance_ready": False,
    })


def promote(repo, row, app_sha, target_sha):
    """Only a fully validated Panel PR may be merged; never force a change."""
    deny("not_checked")
    number = row.get("number")
    if type(number) is not int or number <= 0:
        return bool(deny("invalid_pr_number"))
    if not official_foundation_target(target_sha):
        return bool(deny("foundation_target_unverified"))
    head = promotion_gate(repo, number, app_sha, target_sha)
    if head is None:
        return False
    prefix = "/repos/" + repo
    # A new main commit or source release invalidates this authorization.
    if (api(prefix + "/branches/main")["commit"]["sha"] != app_sha
            or not official_foundation_target(target_sha)
            or promotion_gate(repo, number, app_sha, target_sha) != head):
        if last_reason == "not_checked":
            deny("preflight_changed")
        return False
    # Recover if a previous attempt already removed Draft but was interrupted
    # before the expected-head merge. All exact provenance and MacCI checks
    # above still apply to the ready PR on every tick.
    preflight = api(prefix + "/pulls/" + str(number))
    if preflight.get("draft") is True:
        if not graphql_ready(preflight.get("node_id")):
            if last_reason == "not_checked":
                deny("graphql_ready_failed")
            return False
    elif preflight.get("draft") is not False:
        return bool(deny("invalid_draft_state"))
    pr = api(prefix + "/pulls/" + str(number))
    if pr.get("head", {}).get("sha") != head or pr.get("base", {}).get("sha") != app_sha or pr.get("draft"):
        return bool(deny("ready_ref_changed"))
    # Main-only repositories have no Preview coordinator. The shared decision
    # still chooses the action. A fast-forward merge of the tested candidate
    # is that action; this is not a second delivery policy.
    action = _main_only_action(repo, head, app_sha)
    if action not in {"publish_preview", "publish_main"}:
        return bool(deny("delivery_not_ready"))
    result = api(prefix + "/pulls/" + str(number) + "/merge", method="PUT",
                 payload={"merge_method": "merge", "sha": head})
    if result.get("merged") is True:
        deny("merged")
        return "published"
    return bool(deny("merge_not_completed"))


def graphql_ready(node_id):
    if not isinstance(node_id, str) or not node_id.startswith("PR_"):
        return bool(deny("graphql_invalid_node"))
    data = json.dumps({"query": "mutation($id: ID!) { markPullRequestReadyForReview(input:{pullRequestId:$id}) { pullRequest { isDraft } } }",
                       "variables": {"id": node_id}}).encode()
    req = Request("https://api.github.com/graphql", data=data, method="POST",
                  headers={"Authorization": "Bearer " + upgrade.read_token(),
                           "Content-Type": "application/json", "User-Agent": "foundation-upgrade-auto-merge"})
    try:
        opener = build_opener(ProxyHandler({}), upgrade.NoRedirect())
        with upgrade.github_open(req, lambda outbound: opener.open(outbound, timeout=12), critical=True) as resp:
            outcome = json.load(resp)
        if outcome.get("errors"):
            # Only recognized error categories, never raw GraphQL messages.
            categories = {str(e.get("type","")) for e in outcome["errors"] if isinstance(e,dict)}
            return bool(deny("graphql_forbidden" if categories & {"FORBIDDEN","UNAUTHORIZED"} else "graphql_errors"))
        if outcome["data"]["markPullRequestReadyForReview"]["pullRequest"]["isDraft"] is False:
            return True
        return bool(deny("graphql_still_draft"))
    except HTTPError as exc:
        return bool(deny("graphql_http_" + str(exc.code)))
    except (URLError, OSError, KeyError, TypeError, ValueError):
        return bool(deny("graphql_transport_or_response"))
