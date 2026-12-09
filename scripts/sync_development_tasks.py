"""Refresh the development task snapshot independently of feedback writes."""
from datetime import datetime, timezone, timedelta
import fcntl
import time
import subprocess
import sys
import re
import json
import os
import uuid
from tempfile import NamedTemporaryFile
from urllib.error import URLError
from urllib.parse import urlencode

from app import development_tasks, pr_tracking, release_acceptance
from app import api_performance
from scripts.sync_feedback import REPO, github


def annotate_receipt_heads(prs, executions):
    """Bind an older submission receipt to a rebuilt head only by ancestry.

    The check runs while the snapshot is written. A request must not discover
    containment by guessing a title or by trusting a deployed SHA.
    """
    if not isinstance(prs, list) or not isinstance(executions, dict):
        return
    by_pr = {}
    for row in executions.values():
        if not isinstance(row, dict) or type(row.get("pr")) is not int:
            continue
        head = row.get("head")
        if release_acceptance.valid_sha(head):
            by_pr.setdefault(row["pr"], []).append(head)
    for pr in prs:
        if not isinstance(pr, dict) or type(pr.get("number")) is not int:
            continue
        current = pr.get("head")
        contained = []
        for receipt_head in by_pr.get(pr["number"], []):
            if receipt_head == current:
                continue
            try:
                if release_acceptance.contains(receipt_head, current):
                    contained.append(receipt_head)
            except (OSError, ValueError, KeyError, TypeError, release_acceptance.AcceptanceError):
                continue
        if contained:
            pr["contains_receipt_heads"] = contained


# A delta listing stops at the previous watermark. A closed pull that an older
# base filter dropped is never updated again, so it stays out of later scans.
# Recover only numbers an issue link or an execution receipt already names.
NAMED_PULL_LIMIT = 30
NAMED_PULL_MISS_TTL = timedelta(minutes=15)


def _pull_number(value):
    """A forge PR number. Booleans are ints and are not pull numbers."""
    return type(value) is int and not isinstance(value, bool) and 0 < value <= 1_000_000


def _scan_level_read(exc):
    """Authentication and rate limits belong to the whole scan, not one pull."""
    if isinstance(exc, LocalCooldown):
        return True
    text = str(exc)
    return text.startswith(("GH-REST-401", "GH-REST-403", "GH-REST-429"))


def missing_named_pulls(tasks, executions, present, *, limit=NAMED_PULL_LIMIT, skipped=None):
    """Explicit PR numbers absent from this scan, oldest first, capped.

    ``skipped`` is removed before the cap, so a miss does not keep the next
    explicit number out of this window.
    """
    have = set()
    for row in present or []:
        if isinstance(row, dict) and _pull_number(row.get("number")):
            have.add(row["number"])
    named = set()
    for task in tasks or []:
        if not isinstance(task, dict):
            continue
        for number in task.get("linked_prs") or []:
            if _pull_number(number):
                named.add(number)
    if isinstance(executions, dict):
        for row in executions.values():
            if isinstance(row, dict) and _pull_number(row.get("pr")):
                named.add(row["pr"])
    blocked = {number for number in (skipped or ()) if _pull_number(number)}
    if type(limit) is not int or limit <= 0:
        return []
    return sorted(named - have - blocked)[:limit]


def recent_missing_named_pulls(snapshot, now):
    """Misses still inside the retry interval. They must not fill the next window."""
    rows = snapshot.get("missing_named_pulls") if isinstance(snapshot, dict) else None
    if not isinstance(rows, list):
        return {}
    kept = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        number = row.get("pull_number")
        reason = row.get("reason")
        checked = pr_tracking.instant(row.get("checked_at"))
        if (not _pull_number(number) or reason not in {"missing", "rejected"}
                or checked is None or checked > now
                or now - checked >= NAMED_PULL_MISS_TTL):
            continue
        kept[number] = {"pull_number": number, "reason": reason,
                        "checked_at": checked.isoformat()}
    return kept


def stored_named_pull_misses(kept, new_misses, present):
    """Keep fresh misses plus misses from this scan, except pulls now collected."""
    rows = dict(kept) if isinstance(kept, dict) else {}
    for row in new_misses or []:
        if not isinstance(row, dict) or not _pull_number(row.get("pull_number")):
            continue
        reason = row.get("reason")
        checked = row.get("checked_at")
        if reason not in {"missing", "rejected"} or not isinstance(checked, str):
            continue
        rows[row["pull_number"]] = {"pull_number": row["pull_number"], "reason": reason,
                                    "checked_at": checked}
    have = {row.get("number") for row in present or []
            if isinstance(row, dict) and _pull_number(row.get("number"))}
    return [rows[number] for number in sorted(rows) if number not in have]


def _record_pull_miss(misses, number, reason):
    if not isinstance(misses, list) or not _pull_number(number):
        return
    misses.append({"pull_number": number, "reason": reason,
                   "checked_at": datetime.now(timezone.utc).isoformat()})


def _collect_named(request, repo, branch, fetched, *, cached, ref_shas, misses):
    """Collect named pulls. One bad pull is recorded and does not drop the others."""
    try:
        extra = pr_tracking.collect(
            request, repo, branch, cached=cached, listings=fetched, ref_shas=ref_shas)
    except release_acceptance.AcceptanceError as exc:
        if _scan_level_read(exc):
            raise
        if len(fetched) > 1:
            kept = []
            for row in fetched:
                kept.extend(_collect_named(
                    request, repo, branch, [row], cached=cached, ref_shas=ref_shas, misses=misses))
            return kept
        _record_pull_miss(misses, fetched[0].get("number"),
                          "missing" if str(exc).startswith("GH-REST-404") else "rejected")
        return []
    except (OSError, ValueError, KeyError, TypeError):
        if len(fetched) > 1:
            kept = []
            for row in fetched:
                kept.extend(_collect_named(
                    request, repo, branch, [row], cached=cached, ref_shas=ref_shas, misses=misses))
            return kept
        _record_pull_miss(misses, fetched[0].get("number"), "rejected")
        return []
    if not isinstance(extra, list):
        for row in fetched:
            _record_pull_miss(misses, row.get("number"), "rejected")
        return []
    got = {row.get("number") for row in extra if isinstance(row, dict)}
    for row in fetched:
        if row.get("number") not in got:
            _record_pull_miss(misses, row.get("number"), "rejected")
    return [row for row in extra if isinstance(row, dict)]


