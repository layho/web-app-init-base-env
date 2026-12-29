"""Trusted base-only preview merge coordinator; separate from Docker tests.

No main publishing, arbitrary repository/branch arguments, or forced push.
Owner-authored same-repository PRs with exact successful MacCI receipts may advance Preview.
An explicit loopback isolated drill can read one pinned Gitea Actions receipt instead.
Main acceptance and publication are separate.
"""
import argparse
import base64
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import signal
import sqlite3
import subprocess
import sys
import time
from tempfile import TemporaryDirectory
from urllib.request import Request, build_opener, HTTPRedirectHandler, ProxyHandler
from urllib.parse import quote, urlsplit
from urllib.error import HTTPError, URLError

REPO = "layho/web-app-init-base-env"
OWNER = "layho"
# Restricted CI identities may author Preview PRs. The PR still needs an exact
# Gitea Actions receipt for the deterministic merge; authorship alone is not
# merge authority. Configured on the host, never inferred from GitHub fields.
TRUSTED_PR_AUTHORS = frozenset(
    name.strip() for name in os.getenv("MACCI_TRUSTED_PR_AUTHORS", "basepreview-agent").split(",")
    if name.strip()
) | {OWNER}
TARGET = "refs/heads/preview"
REMOTE = "git@github.com:layho/web-app-init-base-env.git"
# The isolated drill is a second opt-in on top of the loopback forge. Production
# launchd sets neither variable. The repository and origin cannot be redirected.
ISOLATED_ORIGIN = "http://127.0.0.1:3000"
ISOLATED_REPO = "layho/v080-gitea-contract-test"
FOUNDATION_REPO = "layho/web-app-init-base-env"
# Production Gitea never reads the GitHub credential. Missing file blocks.
GITEA_TOKEN = Path.home() / ".config/v080-gitea/token"
ISOLATED_PREVIEW_DEFAULT = "c4-macci-full-base"
ISOLATED_MAIN_DEFAULT = "c4-macci-full-main"
# Explicit loopback repos only. The foundation repo uses its real branch names.
_ISOLATED_REPOS = {
    ISOLATED_REPO: (ISOLATED_PREVIEW_DEFAULT, ISOLATED_MAIN_DEFAULT),
    FOUNDATION_REPO: ("preview", "main"),
}
ACTIONS_CONTEXT = "delivery-ci/exact-candidate"
ACTIONS_JOB = "exact-candidate"
# sha256 of .gitea/workflows/delivery-ci.yml.
# Prepare and receipt use v080-ci-container. exact-candidate uses v080-ci-offline.
TRUSTED_WORKFLOW_SHA256 = "87522d088cd40f5f0806a5d9cfc59c27b046a454480b23d653a96e3373ebb4d7"
_WORKFLOW_FILE = ".gitea/workflows/delivery-ci.yml"
_REF_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,100}\Z")
# Gitea 28.4 keeps the draft flag false. #504 marks those pulls with a title prefix.
_GITEA_DRAFT_TITLE = re.compile(r"(?i)^(?:draft|wip)\b")
_RUN_PATH = re.compile(
    r"delivery-ci\.yml@(refs/(?:heads/[A-Za-z0-9][A-Za-z0-9._/-]{0,100}|pull/[1-9][0-9]{0,8}/head))\Z")
_ACTIONS_DESCRIPTION = re.compile(
    r"run=([1-9][0-9]{0,11}) job=exact-candidate "
    r"head=([0-9a-f]{40}) base=([0-9a-f]{40}) merge=([0-9a-f]{40}) tree=([0-9a-f]{40})\Z")
_ASKPASS_DIR = None
ROOT = Path.home() / ".local/share/macmini-pr-tests"
SHA = re.compile(r"[0-9a-f]{40}\Z")
CONTEXT = "macmini/isolated-tests-v1"
MARKER = "[BASE_PREVIEW_REVIEW] "
PREVIEW_TARGET_CONFIG = Path("/etc/basepreview/macci-target.json")
DEPLOYMENT_FAILURES = {"update_test_build_failed", "update_restart_failed",
                       "update_dependencies_failed", "host_test_failed",
                       "frontend_build_failed"}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def valid(value):
    return isinstance(value, str) and SHA.fullmatch(value) is not None


def _safe_ref(value):
    return (isinstance(value, str) and _REF_NAME.fullmatch(value) is not None
            and ".." not in value and "//" not in value and "@" not in value
            and not value.endswith(".lock"))


def isolated_repo():
    repo = os.environ.get("MACCI_ISOLATED_REPO", "")
    if repo not in _ISOLATED_REPOS:
        return None
    return repo


def forge_mode():
    """Return github, isolated, or foundation. A partial pair raises before any write."""
    api = os.environ.get("MACCI_FORGE_API", "")
    repo = os.environ.get("MACCI_ISOLATED_REPO", "")
    if api == "" and repo == "":
        return "github"
    if api != ISOLATED_ORIGIN or repo not in _ISOLATED_REPOS:
        raise ValueError("incomplete forge configuration")
    try:
        from runner import forge_target
        kind, origin = forge_target()
    except (ImportError, ValueError, OSError) as exc:
        raise ValueError("incomplete forge configuration") from exc
    if kind != "gitea" or origin != ISOLATED_ORIGIN + "/api/v1":
        raise ValueError("incomplete forge configuration")
    if repo == FOUNDATION_REPO:
        preview = os.environ.get("MACCI_ISOLATED_PREVIEW", "")
        main_ref = os.environ.get("MACCI_ISOLATED_MAIN", "")
        if preview not in {"", "preview"} or main_ref not in {"", "main"}:
            raise ValueError("foundation ref is fixed")
        return "foundation"
    return "isolated"


def isolated_drill():
    """True only for the contract fixture. The production repository is not this drill."""
    try:
        return forge_mode() == "isolated"
    except ValueError:
        return False


def foundation_gitea():
    try:
        return forge_mode() == "foundation"
    except ValueError:
        return False


def gitea_transport():
    try:
        return forge_mode() in {"isolated", "foundation"}
    except ValueError:
        return False


def _isolated_ref(env_name, default):
    raw = os.environ.get(env_name, "") or default
    if not _safe_ref(raw):
        raise ValueError("invalid isolated ref")
    return raw


def branch_name(name):
    """GitHub keeps main and preview. The isolated drill maps those roles onto its refs."""
    if name not in {"main", "preview"}:
        raise ValueError("Unexpected branch")
    if forge_mode() != "isolated":
        return name
    preview_default, main_default = _ISOLATED_REPOS[ISOLATED_REPO]
    if name == "preview":
        return _isolated_ref("MACCI_ISOLATED_PREVIEW", preview_default)
    return _isolated_ref("MACCI_ISOLATED_MAIN", main_default)


def active_repo():
    if forge_mode() == "github":
        return REPO
    return isolated_repo()


def remote_url():
    if forge_mode() == "github":
        return REMOTE
    return ISOLATED_ORIGIN + "/" + isolated_repo() + ".git"


def target_ref():
    return "refs/heads/" + branch_name("preview")


def preview_target():
    """Read the root-pinned Preview target and its cross-UID receipt channel."""
    try:
        parent = PREVIEW_TARGET_CONFIG.parent.resolve(strict=True)
        for directory in (parent, *parent.parents):
            info = directory.stat()
            if info.st_uid != 0 or info.st_mode & 0o022:
                raise ValueError("Unsafe Preview target directory")
        fd = os.open(parent / PREVIEW_TARGET_CONFIG.name,
                     os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0
                    or info.st_nlink != 1 or info.st_mode & 0o222 or info.st_size > 4096):
                raise ValueError("Unsafe Preview target file")
            raw = stream.read(4097)
    except (OSError, ValueError):
        return None
    if len(raw) > 4096:
        return None
    try:
        data = json.loads(raw)
    except (UnicodeError, ValueError):
        return None
    required = {"schema", "repository", "environment", "host_id", "service_uid",
                "reader_uid", "checkout", "evidence_dir", "result_dir"}
    if (not isinstance(data, dict) or set(data) != required
            or type(data["schema"]) is not int or data["schema"] != 1
            or data["repository"] != REPO or data["environment"] != "preview"
            or not isinstance(data["host_id"], str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}", data["host_id"])
            or type(data["service_uid"]) is not int or data["service_uid"] <= 0
            or type(data["reader_uid"]) is not int or data["reader_uid"] != os.getuid()
            or any(not isinstance(data[field], str) or not data[field].startswith("/")
                   or ".." in Path(data[field]).parts or str(Path(data[field])) != data[field]
                   for field in ("checkout", "evidence_dir", "result_dir"))):
        return None
    try:
        fd = os.open(parent / "host-id", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1
                    or info.st_mode & 0o222 or not 1 <= info.st_size <= 97
                    or stream.read(98).decode("ascii").strip() != data["host_id"]):
                return None
    except (OSError, ValueError):
        return None
    try:
        evidence = Path(data["evidence_dir"])
        if evidence.resolve(strict=True) != evidence:
            return None
        info = evidence.lstat()
    except OSError:
        return None
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != data["service_uid"]
            or info.st_mode & 0o022):
        return None
    try:
        results = Path(data["result_dir"])
        if results.resolve(strict=True) != results:
            return None
        result_info = results.lstat()
    except OSError:
        return None
    if (not stat.S_ISDIR(result_info.st_mode) or result_info.st_uid != data["reader_uid"]
            or result_info.st_mode & 0o022):
        return None
    return data


