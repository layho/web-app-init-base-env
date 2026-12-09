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
MAX_BODY = 400_000
last_reason = "not_checked"


def deny(reason):
    global last_reason
    last_reason = reason
    return False


def api(repo, path, *, method="GET", payload=None):
    if not re.fullmatch(r"/pulls/[1-9][0-9]*(?:/files|/merge)?|/commits/[0-9a-f]{40}/statuses|/git/commits/[0-9a-f]{40}|/branches/main", path):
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
    body = pr.get("body")
    if not isinstance(body, str) or len(body) > MAX_BODY or "\n\n" not in body:
        return None, deny("upgrade_report_missing")
    try:
        report = json.loads(body.split("\n\n", 1)[1])
        changes = report["changes"]
        target = report["target"]
        if (report.get("schema") != 1 or report.get("blocked") is not False
                or report.get("app_sha") != app_sha or target.get("sha") != target_sha
                or target.get("repository") != upgrade.FOUNDATION
                or not isinstance(changes, list) or len(changes) > 100):
            return None, deny("upgrade_report_mismatch")
        expected = {".app-init.json"}
        for change in changes:
            if (not isinstance(change, dict) or change.get("action") not in {"add", "replace", "merge"}
                    or not isinstance(change.get("path"), str)):
                return None, deny("upgrade_change_invalid")
            expected.add(change["path"])
    except (TypeError, ValueError, KeyError):
        return None, deny("upgrade_report_invalid")
    files = api(repo, "/pulls/" + str(pr["number"]) + "/files")
    if (not isinstance(files, list) or len(files) > 100
            or not expected.issubset({item.get("filename") for item in files if isinstance(item, dict)})
            or not {item.get("filename") for item in files if isinstance(item, dict)}.issubset(expected | {"app/project_info.json"})
            or any(item.get("status") not in {"added", "modified"} for item in files if isinstance(item, dict))):
        return None, deny("file_scope_mismatch")
    return expected, None


def _receipt(repo, head, app_sha):
    statuses = api(repo, "/commits/" + head + "/statuses")
    if not isinstance(statuses, list):
        return deny("status_response_invalid")
    row = next((item for item in statuses if isinstance(item, dict) and item.get("context") == CONTEXT), None)
    if not row or row.get("status") != "success":
        return deny("exact_candidate_not_success")
    match = re.search(r"\bhead=([0-9a-f]{40}) base=([0-9a-f]{40}) merge=([0-9a-f]{40}) tree=([0-9a-f]{40})",
                      row.get("description") or "")
    if not match or match.group(1) != head or match.group(2) != app_sha:
        return deny("exact_candidate_binding_mismatch")
    merge = match.group(3)
    commit = api(repo, "/git/commits/" + merge)
    parents = [item.get("sha") for item in commit.get("parents", [])] if isinstance(commit, dict) else []
    tree = ((commit.get("tree") or {}).get("sha") if isinstance(commit, dict) else None)
    if parents != [app_sha, head] or tree != match.group(4):
        return deny("tested_merge_binding_mismatch")
    return True


def promote(repo, row, app_sha, target_sha):
    deny("not_checked")
    if repo not in APPROVED_REPOS or not upgrade.is_gitea():
        return deny("repo_not_approved")
    number = row.get("number")
    if type(number) is not int or number <= 0:
        return deny("invalid_pr_number")
    pr = api(repo, "/pulls/" + str(number))
    head_obj, base_obj = pr.get("head") or {}, pr.get("base") or {}
    head = head_obj.get("sha")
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
    _, problem = _report(pr, repo, app_sha, head, target_sha)
    if problem:
        return False
    if not _receipt(repo, head, app_sha):
        return False
    # Re-read immediately before the write; the receipt and head must still bind.
    fresh = api(repo, "/pulls/" + str(number))
    if fresh.get("head", {}).get("sha") != head or fresh.get("base", {}).get("sha") != app_sha:
        return deny("preflight_changed")
    title = fresh.get("title") or ""
    if re.match(r"(?i)^wip\s*[:：]", title):
        stripped = re.sub(r"(?i)^wip\s*[:：]\s*", "", title).strip()
        if not stripped:
            return deny("ready_title_invalid")
        updated = api(repo, "/pulls/" + str(number), method="PATCH", payload={"title": stripped})
        if updated.get("title") != stripped:
            return deny("ready_not_confirmed")
        fresh = api(repo, "/pulls/" + str(number))
    if fresh.get("head", {}).get("sha") != head or fresh.get("base", {}).get("sha") != app_sha:
        return deny("ready_ref_changed")
    merged = api(repo, "/pulls/" + str(number) + "/merge", method="POST",
                 payload={"Do": "merge", "head_commit_id": head})
    if merged.get("merged") is True:
        deny("merged")
        return True
    return deny("merge_not_completed")