def recover_named_pulls(request, repo, branch, prs, tasks, executions, *, cached=None, ref_shas=None, attempted=None, misses=None):
    """Read named pulls missing from a scan and keep only those collect() accepts.

    ``collect`` still requires a main or preview base in this repository.
    A missing or rejected pull is recorded and left out of this window.
    Authentication and rate-limit failures still stop the scan.
    """
    blocked = set(attempted) if isinstance(attempted, set) else None
    missing = missing_named_pulls(tasks, executions, prs, skipped=blocked)
    if not missing or not isinstance(prs, list):
        return prs
    prefix = "/repos/" + repo
    fetched = []
    for number in missing:
        if isinstance(attempted, set):
            attempted.add(number)
        try:
            row = request("GET", prefix + "/pulls/" + str(number))
        except release_acceptance.AcceptanceError as exc:
            if str(exc).startswith("GH-REST-404"):
                _record_pull_miss(misses, number, "missing")
                continue
            raise
        if isinstance(row, dict) and row.get("number") == number:
            fetched.append(row)
        else:
            _record_pull_miss(misses, number, "missing")
    if not fetched:
        return prs
    extra = _collect_named(
        request, repo, branch, fetched, cached=cached, ref_shas=ref_shas, misses=misses)
    if not extra:
        return prs
    return pr_tracking.merge_observations(
        {"prs": prs},
        {"prs": extra, "scan_started_at": datetime.now(timezone.utc).isoformat()})


def feedback_issue_state_projection(main, prior):
    """Refresh non-legacy feedback Issue states in the existing sync worker."""
    from app import feedback_progress
    from app.db import SessionLocal
    from app.models import UserFeedback
    from sqlalchemy import select
    from sqlalchemy.exc import SQLAlchemyError

    previous = prior.get("feedback_issue_states") if isinstance(prior, dict) else None
    previous = previous if isinstance(previous, dict) else {}
    old_states = previous.get("states") if isinstance(previous.get("states"), dict) else {}
    old_stamp = pr_tracking.instant(previous.get("synced_at"))
    progress = feedback_progress.load_cache()

    def failed_projection(error, *, states=None):
        attempt = datetime.now(timezone.utc)
        try:
            previous_failures = int(previous.get("consecutive_failures", 0) or 0)
        except (TypeError, ValueError, OverflowError):
            previous_failures = 0
        failures = min(10, max(0, previous_failures) + 1)
        retry_seconds = min(300 * (2 ** (failures - 1)), 1800)
        return {**previous, "states": states if isinstance(states, dict) else old_states,
                "stale": True, "sanitized_error": error,
                "last_attempt_at": attempt.isoformat(),
                "last_failure_at": attempt.isoformat(),
                "consecutive_failures": failures,
                "next_retry_at": (attempt + timedelta(seconds=retry_seconds)).isoformat(),
                "synced_at": previous.get("synced_at")}

    try:
        with SessionLocal() as db:
            rows = db.scalars(select(UserFeedback).order_by(UserFeedback.id.desc()).limit(100)).all()
    except SQLAlchemyError:
        return failed_projection("FeedbackDatabaseUnavailable")
    numbers = list(dict.fromkeys(
        row.github_issue_number for row in rows
        if isinstance(row.github_issue_number, int)
        and not (
            (detail := feedback_progress.feedback_details(progress, row.id, row.github_issue_number)).get("legacy")
            or detail.get("overall_status") == "legacy_migration_record"
        )))
    required = {str(number) for number in numbers}
    now = datetime.now(timezone.utc)
    retry_at = pr_tracking.instant(previous.get("next_retry_at"))
    if previous.get("stale") is True and retry_at and now < retry_at:
        return previous
    if (not previous.get("stale") and old_stamp and now - old_stamp < timedelta(minutes=5)
            and required.issubset(old_states)):
        return previous
    fresh = main.gitea_issue_states(numbers, include_status=True)
    states = {**old_states, **fresh.get("states", {})}
    attempted_at = now.isoformat()
    missing_numbers = ({value for value in fresh.get("missing_numbers", [])
                        if type(value) is int and value > 0}
                       if release_acceptance.forge_provider() == "gitea" else set())
    if missing_numbers:
        for row in rows:
            issue_number = row.github_issue_number
            if issue_number not in missing_numbers:
                continue
            progress[str(issue_number)] = {
                "feedback_id": row.id,
                "checked_at": attempted_at,
                "legacy": True,
                "overall_status": "legacy_migration_record",
            }
        feedback_progress.save_cache(progress)
    failed_numbers = fresh.get("failed_numbers")
    only_missing = (isinstance(failed_numbers, dict)
                   and bool(failed_numbers)
                   and set(failed_numbers) == {str(value) for value in missing_numbers})
    if fresh.get("stale") is True and only_missing:
        # A confirmed 404 in current Gitea is the established migration signal
        # for an old GitHub Issue number. Keep its previous projected status,
        # but stop treating it as a live Gitea Issue on subsequent refreshes.
        fresh = {**fresh, "stale": False, "sanitized_error": None}
    if missing_numbers or fresh.get("stale") is True:
        print("Feedback Issue projection: checked=" + str(len(numbers))
              + " missing_gitea_404=" + ",".join(map(str, sorted(missing_numbers)))
              + " stale=" + str(fresh.get("stale") is True)
              + " error=" + str(fresh.get("sanitized_error") or "none"), flush=True)
    fresh = {key: value for key, value in fresh.items()
             if key not in {"failed_numbers", "missing_numbers"}}
    if fresh.get("stale") is True:
        return failed_projection(fresh.get("sanitized_error") or "ForgeIssueStatusUnavailable",
                                 states=states)
    return {**fresh, "states": states, "synced_at": attempted_at,
            "last_attempt_at": attempted_at, "last_success_at": attempted_at,
            "last_failure_at": previous.get("last_failure_at"),
            "consecutive_failures": 0, "next_retry_at": None}


def recent_missing_linked_issues(snapshot, linked_numbers, now):
    """Reuse short-lived 404s for unchanged linked Issue numbers in this snapshot."""
    rows = snapshot.get("missing_linked_issue_refs") if isinstance(snapshot, dict) else None
    if not isinstance(rows, list):
        return {}
    linked = set(linked_numbers)
    result = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        number = row.get("issue_number")
        checked = pr_tracking.instant(row.get("checked_at"))
        if (type(number) is int and number in linked and checked is not None
                and checked <= now and now - checked < timedelta(minutes=5)):
            result[number] = {"issue_number": number, "checked_at": checked.isoformat()}
    return result


