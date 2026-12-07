"""Repository service adapter for trusted project bindings.

Business callers own persistence, reconciliation and write authorization.
This adapter never retries a write or follows an API redirect.
"""

from dataclasses import dataclass, field
from http.client import HTTPException
import json
import os
import random
import re
import socket
import ssl
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request, build_opener

from .github_budget import BudgetDeferred, classify, open_github, seconds, trusted_https_context


NAME = re.compile(r"[A-Za-z0-9_.-]{1,100}")
INSTANCE = re.compile(r"[a-z0-9-]{1,64}")
AUTHORITY = re.compile(r"(?:[A-Za-z0-9.-]+|\[[0-9a-fA-F:]+\])(?::[0-9]{1,5})?")
SHA = re.compile(r"[0-9a-f]{40}")
MAX_RESPONSE = 2_000_000
REQUEST_BUDGET_SECONDS = 12
SOCKET_TIMEOUT_SECONDS = 5


def is_pull_request_row(row):
    """True only when the row carries a real PR marker object.

    GitHub omits pull_request for ordinary issues; Gitea serialises it as an
    explicit null. Invalid marker values are rejected, never guessed."""
    if not isinstance(row, dict):
        raise ForgeError("invalid issue row")
    if "pull_request" not in row:
        return False
    marker = row["pull_request"]
    if marker is None:
        return False
    if not isinstance(marker, dict):
        raise ForgeError("invalid pull_request marker")
    return True


def issue_web_url(repository, number):
    """Issue page on the configured trusted forge instance."""
    base = os.getenv("APP_FORGE_BASE_URL", "https://api.github.com").strip().rstrip("/")
    provider = os.getenv("APP_FORGE_PROVIDER", "").strip().lower()
    if provider not in {"github", "gitea"}:
        provider = "gitea" if "gitea" in base.lower() else "github"
    if provider == "gitea":
        root = base[:-len("/api/v1")] if base.endswith("/api/v1") else base
        return f"{root}/{repository}/issues/{int(number)}"
    return f"https://github.com/{repository}/issues/{int(number)}"


def git_remote_url(repository):
    """Git transport URL of a repository on the configured trusted forge.

    GitHub keeps HTTPS (the caller's existing credential handling); a local
    Gitea uses its loopback origin so the fetch never leaves the host."""
    provider = os.getenv("APP_FORGE_PROVIDER", "").strip().lower()
    base = os.getenv("APP_FORGE_BASE_URL", "https://api.github.com").strip().rstrip("/")
    if provider not in {"github", "gitea"}:
        provider = "gitea" if "gitea" in base.lower() else "github"
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository or ""):
        raise ValueError("invalid repository name")
    if provider == "gitea":
        root = base[:-len("/api/v1")] if base.endswith("/api/v1") else base
        return f"{root}/{repository}.git"
    return f"https://github.com/{repository}.git"


class ForgeError(RuntimeError):
    """A sanitized failure. The outcome describes the disposition of a write."""

    def __init__(self, code, *, status=None, retry_at=None, outcome="not_sent"):
        super().__init__(code)
        self.code = code
        self.status = status
        self.retry_at = retry_at
        self.outcome = outcome


