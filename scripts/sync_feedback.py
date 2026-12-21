"""Push pending Web App admin feedback to GitHub Issues; no GitHub token in browser."""
import json, os, urllib.request, urllib.parse, urllib.error
from types import SimpleNamespace
from datetime import timedelta, timezone
from sqlalchemy import select
from app.db import SessionLocal
from app import feedback_progress, feedback_attachments, feedback_queue, feedback_tasks
from app.github_budget import BudgetDeferred, TrustStoreUnavailable, describe_transport_failure, json_read, trusted_https_context
from app.models import UserFeedback, utcnow
from app.release_acceptance import NoRedirect
from app import release_acceptance

from app import pr_tracking


def feedback_repository():
    """Repository for this process. Unverified Preview never guesses an app.

    Import time, with no public origin, still returns the template repository
    so generated apps can replace that literal. A verified Main target is the
    installed application, including a single-runtime formal site.
    """
    if os.getenv("APP_BASE_PREVIEW") == "1":
        return "layho/web-app-init-base-env"
    track = os.getenv("TRACK_BRANCH", "main")
    if track == "preview":
        target = pr_tracking.target()
        if not (isinstance(target, tuple) and len(target) == 2 and target[1] == "preview"):
            raise ValueError("Unverified application Preview feedback repository")
        return target[0]
    if track == "main":
        try:
            target = pr_tracking.target()
        except (OSError, ValueError, TypeError):
            target = None
        if isinstance(target, tuple) and len(target) == 2 and target[1] == "main" and target[0]:
            return target[0]
    return "example/web-app"


REPO = feedback_repository()
API = "https://api.github.com"
TOKEN = os.getenv("APP_GITHUB_FEEDBACK_TOKEN", "")
MAX_RESPONSE = 2_000_000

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


def forge_label_ids(names):
    """Translate label names to IDs for the local Gitea dialect."""
    from app import release_acceptance
    if release_acceptance.forge_provider() != "gitea":
        return names
    rows = github("GET", f"/repos/{REPO}/labels?per_page=100")
    if not isinstance(rows, list):
        raise ValueError("Unexpected forge label list")
    mapping = {row.get("name"): row.get("id") for row in rows
               if isinstance(row, dict) and isinstance(row.get("name"), str)
               and type(row.get("id")) is int}
    missing = [name for name in names if name not in mapping]
    if missing:
        raise ValueError("Gitea label missing or unreadable: " + ", ".join(missing))
    return [mapping[name] for name in names]


def read_progress(path):
    if os.getenv("BASE_GITHUB_BUDGET_ENABLED") == "true":
        return github("GET", path, diagnostic=True)
    return github("GET", path)
def feedback_source():
    if os.getenv("APP_BASE_PREVIEW") == "1":
        return "base.layho.com"
    track = os.getenv("TRACK_BRANCH", "main")
    origin = os.getenv("APP_PUBLIC_ORIGIN", "")
    if track == "preview":
        feedback_repository()
        return origin.removeprefix("https://")
    if track == "main" and origin.startswith("https://"):
        try:
            target = pr_tracking.target()
        except (OSError, ValueError, TypeError):
            target = None
        if isinstance(target, tuple) and len(target) == 2 and target[1] == "main":
            return origin.removeprefix("https://")
    return "app.example.com"


def issue_body(entry, source="app.example.com"):
    """Construct readable Markdown, not escaped literal backslash-n sequences."""
    attachments=feedback_attachments.listing("feedback",entry.id)
    origin=os.getenv("APP_PUBLIC_ORIGIN","").rstrip("/")
    evidence="\n".join(f"- 截图（需授权）：{origin}{x['url']}" for x in attachments) if origin.startswith("https://") else ""
    lead, documents = feedback_attachments.development_document_parts("feedback", entry.id)
    task_name = getattr(entry, "task_name", None)
    version = getattr(entry, "version", None)
    identity = ""
    if isinstance(task_name, str) and task_name.strip():
        identity = (f"Task name: {task_name.strip()}\n"
                    f"Version: {'V' + version if isinstance(version, str) and version else '临时任务'}\n")
    return (f"Source: {source} admin feedback\n"
            f"Internal feedback ID: {entry.id}\n"
            f"Category: {entry.category}\n"
            f"{identity}\n"
            f"{lead + chr(10) + chr(10) if lead else ''}"
            f"{entry.message}\n\n"
            f"{evidence + chr(10) + chr(10) if evidence else ''}"
            f"{documents}"
            "Do not treat this as tested/verified without evidence.")