def preview_deployment_events(raw):
    """Parse only complete update attempts from the dedicated Preview channel."""
    attempt = None
    reports = []
    for line in raw.splitlines():
        cols = line.split("\t")
        if len(cols) < 3:
            continue
        stamp, code, sha = cols[:3]
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", stamp) or not valid(sha):
            continue
        if code == "update_started":
            attempt = {"started": stamp, "previous": sha, "candidate": None,
                       "rollback": "unknown", "failures": []}
        elif attempt is not None:
            if code == "update_candidate":
                attempt["candidate"] = sha
            elif code == "rollback_ok" and sha == attempt["previous"]:
                attempt["rollback"] = "ok"
            elif code == "rollback_failed" and sha == attempt["candidate"]:
                attempt["rollback"] = "failed"
            elif code in DEPLOYMENT_FAILURES | {"update_ok", "update_schema_failed",
                                                 "update_preflight_failed", "install_failed"} and sha == attempt["candidate"]:
                detail = cols[3] if len(cols) == 4 and cols[3] in {"host_test_failed", "frontend_build_failed"} else ""
                reports.append({**attempt, "finished": stamp, "code": code, "detail": detail})
                attempt = None
            elif code in {"update_no_change", "update_held"}:
                attempt = None
    return reports


def _sibling(name):
    try:
        return __import__(name)
    except ImportError:
        folder = str(Path(__file__).resolve().parent)
        if folder not in sys.path:
            sys.path.append(folder)
        return __import__(name)


def api(token, path):
    from runner import gitea_api
    if forge_mode() != "github":
        return gitea_api(token, ISOLATED_ORIGIN + "/api/v1", "/repos/" + active_repo() + path)
    url = "https://api.github.com/repos/" + REPO + path
    headers = {"Authorization": "Bearer " + token,
               "Accept": "application/vnd.github+json", "User-Agent": "macci-preview-merge"}
    cache = None
    if os.getenv("BASE_GITHUB_BUDGET_ENABLED") != "true":
        reads = _sibling("github_read_cache")
        cache = reads.GitHubGetCache(ROOT)
        hit = cache.lookup(url, token)
        if hit is not None and hit["fresh"] and reads.allows_ttl(url):
            return hit["payload"]
        if hit is not None and hit["etag"]:
            headers["If-None-Match"] = hit["etag"]
    request = Request(url, headers=headers)
    opener = build_opener(ProxyHandler({}), NoRedirect())
    with github_open(request, lambda outbound: opener.open(outbound, timeout=20)) as response:
        if cache is None:
            return json.load(response)
        return _sibling("github_read_cache").consume(response, cache, url, token)


def github_open(outbound, opener):
    if __package__:
        from .runner import github_proxy
    else:
        from runner import github_proxy
    if os.getenv("BASE_GITHUB_BUDGET_ENABLED") != "true":
        outbound.set_proxy(urlsplit(github_proxy()).netloc, "http")
        outbound.add_unredirected_header("Host", urlsplit(outbound.full_url).netloc)
        return opener(outbound)
    if __package__:
        from .runner import github_open as budget_open
    else:
        from runner import github_open as budget_open
    return budget_open(outbound, opener)


def _same_repo(pr, repo):
    base = (pr.get("base") or {}).get("repo") or {}
    head = (pr.get("head") or {}).get("repo") or {}
    return base.get("full_name") == repo and head.get("full_name") == repo


def _gitea_title_draft(pr):
    """True when a Gitea pull uses the Draft/WIP title that #504 treats as draft."""
    title = pr.get("title") if isinstance(pr, dict) else None
    return isinstance(title, str) and _GITEA_DRAFT_TITLE.match(title.strip()) is not None


def _isolated_eligible(pr):
    """Gitea omits GitHub merge and association fields. Do not treat that as owner proof."""
    if not gitea_transport() or not isinstance(pr, dict):
        return False
    preview = branch_name("preview")
    return (pr.get("state") == "open" and pr.get("draft") is False
            and not _gitea_title_draft(pr)
            and pr.get("mergeable") is True
            and (pr.get("user") or {}).get("login") in TRUSTED_PR_AUTHORS
            and (pr.get("base") or {}).get("ref") == preview
            and _same_repo(pr, active_repo())
            and type(pr.get("number")) is int and pr["number"] > 0
            and all(valid((pr.get(side) or {}).get("sha")) for side in ("head", "base")))


def eligible(pr):
    try:
        mode = forge_mode()
    except ValueError:
        return False
    if mode != "github":
        return _isolated_eligible(pr)
    return (pr.get("state") == "open" and not pr.get("draft")
            and pr.get("mergeable") is True and pr.get("mergeable_state") in {"clean", "unstable"}
            and pr.get("author_association") == "OWNER"
            and pr.get("user", {}).get("login") == OWNER
            and pr.get("base", {}).get("ref") == "preview"
            and pr.get("base", {}).get("repo", {}).get("full_name") == REPO
            and (pr.get("head", {}).get("repo") or {}).get("full_name") == REPO
            and type(pr.get("number")) is int and pr["number"] > 0
            and all(valid(pr.get(side, {}).get("sha")) for side in ("head", "base"))
            and valid(pr.get("merge_commit_sha")))


def review(comments, head):
    """Newest exact-head owner authorization or revocation wins."""
    for comment in sorted(comments, key=lambda c: c["id"], reverse=True):
        if comment.get("author_association") != "OWNER" or comment.get("user", {}).get("login") != OWNER:
            continue
        body = comment.get("body") or ""
        if not body.startswith(MARKER) or "\n" in body:
            continue
        try:
            data = json.loads(body[len(MARKER):])
        except ValueError:
            continue
        if not isinstance(data, dict) or data.get("head") != head:
            continue
        if set(data) != {"schema", "head", "decision", "requires_ancestor"} or data.get("schema") != 1:
            return None
        if data.get("decision") != "approved" or not valid(data.get("requires_ancestor")):
            return None
        return data["requires_ancestor"]
    return None


def owner_decision_present(comments, head):
    """A recorded exact-head owner decision takes precedence over delegation."""
    for item in comments:
        if item.get("author_association") != "OWNER" or (item.get("user") or {}).get("login") != OWNER:
            continue
        body = item.get("body") or ""
        if not body.startswith(MARKER):
            continue
        try:
            data = json.loads(body[len(MARKER):])
        except ValueError:
            continue
        if isinstance(data, dict) and data.get("head") == head:
            return True
    return False


AUTO_POLICY = Path("/usr/local/etc/macmini-pr-tests/preview-auto-paths.json")