def agent_service_projection(prior):
    """Refresh the existing Agent service's small page-summary projections."""
    from app import agent_pool
    from fastapi import HTTPException
    from app.agent_service_client import RequestError, ServiceUnavailable

    now = datetime.now(timezone.utc).isoformat()
    old = prior if isinstance(prior, dict) else {}
    try:
        capabilities = {
            "host_management": agent_pool.scope_available("controller"),
            "application_agent": agent_pool.scope_available("application"),
            "host_diagnostics": agent_pool.host_diagnostics_available(),
            "available": True, "stale": False, "synced_at": now,
        }
    except (HTTPException, RequestError, ServiceUnavailable, OSError, ValueError, TypeError):
        previous = old.get("capabilities") if isinstance(old.get("capabilities"), dict) else {}
        capabilities = {**previous, "available": False, "stale": True,
                        "sanitized_error": "AgentCapabilitiesUnavailable"}
    try:
        values = agent_pool.call("application", "notifications/stats")
        if not isinstance(values, dict) or any(type(values.get(key)) is not int or values[key] < 0
                                               for key in ("today", "delivered", "abnormal", "unread")):
            raise ValueError("Invalid notification statistics")
        stats = {key: values[key] for key in ("today", "delivered", "abnormal", "unread")}
        stats.update(available=True, stale=False, synced_at=now)
    except (HTTPException, RequestError, ServiceUnavailable, OSError, ValueError, TypeError):
        previous = old.get("notification_stats") if isinstance(old.get("notification_stats"), dict) else {}
        stats = {**{key: previous.get(key, 0) for key in ("today", "delivered", "abnormal", "unread")},
                 "available": False, "stale": True,
                 "sanitized_error": "NotificationStatsUnavailable"}
    return capabilities, stats


def _is_pull_request(issue):
    from app.forge_provider import ForgeError, is_pull_request_row
    try:
        return is_pull_request_row(issue)
    except ForgeError:
        raise ValueError("Unexpected Issue row marker") from None


def sync(*, force=False, repository=None, request=None, incremental=False, collect_only=False):
    repository = repository or REPO
    request = request or github
    cache = development_tasks.CACHE_PATH
    now = datetime.now(timezone.utc)
    previous = development_tasks.snapshot()
    if not force and previous["synced_at"] and now - datetime.fromisoformat(previous["synced_at"]) < development_tasks.REFRESH_INTERVAL:
        return

    cached = {t["number"]: t for t in previous["tasks"]} if incremental and previous.get("repository") == repository else {}
    last_full = pr_tracking.instant(previous.get("last_full_at")) if previous.get("repository") == repository else None
    cursor = pr_tracking.instant(previous.get("scan_started_at")) if cached else None
    delta = bool(incremental and cursor and last_full and now-last_full < timedelta(hours=24))
    tasks = dict(cached) if delta else {}
    seen = set()
    page = 1
    page_size = 100
    while True:
        params = {"state": "all", "per_page": page_size, "page": page, "sort": "created", "direction": "asc"}
        if delta:
            params["since"] = (cursor-timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        query = urlencode(params)
        issues = request("GET", f"/repos/{repository}/issues?{query}")
        if not isinstance(issues, list):
            raise ValueError("Unexpected issue page")
        before = len(seen)
        for issue in issues:
            if issue["number"] in seen:
                continue
            seen.add(issue["number"])
            if _is_pull_request(issue):
                continue
            # GitHub user/login is shared by multiple AI workers. Structured
            # APP_PROGRESS comments provide an attributable agent claim.
            # Do not fabricate ownership from the GitHub account alone.
            old = cached.get(issue["number"])
            if (old and issue.get("updated_at") and old.get("updated_at") == issue["updated_at"]
                    and old.get("comment_count") == issue.get("comments")
                    and (not issue.get("title","").startswith("[BASE-") or "release_evidence" in old)):
                tasks[issue["number"]] = old
                continue
            task = fetch_task(issue, repository, request)
            if task:
                tasks[issue["number"]] = task
        if len(issues) < page_size:
            break
        if len(seen) == before:
            raise ValueError("Issue pagination did not advance")
        page += 1

    data = {"synced_at": datetime.now(timezone.utc).isoformat(), "repository": repository,
            "scan_started_at": now.isoformat(), "last_full_at": last_full.isoformat() if delta else now.isoformat(),
            "tasks": list(tasks.values())}
    if collect_only:
        return data
    write_json(cache, data)


def fetch_task(issue, repository, request):
    comments = []
    if type(issue.get("comments")) is int and issue["comments"] > 0:
        page = 1
        seen = set()
        while True:
            batch = request("GET", f"/repos/{repository}/issues/{issue['number']}/comments?per_page=100&page={page}")
            if not isinstance(batch, list):
                raise ValueError("Unexpected Issue comments")
            ids = {x["id"] for x in batch}
            if len(batch) == 100 and not (ids - seen):
                raise ValueError("Issue comment pagination did not advance")
            seen.update(ids)
            comments.extend(batch)
            if len(batch) < 100:
                break
            page += 1
    task = development_tasks.parse_issue(issue, repository, comments)
    if task and repository == release_acceptance.bound_repository():
        task["release_evidence"] = release_acceptance.collect_release_evidence(issue, comments)
    if task:
        task["comment_count"] = issue.get("comments")
    return task


def write_json(cache, data):
    cache.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=cache.parent, delete=False) as temp:
        try:
            json.dump(data, temp, ensure_ascii=False)
            temp.close()
            os.replace(temp.name, cache)
        finally:
            if os.path.exists(temp.name):
                os.unlink(temp.name)



# Both the scheduled worker and the manually spawned worker use this lock.
# Only local status is exposed to the browser; no credential or raw API body.
def refresh_status():
    try:
        data = json.loads((development_tasks.CACHE_PATH.parent / "task-sync-status.json").read_text())
        if not isinstance(data, dict):
            return {"state": "unknown"}
        if data.get("state") in {"queued", "running"}:
            stamp = datetime.fromisoformat(data["updated_at"])
            if datetime.now(timezone.utc) - stamp > timedelta(minutes=15):
                return {**data, "state": "interrupted",
                        "force_requested": data.get("force_requested") is True or (data.get("state") == "queued" and "force_requested" not in data)}
        return data
    except (OSError, ValueError, KeyError, TypeError):
        return {"state": "unknown"}


def write_status(data):
    folder = development_tasks.CACHE_PATH.parent
    folder.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=folder, delete=False) as out:
        try:
            json.dump({**data, "updated_at": datetime.now(timezone.utc).isoformat()}, out)
            out.close()
            os.replace(out.name, folder / "task-sync-status.json")
        finally:
            if os.path.exists(out.name):
                os.unlink(out.name)