@dataclass(frozen=True)
class Binding:
    instance: str
    kind: str
    repository: str
    environment: str
    credential_ref: str
    web_origin: str
    loopback_origin: str | None = None

    def __post_init__(self):
        parts = self.repository.split("/")
        if (not INSTANCE.fullmatch(self.instance) or len(parts) != 2
                or any(not NAME.fullmatch(part) or part in {".", ".."} for part in parts)
                or self.environment not in {"main", "preview", "standalone"}
                or not INSTANCE.fullmatch(self.credential_ref)):
            raise ValueError("invalid repository service binding")
        if self.loopback_origin is not None:
            local = urlsplit(self.loopback_origin)
            if (self.kind != "gitea" or not re.fullmatch(r"http://127\.0\.0\.1:[0-9]{1,5}", self.loopback_origin)
                    or local.port is None or local.port == 0):
                raise ValueError("invalid Gitea loopback origin")
        if self.kind == "github" and self.web_origin == "https://github.com":
            return
        parsed = urlsplit(self.web_origin)
        if (self.kind != "gitea" or parsed.scheme != "https" or not AUTHORITY.fullmatch(parsed.netloc)
                or parsed.port == 0 or not parsed.hostname or self.web_origin != "https://" + parsed.netloc
                or parsed.hostname.endswith(".")
                or parsed.hostname in {"github.com", "api.github.com", "raw.githubusercontent.com",
                                       "codeload.github.com", "objects.githubusercontent.com",
                                       "release-assets.githubusercontent.com"}):
            raise ValueError("invalid repository service origin")

    @property
    def api_origin(self):
        if self.kind == "github":
            return "https://api.github.com"
        return (self.loopback_origin or self.web_origin) + "/api/v1"


@dataclass(frozen=True)
class Credential:
    binding: Binding
    token: str = field(repr=False)


@dataclass(frozen=True)
class Repository:
    identity: tuple[str, str]
    default_branch: str


@dataclass(frozen=True)
class Issue:
    identity: tuple[str, str, str, int]
    url: str
    title: str
    body: str
    author: str | None
    state: str


@dataclass(frozen=True)
class TestCandidate:
    identity: tuple[str, str, str, int]
    head: str
    base: str
    merge: str
    tree: str


@dataclass(frozen=True)
class GiteaPullParents:
    identity: tuple[str, str, str, int]
    head_ref: str
    base_ref: str
    head: str
    base: str


@dataclass(frozen=True)
class CommitStatus:
    context: str
    state: str
    description: str
    author: str | None


def _sha(value):
    return isinstance(value, str) and SHA.fullmatch(value) is not None


def _fields(value):
    return value if isinstance(value, dict) else {}