def automatic_paths():
    """Explicit operator opt-in, outside the candidate and its writable home."""
    for directory in (Path("/usr/local"), AUTO_POLICY.parent.parent, AUTO_POLICY.parent):
        try:
            info = directory.lstat()
        except FileNotFoundError:
            return frozenset()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError("Unsafe automatic policy directory")
    try:
        fd = os.open(AUTO_POLICY, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return frozenset()
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o222 or info.st_size > 8192:
            raise ValueError("Unsafe automatic policy")
        data = json.loads(stream.read(8193))
    if not isinstance(data, dict) or set(data) != {"schema", "paths"} or type(data["schema"]) is not int or data["schema"] != 1:
        raise ValueError("Invalid automatic policy")
    paths = data["paths"]
    if not isinstance(paths, list) or len(paths) > 100 or any(not isinstance(p, str) or not safe_auto_path(p) for p in paths):
        raise ValueError("Invalid automatic path list")
    return frozenset(paths)


def safe_auto_path(path):
    # Deliberately narrow first rollout: documentation and presentation-only
    # styles. No scripts, dependencies, tests, authentication, or host runtime.
    return bool(re.fullmatch(r"(?:docs/[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*\.md|frontend/src/[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*\.css)", path))


def automatic_diff_allowed(folder, base, merge, allowed):
    if not allowed:
        return False
    # Exact tested merge tree against its first parent, including renames,
    # symlinks, mode changes and deletions. Only ordinary modified blobs.
    raw = git(folder, "diff-tree", "--no-commit-id", "--raw", "-r", "--no-renames",
              "--no-abbrev", base, merge)
    if not raw:
        return False
    for line in raw.splitlines():
        match = re.fullmatch(r":100644 100644 [0-9a-f]{40} [0-9a-f]{40} M\t([^\t]+)", line)
        if not match or match.group(1) not in allowed or not safe_auto_path(match.group(1)):
            return False
    return True


def commit_status_state(row):
    """GitHub returns state. Gitea 28.4.0 returns that same value as status."""
    if not isinstance(row, dict):
        return None
    if "state" in row:
        return row.get("state")
    return row.get("status")


def branch_commit_sha(branch):
    """GitHub branch commits use sha. Gitea 28.4.0 uses id."""
    commit = branch["commit"] if isinstance(branch, dict) else None
    if isinstance(commit, dict):
        if "sha" in commit:
            return commit["sha"]
        if isinstance(commit.get("id"), str):
            return commit["id"]
    raise KeyError("sha")


def test_receipt_reason(statuses, head, base, merge):
    """Check the newest raw MacCI status, never an advisory CI success."""
    if not all(valid(x) for x in (head, base, merge)):
        return "test_candidate_invalid"
    if not isinstance(statuses, list) or any(not isinstance(row, dict) for row in statuses):
        return "test_status_response_invalid"
    latest = next((row for row in statuses if row.get("context") == CONTEXT), None)
    if latest is None:
        return "test_receipt_missing"
    creator = latest.get("creator")
    if not isinstance(creator, dict) or not isinstance(creator.get("login"), str) or not creator["login"]:
        return "test_receipt_creator_missing"
    if creator["login"] != OWNER:
        return "test_receipt_creator_untrusted"
    if commit_status_state(latest) != "success":
        return "test_receipt_not_success"
    if latest.get("description") != f"base={base} merge={merge} passed":
        return "test_receipt_candidate_mismatch"
    return None


def tested(statuses, head, base, merge):
    return test_receipt_reason(statuses, head, base, merge) is None


def _actions_creator_ok(creator):
    """A missing Gitea login is not a MacCI identity. A present login must still be the owner."""
    if creator is None:
        return True
    if not isinstance(creator, dict):
        return False
    login = creator.get("login")
    if login is None:
        return True
    return login == OWNER


def _workflow_pinned(token, commit):
    if not valid(commit):
        return False
    payload = api(token, "/contents/" + _WORKFLOW_FILE + "?ref=" + quote(commit, safe=""))
    if not isinstance(payload, dict) or payload.get("encoding") != "base64":
        return False
    encoded = payload.get("content")
    if not isinstance(encoded, str) or len(encoded) > 200_000:
        return False
    try:
        raw = base64.b64decode(encoded, validate=False)
    except (ValueError, TypeError):
        return False
    if len(raw) > 100_000:
        return False
    return hashlib.sha256(raw).hexdigest() == TRUSTED_WORKFLOW_SHA256


def _resolved_ref_sha(token, ref):
    """The workflow ref must name one commit. A prefix list is not a pin."""
    if not isinstance(ref, str) or not ref.startswith("refs/") or not _safe_ref(ref[5:]):
        return None
    payload = api(token, "/git/refs/" + ref[len("refs/"):])
    rows = payload if isinstance(payload, list) else [payload]
    if len(rows) != 1 or not isinstance(rows[0], dict) or rows[0].get("ref") != ref:
        return None
    obj = rows[0].get("object")
    if not isinstance(obj, dict) or obj.get("type") != "commit" or not valid(obj.get("sha")):
        return None
    return obj["sha"]


def _trusted_actions_run(token, run_id, head):
    run = api(token, f"/actions/runs/{run_id}")
    if (not isinstance(run, dict) or run.get("id") != run_id
            or run.get("status") != "completed" or run.get("conclusion") != "success"
            or run.get("head_sha") != head or run.get("event") not in {"pull_request", "push"}):
        return "actions_run_untrusted"
    matched = _RUN_PATH.fullmatch(run.get("path") or "")
    if matched is None or _resolved_ref_sha(token, matched.group(1)) != head:
        return "actions_workflow_untrusted"
    if not _workflow_pinned(token, head):
        return "actions_workflow_untrusted"
    jobs = api(token, f"/actions/runs/{run_id}/jobs")
    if not isinstance(jobs, dict) or type(jobs.get("total_count")) is not int:
        return "actions_job_untrusted"
    rows = jobs.get("jobs")
    if (not isinstance(rows, list) or jobs["total_count"] != len(rows) or not rows
            or any(not isinstance(item, dict) or item.get("status") != "completed"
                   or item.get("conclusion") != "success" for item in rows)):
        return "actions_job_untrusted"
    named = [item for item in rows if item.get("name") == ACTIONS_JOB]
    if len(named) != 1 or named[0].get("head_sha") != head:
        return "actions_job_untrusted"
    return None


def actions_receipt_reason(statuses, head, base, merge, tree, token):
    """Accept only the newest exact Actions status, then re-read the run and workflow bytes."""
    if not gitea_transport():
        return "actions_receipt_missing"
    if not all(valid(value) for value in (head, base, merge, tree)):
        return "test_candidate_invalid"
    if not isinstance(statuses, list) or any(not isinstance(row, dict) for row in statuses):
        return "test_status_response_invalid"
    rows = [row for row in statuses if row.get("context") == ACTIONS_CONTEXT]
    if not rows:
        return "actions_receipt_missing"
    latest = max(rows, key=lambda row: row.get("id") if type(row.get("id")) is int else -1)
    if type(latest.get("id")) is not int:
        return "actions_receipt_missing"
    if not _actions_creator_ok(latest.get("creator")):
        return "actions_creator_untrusted"
    if commit_status_state(latest) != "success":
        return "actions_receipt_not_success"
    match = _ACTIONS_DESCRIPTION.fullmatch(latest.get("description") or "")
    if match is None or match.groups()[1:] != (head, base, merge, tree):
        return "actions_receipt_candidate_mismatch"
    return _trusted_actions_run(token, int(match.group(1)), head)


def commit_parent_shas(commit):
    parents = commit.get("parents") if isinstance(commit, dict) else None
    if not isinstance(parents, list):
        return None
    shas = []
    for parent in parents:
        sha = parent.get("sha") if isinstance(parent, dict) else None
        if not valid(sha):
            return None
        shas.append(sha)
    return shas


def commit_tree_sha(commit):
    """GitHub puts tree on the commit. Gitea 28.4.0 nests it under commit."""
    if not isinstance(commit, dict):
        return None
    tree = commit.get("tree")
    if isinstance(tree, dict) and valid(tree.get("sha")):
        return tree["sha"]
    inner = commit.get("commit")
    if isinstance(inner, dict):
        tree = inner.get("tree")
        if isinstance(tree, dict) and valid(tree.get("sha")):
            return tree["sha"]
        if valid(tree):
            return tree
    return None


def _merge_base_sha(compared):
    if not isinstance(compared, dict):
        return None
    commit = compared.get("merge_base_commit")
    if not isinstance(commit, dict):
        return None
    sha = commit.get("sha")
    return sha if valid(sha) else None


def _preview_contains(token, candidate):
    """True when this commit is the Preview tip or an ancestor of that tip.

    Acceptance of A stays publishable after B enters Preview. The check does
    not move Preview and does not substitute the later tip for A.
    """
    if not valid(candidate):
        return False
    tip = branch_commit_sha(api(token, "/branches/" + branch_name("preview")))
    if not valid(tip):
        return False
    if tip == candidate:
        return True
    try:
        if gitea_transport():
            # Gitea's compare response exposes `total_commits` and `commits`,
            # but not GitHub's `merge_base_commit`. Ask in reverse order: when
            # candidate is an ancestor of tip, tip...candidate has no commits.
            compared = api(token, "/compare/" + tip + "..." + candidate)
            commits = compared.get("commits") if isinstance(compared, dict) else None
            total = compared.get("total_commits") if isinstance(compared, dict) else None
            return type(total) is int and total == 0 and isinstance(commits, list) and not commits
        compared = api(token, "/compare/" + candidate + "..." + tip)
    except (OSError, ValueError):
        return False
    return _merge_base_sha(compared) == candidate


def _isolated_pr_integrated(token, candidate, head):
    """The tested head still has a Preview PR. A stale forge merge SHA does not count."""
    preview = branch_name("preview")
    found = []
    for state in ("open", "closed"):
        found.extend(all_pages(token, f"/pulls?state={state}&base={preview}"))
    for pr in found:
        if not isinstance(pr, dict):
            continue
        if (pr.get("head") or {}).get("sha") != head or (pr.get("base") or {}).get("ref") != preview:
            continue
        if not _same_repo(pr, active_repo()):
            continue
        # Foundation Preview is advanced by a direct tested push, not a forge
        # merge, so delivered PRs are normally left open. A PR that was closed
        # after delivery is still valid integration evidence here: the caller
        # has already verified that this candidate is contained in Preview and
        # that the exact Actions receipt and tree match this head.
        recorded = pr.get("merge_commit_sha")
        if pr.get("merged") is True and valid(recorded) and recorded != candidate:
            continue
        if pr.get("merged") is True or pr.get("state") in {"open", "closed"}:
            return True
    return False


def isolated_publish_evidence(token, data):
    """Re-check the isolated candidate after Preview holds it. A status claim is not enough."""
    if not gitea_transport():
        return False
    candidate = data["candidate_sha"]
    parents = [data["test_base"], data["test_head"]]
    for sha in (candidate, data["tested_merge"]):
        commit = api(token, "/git/commits/" + sha)
        if commit_parent_shas(commit) != parents or commit_tree_sha(commit) != data["tree"]:
            return False
    statuses = all_pages(token, "/commits/" + data["test_head"] + "/statuses")
    if actions_receipt_reason(statuses, data["test_head"], data["test_base"],
                              data["tested_merge"], data["tree"], token) is not None:
        return False
    if not _preview_contains(token, candidate):
        return False
    return _isolated_pr_integrated(token, candidate, data["test_head"])


def _isolated_merge(number, preview, base, head, release=None):
    """Rebuild the pair locally. The forge's claimed merge object is not evidence."""
    with TemporaryDirectory(prefix="macci-isolated-") as folder:
        git(folder, "init", "--bare")
        git(folder, "fetch", "--no-tags", remote_url(),
            f"refs/heads/{preview}:refs/macci/base",
            f"refs/pull/{number}/head:refs/macci/head")
        if (git(folder, "rev-parse", "refs/macci/base") != base
                or git(folder, "rev-parse", "refs/macci/head") != head):
            return None
        merge = _sibling("merge_refresh").deterministic_merge(folder, base, head, release=release)
        if not valid(merge):
            return None
        tree = git(folder, "rev-parse", merge + "^{tree}")
        if not valid(tree):
            return None
        return merge, tree


def _candidate_refresh_dir():
    """One durable claim per pull, head and Preview base. Tests can redirect it."""
    override = os.getenv("MACCI_CANDIDATE_REFRESH_DIR", "").strip()
    path = Path(override) if override else ROOT / "candidate-refresh"
    if not path.is_absolute():
        raise ValueError("unsafe candidate refresh directory")
    return path


def _claim_candidate_refresh(number, head, base):
    if type(number) is not int or number <= 0 or not valid(head) or not valid(base):
        return None
    folder = _candidate_refresh_dir()
    if folder.is_symlink():
        return None
    folder.mkdir(mode=0o700, exist_ok=True)
    if folder.is_symlink() or not folder.is_dir():
        return None
    os.chmod(folder, 0o700)
    marker = folder / f"{number}-{head}-{base}"
    if marker.is_symlink():
        return None
    try:
        fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        return None
    os.close(fd)
    return marker


def _stale_receipt_run(statuses, head, base):
    """The newest exact receipt for this head against an older Preview base."""
    if not isinstance(statuses, list):
        return None
    rows = [row for row in statuses if isinstance(row, dict) and row.get("context") == ACTIONS_CONTEXT]
    if not rows:
        return None
    latest = max(rows, key=lambda row: row.get("id") if type(row.get("id")) is int else -1)
    match = _ACTIONS_DESCRIPTION.fullmatch(latest.get("description") or "")
    if match is None:
        return None
    run_id, recorded_head, recorded_base = match.group(1), match.group(2), match.group(3)
    if recorded_head != head or recorded_base == base:
        return None
    return run_id


def _candidate_run_busy(token, head):
    listing = api(token, "/actions/runs?limit=20")
    runs = listing.get("workflow_runs") if isinstance(listing, dict) else None
    if not isinstance(runs, list):
        return True
    for run in runs:
        if not isinstance(run, dict) or run.get("head_sha") != head:
            continue
        # A completed run is idle. Any other status may still be retesting this head.
        if run.get("status") != "completed":
            return True
    return False


def _maybe_refresh_stale_candidate(token, number, head, base, statuses):
    """Rerun one workflow after Preview moves. A delivered head is not rerun."""
    try:
        run_id = _stale_receipt_run(statuses, head, base)
        if run_id is None or _preview_contains(token, head) or _candidate_run_busy(token, head):
            return
        if _claim_candidate_refresh(number, head, base) is None:
            return
        from runner import gitea_api
        gitea_api(token, ISOLATED_ORIGIN + "/api/v1",
                  "/repos/" + active_repo() + "/actions/runs/" + run_id + "/rerun", None, "POST")
    except (OSError, ValueError, RuntimeError):
        return
    print(f"PR #{number}: candidate refresh requested", flush=True)


def _isolated_authorization(token, number):
    pr = api(token, f"/pulls/{number}")
    if not _isolated_eligible(pr):
        return gate_block(number, "pr_ineligible")
    head = pr["head"]["sha"]
    preview = branch_name("preview")
    base = branch_commit_sha(api(token, "/branches/" + preview))
    if not valid(base):
        return gate_block(number, "invalid_preview_sha")
    try:
        release = _sibling("merge_refresh").release_metadata(pr.get("title"))
    except ValueError:
        return gate_block(number, "invalid_release_version_title")
    if _preview_contains(token, head):
        return gate_block(number, "head_already_in_preview")
    built = _isolated_merge(number, preview, base, head, release=release)
    if built is None:
        return gate_block(number, "candidate_parents_mismatch")
    merge, tree = built
    try:
        statuses = all_pages(token, f"/commits/{head}/statuses")
    except (OSError, ValueError, RuntimeError):
        return gate_block(number, "test_status_request_failed")
    reason = actions_receipt_reason(statuses, head, base, merge, tree, token)
    if reason == "actions_receipt_candidate_mismatch":
        _maybe_refresh_stale_candidate(token, number, head, base, statuses)
    if reason is not None:
        return gate_block(number, reason)
    if branch_commit_sha(api(token, "/branches/" + preview)) != base:
        return gate_block(number, "preview_changed")
    _remember_candidate_release(number, head, base, merge, release)
    return head, base, merge, "owner-continuous-preview"


def advisory_only(statuses, base, merge):
    latest = {}
    for item in statuses:
        context = item.get("context")
        if not isinstance(context, str) or not context:
            return False
        latest.setdefault(context, item)
    for context, item in latest.items():
        if commit_status_state(item) == "success":
            continue
        if (context != "macmini/progress-v1" or commit_status_state(item) != "pending"
                or (item.get("creator") or {}).get("login") != OWNER
                or not re.fullmatch(r"base=" + base + r" merge=" + merge + r" (setup|fetch|context|dependencies|test|cleanup)", item.get("description") or "")):
            return False
    return True


def all_pages(token, path):
    from runner import list_page_size, order_created, page_complete
    size = list_page_size()
    result = []
    for page in range(1, 11):
        batch = api(token, path + ("&" if "?" in path else "?") + f"per_page={size}&page={page}")
        if not isinstance(batch, list):
            raise ValueError("Invalid GitHub list")
        result.extend(batch)
        if page_complete(batch, len(result), size):
            return order_created(path, result)
    # Refuse truncated histories: an unseen newer revocation must not be ignored.
    raise ValueError("GitHub pagination limit exceeded")


def latest_release(token, sha):
    """Read version from the exact immutable commit, never a moving ref."""
    if not valid(sha):
        raise ValueError("Invalid release commit")
    response = api(token, "/contents/app/release_notes.json?ref=" + sha)
    if not isinstance(response, dict) or response.get("encoding") != "base64":
        raise ValueError("Invalid release notes response")
    encoded = response.get("content")
    if not isinstance(encoded, str) or len(encoded) > 700_000:
        raise ValueError("Invalid release notes length")
    notes = json.loads(base64.b64decode(encoded, validate=False))
    if not isinstance(notes, list) or not notes or not isinstance(notes[0], dict):
        raise ValueError("Invalid release notes")
    version = notes[0].get("version")
    if not isinstance(version, str) or not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ValueError("Invalid release version")
    required = notes[0].get("acceptance_required")
    if type(required) is not bool:
        raise ValueError("Invalid release acceptance flag")
    return tuple(map(int, version.split("."))), required


def published_preview_equivalent(read, preview, main):
    """Recognize an exact, officially merged preview-to-main release.

    Equal trees alone are not publication evidence. Only an actual GitHub
    release merge with the preview as a parent and matching PR is accepted.
    A missing or inconsistent receipt leaves the candidate frozen.
    """
    if not all(isinstance(x, str) and SHA.fullmatch(x) for x in (preview, main)):
        return False
    if preview == main:
        return True
    published = read("/git/commits/" + main)
    candidate = read("/git/commits/" + preview)
    if not isinstance(published, dict) or not isinstance(candidate, dict):
        return False
    if published.get("sha") != main or candidate.get("sha") != preview:
        return False
    tree = (candidate.get("tree") or {}).get("sha")
    parents = published.get("parents")
    if (not isinstance(tree, str) or not SHA.fullmatch(tree)
            or (published.get("tree") or {}).get("sha") != tree
            or not isinstance(parents, list) or len(parents) != 2
            or not all(isinstance(p, dict) for p in parents)
            or parents[1].get("sha") != preview):
        return False
    message = published.get("message")
    match = re.match(r"Merge pull request #([1-9][0-9]{0,8}) from layho/preview(?:\n|$)",
                     message) if isinstance(message, str) else None
    if not match:
        return False
    release = read("/pulls/" + match.group(1))
    if not isinstance(release, dict):
        return False
    source, target = release.get("head") or {}, release.get("base") or {}
    return (release.get("merged") is True and release.get("state") == "closed"
            and release.get("merge_commit_sha") == main
            and source.get("sha") == preview and source.get("ref") == "preview"
            and target.get("ref") == "main"
            and (source.get("repo") or {}).get("full_name") == REPO
            and (target.get("repo") or {}).get("full_name") == REPO)


def preview_frozen(token):
    """Freeze when preview's release version is newer than official main.

    Fail closed on inconsistent or unreachable refs / release metadata.
    Automatic unfreeze occurs only after main reaches the candidate version.
    """
    preview = branch_commit_sha(api(token, "/branches/preview"))
    main = branch_commit_sha(api(token, "/branches/main"))
    if not valid(preview) or not valid(main):
        raise ValueError("Invalid branch SHA")
    preview_version, requires_acceptance = latest_release(token, preview)
    main_version, _ = latest_release(token, main)
    if preview_version < main_version:
        raise ValueError("Preview release version older than main")
    if preview_version > main_version:
        print(f"Preview frozen for candidate v{'.'.join(map(str, preview_version))}; main is v{'.'.join(map(str, main_version))}", flush=True)
        return True
    # The web gate offers acceptance for the running SHA, including revisions
    # that retain the same release number and release notes.
    if not requires_acceptance or preview == main:
        return False
    if not published_preview_equivalent(lambda path: api(token, path), preview, main):
        return True
    # The caller still verifies the candidate, OWNER review and test receipt.
    return (branch_commit_sha(api(token, "/branches/preview")) != preview
            or branch_commit_sha(api(token, "/branches/main")) != main)



def read_rollback_observation():
    """Read the protected observer file; consumers still verify its binding."""
    try:
        parent = (Path("/run/basepreview-observer") if sys.platform == "linux"
                  else PREVIEW_TARGET_CONFIG.parent / "observer-state").resolve(strict=True)
        for directory in (parent, *parent.parents):
            info = directory.stat()
            if info.st_uid != 0 or info.st_mode & 0o022:
                return None
        fd = os.open(parent / "macci-rollback-observation.json",
                     os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1
                    or info.st_mode & 0o222 or info.st_size > 4096):
                return None
            raw = stream.read(4097)
        if len(raw) > 4096:
            return None
        observation = json.loads(raw)
    except (OSError, ValueError):
        return None
    return observation


def fresh_rollback_observation(target, failed_sha, restored_sha, deployment_event):
    return rollback_observation_matches(
        read_rollback_observation(), target, failed_sha, restored_sha, deployment_event, time.time(),
    )


def rollback_observation_matches(observation, target, failed_sha, restored_sha, deployment_event, now):
    if not isinstance(observation, dict) or not isinstance(deployment_event, dict):
        return False
    started, finished = deployment_event.get("started"), deployment_event.get("finished")
    if not isinstance(started, str) or not isinstance(finished, str):
        return False
    observed_at = observation.get("observed_at")
    transaction = observation.get("transaction")
    if (type(observed_at) is not int or not 0 <= now - observed_at <= 30
            or not (
                isinstance(transaction, str) and re.fullmatch(r"[0-9a-f]{64}", transaction))):
        return False
    return observation == {
        "schema": 1, "repository": REPO, "environment": "preview",
        "host_id": target["host_id"], "service_uid": target["service_uid"],
        "checkout": target["checkout"],
        "service": "basepreview-web.service" if sys.platform == "linux" else "system/com.layho.basepreview.web",
        "observed_at": observed_at, "transaction": transaction,
        "attempt_started": started, "attempt_finished": finished,
        "failed_sha": failed_sha, "held_sha": failed_sha, "running_sha": restored_sha,
        "checkout_sha": restored_sha, "active_healthy": True, "state": "rolled_back_held",
    } and observation["active_healthy"] is True and type(observation["schema"]) is int


def deployment_replacement_allowed(token, number, base, head, merge, main):
    """Validate rollback evidence and the exact repair review, without push authority."""
    statuses = api(token, "/commits/" + base + "/statuses?per_page=100")
    receipt = next((s for s in statuses if s.get("context") == "macmini/deployment-v1"), None)
    if not receipt or commit_status_state(receipt) != "failure" or (receipt.get("creator") or {}).get("login") != OWNER:
        return False
    description = receipt.get("description") or ""
    receipt_match = re.fullmatch(
        r"(update_test_build_failed|update_restart_failed|update_dependencies_failed|host_test_failed|frontend_build_failed) rollback=([0-9a-f]{40}) at=(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)",
        description,
    )
    if not receipt_match or receipt_match.group(2) != main:
        return False
    # Read only the administrator-pinned evidence channel for the designated
    # Preview UID. Never fall back to the MacCI user's home or arbitrary paths.
    target = preview_target()
    if target is None or target["repository"] != REPO or target["environment"] != "preview":
        return False
    path = Path(target["evidence_dir"]) / "operations.tsv"
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != target["service_uid"]
                    or info.st_nlink != 1 or info.st_mode & 0o022
                    or info.st_size > 64 * 1024 * 1024):
                return False
            stream.seek(max(0, info.st_size - 1024 * 1024))
            raw = stream.read(1024 * 1024).decode("utf-8", errors="replace")
        deployment_event = next(
            (row for row in reversed(preview_deployment_events(raw)) if row["candidate"] == base),
            None,
        )
        if (not deployment_event
                or (deployment_event["detail"] or deployment_event["code"]) != receipt_match.group(1)
                or deployment_event["rollback"] != "ok" or deployment_event["previous"] != main
                or deployment_event["finished"] != receipt_match.group(3)):
            return False
    except (OSError, ValueError, TypeError):
        return False
    if not fresh_rollback_observation(target, base, main, deployment_event):
        print(f"PR #{number}: independent current Preview rollback evidence unavailable", flush=True)
        return False
    comments = all_pages(token, f"/issues/{number}/comments")
    for comment in sorted(comments, key=lambda c: c["id"], reverse=True):
        if comment.get("author_association") != "OWNER" or (comment.get("user") or {}).get("login") != OWNER:
            continue
        body = comment.get("body") or ""
        marker = "[BASE_DEPLOY_REPAIR_REVIEW] "
        if not body.startswith(marker):
            continue
        try:
            repair_review = json.loads(body[len(marker):])
        except ValueError:
            continue
        if not isinstance(repair_review, dict) or repair_review.get("head") != head:
            continue
        expected = {"schema": 1, "head": head, "failed_sha": base,
                    "rollback_sha": main, "decision": "approved"}
        if repair_review != expected:
            return False
        old_version, _ = latest_release(token, base)
        new_version, required = latest_release(token, merge)
        return (required and new_version > old_version
                and fresh_rollback_observation(target, base, main, deployment_event))
    return False


