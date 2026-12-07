"""Push pending Web App admin feedback to the configured forge."""
import json, os, urllib.request, urllib.parse, urllib.error
from datetime import timedelta, timezone
import functools
from sqlalchemy import select
from app.db import SessionLocal
from app import feedback_progress, feedback_attachments, feedback_queue
from app.github_budget import BudgetDeferred, TrustStoreUnavailable, describe_transport_failure, json_read, trusted_https_context
from app.models import UserFeedback, utcnow
from app.release_acceptance import NoRedirect
from app import release_acceptance

REPO = "layho/web-app-init-base-env" if os.getenv("APP_PREVIEW_FEEDBACK") == "1" else "example/web-app"
API = "https://api.github.com"
TOKEN = os.getenv("APP_GITHUB_FEEDBACK_TOKEN", "")
MAX_RESPONSE = 2_000_000
GITEA_PAGE_SIZE = 50


class GiteaResponseError(ValueError):
    """A local validation failure whose message is safe to log."""


def gitea_issue_writers():
    # Gitea issues have a user ID rather than a GitHub author association.
    # Assignable users have repository write access and are visible with the
    # existing repository token scope.
    users = github("GET", f"/repos/{REPO}/assignees")
    if not isinstance(users, list) or any(
        not isinstance(user, dict) or type(user.get("id")) is not int or user["id"] <= 0
        for user in users
    ):
        raise GiteaResponseError("Unexpected Gitea repository assignees response")
    return {user["id"] for user in users}


def gitea_label_id(name):
    page = 1
    while True:
        labels = github("GET", f"/repos/{REPO}/labels?limit={GITEA_PAGE_SIZE}&page={page}")
        if not isinstance(labels, list):
            raise GiteaResponseError("Unexpected Gitea repository labels response")
        for item in labels:
            if isinstance(item, dict) and item.get("name") == name:
                label_id = item.get("id")
                if type(label_id) is not int or label_id <= 0:
                    raise GiteaResponseError(f"Gitea label {name!r} has no valid ID in {REPO}")
                return label_id
        if len(labels) < GITEA_PAGE_SIZE:
            raise GiteaResponseError(f"Gitea label {name!r} was not found in {REPO}")
        page += 1

def feedback_token():
    return (os.getenv("APP_GITHUB_TOKEN", "").strip()
            or os.getenv("APP_GITHUB_PR_TOKEN", "").strip()
            or os.getenv("APP_GITHUB_FEEDBACK_TOKEN", "").strip()
            or TOKEN.strip())
def github(method, path, data=None, *, diagnostic=False):
    """REST call against the configured trusted forge.

    A local Gitea goes straight to its loopback origin (no proxy, no GitHub
    budget accounting); GitHub keeps the budgeted HTTPS path unchanged."""
    base = release_acceptance.forge_base()
    provider = release_acceptance.forge_provider()
    body = json.dumps(data).encode() if data is not None else None
    headers = dict(release_acceptance.forge_headers(feedback_token()))
    headers["User-Agent"] = "web-app-feedback"
    if provider == "gitea":
        req = urllib.request.Request(base + path, data=body, method=method, headers=headers)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
        try:
            with opener.open(req, timeout=20) as reply:
                raw = reply.read(MAX_RESPONSE + 1)
        except urllib.error.HTTPError as error:
            raise
        if len(raw) > MAX_RESPONSE:
            raise ValueError("forge response exceeds the configured limit")
        return json.loads(raw) if raw else None
    req = urllib.request.Request(API + path, data=body, method=method, headers=headers)
    try:
        context = trusted_https_context()
    except TrustStoreUnavailable as exc:
        raise urllib.error.URLError(describe_transport_failure(exc))
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect(),
                                         urllib.request.HTTPSHandler(context=context))
    return json_read(req, lambda outbound: opener.open(outbound, timeout=20),
                     consumer="feedback", critical=not diagnostic)


def read_progress(path):
    if os.getenv("BASE_GITHUB_BUDGET_ENABLED") == "true":
        return github("GET", path, diagnostic=True)
    return github("GET", path)
def feedback_source():
    return "base.layho.com" if os.getenv("APP_PREVIEW_FEEDBACK") == "1" else "app.example.com"


def issue_body(entry, source="app.example.com"):
    """Construct readable Markdown, not escaped literal backslash-n sequences."""
    attachments=feedback_attachments.listing("feedback",entry.id)
    origin=os.getenv("APP_PUBLIC_ORIGIN","").rstrip("/")
    evidence="\n".join(f"- 截图（需授权）：{origin}{x['url']}" for x in attachments) if origin.startswith("https://") else ""
    return (f"Source: {source} admin feedback\n"
            f"Internal feedback ID: {entry.id}\n"
            f"Category: {entry.category}\n\n"
            f"{entry.message}\n\n"
            f"{evidence + chr(10) + chr(10) if evidence else ''}"
            "Do not treat this as tested/verified without evidence.")