def issue_association(issue):
    """Resolve the trusted author association; Gitea has no author_association field."""
    from app import release_acceptance
    association = issue.get("author_association")
    if isinstance(association, str) and association:
        return association
    if release_acceptance.forge_provider() == "gitea":
        login = (issue.get("user") or {}).get("login")
        owner = REPO.split("/", 1)[0]
        trusted = {owner.lower()} | {
            name.strip().lower()
            for name in os.getenv("APP_FEEDBACK_TRUSTED_LOGINS", "basepreview-web").split(",")
            if name.strip()
        }
        if isinstance(login, str) and login.lower() in trusted:
            return "COLLABORATOR"
    return association


def matches_issue(issue, entry):
    marker = issue.get("pull_request") if isinstance(issue, dict) else None
    if not isinstance(issue, dict) or (isinstance(marker, dict)):
        return False
    number = issue.get("number")
    body = issue.get("body")
    association = issue_association(issue)
    expected_title = feedback_tasks.issue_title(entry)
    return (type(number) is int and number > 0
            and isinstance(association, str) and association in feedback_progress.TRUSTED_ASSOCIATIONS
            and issue.get("title") == expected_title
            and isinstance(body, str)
            and body.splitlines()[:3] == [f"Source: {feedback_source()} admin feedback",
                                         f"Internal feedback ID: {entry.id}", f"Category: {entry.category}"])