def replacement_allowed(token, number, base, head, merge):
    """Narrow exception: an explicitly rejected SHA and a specifically approved repair PR."""
    if branch_commit_sha(api(token, "/branches/preview")) != base:
        return False
    main = branch_commit_sha(api(token, "/branches/main"))
    if not valid(main) or main == base:
        return False
    title = f"[BASE-REJECTION {base}]"
    issues = all_pages(token, "/issues?state=open&sort=created&direction=desc")
    rejected = []
    for issue in issues:
        if (issue.get("title") != title or issue.get("author_association") != "OWNER"
                or issue.get("user", {}).get("login") != OWNER or "pull_request" in issue):
            continue
        body = issue.get("body") or ""
        if not body.startswith("[BASE_REJECTION] "):
            continue
        try:
            data = json.loads(body[len("[BASE_REJECTION] "):])
        except ValueError:
            continue
        if (isinstance(data, dict) and data.get("schema") == 1 and data.get("candidate_sha") == base
                and isinstance(data.get("reason"), str) and len(data["reason"].strip()) >= 5
                and type(issue.get("number")) is int):
            rejected.append(issue["number"])
    if not rejected:
        # A ref in a writable checkout is not a protected activation image.
        # An observer snapshot also cannot serialize the deployment with a
        # remote push. Keep the evidence validator separate from this gate.
        gate_block(number, "automatic_deployment_replacement_disabled")
        return False
    if len(rejected) != 1:
        return False
    comments = all_pages(token, f"/issues/{number}/comments")
    for comment in sorted(comments, key=lambda c: c["id"], reverse=True):
        if comment.get("author_association") != "OWNER" or comment.get("user", {}).get("login") != OWNER:
            continue
        body = comment.get("body") or ""
        if not body.startswith("[BASE_REPAIR_REVIEW] "):
            continue
        try:
            event = json.loads(body[len("[BASE_REPAIR_REVIEW] "):])
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("head") != head:
            continue
        expected = {"schema": 1, "head": head, "rejected_sha": base,
                    "rejection_issue": rejected[0], "decision": "approved"}
        if event != expected:
            return False
        old_version, _ = latest_release(token, base)
        new_version, required = latest_release(token, merge)
        return required and new_version > old_version
    return False


