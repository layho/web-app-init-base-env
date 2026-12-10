"""Poll eligible GitHub Issues for an enrolled project's configured sources."""

import argparse
from datetime import datetime, timedelta, timezone
import fcntl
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


# The installed agent does not ship the web document module, so the poller
# parses the document block itself.
_DOC_MAX_FILES = 3
_DOC_MAX_BYTES = 4 * 1024 * 1024
_DOC_EXCERPT_BYTES = 12_000
_DOC_BLOCK_START = "\n@@@BASE-DEVELOPMENT-DOCUMENTS-V1\n"
_DOC_BLOCK_END = "\n@@@END-BASE-DEVELOPMENT-DOCUMENTS-V1"
_DOC_ID = re.compile(r"[0-9a-f]{32}\Z")
_DOC_KEY = re.compile(r"[0-9a-f]{1,40}\Z")


def _doc_clip_text(text, budget):
    raw = text.encode("utf-8")
    if len(raw) <= budget:
        return text, False
    clipped = raw[:max(budget, 0)]
    while clipped and (clipped[-1] & 0xC0) == 0x80:
        clipped = clipped[:-1]
    if clipped and (clipped[-1] & 0xC0) == 0xC0:
        clipped = clipped[:-1]
    return clipped.decode("utf-8", "ignore"), True


def _doc_bound_excerpts(items, total=_DOC_EXCERPT_BYTES):
    if not items:
        return
    share = total // len(items)
    budgets = []
    for item in items:
        budgets.append(min(len(item["text"].encode("utf-8")), share))
    leftover = total - sum(budgets)
    for index, item in enumerate(items):
        extra = min(leftover, len(item["text"].encode("utf-8")) - budgets[index])
        budgets[index] += max(extra, 0)
        leftover -= max(extra, 0)
    for item, budget in zip(items, budgets):
        text, truncated = _doc_clip_text(item["text"], budget)
        item["text"] = text
        if truncated:
            item["truncated"] = True


def _doc_reference(item):
    """Return the file identity, False when that identity is present but invalid, or None."""
    present = [item.get(name) is not None for name in ("id", "key", "sha256", "version", "bytes")]
    if not any(present):
        return None
    if not all(present):
        return False
    ident, key, digest, version, size = (item.get("id"), item.get("key"), item.get("sha256"),
                                          item.get("version"), item.get("bytes"))
    if (not isinstance(ident, str) or not _DOC_ID.fullmatch(ident)
            or not isinstance(key, str) or not _DOC_KEY.fullmatch(key)
            or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
            or digest != version or type(size) is not int or not 1 <= size <= _DOC_MAX_BYTES):
        return False
    return {"id": ident, "key": key, "sha256": digest, "version": version, "bytes": size}


def split_development_documents(body):
    """Separate the document block from the requirement the agent must still see."""
    if not isinstance(body, str):
        return "", None
    start = body.rfind(_DOC_BLOCK_START)
    if start < 0:
        return body, None
    stop = body.find(_DOC_BLOCK_END, start + len(_DOC_BLOCK_START))
    if stop < 0:
        return body, None
    raw = body[start + len(_DOC_BLOCK_START):stop]
    if len(raw) > 80_000:
        return body, None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return body, None
    files = parsed.get("files") if isinstance(parsed, dict) and parsed.get("schema") == 1 else None
    if not isinstance(files, list) or not files or len(files) > _DOC_MAX_FILES:
        return body, None
    records = []
    for item in files:
        if not isinstance(item, dict):
            return body, None
        name, kind, text = item.get("name"), item.get("kind"), item.get("text")
        if (not isinstance(name, str) or not isinstance(text, str) or kind not in {"pdf", "html"}
                or len(name) > 180 or "\n" in name or "\r" in name):
            return body, None
        record = {"name": name, "kind": kind, "text": text}
        reference = _doc_reference(item)
        if reference is False:
            return body, None
        if reference:
            record.update(reference)
        note = item.get("note")
        if isinstance(note, str) and note and len(note) <= 300 and "\n" not in note and "\r" not in note:
            record["note"] = note
        if item.get("truncated") is True:
            record["truncated"] = True
        records.append(record)
    _doc_bound_excerpts(records)
    visible = body[:start] + body[stop + len(_DOC_BLOCK_END):]
    return visible, records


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


# Installing and upgrading the agent remains a root helper. Daily diagnosis
# reads this directory instead, and a missing or world-writable directory is
# ignored so status publishing cannot stall polling or document handoff.
_STATUS_DIR = Path("/Users/Shared/base-agent-runtime-status")
_STATUS_NAMES = {"poll", "project"}
_STATUS_KEEP = {"watch", "handoff", "feedback", "executions", "state", "error",
                "counts", "cursors", "issues", "repositories"}
