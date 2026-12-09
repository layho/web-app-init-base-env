"""Poll eligible GitHub Issues for an enrolled project's configured sources."""

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
import re
from pathlib import Path
import stat
import time
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener, ProxyHandler

from .client import request
from app.github_budget import open_github

PAGE_SIZE = 100
MAX_PAGES = 50
MAX_PAGE_BYTES = 16 * 1024 * 1024


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def utc_stamp(value):
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


def forge_config():
    """Resolve the issue source forge. A local Gitea stays on its trusted
    loopback and never consumes the GitHub budget."""
    base = os.getenv("APP_FORGE_BASE_URL", "https://api.github.com").strip().rstrip("/")
    if not re.fullmatch(r"https?://[A-Za-z0-9.:_-]+(?:/[A-Za-z0-9._/-]*)?", base):
        raise RuntimeError("invalid forge base url")
    provider = os.getenv("APP_FORGE_PROVIDER", "").strip().lower()
    if provider not in {"github", "gitea"}:
        provider = "gitea" if "gitea" in base.lower() else "github"
    return base, provider


def forge_for(kind=None):
    """Pick the forge for one stored source kind.

    A Gitea source always uses the configured loopback. A GitHub source keeps
    the current forge while that forge is already Gitea, so installing this
    poller before the stored kind is switched cannot send foundation issues
    back to github.com.
    """
    base, provider = forge_config()
    if kind == "gitea":
        provider = "gitea"
    elif kind == "github" and provider != "gitea":
        provider = "github"
        base = "https://api.github.com"
    if provider == "gitea" and not re.match(r"http://(?:127\.0\.0\.1|localhost)(?::[0-9]+)?(?:/|$)", base + "/"):
        raise RuntimeError("gitea source requires the configured loopback forge")
    return base, provider


def github_page(repo, parameters, token, *, budget_connection=None, kind=None):
    repo_path = "/".join(quote(part, safe="") for part in repo.split("/"))
    base, provider = forge_for(kind)
    url = f"{base}/repos/{repo_path}/issues?{urlencode(parameters)}"
    if provider == "gitea":
        headers = {"Accept": "application/json"}
        if token:
            headers["Authorization"] = f"token {token}"
    else:
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
    opener = build_opener(ProxyHandler({}), NoRedirect())
    outbound = lambda request: opener.open(request, timeout=20)
    context = (outbound if provider == "gitea"
               else lambda request: open_github(request, outbound, consumer="source",
                                                connection=budget_connection))
    with context(Request(url, headers=headers)) as reply:
        data = reply.read(MAX_PAGE_BYTES + 1)
        if provider == "gitea":
            total = reply.headers.get("X-Total-Count", "")
            has_next = (total.isdigit() and int(total) > int(parameters.get("page", 1)) * PAGE_SIZE)
        else:
            has_next = 'rel="next"' in reply.headers.get("Link", "")
    if len(data) > MAX_PAGE_BYTES:
        raise RuntimeError("GitHub Issues page exceeds the configured response limit")
    issues = json.loads(data)
    if not isinstance(issues, list):
        raise RuntimeError("unexpected GitHub Issues response")
    return issues, has_next


def issue_url(repo, number, kind=None):
    """Web URL of the issue on the configured trusted forge instance."""
    base, provider = forge_for(kind)
    if provider == "gitea":
        root = base[:-len("/api/v1")] if base.endswith("/api/v1") else base
        return f"{root}/{repo}/issues/{number}"
    return f"https://github.com/{repo}/issues/{number}"


def event_from_issue(repo, source, issue):
    if not isinstance(issue, dict):
        raise RuntimeError("unexpected GitHub Issue row")
    number = issue.get("number")
    labels = issue.get("labels", [])
    if issue.get("state") != "open" or issue.get("state_reason") == "duplicate":
        return None
    # GitHub omits pull_request for ordinary issues; Gitea serialises it as an
    # explicit null. Only a real marker object means the row is a PR.
    if "pull_request" in issue:
        marker = issue["pull_request"]
        if marker is not None and not isinstance(marker, dict):
            raise RuntimeError("unexpected GitHub Issue pull_request marker")
        if marker is not None:
            return None
    if type(number) is not int or number < 1 or not isinstance(labels, list):
        raise RuntimeError("unexpected GitHub Issue identity")
    names = {label["name"].lower() for label in labels
             if isinstance(label, dict) and isinstance(label.get("name"), str)}
    if source["scope"] not in names:
        return None
    title, body = issue.get("title"), issue.get("body") or ""
    if not isinstance(title, str) or not isinstance(body, str):
        raise RuntimeError("unexpected GitHub Issue content")
    from app.feedback_attachments import split_development_documents
    visible, documents = split_development_documents(body)
    payload = {
        "url": issue_url(repo, number, source.get("kind")),
        "title": title[:256],
        "body": visible[:4200],
    }
    if documents:
        payload["documents"] = documents
    identity = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    return {"source": source["id"], "event_id": identity, "external_id": str(number), "payload": payload}