def _branch(value):
    return (isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_./-]{1,180}", value)
            and all(part not in {"", ".", ".."} for part in value.split("/")))


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class ForgeProvider:
    """Minimal repository and Issue capabilities shared by the first consumers."""

    def __init__(self, binding, credential=None, *, tls=None, consumer="core", critical=False):
        if credential is not None and (credential.binding != binding
                or not re.fullmatch(r"[A-Za-z0-9_.~-]{1,512}", credential.token)):
            raise ForgeError("credential_scope")
        context = tls if binding.kind == "gitea" and tls is not None else trusted_https_context()
        if not context.check_hostname or context.verify_mode != ssl.CERT_REQUIRED:
            raise ForgeError("tls")
        self.binding = binding
        self._credential = credential
        self._consumer = consumer
        self._critical = critical
        # Explicit routing only. GitHub uses open_github; Gitea ignores ambient
        # proxy variables so a local credential cannot reach the public proxy.
        self._opener = build_opener(ProxyHandler({}), HTTPSHandler(context=context), _NoRedirect())

    def repository(self):
        raw, _ = self._request("")
        branch = raw.get("default_branch") if isinstance(raw, dict) else None
        if (not isinstance(branch, str) or not branch or not isinstance(raw.get("full_name"), str)
                or raw["full_name"].casefold() != self.binding.repository.casefold()):
            raise ForgeError("invalid_response")
        return Repository((self.binding.instance, self.binding.repository), branch)

    def issues(self, page=1, limit=30):
        if type(page) is not int or page < 1 or type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("invalid issue page")
        size = "per_page" if self.binding.kind == "github" else "limit"
        raw, link = self._request("/issues?" + urlencode({"state": "all", "page": page, size: limit}))
        if not isinstance(raw, list) or any(not isinstance(row, dict) for row in raw):
            raise ForgeError("invalid_response")
        # Never follow the provider's pagination URL. Construct the next page
        # from the same trusted binding and ignore GitHub/Gitea PR-as-Issue rows.
        more = bool(re.search(r'\brel\s*=\s*"next"', link)) if link else (
            self.binding.kind == "gitea" and len(raw) == limit)
        return tuple(self._issue(row) for row in raw if row.get("pull_request") is None), page + 1 if more else None

    def create_issue_once(self, title, body):
        self._require_credential()
        if (not isinstance(title, str) or not title.strip() or len(title) > 256
                or not isinstance(body, str) or len(body) > 65536):
            raise ValueError("invalid issue")
        raw, _ = self._request("/issues", {"title": title, "body": body})
        return self._issue(raw, outcome="unknown")

    def comment_once(self, number, body):
        self._require_credential()
        if type(number) is not int or number <= 0 or not isinstance(body, str) or not 1 <= len(body) <= 65536:
            raise ValueError("invalid issue comment")
        raw, _ = self._request(f"/issues/{number}/comments", {"body": body})
        identifier = _fields(raw).get("id")
        if type(identifier) is not int or identifier <= 0:
            raise ForgeError("invalid_response", outcome="unknown")
        return identifier

    def create_pull_once(self, *, head, base, title, body=""):
        self._require_credential()
        if (not _branch(head) or not _branch(base) or head == base or not isinstance(title, str)
                or not title.strip() or len(title) > 256 or not isinstance(body, str) or len(body) > 65536):
            raise ValueError("invalid pull request")
        raw, _ = self._request("/pulls", {"head": head, "base": base, "title": title, "body": body})
        number = _fields(raw).get("number")
        if type(number) is not int or number <= 0:
            raise ForgeError("invalid_response", outcome="unknown")
        return number

    def commit_statuses(self, sha, *, page=1, limit=30):
        if not _sha(sha) or type(page) is not int or page < 1 or type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("invalid commit status query")
        size = "per_page" if self.binding.kind == "github" else "limit"
        path = f"/commits/{sha}/statuses?" + urlencode({"page": page, size: limit})
        raw, _ = self._request(path)
        if not isinstance(raw, list) or len(raw) > limit:
            raise ForgeError("invalid_response")
        return tuple(self._commit_status(row) for row in raw)

    def archive_branch(self, branch, *, deadline=None):
        if not _branch(branch):
            raise ValueError("invalid archive branch")
        raw, _ = self._request("/branches/" + quote(branch, safe=""), deadline=deadline)
        row = _fields(raw)
        commit = _fields(row.get("commit"))
        sha = commit.get("id" if self.binding.kind == "gitea" else "sha")
        if row.get("name") != branch or not _sha(sha):
            raise ForgeError("invalid_response")
        return sha

    def archive_pull(self, number):
        if type(number) is not int or number <= 0:
            raise ValueError("invalid archive pull number")
        raw, _ = self._request(f"/pulls/{number}")
        row = _fields(raw)
        if type(row.get("number")) is not int or row["number"] != number:
            raise ForgeError("invalid_response")
        snapshot = {key: row.get(key) for key in ("number", "state", "updated_at")}
        for side in ("head", "base"):
            ref = _fields(row.get(side))
            if not _sha(ref.get("sha")) or not isinstance(ref.get("ref"), str) or not ref["ref"]:
                raise ForgeError("invalid_response")
            snapshot[side] = {"ref": ref["ref"], "sha": ref["sha"],
                              "repository": _fields(ref.get("repo")).get("full_name")}
        return snapshot

    def archive_page(self, resource, page, *, subject=None):
        """Read-only lossless source metadata for an operator's migration snapshot."""
        paths = {"issues": "/issues", "pulls": "/pulls", "labels": "/labels", "releases": "/releases"}
        if resource in paths and subject is None:
            path = paths[resource]
        elif resource == "comments" and type(subject) is int and subject > 0:
            path = f"/issues/{subject}/comments"
        elif resource == "statuses" and _sha(subject):
            path = f"/commits/{subject}/statuses"
        elif resource == "reviews" and type(subject) is int and subject > 0:
            path = f"/pulls/{subject}/reviews"
        elif (resource == "review_comments" and isinstance(subject, tuple) and len(subject) == 2
              and all(type(part) is int and part > 0 for part in subject)):
            path = f"/pulls/{subject[0]}/reviews/{subject[1]}/comments"
        else:
            raise ValueError("invalid archive resource or subject")
        if type(page) is not int or page < 1:
            raise ValueError("invalid archive page")
        if resource == "review_comments" and self.binding.kind == "gitea":
            # This Gitea endpoint returns a single collection without pagination.
            if page != 1:
                raise ValueError("Gitea review comments do not support pagination")
            rows, link = self._request(path)
            if link or not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                raise ForgeError("invalid_response")
            return rows, False
        size = "per_page" if self.binding.kind == "github" else "limit"
        query = {"page": page, size: 20}
        if resource in {"issues", "pulls"}:
            query["state"] = "all"
        rows, link = self._request(path + "?" + urlencode(query))
        if not isinstance(rows, list) or len(rows) > 20 or any(not isinstance(row, dict) for row in rows):
            raise ForgeError("invalid_response")
        more = bool(re.search(r'\brel\s*=\s*"next"', link)) if link else (
            self.binding.kind == "gitea" and len(rows) == 20)
        return rows, more

    def set_status_once(self, sha, context, state, description):
        self._require_credential()
        if (not _sha(sha) or not isinstance(context, str) or not 1 <= len(context) <= 100
                or state not in {"pending", "success", "failure", "error"}
                or not isinstance(description, str) or len(description) > 140):
            raise ValueError("invalid commit status")
        # Gitea's CreateStatusOption takes state; CommitStatus returns status.
        raw, _ = self._request(f"/statuses/{sha}", {"state": state, "context": context, "description": description})
        result = self._commit_status(raw, outcome="unknown")
        if (result.context, result.state, result.description) != (context, state, description):
            raise ForgeError("invalid_response", outcome="unknown")
        return result

    def _require_credential(self):
        if self._credential is None:
            raise ForgeError("credential_required")

    def _commit_status(self, data, *, outcome="not_sent"):
        row = _fields(data)
        state = row.get("state" if self.binding.kind == "github" else "status")
        creator = _fields(row.get("creator")).get("login")
        description = row.get("description")
        if (not isinstance(row.get("context"), str) or description is not None and not isinstance(description, str)
                or not isinstance(state, str)):
            raise ForgeError("invalid_response", outcome=outcome)
        return CommitStatus(row["context"], state, description or "", creator if isinstance(creator, str) else None)

    def test_candidate(self, number, base_branch):
        """Read a GitHub preview snapshot. Callers still gate actions on freshness and receipts."""
        if self.binding.kind != "github":
            raise ForgeError("capability_unavailable")
        if type(number) is not int or number <= 0 or not _branch(base_branch):
            raise ValueError("invalid pull request or base branch")

        deadline = time.monotonic() + REQUEST_BUDGET_SECONDS
        pull, _ = self._request(f"/pulls/{number}", deadline=deadline)
        repo = self.binding.repository
        pull = _fields(pull)
        head = _fields(pull.get("head"))
        base = _fields(pull.get("base"))
        head_branch = head.get("ref")
        head_sha, base_sha, merge_sha = head.get("sha"), base.get("sha"), pull.get("merge_commit_sha")
        if (pull.get("number") != number or pull.get("state") != "open" or pull.get("merged") is not False
                or pull.get("mergeable") is not True or base.get("ref") != base_branch
                or not _branch(head_branch)
                or any(_fields(side.get("repo")).get("full_name") != repo for side in (head, base))
                or not all(_sha(value) for value in (head_sha, base_sha, merge_sha))):
            raise ForgeError("candidate_unavailable")
        commit, _ = self._request(f"/git/commits/{merge_sha}", deadline=deadline)
        commit = _fields(commit)
        parents = commit.get("parents")
        tree = _fields(commit.get("tree")).get("sha")
        if (commit.get("sha") != merge_sha or not _sha(tree) or not isinstance(parents, list)
                or [_fields(parent).get("sha") for parent in parents] != [base_sha, head_sha]):
            raise ForgeError("candidate_unavailable")
        self._verify_candidate_ref(head_branch, head_sha, deadline)
        self._verify_candidate_ref(base_branch, base_sha, deadline)
        return TestCandidate((self.binding.instance, repo, "pull", number), head_sha, base_sha, merge_sha, tree)

    def gitea_pull_parents(self, number, base_branch):
        """Authorize no writes; resolve what MacCI must fetch and test locally."""
        if self.binding.kind != "gitea":
            raise ForgeError("capability_unavailable")
        if type(number) is not int or number <= 0 or not _branch(base_branch):
            raise ValueError("invalid pull request or base branch")
        deadline = time.monotonic() + REQUEST_BUDGET_SECONDS
        raw, _ = self._request(f"/pulls/{number}", deadline=deadline)
        pull = _fields(raw)
        head, base = (_fields(pull.get(side)) for side in ("head", "base"))
        repo = self.binding.repository
        if (type(pull.get("number")) is not int or pull["number"] != number
                or pull.get("state") != "open" or pull.get("merged") is not False
                or pull.get("draft") is not False or pull.get("mergeable") is not True
                or base.get("ref") != base_branch or not _branch(head.get("ref"))
                or head["ref"] == base_branch or not _sha(head.get("sha"))
                or any(_fields(side.get("repo")).get("full_name") != repo for side in (head, base))):
            raise ForgeError("candidate_unavailable")
        # The PR's base SHA may lag the target branch. Use the actual current
        # target, and let MacCI revalidate both fetched parents before testing.
        try:
            base_sha = self.archive_branch(base_branch, deadline=deadline)
            head_sha = self.archive_branch(head["ref"], deadline=deadline)
        except ForgeError as error:
            if error.code == "not_found":
                raise ForgeError("candidate_changed") from None
            raise
        if head_sha != head["sha"]:
            raise ForgeError("candidate_changed")
        if head_sha == base_sha:
            raise ForgeError("candidate_unavailable")
        return GiteaPullParents((self.binding.instance, repo, "pull", number), head["ref"], base_branch,
                                head_sha, base_sha)

    def _verify_candidate_ref(self, branch, sha, deadline):
        try:
            current, _ = self._request("/git/ref/heads/" + quote(branch, safe="/"), deadline=deadline)
        except ForgeError as error:
            if error.code == "not_found":
                raise ForgeError("candidate_changed") from None
            raise
        current = _fields(current)
        ref = _fields(current.get("object"))
        if current.get("ref") != "refs/heads/" + branch or ref.get("type") != "commit" or ref.get("sha") != sha:
            raise ForgeError("candidate_changed")

    def _issue(self, row, *, outcome="not_sent"):
        if (not isinstance(row, dict) or type(row.get("number")) is not int or row["number"] <= 0
                or not isinstance(row.get("title"), str) or row.get("state") not in {"open", "closed"}
                or row.get("body") is not None and not isinstance(row["body"], str)):
            raise ForgeError("invalid_response", outcome=outcome)
        number = row["number"]
        repo = self.binding.repository
        user = row.get("user")
        author = user.get("login") if isinstance(user, dict) else None
        return Issue((self.binding.instance, repo, "issue", number),
                     f"{self.binding.web_origin}/{repo}/issues/{number}", row["title"],
                     row.get("body") or "", author if isinstance(author, str) else None, row["state"])

    def _request(self, suffix, data=None, *, deadline=None):
        write = data is not None
        if deadline is None:
            deadline = time.monotonic() + REQUEST_BUDGET_SECONDS
        attempts = 1 if write else 3
        for attempt in range(attempts):
            if time.monotonic() >= deadline:
                raise ForgeError("timeout")
            req = Request(self.binding.api_origin + "/repos/" + self.binding.repository + suffix,
                          method="POST" if write else "GET",
                          data=json.dumps(data).encode() if write else None,
                          headers={"Accept": "application/json", "Content-Type": "application/json",
                                   "User-Agent": "web-app-init-base-env"})
            if self._credential is not None:
                scheme = "Bearer" if self.binding.kind == "github" else "token"
                req.add_unredirected_header("Authorization", f"{scheme} {self._credential.token}")
            try:
                result = self._open(req, deadline)
                if not write and time.monotonic() >= deadline:
                    raise ForgeError("timeout")
                return result
            except ForgeError as error:
                if attempt + 1 == attempts or error.code not in {
                    "dns", "connect", "transport", "timeout", "upstream", "rate_limited",
                }:
                    raise
                delay = max(0.2 * (2 ** attempt) + random.uniform(0, 0.1),
                            (error.retry_at or 0) - time.time())
                if time.monotonic() + delay >= deadline:
                    raise
                time.sleep(delay)

    def _open(self, req, deadline):
        write = req.get_method() == "POST"
        unknown = "unknown" if write else "not_sent"

        def connect(outbound):
            timeout = min(SOCKET_TIMEOUT_SECONDS, deadline - time.monotonic())
            if timeout <= 0:
                raise ForgeError("timeout")
            return self._opener.open(outbound, timeout=timeout)

        try:
            connection = (open_github(req, connect, consumer=self._consumer, critical=self._critical)
                          if self.binding.kind == "github" else connect(req))
            with connection as response:
                if response.status != (201 if write else 200):
                    raise ForgeError("invalid_response", status=response.status, outcome=unknown)
                encoded = response.read(MAX_RESPONSE + 1)
                length = response.headers.get("Content-Length")
                if (len(encoded) > MAX_RESPONSE or length is not None and (
                    not re.fullmatch(r"[0-9]{1,7}", length) or int(length) != len(encoded)
                )):
                    raise ForgeError("invalid_response", status=response.status, outcome=unknown)
                return json.loads(encoded), response.headers.get("Link", "")
        except BudgetDeferred as error:
            raise ForgeError("budget_deferred", retry_at=error.retry_at) from None
        except HTTPError as error:
            try:
                raise self._http_error(error, unknown) from None
            finally:
                error.close()
        except (OSError, HTTPException) as error:
            reason = error.reason if isinstance(error, URLError) else error
            if isinstance(reason, ssl.SSLCertVerificationError):
                raise ForgeError("tls") from None
            if isinstance(reason, ssl.SSLError):
                raise ForgeError("tls", outcome=unknown) from None
            if isinstance(reason, socket.gaierror):
                raise ForgeError("dns") from None
            if isinstance(reason, ConnectionRefusedError):
                raise ForgeError("connect") from None
            if isinstance(reason, TimeoutError):
                raise ForgeError("timeout", outcome=unknown) from None
            raise ForgeError("transport", outcome=unknown) from None
        except (ValueError, RecursionError):
            raise ForgeError("invalid_response", outcome=unknown) from None

    def _http_error(self, error, unknown):
        status = error.code
        now = int(time.time())
        if self.binding.kind == "github":
            retry_at = classify(status, error.headers, now=now).get("retry_at")
        else:
            delay = seconds(error.headers.get("Retry-After"), now)
            retry_at = now + delay if delay is not None else None
        if status == 429 or status == 403 and retry_at is not None:
            return ForgeError("rate_limited", status=status, retry_at=retry_at, outcome="rejected")
        if 500 <= status <= 599 or status == 408:
            return ForgeError("upstream", status=status, retry_at=retry_at, outcome=unknown)
        if 300 <= status <= 399:
            return ForgeError("redirect", status=status, outcome=unknown)
        code = {401: "authentication", 403: "permission", 404: "not_found", 409: "conflict"}.get(status, "rejected")
        return ForgeError(code, status=status, outcome="rejected")