def gate_block(number, reason):
    # Fixed reason codes only: never print API payloads, credentials or git output.
    # Preserve the established summary code for existing status consumers;
    # publish the specific reason separately for new diagnostic consumers.
    if reason in {
        "test_candidate_invalid", "test_status_response_invalid", "test_receipt_missing",
        "test_receipt_creator_missing", "test_receipt_creator_untrusted",
        "test_receipt_not_success", "test_receipt_candidate_mismatch", "test_status_request_failed",
        "actions_receipt_missing", "actions_receipt_not_success", "actions_receipt_candidate_mismatch",
        "actions_creator_untrusted", "actions_run_untrusted", "actions_workflow_untrusted",
        "actions_job_untrusted",
    }:
        print(f"PR #{number}: preview gate blocked: exact_test_receipt_missing_or_invalid", flush=True)
        print(f"PR #{number}: preview gate detail: {reason}", flush=True)
    else:
        print(f"PR #{number}: preview gate blocked: {reason}", flush=True)
    return None


def authorization(token, number):
    if forge_mode() != "github":
        return _isolated_authorization(token, number)
    pr = api(token, f"/pulls/{number}")
    if not eligible(pr):
        return gate_block(number, "github_merge_state_unstable" if pr.get("mergeable") is True and pr.get("mergeable_state") == "unstable" and not pr.get("draft") else "pr_ineligible")
    head, merge = pr["head"]["sha"], pr["merge_commit_sha"]
    base = branch_commit_sha(api(token, "/branches/preview"))
    if not valid(base):
        return gate_block(number, "invalid_preview_sha")
    commit = api(token, "/git/commits/" + merge)
    if [p["sha"] for p in commit["parents"]] != [base, head]:
        # GitHub's merge ref is still the previous preview. Rebuild this exact
        # pair and require a receipt for that commit. An ancestor is not enough.
        from runner import refresh_candidate_merge
        merge = refresh_candidate_merge(REPO, number, "preview", base, head, token=token)
        if not valid(merge):
            return gate_block(number, "candidate_parents_mismatch")
    comments = all_pages(token, f"/issues/{number}/comments")
    required = review(comments, head)
    if not required:
        # An explicit owner denial must never fall through to delegated review.
        if owner_decision_present(comments, head):
            return gate_block(number, "owner_review_missing_or_revoked")
        # Owner-approved continuous Preview delivery (2026-12-01).
        # eligible() already restricts this to owner-authored same-repository PRs.
        # Explicit owner revocation above still takes precedence.
        required = "owner-continuous-preview"
    try:
        statuses = api(token, f"/commits/{head}/statuses?per_page=100")
    except (OSError, ValueError, RuntimeError):
        return gate_block(number, "test_status_request_failed")
    receipt_reason = test_receipt_reason(statuses, head, base, merge)
    if receipt_reason is not None:
        return gate_block(number, receipt_reason)
    if pr.get("mergeable_state") == "unstable":
        if len(statuses) >= 100 or not advisory_only(statuses, base, merge):
            return gate_block(number, "github_non_advisory_check_blocked")
        # Statuses are not the entire check suite. Refuse unknown or failed
        # check runs rather than treating all unstable states as advisory.
        checks = api(token, "/commits/" + head + "/check-runs?per_page=100")
        if (not isinstance(checks.get("check_runs"), list)
                or checks.get("total_count") != len(checks["check_runs"])
                or any(x.get("status") != "completed" or x.get("conclusion") != "success" for x in checks["check_runs"])):
            return gate_block(number, "github_check_run_blocked")
        if not any(x.get("context") == "macmini/progress-v1" and commit_status_state(x) == "pending" for x in statuses[:1] + [next((x for x in statuses if x.get("context") == "macmini/progress-v1"), {})]):
            return gate_block(number, "github_unstable_unexplained")
    if branch_commit_sha(api(token, "/branches/preview")) != base:
        return gate_block(number, "preview_changed")
    return head, base, merge, required


