"""Read Gitea Actions status, runs, jobs and logs for the base test pages.

The client is read-only: it never starts, cancels or re-runs a workflow, so
the base application cannot become a second scheduler. Re-run stays a human
action in the Gitea UI (the 28.4.0 API does not expose it).
"""

from __future__ import annotations

import json
import os
import re
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


class ActionsError(RuntimeError):
    pass


class NoRedirect(HTTPRedirectHandler):
    """A redirected read is a different forge; refuse to follow it."""

    def redirect_request(self, request, fp, code, msg, headers, newurl):
        return None


def _config():
    """Trusted binding: a fixed loopback Gitea API and an explicit repository.

    The origin is never configurable through an arbitrary URL and there is no
    GitHub token fallback: a misconfigured deployment fails closed."""
    base = os.getenv("APP_GITEA_API", "http://127.0.0.1:3000/api/v1").strip().rstrip("/")
    if not re.fullmatch(r"http://127\.0\.0\.1:[0-9]{1,5}/api/v1", base):
        raise ActionsError("Gitea API must be the trusted loopback origin")
    token = os.getenv("APP_FORGE_TOKEN", "").strip()
    if not token:
        raise ActionsError("Gitea token is not configured")
    repository = os.getenv("APP_ACTIONS_REPOSITORY", "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
        raise ActionsError("APP_ACTIONS_REPOSITORY must name one trusted repository")
    return base, token, repository


def _get(path, params=None):
    base, token, repository = _config()
    url = f"{base}/repos/{repository}/actions/{path}"
    if params:
        url += "?" + urlencode(params)
    request = Request(url, headers={"Authorization": "token " + token,
                                    "Accept": "application/json"})
    opener = build_opener(ProxyHandler({}), NoRedirect())
    try:
        with opener.open(request, timeout=20) as reply:
            raw = reply.read(4 * 1024 * 1024 + 1)
    except OSError as error:
        raise ActionsError(f"Gitea Actions request failed: {type(error).__name__}") from None
    if len(raw) > 4 * 1024 * 1024:
        raise ActionsError("Gitea Actions response exceeds the limit")
    return json.loads(raw)


def runs(limit=20):
    """Latest workflow runs with their exact head SHA and outcome."""
    data = _get("tasks", {"limit": limit})
    rows = data.get("workflow_runs") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise ActionsError("unexpected workflow run list")
    return [{"id": row.get("id"), "workflow": row.get("workflow_id"),
             "branch": row.get("head_branch"), "sha": row.get("head_sha"),
             "event": row.get("event"), "status": row.get("status")}
            for row in rows if isinstance(row, dict)]


def run(run_id):
    return _get(f"runs/{int(run_id)}")


def jobs(run_id):
    data = _get(f"runs/{int(run_id)}/jobs")
    rows = data.get("jobs") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise ActionsError("unexpected job list")
    return rows


def job_logs(job_id):
    """Full plain-text log; the API returns the CI log, never a token."""
    base, token, repository = _config()
    url = f"{base}/repos/{repository}/actions/jobs/{int(job_id)}/logs"
    request = Request(url, headers={"Authorization": "token " + token})
    opener = build_opener(ProxyHandler({}), NoRedirect())
    try:
        with opener.open(request, timeout=30) as reply:
            return reply.read(8 * 1024 * 1024).decode("utf-8", "replace")
    except OSError as error:
        raise ActionsError(f"job log request failed: {type(error).__name__}") from None


def statuses(sha):
    """Commit statuses (the Actions contexts) for the exact SHA."""
    base, token, repository = _config()
    url = f"{base}/repos/{repository}/commits/{sha}/statuses"
    request = Request(url, headers={"Authorization": "token " + token})
    opener = build_opener(ProxyHandler({}), NoRedirect())
    try:
        with opener.open(request, timeout=20) as reply:
            raw = reply.read(2 * 1024 * 1024 + 1)
    except OSError as error:
        raise ActionsError(f"status request failed: {type(error).__name__}") from None
    rows = json.loads(raw)
    if not isinstance(rows, list):
        raise ActionsError("unexpected status list")
    return rows