def retry_deadline(reason, now):
    """Only classified rate limits trigger a shared cooldown; no raw API body."""
    if not isinstance(reason, str):
        return None
    if "GitHub API 主额度耗尽" in reason:
        match = re.search(r"恢复时间 ([^；]+)$", reason)
        if match:
            try:
                stamp = datetime.fromisoformat(match[1])
                if stamp.tzinfo is not None:
                    return max(now + timedelta(seconds=60), stamp + timedelta(seconds=5))
            except ValueError:
                pass
        return now + timedelta(minutes=5)
    if "GitHub 请求限流" in reason:
        match = re.search(r"建议等待 ([0-9]{1,6}) 秒", reason)
        return now + timedelta(seconds=max(60, int(match[1]) if match else 60))
    return None


def cooldown(reason=None):
    """Share a durable retry deadline across manual, history and active workers."""
    folder = development_tasks.CACHE_PATH.parent
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "task-sync-cooldown.json"
    now = datetime.now(timezone.utc)
    with (folder / "task-sync-cooldown.lock").open("a") as gate:
        fcntl.flock(gate, fcntl.LOCK_EX)
        try:
            saved = json.loads(path.read_text())
            until = pr_tracking.instant(saved.get("retry_at"))
            if not isinstance(saved.get("reason"), str) or not retry_deadline(saved["reason"], now):
                saved, until = {}, None
        except (OSError, ValueError, TypeError, AttributeError):
            saved, until = {}, None
        # Re-observing our own local hold is not a new server rate limit.
        # The worker must not extend a relative Retry-After on every retry.
        candidate = retry_deadline(reason, now)
        if candidate and (until is None or candidate > until):
            until = candidate
            saved = {"retry_at": until.isoformat(), "reason": reason}
            write_json(path, saved)
        return saved if until and until > now else None


class LocalCooldown(release_acceptance.AcceptanceError):
    """A local hold, not a new GitHub response."""