_PROJECT_KEYS = {"watch", "handoff", "feedback", "executions"}
_POLL_KEYS = {"state", "error", "counts", "cursors", "issues"}
_STATUS_DROP = {"text", "body", "token", "password", "secret", "authorization",
                "cookie", "note", "prompt", "progress", "progress_summary",
                "summary", "repair", "instruction"}
_STATUS_MAX = 48_000


def _status_repository(value):
    """Repository key for a shared status file. One file must not mix apps."""
    if not isinstance(value, str):
        return None
    value = value.strip().lower()
    if len(value) > 200 or not re.fullmatch(r"[a-z0-9_.-]+/[a-z0-9_.-]+", value):
        return None
    if any(part in {".", ".."} for part in value.split("/")):
        return None
    return value


def _stored_repositories(previous, allowed):
    found = {}
    stored = previous.get("repositories") if isinstance(previous, dict) else None
    if not isinstance(stored, dict):
        return found
    for key, value in stored.items():
        repo = _status_repository(key)
        if repo is None or not isinstance(value, dict):
            continue
        found[repo] = {name: item for name, item in value.items() if name in allowed}
        if len(found) == 8:
            break
    return found


def _cap_repositories(repos, preferred):
    if len(repos) <= 8:
        return repos
    ordered = {}
    for key in preferred:
        if key in repos:
            ordered[key] = repos[key]
    for key, value in repos.items():
        if key not in ordered:
            ordered[key] = value
        if len(ordered) == 8:
            break
    return ordered


def runtime_status_directory():
    """Return the staff status directory, or None when it is missing or unsafe."""
    raw = os.environ.get("APP_RUNTIME_STATUS_DIR", "").strip()
    path = Path(raw) if raw else _STATUS_DIR
    try:
        if not path.is_absolute():
            return None
        info = path.lstat()
    except OSError:
        return None
    if not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) & 0o002:
        return None
    if not os.access(path, os.W_OK):
        return None
    return path


def _status_file(path):
    try:
        info = path.lstat()
    except OSError:
        return None
    mode = stat.S_IMODE(info.st_mode)
    if (not stat.S_ISREG(info.st_mode) or mode & 0o007 or not mode & 0o040
            or info.st_size > _STATUS_MAX):
        return None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        data = os.read(fd, _STATUS_MAX + 1)
    finally:
        os.close(fd)
    if len(data) > _STATUS_MAX:
        return None
    try:
        parsed = json.loads(data.decode("ascii"))
    except (UnicodeError, json.JSONDecodeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _redact_status(value, depth=0):
    # repositories → one app → handoff → documents → sha256 needs eight levels.
    if depth > 8:
        return None
    if isinstance(value, dict):
        cleaned = {}
        for key, item in value.items():
            if not isinstance(key, str) or key.lower() in _STATUS_DROP:
                continue
            cleaned[key] = _redact_status(item, depth + 1)
        return cleaned
    if isinstance(value, list):
        return [_redact_status(item, depth + 1) for item in value[:40]]
    if isinstance(value, str):
        return value if len(value) <= 240 else None
    if type(value) is int or type(value) is bool or value is None:
        return value
    return None


def publish_runtime_status(name, payload, *, repository=None):
    """Atomically publish redacted runtime status. Never raises into the caller.

    Project and poll records are stored under the repository. A second bridge
    can update its own key and cannot replace the other application's handoff.
    """
    try:
        if name not in _STATUS_NAMES or not isinstance(payload, dict):
            return False
        # Pytest sets this variable. A suite must opt in with an explicit
        # directory so it cannot write the machine status files.
        if os.environ.get("PYTEST_CURRENT_TEST") and not os.environ.get("APP_RUNTIME_STATUS_DIR"):
            return False
        directory = runtime_status_directory()
        if directory is None:
            return False
        # Two bridges share each status file. The lock keeps one merge from
        # dropping the other application's record.
        lock_fd = os.open(directory / ".status.lock",
                          os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o640)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            return _write_runtime_status(directory, name, payload, repository)
        finally:
            os.close(lock_fd)
    except Exception:
        return False


def _write_runtime_status(directory, name, payload, repository):
    partial = None
    try:
        target = directory / f"{name}.json"
        if name == "project":
            repo = _status_repository(repository)
            if repo is None:
                return False
            incoming = {key: value for key, value in payload.items() if key in _PROJECT_KEYS}
            repos = _stored_repositories(_status_file(target), _PROJECT_KEYS)
            current = {key: value for key, value in repos.get(repo, {}).items() if key not in incoming}
            current.update(incoming)
            repos[repo] = current
            body = {"repositories": _cap_repositories(repos, (repo,))}
        elif name == "poll" and isinstance(payload.get("repositories"), dict):
            repos = _stored_repositories(_status_file(target), _POLL_KEYS)
            preferred = []
            for key, value in payload["repositories"].items():
                repo = _status_repository(key)
                if repo is None or not isinstance(value, dict):
                    continue
                preferred.append(repo)
                repos[repo] = {item: value[item] for item in _POLL_KEYS if item in value}
            body = {"repositories": _cap_repositories(repos, preferred)}
        else:
            body = {key: value for key, value in payload.items()
                    if key in _STATUS_KEEP and key != "repositories"}
            if name == "poll":
                body["repositories"] = _stored_repositories(_status_file(target), _POLL_KEYS)
        body = _redact_status(body)
        if not isinstance(body, dict):
            return False
        record = {"schema": 1, "kind": name,
                  "observed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
        record.update(body)
        encoded = json.dumps(record, sort_keys=True, ensure_ascii=True,
                             separators=(",", ":"), allow_nan=False).encode("ascii")
        if len(encoded) > _STATUS_MAX:
            encoded = json.dumps(
                {"schema": 1, "kind": name, "state": "omitted", "reason": "too_large",
                 "observed_at": record["observed_at"]},
                sort_keys=True, separators=(",", ":")).encode("ascii")
        partial = directory / f".{name}.{os.getpid()}.json.partial"
        fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o640)
        try:
            os.write(fd, encoded)
            os.fchmod(fd, 0o640)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(partial, directory / f"{name}.json")
        partial = None
        return True
    except Exception:
        if partial is not None:
            try:
                partial.unlink()
            except OSError:
                pass
        return False


def status_documents(documents):
    """File identities only. Document text, notes and tokens are not status."""
    if not isinstance(documents, list):
        return []
    rows = []
    for item in documents[:3]:
        if not isinstance(item, dict):
            continue
        digest = item.get("sha256")
        ident, key, name, kind, size = (item.get("id"), item.get("key"), item.get("name"),
                                         item.get("kind"), item.get("bytes"))
        rows.append({
            "name": name if isinstance(name, str) and len(name) <= 180 and "\n" not in name else None,
            "kind": kind if kind in {"pdf", "html"} else None,
            "id": ident if isinstance(ident, str) and _DOC_ID.fullmatch(ident) else None,
            "key": key if isinstance(key, str) and _DOC_KEY.fullmatch(key) else None,
            "sha256": digest if isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest) else None,
            "bytes": size if type(size) is int else None,
        })
    return rows