# One candidate may refresh a stale merge ref, fetch that ref, refetch the
# exact head, and push. The same advance can still start one later candidate.
# Network calls keep their full single-call budget; a call that no longer fits
# is not started. The runner waits past this budget and signals the process
# group so a git child cannot outlive the coordinator.
GIT_TIMEOUT_SECONDS = 240
LOCAL_GIT_TIMEOUT_SECONDS = 30
MERGE_TREE_SECONDS = 60
_NETWORK_GIT = {"fetch", "push"}
# Stale merge: refresh, merge fetch, exact head, refresh again after the 60s
# cache, then push. A candidate is not started unless all of those still fit.
GIT_CALLS_PER_CANDIDATE = 5
CANDIDATES_PER_ADVANCE = 2
COORDINATOR_BUDGET_SECONDS = (
    GIT_TIMEOUT_SECONDS * GIT_CALLS_PER_CANDIDATE * CANDIDATES_PER_ADVANCE
    + LOCAL_GIT_TIMEOUT_SECONDS * 4
    + MERGE_TREE_SECONDS * CANDIDATES_PER_ADVANCE)
COORDINATOR_TIMEOUT_SECONDS = COORDINATOR_BUDGET_SECONDS + 60
_GIT_VERBS = {"cat-file", "diff", "fetch", "init", "ls-tree", "merge-base", "push",
              "rev-parse", "show", "update-ref"}
_advance_deadline = None
_git_groups = []
_CANDIDATE_RELEASES = {}


def _remember_candidate_release(number, head, base, merge, release):
    _CANDIDATE_RELEASES[(number, head, base, merge)] = release
    while len(_CANDIDATE_RELEASES) > 64:
        _CANDIDATE_RELEASES.pop(next(iter(_CANDIDATE_RELEASES)))


def _safe_output_line(exc):
    output = getattr(exc, "output", None)
    if output is None:
        output = getattr(exc, "stderr", None)
    if isinstance(output, bytes):
        output = output.decode(errors="replace")
    if not isinstance(output, str) or not output.strip():
        return ""
    line = output.strip().splitlines()[0][:120]
    lowered = line.lower()
    if "@" in line or "://" in line or any(word in lowered for word in ("gho_", "github_pat", "bearer", "token")):
        return ""
    return line


def failure_detail(exc):
    """Status code, git verb, and one safe git line. Never a remote, path, or token."""
    detail = type(exc).__name__
    code = exc.code if isinstance(exc, HTTPError) and type(exc.code) is int else None
    if code is not None:
        detail += f" {code}"
    cmd = getattr(exc, "cmd", None)
    if isinstance(cmd, (list, tuple)):
        verbs = [part for part in cmd if isinstance(part, str) and part in _GIT_VERBS]
        if verbs:
            detail += " " + verbs[0]
    line = _safe_output_line(exc)
    if line:
        detail += " " + line
    return detail


def begin_advance_budget():
    global _advance_deadline
    _advance_deadline = time.monotonic() + COORDINATOR_BUDGET_SECONDS


def _clear_advance_budget():
    global _advance_deadline
    _advance_deadline = None
    _git_groups.clear()


class GitCallRefused(subprocess.SubprocessError):
    """The shared budget cannot finish this call, so no process was started."""

    def __init__(self, args):
        self.cmd = ("git", *args)
        super().__init__("shared budget cannot finish this git call")


def _git_timeout(args):
    verb = args[0] if args else ""
    budget = GIT_TIMEOUT_SECONDS if verb in _NETWORK_GIT else LOCAL_GIT_TIMEOUT_SECONDS
    if _advance_deadline is None:
        return budget
    remaining = _advance_deadline - time.monotonic()
    if verb in _NETWORK_GIT and remaining < GIT_TIMEOUT_SECONDS:
        raise GitCallRefused(args)
    if remaining < 1:
        raise GitCallRefused(args)
    return min(budget, remaining)


def _network_budget_fits(calls):
    if _advance_deadline is None:
        return True
    return _advance_deadline - time.monotonic() >= calls * GIT_TIMEOUT_SECONDS


def _another_candidate_fits():
    """Do not open a candidate that cannot finish a stale refresh and a push."""
    return _network_budget_fits(GIT_CALLS_PER_CANDIDATE)


def push_outcome_unknown(exc):
    """True only when a push process may have reached the remote.

    A call that never started, a fetch, and a finished non-force rejection
    are known. They must not block the journal or the next candidate.
    """
    if isinstance(exc, GitCallRefused) or definitive_push_rejection(exc):
        return False
    cmd = getattr(exc, "cmd", None)
    if not isinstance(cmd, (list, tuple)):
        return False
    return any(part == "push" for part in cmd if isinstance(part, str))


def candidate_error_stops_advance(exc, journal):
    """Reconcile an unknown push before another candidate is allowed to push."""
    if push_outcome_unknown(exc):
        return True
    return journal is not None and bool(journal.pending())


def _kill_process_group(pid):
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def _reap_git_groups():
    for pid in list(_git_groups):
        _kill_process_group(pid)


def _stop_for_runner(signum, _frame):
    _reap_git_groups()
    raise SystemExit(1)


def _stop_git_child(proc, detach):
    if detach:
        _kill_process_group(proc.pid)
        return
    try:
        proc.kill()
    except ProcessLookupError:
        pass


def _isolated_askpass():
    """A private helper. The token stays in the child environment, never in the script or argv."""
    global _ASKPASS_DIR
    if _ASKPASS_DIR is not None:
        return _ASKPASS_DIR.script
    folder = TemporaryDirectory(prefix="macci-askpass-")
    os.chmod(folder.name, 0o700)
    path = str(Path(folder.name) / "askpass")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o700)
    with os.fdopen(fd, "w") as stream:
        stream.write("#!/bin/sh\n"
                     "case \"$1\" in\n"
                     "*[Uu]sername*) printf '%s\\n' layho ;;\n"
                     "*) printf '%s\\n' \"$MACCI_GIT_TOKEN\" ;;\n"
                     "esac\n")
    os.chmod(path, 0o700)
    folder.script = path
    _ASKPASS_DIR = folder
    return path


def _isolated_git_env():
    token = read_token()
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("GIT_TRACE", "GIT_CONFIG")) and key != "GIT_CURL_VERBOSE"}
    for key in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "all_proxy"):
        env.pop(key, None)
    env.update(GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1",
               GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_SYSTEM="/dev/null",
               GIT_ASKPASS=_isolated_askpass(), NO_PROXY="127.0.0.1", no_proxy="127.0.0.1",
               MACCI_GIT_TOKEN=token)
    return env