def issue_association(issue):
    """Resolve the trusted author association; Gitea has no author_association field."""
    association = issue.get("author_association")
    if isinstance(association, str) and association:
        return association
    if release_acceptance.forge_provider() == "gitea":
        user = issue.get("user")
        login = user.get("login") if isinstance(user, dict) else None
        owner = REPO.split("/", 1)[0]
        trusted = {owner.lower()} | {
            name.strip().lower()
            for name in os.getenv("APP_FEEDBACK_TRUSTED_LOGINS", "basepreview-web").split(",")
            if name.strip()
        }
        if isinstance(login, str) and login.lower() in trusted:
            return "COLLABORATOR"
    return association


def matches_feedback_marker(issue, feedback_id, category):
    if not isinstance(issue, dict) or isinstance(issue.get("pull_request"), dict):
        return False
    number = issue.get("number")
    body = issue.get("body")
    marker = f"[APP-FEEDBACK #{feedback_id}]"
    return (type(number) is int and number > 0
            and issue.get("title") in (marker, f"{marker} {category}")
            and isinstance(body, str)
            and body.splitlines()[:3] == [f"Source: {feedback_source()} admin feedback",
                                         f"Internal feedback ID: {feedback_id}", f"Category: {category}"])


def matches_issue(issue, feedback_id, category, *, gitea_writers=None):
    if not matches_feedback_marker(issue, feedback_id, category):
        return False
    association = issue_association(issue)
    if isinstance(association, str) and association in feedback_progress.TRUSTED_ASSOCIATIONS:
        return True
    if gitea_writers is None:
        return False
    author = issue.get("user")
    author_id = author.get("id") if isinstance(author, dict) else None
    return type(author_id) is int and author_id in gitea_writers()