def enqueue_refresh(*, full=True):
    folder = development_tasks.CACHE_PATH.parent
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "task-sync-request.lock").open("a") as gate:
        fcntl.flock(gate, fcntl.LOCK_EX)
        with (folder / "task-sync.lock").open("a") as worker:
            try:
                fcntl.flock(worker, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return refresh_status()
            if refresh_status().get("state") == "queued":
                return refresh_status()
            prior = refresh_status()
            full = bool(full or prior.get("force_requested") is True)
            held = cooldown()
            if held:
                write_status({**refresh_status(), "state": "failed", "phase": "rate_limit", "requests": 0,
                              "force_requested": full, "retry_at": held["retry_at"],
                              "reason": held["reason"] + "；下次重试 " + held["retry_at"]})
                return refresh_status()
            write_status({"state": "queued", "requests": 0, "force_requested": full,
                          "task_id": uuid.uuid4().hex,
                          "token_health": prior.get("token_health", {}),
                          "token_health_checked_at": prior.get("token_health_checked_at")})
            try:
                with (folder / "task-sync-worker.log").open("ab") as log:
                    subprocess.Popen([sys.executable, "-m", "scripts.sync_development_tasks", "--force" if full else "--now"],
                                     cwd=str(development_tasks.CACHE_PATH.parent.parent),
                                     stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                     start_new_session=True)
            except OSError:
                write_status({"state": "failed", "reason": "WorkerStartFailed", "force_requested": full})
            return refresh_status()


def token_health(repository, request):
    """Read-only checks using the actual server credential; no secret is returned."""
    from app import release_acceptance
    result = {}
    def check(label, call, extract):
        started = time.monotonic()
        try:
            obj = call()
            result[label] = {"state": "ok", **extract(obj)}
        except (release_acceptance.AcceptanceError, OSError, ValueError, KeyError, TypeError) as exc:
            result[label] = {"state": "failed", "reason": str(exc) if isinstance(exc, release_acceptance.AcceptanceError) else type(exc).__name__}
            if isinstance(exc, release_acceptance.AcceptanceError):
                # Stop remaining diagnostic probes when quota is exhausted.
                if retry_deadline(str(exc), datetime.now(timezone.utc)):
                    raise
        result[label]["elapsed_seconds"] = round(time.monotonic() - started, 2)
        result[label]["checked_at"] = datetime.now(timezone.utc).isoformat()
    provider = release_acceptance.forge_provider()
    if provider != "gitea":
        check("identity", lambda: request("GET", "/user"), lambda o: {"login": o["login"]})
    if os.getenv("BASE_GITHUB_BUDGET_ENABLED") == "true":
        from app.github_budget import local_core_window
        window = local_core_window()
        result["rate_limit"] = ({"state": "ok", "remaining": window["remaining"], "limit": window["limit"]}
                                if window and window["remaining"] is not None else {"state": "unknown"})
    elif provider != "gitea":
        check("rate_limit", lambda: request("GET", "/rate_limit"),
              lambda o: {"remaining": o["resources"]["core"]["remaining"], "limit": o["resources"]["core"]["limit"]})
    check("repository", lambda: request("GET", "/repos/" + repository),
          lambda o: {"permissions": {k: v for k, v in o.get("permissions", {}).items()
                                     if k in {"admin", "maintain", "push", "triage", "pull"} and type(v) is bool}})
    def list_fields(obj):
        if not isinstance(obj, list):
            raise ValueError("Invalid list response")
        return {}
    check("issues", lambda: request("GET", "/repos/" + repository + "/issues?state=all&per_page=1"), list_fields)
    check("pulls", lambda: request("GET", "/repos/" + repository + "/pulls?state=open&per_page=1"), list_fields)
    if provider == "gitea":
        return result
    owner, name = repository.split("/")
    # GraphQL POST carries a fixed read query, never a mutation.
    query = 'query($owner:String!,$name:String!){viewer{login} repository(owner:$owner,name:$name){viewerPermission}}'
    def graphql_fields(o):
        if o.get("errors") or not o.get("data", {}).get("repository"):
            raise ValueError("GraphQL read failed")
        return {"permission": o["data"]["repository"]["viewerPermission"]}
    check("graphql", lambda: release_acceptance.github("/graphql", {"query": query, "variables": {"owner": owner, "name": name}}), graphql_fields)
    return result


def publication_history(request, repository, main_sha, tracking, prs):
    """Reuse positive ancestry evidence only across a verified forward move."""
    from app import release_acceptance
    previous = tracking.get("published_main_sha")
    old = tracking.get("published_commits", {})
    prefix = "/repos/" + repository + "/compare/"
    def contains(ancestor, descendant):
        if ancestor == descendant:
            return True
        if release_acceptance.forge_provider() == "gitea":
            return release_acceptance.contains(ancestor, descendant)
        # The local object database may not contain a remote PR commit. Ask
        # the configured Forge for a positive/negative relation; transport or
        # malformed responses remain unknown and fail sync rather than
        # advancing a false publication result.
        result = request("GET", prefix + ancestor + "..." + descendant)
        status = result.get("status") if isinstance(result, dict) else None
        if status in {"ahead", "identical"}:
            relation = True
        elif status in {"behind", "diverged"}:
            relation = False
        else:
            raise release_acceptance.AcceptanceError("GH-ANCESTRY：无法确认提交祖先关系")
        if release_acceptance.forge_provider() == "gitea":
            release_acceptance._ancestry_cache_write(
                release_acceptance._ancestry_key(ancestor, descendant), relation)
        return relation
    if not isinstance(old, dict) or not release_acceptance.valid_sha(previous) or not contains(previous, main_sha):
        old = {}
    published = {}
    for pr in prs:
        candidate = pr.get("merge_sha")
        if pr.get("merge_state") != "merged" or not release_acceptance.valid_sha(candidate):
            continue
        if candidate not in published:
            published[candidate] = candidate == main_sha or old.get(candidate) is True or contains(candidate, main_sha)
    return published


def _run_refresh(force=False, immediate=False):
    from app import release_acceptance
    folder = development_tasks.CACHE_PATH.parent
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "task-sync.lock").open("a") as lock:
        lock_started = time.perf_counter()
        try:
            fcntl.flock(lock, fcntl.LOCK_EX if force else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            api_performance.record("lock_wait_ms", (time.perf_counter() - lock_started) * 1000)
            return 0
        api_performance.record("lock_wait_ms", (time.perf_counter() - lock_started) * 1000)
        prior_status = refresh_status()
        # Acquiring the exclusive worker lock proves no other worker owns
        # the refresh. A leftover running record is therefore recoverable.
        recovering = prior_status.get("state") in {"failed", "interrupted", "running", "queued"}
        force = force or (prior_status.get("state") == "queued" and prior_status.get("force_requested", True) is True) or prior_status.get("force_requested") is True
        held = cooldown()
        if held:
            write_status({**prior_status, "state": "failed", "phase": "rate_limit", "requests": 0,
                          "force_requested": force, "retry_at": held["retry_at"],
                          "reason": held["reason"] + "；下次重试 " + held["retry_at"]})
            return 1
        target = pr_tracking.target()
        from app import api_query_snapshot
        runtime = api_query_snapshot.active_runtime(folder)
        running_sha = runtime.get("running_sha") if runtime else "unknown"
        if not release_acceptance.valid_sha(running_sha):
            running_sha = "unknown"
        cached_api = None
        if target:
            try:
                cached_api = api_query_snapshot.read(folder, expected=api_query_snapshot.identity(target[0]))
            except (release_acceptance.AcceptanceError, OSError, ValueError, TypeError):
                cached_api = None
        module_statuses = cached_api.get("module_statuses", {}) if isinstance(cached_api, dict) else {}
        projection_fresh = bool(cached_api and cached_api.get("running_sha") == running_sha
                                and not cached_api.get("stale")
                                and all(name in module_statuses and isinstance(module_statuses[name], dict)
                                        and not module_statuses[name].get("stale", True)
                                        for name in api_query_snapshot.MODULE_NAMES))
        if os.getenv("PYTEST_CURRENT_TEST") and cached_api is None:
            projection_fresh = True
        previous = development_tasks.snapshot()
        tracking = pr_tracking.sanitize_snapshot(pr_tracking.read_snapshot()) if target else {}
        if (not force and not immediate and not recovering and projection_fresh
                and not previous.get("stale") and not tracking.get("stale", True)):
            if all(datetime.now(timezone.utc) - datetime.fromisoformat(x["synced_at"]) < development_tasks.REFRESH_INTERVAL for x in (previous, tracking)):
                return 0
        start = time.monotonic()
        state = {"state": "running", "phase": "issues", "requests": 0,
                 "task_id": ((prior_status.get("task_id") if prior_status.get("state") in {"queued", "running"}
                              else None) or uuid.uuid4().hex),
                 "token_health": prior_status.get("token_health", {}),
                 "token_health_checked_at": prior_status.get("token_health_checked_at"),
                 "started_at": datetime.now(timezone.utc).isoformat(),
                 "last_attempt_at": datetime.now(timezone.utc).isoformat(),
                 "force_requested": force}
        if recovering:
            state["recovery_from"] = prior_status.get("state")
            state["previous_failure"] = prior_status.get("reason")
        write_status(state)
        if runtime is None and not os.getenv("PYTEST_CURRENT_TEST"):
            state.update(state="failed", phase="runtime_identity", reason="RuntimeIdentityUnavailable")
            write_status(state)
            return 1
        def request(method, path):
            if method != "GET":
                raise ValueError("Read-only task sync")
            held = cooldown()
            if held:
                raise LocalCooldown(held["reason"])
            state["requests"] += 1
            write_status({**state, "elapsed_seconds": round(time.monotonic() - start, 1)})
            try:
                return release_acceptance.github(path, consumer="core")
            except release_acceptance.AcceptanceError as exc:
                if not isinstance(exc, LocalCooldown):
                    cooldown(str(exc))
                raise
        try:
            if target is None:
                raise ValueError("No verified repository")
            if force:
                state["phase"] = "token_health"
                state["token_health"] = token_health(target[0], request)
                state["token_health_checked_at"] = datetime.now(timezone.utc).isoformat()
                held = cooldown()
                if held:
                    raise LocalCooldown(held["reason"])
                state["phase"] = "issues"
                write_status(state)
            issues = sync(force=True, repository=target[0], request=request,
                          incremental=not force, collect_only=True)
            stamp = datetime.now(timezone.utc).isoformat()
            state["token_health"] = {**state["token_health"], "issues": {"state": "ok", "checked_at": stamp}}
            state["token_health_checked_at"] = stamp
            state["phase"] = "pulls"
            write_status(state)
            cached = {} if force else {p["number"]: p for p in tracking.get("prs", [])}
            ref_shas = {}
            scan_started = datetime.now(timezone.utc).isoformat()
            last_full = pr_tracking.instant(tracking.get("last_full_at"))
            cursor = pr_tracking.instant(tracking.get("scan_started_at"))
            scan_time = pr_tracking.instant(scan_started)
            delta = bool(not force and last_full and cursor and scan_time-last_full < timedelta(hours=24))
            if delta:
                prefix = "/repos/" + target[0]
                listings = pr_tracking.list_updated_prs(request, prefix, cursor-timedelta(minutes=2))
                seen = {p["number"] for p in listings}
                # Commit statuses can change without PR updated_at changing.
                for old in cached.values():
                    if old.get("merge_state") in {"open","draft"} and old["number"] not in seen:
                        listings.append(request("GET", prefix + "/pulls/" + str(old["number"])))
                prs = pr_tracking.collect(request, *target, cached=cached, listings=listings,
                                          ref_shas=ref_shas)
            else:
                prs = pr_tracking.collect(request, *target, cached=cached, ref_shas=ref_shas)
            if "preview" not in ref_shas:
                preview_row = request("GET", "/repos/" + target[0] + "/branches/preview")["commit"]
                preview_sha = preview_row.get("sha") or preview_row.get("id")
                if not release_acceptance.valid_sha(preview_sha):
                    raise ValueError("Invalid Preview SHA")
                ref_shas["preview"] = preview_sha
            # Preserve active observations already fetched while history was scanning.
            # The active file remains independently merged on every read.
            observed = pr_tracking.merge_active_snapshot({**tracking, "repository":target[0], "branch":target[1]})
            prs = pr_tracking.merge_observations({"prs":prs,"scan_started_at":scan_started}, observed)
            from app import api_query_snapshot, feedback_queue
            query_identity = api_query_snapshot.identity(target[0])
            previous_api = api_query_snapshot.read(folder, expected=query_identity)
            execution_rows = feedback_queue.execution_evidence()
            kept_pull_misses = recent_missing_named_pulls(previous_api, datetime.now(timezone.utc))
            attempted_pulls = set(kept_pull_misses)
            new_pull_misses = []
            prs = recover_named_pulls(
                request, target[0], target[1], prs, issues["tasks"], execution_rows,
                cached=cached, ref_shas=ref_shas, attempted=attempted_pulls,
                misses=new_pull_misses)
            stamp = datetime.now(timezone.utc).isoformat()
            state["token_health"] = {**state["token_health"], "pulls": {"state": "ok", "checked_at": stamp}}
            state["token_health_checked_at"] = stamp
            state["phase"] = "reconcile"
            write_status(state)
            known = {t["number"] for t in issues["tasks"]}
            missing = {n for p in prs for n in development_tasks.pr_linked_issues(p)} - known
            missing_linked_refs = recent_missing_linked_issues(
                previous_api, missing, datetime.now(timezone.utc))
            for n in sorted(missing):
                if n in missing_linked_refs:
                    continue
                try:
                    issue = request("GET", f"/repos/{target[0]}/issues/{n}")
                except release_acceptance.AcceptanceError as exc:
                    if str(exc).startswith("GH-REST-404"):
                        missing_linked_refs[n] = {"issue_number": n,
                                                  "checked_at": datetime.now(timezone.utc).isoformat()}
                        print(f"PR linked Issue missing in current Forge: issue={n}", flush=True)
                        continue
                    raise
                missing_linked_refs.pop(n, None)
                if issue.get("number") != n or _is_pull_request(issue):
                    continue
                task = fetch_task(issue, target[0], request)
                if task:
                    issues["tasks"].append(task)
            # A pull recovered above can name an issue, and that issue can name
            # another pull. Re-run only for numbers still absent.
            prs = recover_named_pulls(
                request, target[0], target[1], prs, issues["tasks"], execution_rows,
                cached=cached, ref_shas=ref_shas, attempted=attempted_pulls,
                misses=new_pull_misses)
            named_pull_misses = stored_named_pull_misses(kept_pull_misses, new_pull_misses, prs)
            stamp = datetime.now(timezone.utc).isoformat()
            issues["synced_at"] = stamp
            evidence = {}
            for task in issues["tasks"]:
                event = task.get("release_evidence")
                if event:
                    previous = evidence.get(event["candidate_sha"])
                    if previous is None or event["at"] > previous["at"]:
                        evidence[event["candidate_sha"]] = event
            # Publication is a distinct fact from per-PR user acceptance.
            # Prove historical commits by ancestry of actual official main.
            # Reuse positive results only if previous main is proven an ancestor.
            published = {}
            main_sha = None
            if target == (release_acceptance.REPO, "preview"):
                state["phase"] = "publication_history"
                write_status(state)
                main_commit = request("GET", "/repos/" + target[0] + "/branches/main")["commit"]
                main_sha = main_commit.get("sha") or main_commit.get("id")
                if not release_acceptance.valid_sha(main_sha):
                    raise ValueError("Invalid official main")
                published = publication_history(request, target[0], main_sha, tracking, prs)
            elif target == (release_acceptance.REPO, "main"):
                main_sha = ref_shas.get("main")
            if not release_acceptance.valid_sha(main_sha) and release_acceptance.valid_sha(ref_shas.get("main")):
                main_sha = ref_shas.get("main")
            pr_data = {"synced_at": stamp, "repository": target[0], "branch": target[1], "prs": prs, "release_evidence": evidence,
                       "published_main_sha":main_sha, "published_commits":published, "preview_sha": ref_shas.get("preview"),
                       "scan_started_at":scan_started,
                        "last_full_at":last_full.isoformat() if delta else scan_started}
            if observed.get("active_synced_at"):
                pr_data["active_synced_at"] = observed["active_synced_at"]
                pr_data["history_synced_at"] = observed.get("history_synced_at")
            # Expensive publication/deployment/release evidence is derived only
            # in this worker. The API snapshot is the single generation read by
            # ordinary task and release-note GETs.
            from app import agent_branch_link, foundation_version, main, operations
            with api_performance.measure("aggregation_ms"):
                projected_tracking = pr_tracking.project_snapshot(pr_data, running_sha=running_sha)
                execution_rows = agent_branch_link.annotate_from_activity(
                    execution_rows, projected_tracking.get("prs") or [])
                annotate_receipt_heads(projected_tracking.get("prs") or [], execution_rows)
                tasks = development_tasks.unified_tasks(
                    issues["tasks"], projected_tracking, execution_rows,
                    runtime=pr_tracking.runtime_mode())
            releases = json.loads(main.RELEASE_NOTES.read_text(encoding="utf-8"))
            state["phase"] = "deployment"
            write_status(state)
            deployments = operations.recent_operations(operations.OPERATIONS_LOG, deployments_only=True)
            deploy_status = operations.deploy_status(running_sha)
            deploy_check = operations.check_available_update(running_sha)
            state["phase"] = "release_projection"
            write_status(state)
            with api_performance.measure("aggregation_ms"):
                release_projection = main.build_release_notes_projection(
                    running_sha, releases, deployments, projected_tracking)

                def read_preview_note(sha):
                    try:
                        payload = request(
                            "GET", "/repos/" + target[0] + "/contents/app/release_notes.json?ref=" + sha)
                    except (release_acceptance.AcceptanceError, OSError, ValueError, TypeError):
                        return None
                    return pr_tracking.release_note_from_contents(payload)

                try:
                    pr_tracking.attach_preview_release(
                        release_projection, ref_shas.get("preview"), read_preview_note, main_sha)
                except (OSError, ValueError, TypeError, KeyError, release_acceptance.AcceptanceError):
                    pass
            state["phase"] = "feedback_states"
            write_status(state)
            feedback_states = feedback_issue_state_projection(main, previous_api)
            state["phase"] = "agent_capabilities"
            write_status(state)
            capabilities, notification_stats = agent_service_projection(previous_api)
            release_stale = (release_projection.get("acceptance", {}).get("state") == "unknown"
                             or release_projection.get("acceptance", {}).get("features_unavailable") is True)
            prior_release = previous_api.get("release_notes") if isinstance(previous_api, dict) else None
            if (release_projection.get("acceptance", {}).get("state") == "unknown"
                    and isinstance(prior_release, dict) and prior_release.get("running_sha") == running_sha):
                release_projection = prior_release
            if not release_acceptance.valid_sha(running_sha) and isinstance(previous_api, dict):
                deploy_status = previous_api.get("deploy_status", deploy_status)
                deploy_check = previous_api.get("deploy_check", deploy_check)
            # Unregistered checkouts have no foundation version panel. Probing
            # them would publish source None and can fail the rest of the sync.
            if os.getenv("APP_BASE_PREVIEW") == "1" or foundation_version.registered_version() is not None:
                state["phase"] = "version"
                write_status(state)
                try:
                    probed = foundation_version.refresh_if_due()
                except foundation_version.probe_errors() as exc:
                    state["version_refresh_error"] = type(exc).__name__
                else:
                    # A failed probe is stored and returned. It does not raise.
                    source = probed.get("source") if isinstance(probed, dict) else None
                    if (not isinstance(probed, dict)
                            or source not in foundation_version.LEGAL_SOURCES
                            or probed.get("error")):
                        state["version_refresh_error"] = "VersionProbeFailed"
            version_status = foundation_version.snapshot()
            # The API generation is published only after compatibility files
            # have been committed, so a failed legacy write cannot advertise
            # a generation the worker ultimately reports as failed.
            write_json(development_tasks.CACHE_PATH, issues)
            write_json(pr_tracking.CACHE, projected_tracking)
            write_json(folder / "task-sync-combined.json", {"issues": issues, "tracking": projected_tracking})
            attempt_stamp = state.get("started_at")
            module_statuses = {}
            def module(name, stale=False, error=None, previous_status=None):
                return api_query_snapshot.module_projection_status(
                    stale=stale is True, error=error, attempt_at=attempt_stamp,
                    success_at=stamp, previous=previous_status,
                    retry_at=state.get("retry_at"))
            old_statuses = previous_api.get("module_statuses", {}) if isinstance(previous_api, dict) else {}
            module_statuses["tasks"] = module("tasks", False, previous_status=old_statuses.get("tasks"))
            module_statuses["pr_tracking"] = module("pr_tracking", projected_tracking.get("projection_stale") is True,
                "PublicationEvidenceUnknown" if projected_tracking.get("projection_stale") is True else None,
                old_statuses.get("pr_tracking"))
            module_statuses["release_notes"] = module("release_notes", release_stale,
                "ReleaseEvidenceUnknown" if release_stale else None, old_statuses.get("release_notes"))
            module_statuses["deployment"] = module("deployment", not release_acceptance.valid_sha(running_sha),
                "RuntimeIdentityUnavailable" if not release_acceptance.valid_sha(running_sha) else None,
                old_statuses.get("deployment"))
            module_statuses["version"] = module("version", bool(state.get("version_refresh_error")),
                "VersionProjectionUnavailable" if state.get("version_refresh_error") else None,
                old_statuses.get("version"))
            feedback_module_status = module("feedback_issue_states", feedback_states.get("stale") is True,
                feedback_states.get("sanitized_error"), old_statuses.get("feedback_issue_states"))
            feedback_module_status.update({key: feedback_states.get(key) for key in (
                "last_attempt_at", "last_success_at", "last_failure_at",
                "consecutive_failures", "next_retry_at") if key in feedback_states})
            module_statuses["feedback_issue_states"] = feedback_module_status
            module_statuses["capabilities"] = module("capabilities", capabilities.get("stale") is True,
                capabilities.get("sanitized_error"), old_statuses.get("capabilities"))
            module_statuses["notifications"] = module("notifications", notification_stats.get("stale") is True,
                notification_stats.get("sanitized_error"), old_statuses.get("notifications"))
            # Global status must reflect every projection, while each module
            # retains its own independent validity and error fields.
            projection_stale, projection_error = api_query_snapshot.projection_health(module_statuses)
            # Do not publish a projection built by a worker from a prior Web
            # generation after a deployment changes the serving process.
            latest_runtime = api_query_snapshot.active_runtime(folder)
            if latest_runtime and latest_runtime.get("running_sha") != running_sha:
                state.update(state="superseded", phase="runtime_changed")
                write_status(state)
                return 0
            query_snapshot = api_query_snapshot.write(folder, {
                **query_identity, "main_sha": main_sha,
                "preview_sha": ref_shas.get("preview"),
                "running_sha": running_sha, "tasks": tasks,
                "task_summary": development_tasks.task_summary(tasks),
                "missing_linked_issue_refs": sorted(missing_linked_refs.values(),
                                                     key=lambda row: row["issue_number"]),
                "missing_named_pulls": named_pull_misses,
                "runtime_version": {"version": main.app.version,
                                    "running_sha": running_sha,
                                    "manual_update_available": operations.updater_target() is not None},
                "pr_tracking": projected_tracking,
                "deploy_check": deploy_check,
                "deploy_status": deploy_status,
                "issue_poll": development_tasks.issue_poll_status(),
                "release_notes": release_projection,
                "feedback_issue_states": feedback_states,
                "capabilities": capabilities,
                "notification_stats": notification_stats,
                "foundation_version": version_status,
                "last_attempt_at": state.get("started_at"),
                "module_statuses": module_statuses,
                "stale": projection_stale,
                "sanitized_error": projection_error,
            })
            pr_data = projected_tracking
            state["state"] = "degraded" if projection_stale else "success"
            if projection_stale:
                state["reason"] = projection_error or "ModuleProjectionDegraded"
            state["force_requested"] = False
        except (release_acceptance.AcceptanceError, OSError, ValueError, TypeError, KeyError) as exc:
            state["state"] = "failed"
            # AcceptanceError messages are already sanitized by the REST client.
            state["reason"] = str(exc) if isinstance(exc, release_acceptance.AcceptanceError) else type(exc).__name__
            held = cooldown() if isinstance(exc, LocalCooldown) else cooldown(state["reason"])
            if held:
                state["retry_at"] = held["retry_at"]
                state["reason"] = held["reason"] + "；下次重试 " + held["retry_at"]
            if state["phase"] in {"issues", "pulls"} and isinstance(exc, release_acceptance.AcceptanceError):
                stamp = datetime.now(timezone.utc).isoformat()
                state["token_health"] = {**state["token_health"], state["phase"]: {"state": "failed", "reason": state["reason"], "checked_at": stamp}}
                state["token_health_checked_at"] = stamp
        write_status({**state, "elapsed_seconds": round(time.monotonic() - start, 1)})
        return int(state["state"] == "failed")


def run_refresh(force=False, immediate=False):
    """Run the existing full sync and emit its independent timing record."""
    metrics = api_performance.begin()
    token = api_performance.bind(metrics)
    result = 1
    try:
        result = _run_refresh(force=force, immediate=immediate)
        return result
    finally:
        api_performance.finish(metrics, route="background:development-task-sync",
                               status=200 if result == 0 else 503)
        api_performance.reset(token)


def active_refresh_status():
    try:
        value = json.loads((development_tasks.CACHE_PATH.parent / "pr-active-status.json").read_text())
        return value if isinstance(value, dict) else {"state":"unknown"}
    except (OSError, ValueError):
        return {"state":"unknown"}


def write_active_status(state, reason=None, task_id=None):
    previous = active_refresh_status()
    now = datetime.now(timezone.utc).isoformat()
    data = {"state":state, "updated_at":now,
            "task_id": task_id or previous.get("task_id")}
    if state == "success":
        data["last_success_at"] = now
    elif state == "queued" or state == "running":
        data["last_success_at"] = previous.get("last_success_at")
    else:
        data["last_success_at"] = previous.get("last_success_at")
        data["reason"] = reason
        data["first_failed_at"] = previous.get("first_failed_at") or now
    write_json(development_tasks.CACHE_PATH.parent / "pr-active-status.json", data)


def enqueue_active_refresh():
    folder = development_tasks.CACHE_PATH.parent
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "pr-active.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {**active_refresh_status(), "state": "running"}
        fd = lock.fileno()
        task_id = uuid.uuid4().hex
        write_active_status("queued", task_id=task_id)
        try:
            with (folder / "pr-active-worker.log").open("ab") as log:
                subprocess.Popen([sys.executable, "-m", "scripts.sync_development_tasks", "--active", str(fd)],
                                 cwd=str(development_tasks.CACHE_PATH.parent.parent), stdin=subprocess.DEVNULL,
                                 stdout=log, stderr=log, start_new_session=True, pass_fds=(fd,))
        except OSError:
            write_active_status("failed", "WorkerStartFailed")
            raise
    return {**active_refresh_status(), "state": "queued", "task_id": task_id}


def refresh_active(lock_fd=None):
    """Fast path independent of the full-history lock; no HTTP request waits."""
    target = pr_tracking.target()
    if not target:
        return 0
    folder = development_tasks.CACHE_PATH.parent
    folder.mkdir(parents=True, exist_ok=True)
    with (os.fdopen(lock_fd, "a") if lock_fd is not None else (folder / "pr-active.lock").open("a")) as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        write_active_status("running")
        path=folder/"pr-active.json"
        try:
            old=pr_tracking.sanitize_snapshot(json.loads(path.read_text()))
        except (OSError,ValueError):
            old={}
        stamp=pr_tracking.instant(old.get("synced_at"))
        held = cooldown()
        if held:
            write_active_status("failed", held["reason"] + "；下次重试 " + held["retry_at"])
            return 1
        if stamp and (old.get("repository"),old.get("branch"))==target and (datetime.now(timezone.utc)-stamp).total_seconds()<25:
            return 0
        def request(method,path):
            if method!="GET":
                raise ValueError("Read only")
            held = cooldown()
            if held:
                raise LocalCooldown(held["reason"])
            try:
                return release_acceptance.github(path, consumer="core")
            except release_acceptance.AcceptanceError as exc:
                if not isinstance(exc, LocalCooldown):
                    cooldown(str(exc))
                raise
        try:
            repo,branch=target
            prefix="/repos/"+repo
            scan_started = datetime.now(timezone.utc).isoformat()
            listings=[]
            seen=set()
            for page in range(1,21):
                batch=request("GET",prefix+"/pulls?state=open&sort=created&direction=desc&per_page=100&page="+str(page))
                if not isinstance(batch,list):
                    raise ValueError("Invalid open PR page")
                for row in batch:
                    if row["number"] not in seen:
                        listings.append(row)
                        seen.add(row["number"])
                if len(batch)<100:
                    break
            else:
                raise ValueError("Open PR pagination limit")
            # Resolve previously open PRs that just closed/merged, so the fast
            # overlay cannot leave a ghost Draft or pending merge indefinitely.
            previous=pr_tracking.sanitize_snapshot(pr_tracking.read_snapshot())
            retained = pr_tracking.merge_observations(previous,old) if (old.get("repository"),old.get("branch"))==target else previous.get("prs",[])
            old_rows={p["number"]:p for p in retained}
            for number,row in old_rows.items():
                if row.get("merge_state") in {"open","draft"} and number not in seen:
                    listings.append(request("GET",prefix+"/pulls/"+str(number)))
            rows=pr_tracking.collect(request,repo,branch,listings=listings)
            # Carry forward recent terminal transitions until history catches up.
            # Preserve terminal transitions with their original observation time.
            terminal = [row for row in old.get("prs",[]) if row.get("merge_state") in {"merged","closed"}] if (old.get("repository"),old.get("branch"))==target else []
            rows = pr_tracking.merge_observations({"prs":terminal,"synced_at":old.get("synced_at")}, {"prs":rows,"scan_started_at":scan_started})
            write_json(path,{"repository":repo,"branch":branch,"scan_started_at":scan_started,"synced_at":datetime.now(timezone.utc).isoformat(),"prs":rows})
            write_active_status("success")
            return 0
        except (release_acceptance.AcceptanceError,OSError,ValueError,KeyError,TypeError) as exc:
            write_active_status("failed", str(exc) if isinstance(exc, release_acceptance.AcceptanceError) else type(exc).__name__)
            return 1


if __name__ == "__main__":
    args = sys.argv[1:]
    if args[:1] == ["--active"]:
        raise SystemExit(refresh_active(int(args[1]) if len(args) > 1 else None))
    raise SystemExit(run_refresh(force="--force" in args, immediate="--now" in args))