def git(folder, *args, accepted_timeout=None):
    if __package__:
        from .runner import github_git_ssh
    else:
        from runner import github_git_ssh
    # Never pass a GitHub token as a command argument. Only a network git
    # call leaves this process group: its timeout must reap index-pack, and
    # the caller's SIGTERM handler reaps the session recorded in _git_groups.
    # Local git stays here so a service stop kills it with the caller.
    verb = args[0] if args else ""
    detach = verb in _NETWORK_GIT
    timeout = accepted_timeout if accepted_timeout is not None else _git_timeout(args)
    if detach and forge_mode() != "github":
        env = _isolated_git_env()
        cmd = ["git", "-c", "core.hooksPath=/dev/null", "-c", "credential.helper=",
               "-c", "http.followRedirects=false", "-C", str(folder), *args]
    else:
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0",
               "GIT_SSH_COMMAND": github_git_ssh(),
               "GIT_CONFIG_NOSYSTEM": "1"}
        cmd = ["git", "-c", "core.hooksPath=/dev/null", "-C", str(folder), *args]
    # Do not block SIGTERM across Popen: the child would inherit the mask and
    # ignore the timeout signal. Record the pid on the next line.
    proc = subprocess.Popen(
        cmd, env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        start_new_session=detach)
    if detach:
        _git_groups.append(proc.pid)
    try:
        try:
            output, _ = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            _stop_git_child(proc, detach)
            output, _ = proc.communicate()
            exc.output = output
            raise
        if proc.returncode != 0:
            raise subprocess.CalledProcessError(proc.returncode, cmd, output=output)
        return (output or "").strip()
    finally:
        if proc.poll() is None:
            _stop_git_child(proc, detach)
            proc.wait()
        if detach:
            try:
                _git_groups.remove(proc.pid)
            except ValueError:
                pass


def bind_tested_commit(folder, number, base, head, merge):
    """Keep GitHub's merge object when it is exact. Otherwise rebuild that SHA locally."""
    shown = git(folder, "show", "-s", "--format=%H %P", "refs/macci/tested")
    if not isinstance(shown, str) or shown.split() == [merge, base, head]:
        return
    if git(folder, "rev-parse", "refs/macci/base") != base:
        raise ValueError("Preview moved")
    git(folder, "fetch", "--no-tags", remote_url(), f"refs/pull/{number}/head:refs/macci/head")
    if git(folder, "rev-parse", "refs/macci/head") != head:
        raise ValueError("Head moved")
    built = _sibling("merge_refresh").deterministic_merge(folder, base, head)
    if built != merge:
        raise ValueError("Refreshed merge does not match the tested candidate")
    git(folder, "update-ref", "refs/macci/tested", built)


def verify_candidate(folder, base, head, candidate, required):
    fields = git(folder, "show", "-s", "--format=%H %P", "refs/macci/tested").split()
    if fields != [candidate, base, head]:
        raise ValueError("Fetched merge candidate differs from tested parents")
    if git(folder, "rev-parse", "refs/macci/base") != base:
        raise ValueError("Preview moved")
    if required == "automatic-path-policy":
        if not automatic_diff_allowed(folder, base, candidate, automatic_paths()):
            raise ValueError("Candidate outside operator automatic path policy")
    elif required != "owner-continuous-preview":
        git(folder, "merge-base", "--is-ancestor", required, base)


def definitive_push_rejection(exc):
    """Only parse a single porcelain status for the exact target ref.

    Never infer rejection from generic stderr, transport failure or timeout.
    """
    if not isinstance(exc, subprocess.CalledProcessError):
        return False
    output=exc.output
    if not isinstance(output,str):
        return False
    statuses=[line.split("\t") for line in output.splitlines() if len(line)>1 and line[1]=="\t"]
    return (len(statuses)==1 and len(statuses[0])==3 and statuses[0][0]=="!"
            and statuses[0][1].endswith(":"+target_ref())
            and statuses[0][2] in ("[remote rejected] (pre-receive hook declined)",
                                   "[rejected] (non-fast-forward)", "[rejected] (fetch first)"))


def request_preview_update():
    """Wake the existing Preview updater through its installed WatchPaths signal."""
    if sys.platform != "darwin":
        return False
    target = preview_target()
    if target is not None:
        checkout = Path(target["checkout"])
        service_uid = target["service_uid"]
    else:
        # Existing same-user macOS installation predates the cross-UID channel.
        checkout = Path.home() / "web-app-init-base-env-preview"
        service_uid = os.getuid()
    signal = checkout / "logs" / "update-request"
    try:
        for directory in (checkout, signal.parent):
            info = directory.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != service_uid or info.st_mode & 0o022:
                return False
        fd = os.open(signal, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "ab") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != service_uid or info.st_nlink != 1 or info.st_mode & 0o022:
                return False
            stream.write(b"1")
        return True
    except OSError:
        return False


def _foundation_preview_held(token, number):
    """Hold only the foundation Preview tip while it is unaccepted or publishing.

    preview_frozen already means a newer release than main, or the same release
    still waiting for its official preview-to-main publication. GitHub continuous
    preview, the isolated contract drill, and single-environment auto_main do not
    use this publisher path. recover_stale_candidate rebuilds the candidate branch
    and does not call this.
    """
    if not foundation_gitea():
        return False
    if not preview_frozen(token):
        return False
    gate_block(number, "acceptance_freeze")
    return True


def merge_one(token, number, dry_run=False, journal=None, managed_queue=False):
    mode = forge_mode()
    gate = authorization(token, number)
    if gate is None:
        return False
    head, base, merge, required = gate
    if _foundation_preview_held(token, number):
        return False
    release = _CANDIDATE_RELEASES.pop((number, head, base, merge), None) if mode != "github" else None
    with TemporaryDirectory(prefix="macci-preview-") as folder:
        git(folder, "init", "--bare")
        if mode != "github":
            preview_ref = branch_name("preview")
            git(folder, "fetch", "--no-tags", remote_url(),
                f"refs/heads/{preview_ref}:refs/macci/base",
                f"refs/pull/{number}/head:refs/macci/head")
            if (git(folder, "rev-parse", "refs/macci/base") != base
                    or git(folder, "rev-parse", "refs/macci/head") != head):
                print(f"PR #{number}: candidate or dependency changed; no push", flush=True)
                return False
            built = _sibling("merge_refresh").deterministic_merge(folder, base, head, release=release)
            if built != merge:
                print(f"PR #{number}: candidate or dependency changed; no push", flush=True)
                return False
            git(folder, "update-ref", "refs/macci/tested", built)
        else:
            git(folder, "fetch", "--no-tags", REMOTE,
                f"refs/pull/{number}/merge:refs/macci/tested",
                "refs/heads/preview:refs/macci/base")
            bind_tested_commit(folder, number, base, head, merge)
        try:
            verify_candidate(folder, base, head, merge, required)
        except (ValueError, subprocess.CalledProcessError):
            print(f"PR #{number}: candidate or dependency changed; no push", flush=True)
            return False
        if authorization(token, number) != gate:
            print(f"PR #{number}: gate changed; no push", flush=True)
            return False
        if required == "automatic-path-policy" and not automatic_diff_allowed(folder, base, merge, automatic_paths()):
            gate_block(number, "automatic_path_policy_changed")
            return False
        if dry_run:
            print(f"PR #{number}: dry run verified {merge}; no push", flush=True)
            return False
        # Push the exact tested commit, not PR head or a moving merge ref.
        # Non-force push protects concurrent divergent preview updates; branch rules
        # still apply. A failed push must never be retried with force.
        changed_files = None
        if journal is not None and managed_queue:
            # --no-renames includes both sides of a rename. NUL separation
            # preserves paths with spaces; invalid paths cannot match a reservation.
            changed_files=git(folder,"diff","--no-renames","--name-only","-z",base,merge).split("\0")
            changed_files=[p for p in changed_files if p]
            from preview_journal import ReservationBlocked
            try:
                journal.stage(number,head,base,changed_files)
            except ReservationBlocked as exc:
                print(f"PR #{number}: reservation deferred: {exc}",flush=True)
                return False
        if not _network_budget_fits(1):
            # prepare() records PENDING. A push that never starts must not, or
            # reconcile blocks every later advance while preview is still the base.
            print(f"PR #{number}: push deferred; shared budget cannot finish it", flush=True)
            return False
        if _foundation_preview_held(token, number):
            return False
        # Admit this push once. prepare() can block on sqlite; a second check
        # after that row exists would leave PENDING with no child to reconcile.
        push_timeout = _git_timeout(("push",))
        if journal is not None:
            journal.prepare(number, head, base, merge, changed_files=changed_files)
        try:
            git(folder, "push", "--porcelain", remote_url(), merge + ":" + target_ref(),
                accepted_timeout=push_timeout)
        except subprocess.CalledProcessError as exc:
            if journal is not None and definitive_push_rejection(exc):
                actual=branch_commit_sha(api(token,"/branches/"+branch_name("preview")))
                if journal.reject_without_push(number,head,base,merge,actual):
                    print(f"PR #{number}: definitive push rejection recorded; fresh gates required",flush=True)
                    return False
            raise
        actual = branch_commit_sha(api(token, "/branches/" + branch_name("preview")))
        if actual != merge:
            print(f"PR #{number}: preview changed after push; reconcile before further release", flush=True)
            return True
        if journal is not None:
            journal.confirm(number, head, base, merge, actual)
        if mode == "isolated":
            # The contract fixture is a different repository. Do not wake production.
            print(f"PR #{number}: isolated preview advanced to tested SHA {merge}; production updater not signalled", flush=True)
            return True
        if request_preview_update():
            print(f"PR #{number}: Preview updater signalled", flush=True)
        else:
            print(f"PR #{number}: Preview updater signal unavailable; scheduled updater remains fallback", flush=True)
        pr = api(token, f"/pulls/{number}")
        print(f"PR #{number}: preview advanced to tested SHA {merge}; GitHub merged={pr.get('merged') is True}", flush=True)
        return True