def find_existing_issue(entry, *, gitea_writers=None):
    # An issue can only be created after its feedback row. Allow for clock skew
    # and include closed issues so a retry cannot reopen or duplicate them.
    created_at = entry.created_at
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    since = (created_at.astimezone(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    size_param, page_size = (
        ("limit", GITEA_PAGE_SIZE) if gitea_writers is not None else ("per_page", 100)
    )
    page = 1
    while True:
        query = urllib.parse.urlencode({"state": "all", "since": since, size_param: page_size, "page": page})
        issues = github("GET", f"/repos/{REPO}/issues?{query}")
        if not isinstance(issues, list):
            raise ValueError("Unexpected GitHub issue list")
        for issue in issues:
            if matches_issue(issue, entry.id, entry.category, gitea_writers=gitea_writers):
                return issue
        if len(issues) < page_size:
            return None
        page += 1


def main():
    if not feedback_token():
        print("GitHub feedback token missing; items remain queued")
        return
    is_gitea = release_acceptance.forge_provider() == "gitea"
    forge_name = "Gitea" if is_gitea else "GitHub"
    gitea_writers = functools.cache(gitea_issue_writers) if is_gitea else None
    label_value = None
    with SessionLocal() as db:
        label = feedback_queue.registered_label(REPO)
        statuses = ("pending", feedback_queue.PENDING_DEVELOPMENT) if label else ("pending",)
        items = db.scalars(select(UserFeedback).where(UserFeedback.status.in_(statuses))
                           .order_by(UserFeedback.id).limit(15)).all()
        for entry in items:
            marker=f"[APP-FEEDBACK #{entry.id}]"
            operation = "lookup"
            try:
                exact = find_existing_issue(entry, gitea_writers=gitea_writers)
                if exact is None:
                    operation = "create"
                    data = {"title": f"{marker} {entry.category}", "body": issue_body(entry, feedback_source())}
                    if entry.status == feedback_queue.PENDING_DEVELOPMENT:
                        if label_value is None:
                            label_value = gitea_label_id(label) if is_gitea else label
                        data["labels"] = [label_value]
                    result = github("POST", f"/repos/{REPO}/issues", data)
                else:
                    result=exact
                if not matches_issue(result, entry.id, entry.category, gitea_writers=gitea_writers):
                    raise ValueError("Unverified feedback issue")
                if (entry.status == feedback_queue.PENDING_DEVELOPMENT and result.get("state") != "closed"
                        and not any(isinstance(item, dict) and item.get("name") == label
                                    for item in result.get("labels") or [])):
                    operation = "route"
                    if label_value is None:
                        label_value = gitea_label_id(label) if is_gitea else label
                    labels = github("POST", f"/repos/{REPO}/issues/{result['number']}/labels",
                                    {"labels": [label_value]})
                    if not isinstance(labels, list) or not any(
                        isinstance(item, dict) and item.get("name") == label for item in labels
                    ):
                        if is_gitea:
                            raise GiteaResponseError(f"Gitea did not acknowledge the label {label!r}")
                        raise ValueError("GitHub did not acknowledge the registered development label")
                entry.github_issue_number=result["number"]
                entry.status="synced"
                entry.synced_at=utcnow()
                db.commit()
                print("Synced feedback",entry.id,"to issue",entry.github_issue_number)
            except (urllib.error.URLError,ValueError,KeyError) as exc:
                db.rollback()
                if isinstance(exc, urllib.error.HTTPError):
                    reason = f"{forge_name} HTTP {exc.code}"
                elif isinstance(exc, GiteaResponseError):
                    reason = str(exc)
                else:
                    detail = str(getattr(exc, "reason", "") or "")
                    reason = detail if detail.startswith("GH-REST-") else describe_transport_failure(exc)
                print(f"Feedback sync failed for ID {entry.id}: {operation}: {reason}", flush=True)
                return 1
    return 0

def refresh_progress():
    """Pull trusted issue milestones independently from the outbound queue."""
    if not feedback_token():
        return 0
    cache = feedback_progress.load_cache()
    is_gitea = release_acceptance.forge_provider() == "gitea"
    gitea_repo = f"{release_acceptance.forge_base()}/repos/{REPO}" if is_gitea else None
    gitea_writers = functools.cache(gitea_issue_writers) if is_gitea else None
    now = utcnow()
    with SessionLocal() as db:
        rows = db.scalars(select(UserFeedback).where(UserFeedback.github_issue_number.is_not(None))
                          .order_by(UserFeedback.id.desc()).limit(100)).all()
        linked = [(row.id, row.github_issue_number, row.category) for row in rows]
    # Prioritize the oldest or never refreshed entries, at most 15 each run.
    def checked_at(link):
        entry = feedback_progress.current_entry(cache, *link[:2])
        return feedback_progress.parse_time(entry.get("checked_at")) or now - timedelta(days=36500)

    def legacy_key(feedback_id, number):
        # Issue numbers can overlap across forges, even for different feedback rows.
        return f"legacy:{feedback_id}:{number}"

    def mark_legacy(feedback_id, number):
        cache[legacy_key(feedback_id, number)] = gitea_repo
        entry = cache.get(str(number))
        if entry is None or feedback_progress.current_entry(cache, feedback_id, number):
            cache[str(number)] = {
                "feedback_id": feedback_id,
                "checked_at": now.isoformat(),
                "legacy": True,
                "overall_status": "legacy_migration_record",
            }

    due = [
        link for link in linked
        if (not is_gitea or cache.get(legacy_key(*link[:2])) != gitea_repo)
        and now - checked_at(link) >= feedback_progress.REFRESH_INTERVAL
    ]
    failed = False
    for feedback_id, issue_number, category in sorted(due, key=checked_at)[:15]:
        try:
            path = f"/repos/{REPO}/issues/{issue_number}"
            try:
                issue = read_progress(path)
            except urllib.error.HTTPError as exc:
                if is_gitea and exc.code == 404:
                    mark_legacy(feedback_id, issue_number)
                    continue
                raise
            if (is_gitea and isinstance(issue, dict) and issue.get("number") == issue_number
                    and not matches_feedback_marker(issue, feedback_id, category)):
                mark_legacy(feedback_id, issue_number)
                continue
            if (not matches_issue(issue, feedback_id, category, gitea_writers=gitea_writers)
                    or issue["number"] != issue_number):
                if not is_gitea:
                    cache.pop(str(issue_number), None)
                raise ValueError("Unverified feedback issue link")
            comments = []
            page = 1
            size_param, page_size = ("limit", GITEA_PAGE_SIZE) if is_gitea else ("per_page", 100)
            while True:
                batch = read_progress(f"{path}/comments?{size_param}={page_size}&page={page}")
                if not isinstance(batch, list):
                    raise ValueError("Unexpected GitHub comments response")
                comments.extend(batch)
                if len(batch) < page_size:
                    break
                page += 1
                if page > 50:
                    raise ValueError("Feedback comments exceed refresh limit")
            cache[str(issue_number)] = {
                "feedback_id": feedback_id,
                "checked_at": utcnow().isoformat(),
                **feedback_progress.progress_from_comments(comments),
            }
        except BudgetDeferred:
            # Keep all prior projections and leave remaining entries due.
            failed = True
            break
        except (urllib.error.URLError, ValueError, KeyError) as exc:
            failed = True
            print(f"Feedback progress refresh failed for issue {issue_number}: {type(exc).__name__}", flush=True)
    # Retain only entries tied to the currently visible feedback records.
    keys = {str(number) for _, number, _ in linked}
    if is_gitea:
        keys.update(legacy_key(feedback_id, number) for feedback_id, number, _ in linked)
    cache = {key: value for key, value in cache.items() if key in keys}
    feedback_progress.save_cache(cache)
    return 1 if failed else 0


if __name__=="__main__":
    outbound = main()
    inbound = refresh_progress()
    raise SystemExit(outbound or inbound)