def find_existing_issue(entry):
    # An issue can only be created after its feedback row. Allow for clock skew
    # and include closed issues so a retry cannot reopen or duplicate them.
    created_at = entry.created_at
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    since = (created_at.astimezone(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    page_size = 100
    page = 1
    while True:
        query = urllib.parse.urlencode({"state": "all", "since": since, "per_page": page_size, "page": page})
        issues = github("GET", f"/repos/{REPO}/issues?{query}")
        if not isinstance(issues, list):
            raise ValueError("Unexpected GitHub issue list")
        for issue in issues:
            if matches_issue(issue, entry):
                return issue
        if len(issues) < page_size:
            return None
        page += 1


def _unclaimed_development_issue(issue, entry, label):
    """Open, uncommented, unassigned development issue that still needs the label."""
    if not isinstance(issue, dict) or issue.get("state") != "open" or issue.get("pull_request"):
        return False
    comments = issue.get("comments")
    if type(comments) is int and comments > 0:
        return False
    assignees = issue.get("assignees")
    if assignees not in (None, []):
        return False
    body = issue.get("body")
    if not isinstance(body, str) or f"Category: {entry.category}" not in body.splitlines():
        return False
    labels = issue.get("labels") or []
    if any(isinstance(item, dict) and item.get("name") == label for item in labels):
        return False
    return True


def label_unclaimed_development(db, label):
    """Add the existing development label to synced issues that nobody has claimed.

    Single mode only. This never creates an issue. Claim state that cannot be
    read skips the whole pass. Closed, commented, assigned, and already linked
    issues stay as they are.
    """
    if pr_tracking.runtime_mode() != "single" or not label:
        return
    try:
        payload = feedback_queue.agent_pool.call("application", "execution/feedback")
    except Exception:
        print("development label skipped: claim state unavailable", flush=True)
        return
    rows = payload.get("feedback") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        print("development label skipped: claim state unavailable", flush=True)
        return
    linked = set()
    for row in rows:
        if not isinstance(row, dict) or row.get("external_id") is None:
            continue
        external = row["external_id"]
        linked.add(external)
        if isinstance(external, str) and external.isdigit():
            linked.add(int(external))
    items = db.scalars(select(UserFeedback).where(
        UserFeedback.status == "synced",
        UserFeedback.category.in_(("bug", "suggestion")),
    ).order_by(UserFeedback.id)).all()
    for entry in items:
        number = entry.github_issue_number
        if type(number) is not int or number <= 0 or number in linked:
            continue
        try:
            issue = github("GET", f"/repos/{REPO}/issues/{number}")
        except (urllib.error.URLError, ValueError, KeyError):
            print("development label skipped: issue unreadable", flush=True)
            return
        if not _unclaimed_development_issue(issue, entry, label):
            continue
        try:
            posted = github("POST", f"/repos/{REPO}/issues/{number}/labels",
                            {"labels": forge_label_ids([label])})
        except (urllib.error.URLError, ValueError, KeyError):
            print("development label skipped: label was not acknowledged", flush=True)
            return
        if not isinstance(posted, list) or not any(
            isinstance(item, dict) and item.get("name") == label for item in posted
        ):
            print("development label skipped: label was not acknowledged", flush=True)
            return
        print("labeled development issue", number, flush=True)


def main():
    if not feedback_token():
        print("GitHub feedback token missing; items remain queued")
        return
    with SessionLocal() as db:
        label = feedback_queue.registered_label(REPO)
        statuses = ("pending", feedback_queue.PENDING_DEVELOPMENT) if label else ("pending",)
        items = db.scalars(select(UserFeedback).where(UserFeedback.status.in_(statuses))
                           .order_by(UserFeedback.id).limit(15)).all()
        for entry in items:
            operation = "lookup"
            try:
                exact = find_existing_issue(entry)
                if exact is None:
                    operation = "create"
                    data = {"title": feedback_tasks.issue_title(entry), "body": issue_body(entry, feedback_source())}
                    if entry.status == feedback_queue.PENDING_DEVELOPMENT:
                        data["labels"] = forge_label_ids([label])
                    result = github("POST", f"/repos/{REPO}/issues", data)
                else:
                    result=exact
                if not matches_issue(result, entry):
                    raise ValueError("Unverified feedback issue")
                if (entry.status == feedback_queue.PENDING_DEVELOPMENT and result.get("state") != "closed"
                        and not any(isinstance(item, dict) and item.get("name") == label
                                    for item in result.get("labels") or [])):
                    operation = "route"
                    labels = github("POST", f"/repos/{REPO}/issues/{result['number']}/labels",
                                     {"labels": forge_label_ids([label])})
                    if not isinstance(labels, list) or not any(
                        isinstance(item, dict) and item.get("name") == label for item in labels
                    ):
                        raise ValueError("GitHub did not acknowledge the registered development label")
                entry.github_issue_number=result["number"]
                entry.status="synced"
                entry.synced_at=utcnow()
                db.commit()
                print("Synced feedback",entry.id,"to issue",entry.github_issue_number)
            except (urllib.error.URLError,ValueError,KeyError) as exc:
                db.rollback()
                if isinstance(exc, urllib.error.HTTPError):
                    reason = f"GitHub HTTP {exc.code}"
                else:
                    detail = str(getattr(exc, "reason", "") or "")
                    reason = detail if detail.startswith("GH-REST-") else describe_transport_failure(exc)
                print(f"Feedback sync failed for ID {entry.id}: {operation}: {reason}", flush=True)
                return 1
        if label:
            label_unclaimed_development(db, label)
    return 0

def refresh_progress():
    """Pull trusted issue milestones independently from the outbound queue."""
    if not feedback_token():
        return 0
    cache = feedback_progress.load_cache()
    now = utcnow()
    with SessionLocal() as db:
        rows = db.scalars(select(UserFeedback).where(UserFeedback.github_issue_number.is_not(None))
                          .order_by(UserFeedback.id.desc()).limit(100)).all()
        linked = [(row.id, row.github_issue_number, row.category, row.task_name, row.version)
                  for row in rows]
    # Prioritize the oldest or never refreshed entries, at most 15 each run.
    def checked_at(link):
        entry = feedback_progress.current_entry(cache, *link[:2])
        return feedback_progress.parse_time(entry.get("checked_at")) or now - timedelta(days=36500)
    due = [link for link in linked if now - checked_at(link) >= feedback_progress.REFRESH_INTERVAL]
    failed = False
    processed_issue_numbers = set()
    for feedback_id, issue_number, category, task_name, version in sorted(due, key=checked_at):
        issue_key = str(issue_number)
        if issue_key in processed_issue_numbers:
            continue
        if len(processed_issue_numbers) >= 15:
            break
        processed_issue_numbers.add(issue_key)
        try:
            issue = read_progress(f"/repos/{REPO}/issues/{issue_number}")
            entry = SimpleNamespace(id=feedback_id, category=category, task_name=task_name, version=version)
            if not matches_issue(issue, entry) or issue["number"] != issue_number:
                cache.pop(str(issue_number), None)
                raise ValueError("Unverified feedback issue link")
            comments = []
            page = 1
            while True:
                batch = read_progress(f"/repos/{REPO}/issues/{issue_number}/comments?per_page=100&page={page}")
                if not isinstance(batch, list):
                    raise ValueError("Unexpected GitHub comments response")
                comments.extend(batch)
                if len(batch) < 100:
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
            from app import release_acceptance
            legacy = (release_acceptance.forge_provider() == "gitea"
                      and (isinstance(exc, ValueError) or isinstance(exc, urllib.error.HTTPError)))
            if legacy:
                # Pre-migration rows point at GitHub issue numbers that the
                # Gitea forge never had. Keep them visible as legacy records
                # and never retry them against the new forge.
                print(f"Feedback progress marked legacy: issue={issue_number}", flush=True)
                cache[str(issue_number)] = {
                    "feedback_id": feedback_id,
                    "checked_at": utcnow().isoformat(),
                    "legacy": True,
                    "overall_status": "legacy_migration_record",
                }
                continue
            failed = True
            print(f"Feedback progress refresh failed for issue {issue_number}: {type(exc).__name__}", flush=True)
    # Retain only entries tied to the currently visible feedback records.
    cache = {str(link[1]): cache[str(link[1])] for link in linked if str(link[1]) in cache}
    feedback_progress.save_cache(cache)
    return 1 if failed else 0


if __name__=="__main__":
    outbound = main()
    inbound = refresh_progress()
    raise SystemExit(outbound or inbound)