def shared_token_path():
    """Explicit opt-in: a private, same-user host credential; never use a symlink."""
    root = Path.home() / ".local/share/macmini-github"
    try:
        info = root.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("Unsafe shared GitHub credential directory")
    path = root / "github-token"
    try:
        path.lstat()
    except FileNotFoundError:
        return None
    return path


def read_token():
    if forge_mode() == "foundation":
        path = GITEA_TOKEN
    else:
        path = shared_token_path() or ROOT / "github-token"
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "r") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("Unsafe credential file")
        token = stream.read(4096).strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]+", token):
            raise ValueError("Invalid credential")
        return token


def _delivery_lane():
    """The shared decision module. An installed single-file copy may not have it."""
    try:
        folder = str(Path(__file__).resolve().parents[1] / "app-init")
        if folder not in sys.path:
            sys.path.append(folder)
        return __import__("delivery_lane")
    except (ImportError, OSError, ValueError):
        return None


class _GitText:
    def __init__(self, returncode, stdout):
        self.returncode = returncode
        self.stdout = stdout or ""


def recover_stale_candidate(token, pr, dry_run=False):
    """Rebuild a tested branch after Preview or Main moves. Never force-push.

    Pull requests without a head SHA are ignored. The installed preview
    coordinator's unit fixtures use that shape, and a dry run must not push.
    """
    if dry_run or not isinstance(pr, dict):
        return False
    head_obj = pr.get("head") if isinstance(pr.get("head"), dict) else None
    if head_obj is None:
        return False
    head, ref = head_obj.get("sha"), head_obj.get("ref")
    number = pr.get("number")
    if not isinstance(head, str) or not SHA.fullmatch(head):
        return False
    if not isinstance(ref, str) or not _REF_NAME.fullmatch(ref) or type(number) is not int:
        return False
    lane = _delivery_lane()
    if lane is None:
        return False
    preview = branch_commit_sha(api(token, "/branches/" + branch_name("preview")))
    main = branch_commit_sha(api(token, "/branches/" + branch_name("main")))
    if not SHA.fullmatch(preview or "") or not SHA.fullmatch(main or ""):
        return False
    statuses = api(token, "/commits/" + head + "/statuses?per_page=100")
    receipt = None
    rows = statuses if isinstance(statuses, list) else []
    for item in sorted(rows, key=lambda row: (row or {}).get("created_at") or "", reverse=True):
        if not isinstance(item, dict):
            continue
        state = item.get("state") or item.get("status")
        if item.get("context") != ACTIONS_CONTEXT or state != "success":
            continue
        match = re.search(r"\bhead=([0-9a-f]{40}) base=([0-9a-f]{40}) merge=([0-9a-f]{40})",
                          item.get("description") or "")
        if match and match.group(1) == head:
            receipt = {"head": head, "base": match.group(2), "merge": match.group(3)}
            break
    with TemporaryDirectory(prefix="delivery-recover-") as folder:
        git(folder, "init", "--bare", "--quiet")
        git(folder, "fetch", "--no-tags", remote_url(),
            "refs/heads/" + branch_name("preview") + ":refs/recover/preview",
            "refs/heads/" + branch_name("main") + ":refs/recover/main",
            "refs/heads/" + ref + ":refs/recover/head")
        if (git(folder, "rev-parse", "refs/recover/preview") != preview
                or git(folder, "rev-parse", "refs/recover/main") != main
                or git(folder, "rev-parse", "refs/recover/head") != head):
            return False

        def run(args, env=None):
            previous = {}
            if env:
                for key in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME",
                            "GIT_COMMITTER_EMAIL", "GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE"):
                    previous[key] = os.environ.get(key)
                    if key in env:
                        os.environ[key] = env[key]
            try:
                try:
                    return _GitText(0, git(folder, *args))
                except subprocess.CalledProcessError as exc:
                    return _GitText(exc.returncode, exc.output if isinstance(exc.output, str) else "")
            finally:
                for key, value in previous.items():
                    if value is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = value

        def contained(older, newer):
            return run(["merge-base", "--is-ancestor", older, newer]).returncode == 0

        action = lane.queue_action({
            "policy": "acceptance",
            "preview": preview, "main": main, "head": head,
            "base_ref": "preview",
            "upgrade": ref.startswith("base-upgrade/"),
            "ever_tested": receipt is not None,
            "contains_main": contained(main, head),
            "contains_preview": contained(preview, head),
            "preview_contains_head": contained(head, preview),
            "main_contains_head": contained(head, main),
            "receipt_head": (receipt or {}).get("head") or "",
            "receipt_base": (receipt or {}).get("base") or "",
            "receipt_merge": (receipt or {}).get("merge") or "",
            "computed_merge": "",
            "preview_conflict": False,
            "recovery_conflict": False,
            "main_can_fast_forward": False,
            "acceptance_ready": False,
        })
        if action != "recover_merge":
            return False
        new, paths = lane.combine(run, head, [main, preview])
        if paths:
            print(f"PR #{number}: baseline conflict; repair stays with the application queue", flush=True)
            return False
        if new == head and receipt is not None and receipt.get("base") != preview:
            new = lane.same_tree_commit(run, head, "Retest " + preview + " " + main)
        if new == head:
            return False
        try:
            git(folder, "push", remote_url(), new + ":refs/heads/" + ref)
        except subprocess.CalledProcessError:
            print(f"PR #{number}: rebuild was not a fast-forward; no force", flush=True)
            return False
    return True


def _advance_locked(token, args):
    journal = None
    managed_queue = os.getenv("MACCI_MANAGED_QUEUE") == "1"
    active_version = os.getenv("MACCI_ACTIVE_VERSION","")
    active_pr = os.getenv("MACCI_ACTIVE_PR","")
    if managed_queue and not re.fullmatch(r"[1-9][0-9]{0,9}",active_pr):
        raise ValueError("managed mode requires explicit active candidate PR")
    if (managed_queue or os.getenv("MACCI_INTEGRATION_JOURNAL") == "1") and not args.dry_run:
        from preview_journal import PreviewJournal
        journal = PreviewJournal(ROOT / ("integration-queue.sqlite3" if managed_queue else "preview-integration.sqlite3"))
        # Never dispatch another push while an earlier outcome is unknown.
        if not journal.reconcile(lambda: branch_commit_sha(api(token, "/branches/" + branch_name("preview")))):
            print("Preview coordinator blocked: unresolved integration journal", flush=True)
            return 1
    if managed_queue and journal is not None:
        journal.initialize_version(active_version)
        prepared=journal.prepared()
        if prepared is not None:
            # Only a closed PR can be automatically cancelled here.
            # An amended or Draft PR retains its reservation for review.
            match=re.fullmatch(r"pr-([1-9][0-9]*)",prepared["id"])
            if match:
                current=api(token,"/pulls/"+match.group(1))
                if current.get("number")==int(match.group(1)) and current.get("state")=="closed" and current.get("merged") is False:
                    journal.cancel_prepared(prepared["id"],prepared["head"],prepared["base"])
    prs = all_pages(token, "/pulls?state=open&base=" + branch_name("preview") + "&sort=created&direction=asc")
    for pr in prs:
        number = pr.get("number")
        if type(number) is not int or number <= 0 or pr.get("draft") is not False:
            continue
        if gitea_transport() and _gitea_title_draft(pr):
            continue
        if managed_queue and number!=int(active_pr):
            continue
        if not _another_candidate_fits():
            print("Preview coordinator: shared budget reserved the remaining candidates", flush=True)
            return 0
        try:
            if recover_stale_candidate(token, pr, dry_run=args.dry_run):
                print(f"PR #{number}: baseline changed; rebuilt the candidate on its branch", flush=True)
                return 0
        except (ValueError, KeyError, TypeError, OSError, URLError, subprocess.SubprocessError):
            print(f"PR #{number}: baseline recovery skipped", flush=True)
        try:
            if merge_one(token, number, args.dry_run, journal=journal, managed_queue=managed_queue):
                return 0  # New base requires fresh tests for following PRs.
        except (ValueError, KeyError, TypeError, OSError, URLError, subprocess.SubprocessError, sqlite3.Error) as exc:
            print(f"PR #{number}: gate/push blocked: {failure_detail(exc)}", flush=True)
            if candidate_error_stops_advance(exc, journal):
                return 1  # A possibly completed push must be reconciled on the next tick.
            # Known pre-push failures must not starve later independent candidates.
    return 0


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        token = read_token()
        with (ROOT / "preview-merge.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return 0
            previous_term = signal.signal(signal.SIGTERM, _stop_for_runner)
            begin_advance_budget()
            try:
                return _advance_locked(token, args)
            finally:
                _clear_advance_budget()
                signal.signal(signal.SIGTERM, previous_term)
    except (ValueError, KeyError, TypeError, OSError, URLError, subprocess.SubprocessError, sqlite3.Error) as exc:
        print(f"Preview coordinator blocked: {failure_detail(exc)}", flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