def poll(socket, application_token, github_token=None, *, fetch=github_page, clock=None):
    def call(path, **kwargs):
        return request(socket, "/v1/" + path, token=application_token, **kwargs)

    sources = call("sources")["sources"]
    counts = {}
    for source in sources:
        if source["kind"] not in {"github", "gitea"} or not source.get("enabled", 1):
            continue
        # Overlap for equal timestamps and GitHub visibility delays. The service
        # returns the same durable event identity when a page is read again.
        started = clock() if clock else datetime.now(timezone.utc)
        query = {"state": "open", "labels": source["scope"], "sort": "updated",
                 "direction": "asc", "per_page": PAGE_SIZE}
        if source["since"]:
            cursor = datetime.fromisoformat(source["since"].replace("Z", "+00:00"))
            query["since"] = utc_stamp(cursor - timedelta(minutes=2))
        count = 0
        for page in range(1, MAX_PAGES + 1):
            parameters = {**query, "page": page}
            if fetch is github_page:
                issues, has_next = fetch(source["location"], parameters, github_token,
                                         budget_connection=(socket, application_token),
                                         kind=source["kind"])
            else:
                issues, has_next = fetch(source["location"], parameters, github_token)
            for issue in issues:
                event = event_from_issue(source["location"], source, issue)
                if event is not None:
                    call("events", data=event)
                    count += 1
            if not has_next:
                break
        else:
            raise RuntimeError("GitHub Issues scan exceeded its page limit; cursor remains unchanged")
        call("sources/cursor", data={"source": source["id"], "since": utc_stamp(started)})
        counts[source["id"]] = count
    return counts


def watch(socket, application_token, github_token=None, *, poll_once=poll, sleep=time.sleep, stop=None):
    """Poll Gitea inside the launchd job that already owns this process.

    The installed job starts the module once per StartInterval. Leaving after
    one pass waits for that interval. Staying here reuses the job: a second
    copy is not started while this process is still running.
    """
    from .polling import failure_wait, normal_interval

    delay = normal_interval("gitea")
    while stop is None or not stop():
        try:
            counts = poll_once(socket, application_token, github_token)
        except (OSError, RuntimeError, ValueError) as error:
            delay, nxt = failure_wait(delay)
            print(json.dumps({"state": "retrying", "error": type(error).__name__, "next_in": delay},
                             sort_keys=True), flush=True)
            sleep(delay)
            delay = nxt
            continue
        delay = normal_interval("gitea")
        print(json.dumps({"state": "polled", "counts": counts, "next_in": delay}, sort_keys=True), flush=True)
        sleep(delay)


def read_token(path):
    details = path.lstat()
    if (not stat.S_ISREG(details.st_mode) or details.st_uid != os.geteuid()
            or details.st_mode & 0o077 or details.st_size > 512):
        raise RuntimeError("unsafe credential file")
    return path.read_text(encoding="ascii").strip()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--socket", type=Path, required=True)
    parser.add_argument("--application-token-file", type=Path, required=True)
    parser.add_argument("--github-token-file", type=Path)
    args = parser.parse_args()
    try:
        application_token = read_token(args.application_token_file)
        github_token = read_token(args.github_token_file) if args.github_token_file else None
        if os.getenv("APP_FORGE_PROVIDER", "").strip().lower() == "gitea":
            watch(args.socket, application_token, github_token)
            return
        print(json.dumps(poll(args.socket, application_token, github_token)))
    except HTTPError as error:
        parser.exit(1, f"GitHub Issues API returned HTTP {error.code}; cursor remains unchanged\n")
    except (OSError, RuntimeError, ValueError) as error:
        parser.exit(1, f"Issue polling failed: {type(error).__name__}\n")


if __name__ == "__main__":
    main()