def poll(socket, application_token, github_token=None, *, fetch=github_page, clock=None):
    def call(path, **kwargs):
        return request(socket, "/v1/" + path, token=application_token, **kwargs)

    seen = []
    counts = {}
    by_repo = {}
    try:
        return _poll_sources(call, fetch, socket, application_token, github_token, clock, seen, counts, by_repo)
    except (OSError, RuntimeError, ValueError) as error:
        if by_repo:
            publish_runtime_status("poll", {"repositories": by_repo})
        failed = tuple(dict.fromkeys(repo for repo in seen if repo not in by_repo))
        if failed:
            error.runtime_repositories = failed
        raise


def _poll_sources(call, fetch, socket, application_token, github_token, clock, seen, counts, by_repo):
    sources = call("sources")["sources"]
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
        noticed = []
        repo = _status_repository(source.get("location"))
        if repo is not None:
            seen.append(repo)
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
                    payload = event.get("payload") if isinstance(event, dict) else None
                    documents = payload.get("documents") if isinstance(payload, dict) else None
                    external = event.get("external_id")
                    noticed.append({
                        "external_id": external if isinstance(external, str) and len(external) <= 40 else None,
                        "documents": status_documents(documents),
                    })
            if not has_next:
                break
        else:
            raise RuntimeError("GitHub Issues scan exceeded its page limit; cursor remains unchanged")
        written = utc_stamp(started)
        call("sources/cursor", data={"source": source["id"], "since": written})
        counts[source["id"]] = count
        if repo is None:
            continue
        bucket = by_repo.setdefault(repo, {"state": "polled", "counts": {}, "cursors": {}, "issues": []})
        bucket["counts"][source["id"]] = count
        bucket["cursors"][source["id"]] = written
        bucket["issues"].extend(noticed)
        bucket["issues"] = bucket["issues"][:40]
    publish_runtime_status("poll", {"repositories": by_repo})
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
            repos = getattr(error, "runtime_repositories", None)
            if isinstance(repos, tuple) and repos:
                publish_runtime_status("poll", {"repositories": {
                    repo: {"state": "retrying", "error": type(error).__name__} for repo in repos
                }})
            else:
                publish_runtime_status("poll", {"state": "retrying", "error": type(error).__name__})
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
