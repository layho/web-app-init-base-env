"""Project-side source consumption and GitHub candidate handoff."""

from contextlib import contextmanager
import fcntl
import hashlib
import json
import plistlib
import re
import os
import sqlite3
import stat
from pathlib import Path
import subprocess
import sys
import time
from tempfile import NamedTemporaryFile, TemporaryDirectory
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from .client import RequestError, ServiceUnavailable, request
from .macci import SHA
from .store import ServiceError, identifier, repository
from .github import publish_runtime_status, read_token, status_documents


class ProjectError(RuntimeError):
    pass


def valid_sha(value):
    return isinstance(value, str) and SHA.fullmatch(value) is not None


_ACTIONS_RECEIPT = re.compile(
    r"run=([1-9][0-9]{0,11}) job=exact-candidate "
    r"head=([0-9a-f]{40}) base=([0-9a-f]{40}) merge=([0-9a-f]{40}) tree=([0-9a-f]{40})\Z")


def commit_parents(commit):
    parents = commit.get("parents") if isinstance(commit, dict) else None
    if not isinstance(parents, list):
        return None
    shas = []
    for parent in parents:
        sha = parent.get("sha") if isinstance(parent, dict) else None
        if not valid_sha(sha):
            return None
        shas.append(sha)
    return shas


def commit_tree(commit):
    """GitHub puts tree on the commit. Gitea nests it under commit."""
    if not isinstance(commit, dict):
        return None
    nodes = [commit]
    inner = commit.get("commit")
    if isinstance(inner, dict):
        nodes.append(inner)
    for node in nodes:
        tree = node.get("tree")
        if isinstance(tree, dict) and valid_sha(tree.get("sha")):
            return tree["sha"]
        if valid_sha(tree):
            return tree
    return None


_EXIT_CODE = re.compile(r"##\[error\]Process completed with exit code ([1-9][0-9]{0,2})\.")
_PYTEST_NODE = re.compile(
    r"FAILED (tests/[A-Za-z0-9_./]{1,140}\.py::"
    r"[A-Za-z_][A-Za-z0-9_]{0,80}(?:::[A-Za-z_][A-Za-z0-9_]{0,80}){0,2})")
_EXIT_PHASE = {"41": "pytest-failed", "42": "compile-failed", "43": "frontend-failed"}


def actions_failure_report(log):
    """Map one exact-candidate log to a repair phase.

    Exit 41, 42 and 43 are the workflow's pytest, compileall and frontend
    steps. Any other exit, or more than one exit line, is not a repair.
    """
    if not isinstance(log, str) or not log or len(log) > 300_000:
        return None
    codes = _EXIT_CODE.findall(log)
    if len(codes) != 1:
        return None
    phase = _EXIT_PHASE.get(codes[0])
    if phase is None:
        return None
    if phase != "pytest-failed":
        return {"phase": phase, "failures": [{"category": phase}]}
    seen = []
    for node in _PYTEST_NODE.findall(log):
        if node not in seen:
            seen.append(node)
        if len(seen) == 12:
            break
    failures = []
    for node in seen:
        file_name, separator, test_name = node.partition("::")
        if separator and file_name and test_name:
            failures.append({"file": file_name, "test": test_name})
    if not failures:
        failures = [{"category": "pytest-failed"}]
    return {"phase": phase, "failures": failures}


def actions_receipt(statuses, head):
    """Newest exact-candidate receipt for this head, or None when it is not final."""
    if not isinstance(statuses, list) or not valid_sha(head):
        return None
    rows = [row for row in statuses
            if isinstance(row, dict) and row.get("context") == "delivery-ci/exact-candidate"]
    if not rows:
        return None
    latest = max(rows, key=lambda row: row.get("id") if type(row.get("id")) is int else -1)
    state = latest.get("status") or latest.get("state")
    if state not in {"success", "failure"}:
        return None
    match = _ACTIONS_RECEIPT.fullmatch(latest.get("description") or "")
    if match is None:
        return None
    run, got_head, base, merge, tree = match.groups()
    if got_head != head or not all(map(valid_sha, (base, merge, tree))):
        return None
    return {"state": state, "run": run, "head": head, "base": base, "merge": merge, "tree": tree}


def matching_actions_success(statuses, head, base, merge, tree):
    """The exact-candidate success that names this quadruple, not merely the newest status."""
    if not isinstance(statuses, list) or not all(map(valid_sha, (head, base, merge, tree))):
        return None
    for row in statuses:
        if not isinstance(row, dict) or row.get("context") != "delivery-ci/exact-candidate":
            continue
        state = row.get("status") or row.get("state")
        if state != "success":
            continue
        match = _ACTIONS_RECEIPT.fullmatch(row.get("description") or "")
        if match is None:
            continue
        run, got_head, got_base, got_merge, got_tree = match.groups()
        if (got_head, got_base, got_merge, got_tree) == (head, base, merge, tree):
            return run
    return None


def compare_contains(compared):
    """True when the candidate is the tip or its ancestor.

    Gitea compare has no merge-base field. Comparing the tip to the candidate
    yields no commits exactly when every commit of the candidate is already
    in the tip.
    """
    if not isinstance(compared, dict) or type(compared.get("total_commits")) is not int:
        return False
    return compared["total_commits"] == 0


VERIFY_FILES = ("app/verify.py", "app/verify_rules_snapshot.json")


def _archive_name_is_safe(name):
    if not isinstance(name, str) or name in {"", "."} or "\x00" in name or "\n" in name:
        return False
    path = Path(name)
    return not path.is_absolute() and ".." not in path.parts


def _extract_checked_tree(checkout, head, destination):
    """Materialize the checked commit for Quality Guard.

    The executor writes the shared worktree with a private umask, so the
    bridge can read the Git objects and still be unable to read the files.
    The guard judges the commit. A missing object keeps the caller's
    worktree, which the unit fixtures use for a synthetic head.
    """
    try:
        git(checkout, "cat-file", "-e", f"{head}^{{commit}}")
    except (OSError, subprocess.CalledProcessError):
        return None
    import io
    import tarfile
    blob = git_bytes(checkout, "archive", "--format=tar", head)
    destination.mkdir(parents=True, exist_ok=True)
    root = destination.resolve()
    try:
        with tarfile.open(fileobj=io.BytesIO(blob), mode="r:") as archive:
            members = archive.getmembers()
            for member in members:
                target = (destination / member.name).resolve()
                inside = target == root or root in target.parents
                if not (member.isreg() or member.isdir()) or not _archive_name_is_safe(member.name) or not inside:
                    raise ProjectError("checked tree archive is unsafe")
                keep_executable = member.isdir() or bool(member.mode & 0o111)
                member.mode = 0o755 if keep_executable else 0o644
            archive.extractall(destination, members=members)
    except ProjectError:
        raise
    except (OSError, tarfile.TarError) as error:
        raise ProjectError("checked tree archive is unreadable") from error
    return destination


def verify_ready(checkout, head, base, project, environment):
    """Trusted Quality Guard gate before Ready (W02).

    The rules snapshot and the verify implementation are both resolved from the
    approved base commit, so a candidate cannot rewrite the gate it is judged by.
    Checks run in a subprocess against the checked commit when that object is
    present. A missing object keeps the caller's workspace. The project
    service's own interpreter and forge environment do not enter the check.
    """
    import json as _json
    import subprocess
    from tempfile import TemporaryDirectory

    runner = r"""
import importlib.util, json, os, sys
checkout, folder, head, base, project, environment = sys.argv[1:7]
sys.path.insert(0, checkout)
spec = importlib.util.spec_from_file_location("verify_trusted", os.path.join(folder, "verify.py"))
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
snapshot = module.Snapshot.load(path=os.path.join(folder, "verify_rules_snapshot.json"))
results = module.run(snapshot)
blockers = [f"{item.rule}: {item.state} - {item.detail} (repair: {item.repair})"
            for item in module.necessary_failures(results, snapshot)]
record = module.evidence(
    {"host": os.uname().nodename, "project": project, "environment": environment,
     "head": head, "base": base, "rules_version": snapshot.version},
    results, rules_digest=snapshot.digest, duration=sum(item.duration for item in results))
print(json.dumps({"blockers": blockers, "record": record}, ensure_ascii=False))
"""
    with TemporaryDirectory(prefix="base-verify-") as temp:
        folder = Path(temp)
        for name in VERIFY_FILES:
            (folder / Path(name).name).write_bytes(git_bytes(checkout, "show", f"{base}:{name}"))
        judged = _extract_checked_tree(checkout, head, folder / "tree") or checkout
        python = os.getenv("APP_VERIFY_PYTHON", "").strip() or sys.executable
        # Judge the candidate in a clean, CI-like environment: the project
        # service's forge configuration must not leak into historical checks.
        blocked_prefixes = ("APP_", "BASE_", "GIT_", "GH_", "HTTP_", "HTTPS_",
                            "http_", "https_", "ALL_", "all_", "NO_PROXY", "no_proxy")
        environment_vars = {k: v for k, v in os.environ.items()
                            if not k.startswith(blocked_prefixes)}
        environment_vars.update({"VERIFY_ROOT": str(judged),
                                 "PYTHONPATH": str(judged),
                                 "HOME": str(checkout.parent / ".verify-home"),
                                 "TMPDIR": os.environ.get("TMPDIR", "/private/tmp")})
        Path(environment_vars["HOME"]).mkdir(mode=0o700, exist_ok=True)
        proc = subprocess.run(
            [python, "-I", "-B", "-c", runner, str(judged), str(folder), head, base, project, environment],
            cwd=str(judged), env=environment_vars, capture_output=True, text=True, timeout=1800)
        if proc.returncode != 0:
            raise ProjectError("Quality Guard execution failed: " + (proc.stderr or proc.stdout or "")[-400:])
        payload = _json.loads(proc.stdout.strip().splitlines()[-1])
        if payload.get("blockers"):
            raise ProjectError("Quality Guard blocked Ready: " + " | ".join(payload["blockers"]))
        record = payload["record"]
        # The decision is the blocker list. The copy sits beside the checkout
        # so a later git add cannot deliver it as the task result. A refused
        # copy does not turn a passed guard into a tick failure.
        try:
            evidence_root = guard_evidence_directory(checkout)
            evidence_root.parent.mkdir(mode=0o700, exist_ok=True)
            evidence_root.mkdir(mode=0o700, exist_ok=True)
            (evidence_root / f"evidence-{head}.json").write_text(json.dumps(record, indent=1))
        except (OSError, ProjectError):
            pass
        return record


def guard_evidence_directory(checkout):
    """Directory for one task's Quality Guard copy, outside its git worktree."""
    name = checkout.name
    if name in {"", ".", ".."} or "/" in name or "\\" in name or name.startswith("."):
        raise ProjectError("evidence directory is unsafe")
    parent = checkout.parent
    if parent.is_symlink():
        raise ProjectError("evidence parent is a symlink")
    root = parent / ".verify"
    target = root / name
    if root.is_symlink() or target.is_symlink():
        raise ProjectError("evidence directory is a symlink")
    return target


def task_branch(task):
    return "agent/" + identifier(task)


_CREDENTIAL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}-git-credential\Z")


def git_credential_args(project, environment):
    """Git credential for this registered application only.

    The helper comes from the process environment, must be named for this
    project, and must read that project's forge token. The shared admin helper
    is refused.
    """
    if environment != "preview" or not isinstance(project, str):
        raise ProjectError("project git credential is not configured")
    expected = project + "-git-credential"
    token_name = project + "-forge.token"
    raw = os.environ.get("BASE_PROJECT_GIT_CREDENTIAL_HELPER") or ""
    path = Path(raw)
    if (not _CREDENTIAL_NAME.fullmatch(expected) or not path.is_absolute()
            or path.name != expected or path.parent.name != "apps"
            or path.is_symlink() or path.parent.is_symlink()
            or not re.fullmatch(r"/[A-Za-z0-9._/-]{1,240}", path.as_posix())):
        raise ProjectError("project git credential is not configured")
    try:
        info = path.lstat()
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as error:
        raise ProjectError("project git credential is unavailable") from error
    try:
        if (not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077
                or not info.st_mode & stat.S_IXUSR or info.st_uid != os.geteuid()):
            raise ProjectError("project git credential is unsafe")
        blob = os.read(fd, 4097)
    finally:
        os.close(fd)
    if len(blob) > 4096:
        raise ProjectError("project git credential is unsafe")
    text = blob.decode("utf-8", "replace")
    if (token_name not in text or text.count(token_name) != 1
            or "agent-forge-token" in text or "gitea-git-credential" in text):
        raise ProjectError("project git credential is unsafe")
    return ("-c", "credential.helper=", "-c", "credential.helper=!" + path.as_posix())


def clone_base_from_reflog(text):
    """Oldest branch tip. The bridge creates the task branch at cloned Preview."""
    if not isinstance(text, str):
        return None
    lines = [line for line in text.splitlines() if SHA.fullmatch(line)]
    return lines[-1] if lines else None


_TASK_BRANCH = re.compile(r"agent/[A-Za-z0-9][A-Za-z0-9_.-]{0,95}\Z")


def commit_matches_clone_base(checkout, branch, head):
    """True when this commit is still the Preview commit the branch was created from."""
    if not valid_sha(head) or not isinstance(branch, str) or _TASK_BRANCH.fullmatch(branch) is None:
        return False
    try:
        current = git(checkout, "rev-parse", "HEAD")
        text = git(checkout, "reflog", "show", "--format=%H", "refs/heads/" + branch)
    except (OSError, subprocess.CalledProcessError):
        return False
    return current == head and clone_base_from_reflog(text) == head


def pin_baseline(checkout):
    """Record the clone base. Never invent it from the current HEAD.

    An existing ref is kept. Otherwise only the oldest branch reflog entry is
    trusted. A missing reflog leaves the ref absent so the caller fails closed.
    """
    try:
        existing = git(checkout, "rev-parse", "--verify", "--quiet", "refs/agent/baseline")
    except (OSError, subprocess.CalledProcessError):
        existing = ""
    if valid_sha(existing):
        return existing
    try:
        branch = git(checkout, "branch", "--show-current")
        if _TASK_BRANCH.fullmatch(branch or "") is None:
            return None
        text = git(checkout, "reflog", "show", "--format=%H", "refs/heads/" + branch)
        base = clone_base_from_reflog(text)
        if not valid_sha(base):
            return None
        git(checkout, "update-ref", "refs/agent/baseline", base)
    except (OSError, subprocess.CalledProcessError):
        return None
    return base


def effective_change_args(baseline, head):
    """Diff args for a development result between two commits.

    Quality Guard copies and the legal no-change marker are not that result,
    including when an older commit already recorded them. Callers pass commits
    they already resolved; this does not rewrite published history.
    """
    return (
        "diff", "--name-only", baseline, head, "--",
        ".", ":!.verify", ":!AGENT_NO_CHANGE.json",
    )


def diff_has_effective_path(text):
    return any(line.strip() for line in (text or "").splitlines())


def development_is_unproven(checkout, task, *, checked_head=None):
    """True when this worktree has no development result past a trusted baseline.

    A commit that only records Quality Guard copies or the no-change marker
    is not that result. The commits themselves stay in the branch.
    """
    try:
        if (not checkout.is_dir() or checkout.is_symlink() or checkout.resolve() != checkout
                or git(checkout, "branch", "--show-current") != task_branch(task)):
            return True
        baseline = (pin_baseline(checkout) if checked_head is None
                    else git(checkout, "rev-parse", "--verify", "refs/agent/baseline"))
        if not valid_sha(baseline):
            return True
        head = git(checkout, "rev-parse", "HEAD")
        if checked_head is not None and head != checked_head:
            raise ProjectError("task HEAD changed after local checks")
        if not valid_sha(head) or head == baseline:
            return True
        return not diff_has_effective_path(git(checkout, *effective_change_args(baseline, head)))
    except (OSError, subprocess.CalledProcessError, ServiceError) as error:
        if checked_head is not None:
            raise ProjectError("checked workspace Git proof unavailable; retaining publication") from error
        return True
    except ProjectError:
        if checked_head is not None:
            raise
        return True


def git(path, *args):
    from app.github_budget import github_environment, github_proxy_url

    environment = {**github_environment(), "GIT_TERMINAL_PROMPT": "0"}
    proxy = github_proxy_url()
    forge = os.getenv("APP_FORGE_BASE_URL", "").strip()
    if os.getenv("APP_FORGE_PROVIDER", "").strip().lower() == "gitea" or "127.0.0.1" in forge or "localhost" in forge:
        proxy = ""
        for name in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
            environment.pop(name, None)
    return subprocess.check_output(
        ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", "-c", "http.proxy=" + proxy,
         "-c", "http.version=HTTP/1.1", "-C", str(path), *args],
        text=True, timeout=120, env=environment,
    ).strip()


def git_bytes(path, *args):
    from app.github_budget import github_environment, github_proxy_url

    environment = {**github_environment(), "GIT_TERMINAL_PROMPT": "0"}
    proxy = github_proxy_url()
    forge = os.getenv("APP_FORGE_BASE_URL", "").strip()
    if os.getenv("APP_FORGE_PROVIDER", "").strip().lower() == "gitea" or "127.0.0.1" in forge or "localhost" in forge:
        proxy = ""
        for name in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
            environment.pop(name, None)
    return subprocess.check_output(
        ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", "-c", "http.proxy=" + proxy,
         "-c", "http.version=HTTP/1.1", "-C", str(path), *args],
        text=False, timeout=120, env=environment,
    )


def integration_ref(base):
    if not valid_sha(base):
        raise ProjectError("invalid integration base")
    return f"refs/agent/integration/{base}"


def ancestor(checkout, older, newer):
    # Same ownership rule as the executor commit: the checkout may belong to
    # the project user while this process does not.
    result = subprocess.run(["/usr/bin/git", "-C", str(checkout), "-c", "safe.directory=" + str(checkout), "merge-base", "--is-ancestor", older, newer],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
    return result.returncode == 0


class _NoRedirect(HTTPRedirectHandler):
    """Never follow a forge redirect (a redirected write is not this write)."""

    def redirect_request(self, request, fp, code, msg, headers, newurl):
        return None


class Forge:
    """Operate on the single repository bound to the project configuration."""

    def __init__(self, repo, *, budget_connection=None):
        self.repo = repository(repo)
        self.owner = self.repo.split("/", 1)[0]
        provider = os.getenv("APP_FORGE_PROVIDER", "").strip().lower()
        base = os.getenv("APP_FORGE_BASE_URL", "https://api.github.com").strip().rstrip("/")
        if provider not in {"github", "gitea"}:
            provider = "gitea" if "gitea" in base.lower() else "github"
        if provider == "gitea":
            root = base[:-len("/api/v1")] if base.endswith("/api/v1") else base
            self.remote = f"{root}/{self.repo}.git"
        else:
            self.remote = f"https://github.com/{self.repo}.git"
        self.budget_connection = budget_connection
        self.forge_provider = provider
        self.api_origin = (base if provider == "gitea"
                           else "https://api.github.com")

    def api(self, path, *fields):
        if self.forge_provider == "gitea":
            return self._gitea_api(path, fields)
        from app.github_budget import gh_json
        return gh_json(path, fields, connection=self.budget_connection)

    def _gitea_api(self, path, fields):
        """Translate the gh-style call into a direct loopback REST request.

        Only read paths and single-PR/comment writes are used, so the mapping
        stays explicit: --method chooses GET/POST, repeated -f are the query
        parameters (GET) or the JSON body (POST)."""
        method, params = None, {}
        iterator = iter(fields)
        for token in iterator:
            if token == "--method":
                method = next(iterator).upper()
            elif token == "-f":
                key, _, value = next(iterator).partition("=")
                params[key] = value
            else:
                raise ProjectError("unsupported forge argument")
        if method is None:
            # gh api semantics: parameters imply POST, no parameters imply GET.
            method = "POST" if params else "GET"
        token = (os.getenv("APP_FORGE_TOKEN", "").strip()
                 or os.getenv("APP_GITHUB_TOKEN", "").strip()
                 or os.getenv("APP_GITHUB_PR_TOKEN", "").strip())
        if not token:
            token_path = os.getenv("APP_FORGE_TOKEN_FILE", "").strip()
            if token_path:
                try:
                    token = Path(token_path).read_text(encoding="ascii").strip()
                except OSError:
                    token = ""
        if not token:
            raise ProjectError("forge token is not configured")
        url = self.api_origin + "/" + path
        body = None
        if method == "GET":
            if params:
                url += "?" + urlencode(params)
        else:
            body = json.dumps(params, ensure_ascii=True).encode()
        request = Request(url, data=body, method=method,
                          headers={"Authorization": "token " + token,
                                   "Content-Type": "application/json",
                                   "User-Agent": "base-agent-project"})
        opener = build_opener(ProxyHandler({}), _NoRedirect())
        try:
            with opener.open(request, timeout=20) as reply:
                raw = reply.read(4 * 1024 * 1024 + 1)
        except HTTPError as error:
            raise ProjectError(f"forge rejected request: {error.code}") from None
        if len(raw) > 4 * 1024 * 1024:
            raise ProjectError("forge response exceeds the limit")
        return json.loads(raw) if raw else None

    def _gitea_text(self, path):
        """Read one Gitea text body and keep its tail. Logs are not JSON."""
        if self.forge_provider != "gitea" or not isinstance(path, str) or path.startswith("/"):
            raise ProjectError("unsupported forge log")
        token = (os.getenv("APP_FORGE_TOKEN", "").strip()
                 or os.getenv("APP_GITHUB_TOKEN", "").strip()
                 or os.getenv("APP_GITHUB_PR_TOKEN", "").strip())
        if not token:
            token_path = os.getenv("APP_FORGE_TOKEN_FILE", "").strip()
            if token_path:
                try:
                    token = Path(token_path).read_text(encoding="ascii").strip()
                except OSError:
                    token = ""
        if not token:
            raise ProjectError("forge token is not configured")
        request = Request(self.api_origin + "/" + path, method="GET",
                          headers={"Authorization": "token " + token,
                                   "User-Agent": "base-agent-project"})
        opener = build_opener(ProxyHandler({}), _NoRedirect())
        try:
            with opener.open(request, timeout=20) as reply:
                kept = b""
                total = 0
                while True:
                    block = reply.read(65536)
                    if not block:
                        break
                    total += len(block)
                    if total > 8 * 1024 * 1024:
                        raise ProjectError("forge log exceeds the limit")
                    kept = (kept + block)[-262144:]
        except HTTPError as error:
            raise ProjectError(f"forge rejected request: {error.code}") from None
        return kept.decode("utf-8", "replace")

    def pull(self, number):
        return self.api(f"repos/{self.repo}/pulls/{number}")

    def find(self, branch):
        rows = self.api(f"repos/{self.repo}/pulls", "--method", "GET", "-f", "state=open",
                        "-f", f"head={self.owner}:{branch}")
        if self.forge_provider == "gitea":
            # Gitea ignores the head filter; select the exact task branch locally.
            rows = [row for row in rows
                    if ((row.get("head") or {}).get("ref") == branch
                        and ((row.get("head") or {}).get("repo") or {}).get("full_name") == self.repo)]
        if len(rows) > 1:
            raise ProjectError("multiple open PRs for task branch")
        return rows[0] if rows else None

    def open_pulls(self):
        """Every open pull request.

        Gitea ignores the head filter and per_page. The default page is 30
        pulls, while limit is honored, so the scan walks pages of 50.
        """
        if self.forge_provider != "gitea":
            raise ProjectError("open pull scan is only defined for gitea")
        found = []
        for page in range(1, 11):
            rows = self.api(f"repos/{self.repo}/pulls", "--method", "GET", "-f", "state=open",
                            "-f", "limit=50", "-f", f"page={page}")
            if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                raise ProjectError("unexpected pull list")
            found.extend(rows)
            if len(rows) < 50:
                break
        else:
            raise ProjectError("open pull scan exceeded its page limit")
        return found

    def _same_repository(self, pr):
        return all(((pr.get(key) or {}).get("repo") or {}).get("full_name", "").lower() == self.repo
                   for key in ("head", "base"))

    def check_bound(self, pr, head):
        """Accept one open, ready Preview PR whose head is the checked commit."""
        if (pr.get("state") != "open" or pr.get("draft") is not False
                or (pr.get("base") or {}).get("ref") != "preview"
                or (pr.get("head") or {}).get("sha") != head or not self._same_repository(pr)):
            raise ProjectError("PR is outside the checked head")
        return pr

    def adopt_checked(self, head):
        """Return the single existing ready PR for this commit, without opening another."""
        if not valid_sha(head):
            raise ProjectError("missing exact local check")
        matches = []
        for page in range(1, 11):
            rows = self.api(f"repos/{self.repo}/pulls", "--method", "GET", "-f", "state=open",
                            "-f", "base=preview", "-f", "per_page=100", "-f", f"page={page}")
            if not isinstance(rows, list):
                raise ProjectError("unexpected pull list")
            for pr in rows:
                if not isinstance(pr, dict):
                    raise ProjectError("unexpected pull list")
                if (pr.get("head") or {}).get("sha") != head:
                    continue
                if (pr.get("state") != "open" or (pr.get("base") or {}).get("ref") != "preview"
                        or not self._same_repository(pr)):
                    continue
                if pr.get("draft") is True:
                    raise ProjectError("checked head is held on a draft pull request")
                if pr.get("draft") is not False:
                    raise ProjectError("PR draft state is invalid")
                matches.append(pr)
            if len(rows) < 100:
                break
        else:
            raise ProjectError("open pull scan exceeded its page limit")
        if len(matches) > 1:
            raise ProjectError("multiple open PRs for the checked head")
        return matches[0] if matches else None

    def _draft_title(self, title):
        # Gitea 28.4.0 marks a draft only for the WIP: title prefix (verified
        # against the isolated repository); "Draft:" is not recognised.
        return title if re.match(r"(?i)^wip\s*:", title.strip()) else "WIP: " + title

    def create(self, branch, title):
        # GitHub accepts a typed draft flag; Gitea has no draft field and marks
        # a pull request as draft from the title prefix instead.
        try:
            if self.forge_provider == "gitea":
                return self.api(f"repos/{self.repo}/pulls", "-f", f"title={self._draft_title(title)}",
                                "-f", f"head={branch}", "-f", "base=preview")
            return self.api(f"repos/{self.repo}/pulls", "-f", f"title={title}",
                            "-f", f"head={branch}", "-f", "base=preview", "-F", "draft=true")
        except (subprocess.SubprocessError, OSError, ProjectError):
            existing = self.find(branch)
            if existing is None:
                raise
            return existing

    def check_pull(self, pr, branch, head=None):
        if (pr.get("state") != "open" or type(pr.get("draft")) is not bool
                or (pr.get("base") or {}).get("ref") != "preview"
                or (pr.get("head") or {}).get("ref") != branch
                or (head is not None and (pr.get("head") or {}).get("sha") != head)
                or any(((pr.get(key) or {}).get("repo") or {}).get("full_name", "").lower() != self.repo
                       for key in ("head", "base"))):
            raise ProjectError("PR is outside the checked task branch")
        return pr

    def ready(self, pr, branch, head):
        current = self.check_pull(self.pull(pr["number"]), branch, head)
        if current["draft"] and self.forge_provider == "gitea":
            title = current.get("title") or ""
            stripped = re.sub(r"(?i)^wip\s*[:：]\s*", "", title).strip()
            if not stripped:
                raise ProjectError("cannot derive a ready title")
            self.api(f"repos/{self.repo}/pulls/{current['number']}", "--method", "PATCH",
                     "-f", f"title={stripped}")
            current = self.check_pull(self.pull(pr["number"]), branch, head)
            if current["draft"]:
                raise ProjectError("Gitea has not confirmed Ready")
            return current
        if current["draft"]:
            try:
                self.api("graphql", "-f", "query=mutation($id:ID!){markPullRequestReadyForReview(input:"
                         "{pullRequestId:$id}){pullRequest{isDraft}}}", "-f", f"id={current['node_id']}")
            except (OSError, subprocess.SubprocessError):
                if self.check_pull(self.pull(pr["number"]), branch, head)["draft"]:
                    raise
            current = self.check_pull(self.pull(pr["number"]), branch, head)
            if current["draft"]:
                raise ProjectError("GitHub has not confirmed Ready")
        return current

    def preview_head(self):
        commit = self.api(f"repos/{self.repo}/branches/preview")["commit"]
        return commit.get("sha") or commit.get("id")

    def commit_in_preview(self, preview, commit):
        """Whether Preview already contains this commit.

        None means the compare answer cannot be used. A caller must not treat
        that as permission to deliver the same commit again.
        """
        if not valid_sha(preview) or not valid_sha(commit):
            return None
        compared = self.api(f"repos/{self.repo}/compare/{preview}...{commit}")
        if not isinstance(compared, dict) or type(compared.get("total_commits")) is not int:
            return None
        return compared["total_commits"] == 0

    def candidate(self, pr):
        base = self.preview_head()
        head = (pr.get("head") or {}).get("sha")
        merge = pr.get("merge_commit_sha")
        if not valid_sha(head) or not valid_sha(base) or type(pr.get("number")) is not int:
            return None
        if valid_sha(merge):
            commit = self.api(f"repos/{self.repo}/git/commits/{merge}")
            tree = commit_tree(commit)
            if commit_parents(commit) != [base, head] or not valid_sha(tree):
                return None
            return {"pr": pr["number"], "head": head, "base": base, "merge": merge, "tree": tree}
        if self.forge_provider != "gitea":
            return None
        try:
            statuses = self.api(f"repos/{self.repo}/commits/{head}/statuses")
        except ProjectError:
            return None
        receipt = actions_receipt(statuses, head)
        if receipt is None or receipt["state"] != "success" or receipt["base"] != base:
            return None
        return {"pr": pr["number"], "head": head, "base": base,
                "merge": receipt["merge"], "tree": receipt["tree"]}

    def actions_failure(self, run):
        """Read the failed exact-candidate log. Unknown exits return None."""
        if (self.forge_provider != "gitea" or not isinstance(run, str)
                or re.fullmatch(r"[1-9][0-9]{0,11}", run) is None):
            return None
        try:
            body = self.api(f"repos/{self.repo}/actions/runs/{run}/jobs")
        except ProjectError:
            return None
        jobs = body.get("jobs") if isinstance(body, dict) else None
        if not isinstance(jobs, list):
            return None
        exact = [job for job in jobs
                 if isinstance(job, dict) and job.get("name") == "exact-candidate"
                 and job.get("conclusion") == "failure" and type(job.get("id")) is int
                 and 0 < job["id"] <= 10**12]
        if len(exact) != 1:
            return None
        try:
            log = self._gitea_text(f"repos/{self.repo}/actions/jobs/{exact[0]['id']}/logs")
        except ProjectError:
            return None
        return actions_failure_report(log)

    def repairable_failure(self, pr, base):
        """A current-base exact-candidate failure whose phase is known."""
        if self.forge_provider != "gitea" or not valid_sha(base) or type(pr.get("number")) is not int:
            return None
        head = (pr.get("head") or {}).get("sha")
        if not valid_sha(head):
            return None
        try:
            statuses = self.api(f"repos/{self.repo}/commits/{head}/statuses")
        except ProjectError:
            return None
        receipt = actions_receipt(statuses, head)
        if receipt is None or receipt["state"] != "failure" or receipt["base"] != base:
            return None
        report = self.actions_failure(receipt["run"])
        if report is None:
            return None
        return {"run_id": receipt["run"], "pr": pr["number"], "head": head, "base": base,
                "merge": receipt["merge"], "tree": receipt["tree"], **report}

    def preview_outcome(self, pr, head):
        """Classify a Preview tip that is not an ancestor of the checked head.

        ``delivered`` means this tip is the tested merge of the head.
        ``own`` means the tip merges this head but the receipt is not a success,
        so the caller must wait instead of integrating it again.
        ``foreign`` means Preview moved for another reason.
        """
        if self.forge_provider != "gitea" or not valid_sha(head) or type(pr.get("number")) is not int:
            return "foreign", None
        preview = self.preview_head()
        if not valid_sha(preview):
            return "foreign", None
        try:
            commit = self.api(f"repos/{self.repo}/git/commits/{preview}")
            statuses = self.api(f"repos/{self.repo}/commits/{head}/statuses")
        except ProjectError:
            return "foreign", None
        parents = commit_parents(commit)
        tree = commit_tree(commit)
        if parents is None or len(parents) != 2 or parents[1] != head or not valid_sha(tree):
            return "foreign", None
        receipt = actions_receipt(statuses, head)
        if (receipt is None or receipt["state"] != "success" or receipt["base"] != parents[0]
                or receipt["merge"] != preview or receipt["tree"] != tree):
            return "own", None
        return "delivered", {"pr": pr["number"], "head": head, "base": parents[0],
                             "merge": preview, "tree": tree}


_DOC_ID = re.compile(r"[0-9a-f]{32}\Z")
_DOC_KEY = re.compile(r"[0-9a-f]{1,40}\Z")
_DOC_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_DOC_MAX_BYTES = 4 * 1024 * 1024


def task_document_directory(checkout):
    """Original files sit beside the checkout, so git add --all cannot commit them."""
    checkout = Path(checkout)
    name = checkout.name
    if name in {"", ".", ".."} or name.startswith(".") or "/" in name or "\\" in name:
        raise ProjectError("task document directory is unsafe")
    return checkout.parent / (".documents-" + name)


def _document_refs(documents):
    """Immutable file identities. Text-only records are ignored. A partial identity is refused."""
    if not isinstance(documents, list):
        return []
    refs = []
    for item in documents:
        if not isinstance(item, dict) or item.get("sha256") is None:
            continue
        ident, key, digest, version = item.get("id"), item.get("key"), item.get("sha256"), item.get("version")
        size, kind = item.get("bytes"), item.get("kind")
        if (not isinstance(ident, str) or not _DOC_ID.fullmatch(ident)
                or not isinstance(key, str) or not _DOC_KEY.fullmatch(key)
                or not isinstance(digest, str) or not _DOC_DIGEST.fullmatch(digest)
                or digest != version or type(size) is not int or not 1 <= size <= _DOC_MAX_BYTES
                or kind not in {"pdf", "html"}):
            raise ProjectError("development document reference is invalid")
        refs.append({"id": ident, "key": key, "sha256": digest, "version": version, "bytes": size, "kind": kind})
    return refs


def _read_exact(path, size):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size != size:
            raise ProjectError("development document size does not match")
        data = os.read(fd, size + 1)
    finally:
        os.close(fd)
    if len(data) != size:
        raise ProjectError("development document size does not match")
    return data


def _source_document(root, ref):
    folder = root / ref["key"]
    path = folder / f"{ref['id']}.{'pdf' if ref['kind'] == 'pdf' else 'html'}"
    if folder.is_symlink() or path.is_symlink():
        raise ProjectError("task document path is unsafe")
    try:
        if not path.is_file() or path.resolve().parent != folder.resolve():
            raise ProjectError("development document is missing")
    except OSError as error:
        raise ProjectError("development document is missing") from error
    return path


def install_task_documents(checkout, documents, source_root):
    """Copy referenced originals into the task directory. The same bytes are kept on retry."""
    refs = _document_refs(documents)
    if not refs:
        return None
    root = Path(source_root) if source_root is not None else None
    if root is None or not root.is_absolute() or root.is_symlink() or not root.is_dir():
        raise ProjectError("development document root is unavailable")
    destination = task_document_directory(checkout)
    if destination.is_symlink():
        raise ProjectError("task document path is unsafe")
    destination.mkdir(mode=0o700, exist_ok=True)
    if not destination.is_dir() or destination.is_symlink():
        raise ProjectError("task document path is unsafe")
    os.chmod(destination, 0o700)
    for ref in refs:
        source = _source_document(root, ref)
        data = _read_exact(source, ref["bytes"])
        if hashlib.sha256(data).hexdigest() != ref["sha256"]:
            raise ProjectError("development document checksum does not match")
        name = f"{ref['id']}.{'pdf' if ref['kind'] == 'pdf' else 'html'}"
        target = destination / name
        if target.is_symlink():
            raise ProjectError("task document path is unsafe")
        if target.exists():
            current = _read_exact(target, ref["bytes"])
            if hashlib.sha256(current).hexdigest() != ref["sha256"]:
                raise ProjectError("task document version changed")
            continue
        partial = destination / f".{name}.partial"
        if partial.is_symlink():
            raise ProjectError("task document path is unsafe")
        fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        try:
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.chmod(partial, 0o600)
        os.replace(partial, target)
    return destination


def verify_task_documents(checkout, documents):
    """The executor accepts only the same bytes the bridge copied. No source root is consulted."""
    refs = _document_refs(documents)
    if not refs:
        return None
    destination = task_document_directory(checkout)
    if destination.is_symlink() or not destination.is_dir():
        raise ProjectError("development documents were not delivered")
    for ref in refs:
        name = f"{ref['id']}.{'pdf' if ref['kind'] == 'pdf' else 'html'}"
        target = destination / name
        if target.is_symlink() or not target.is_file():
            raise ProjectError("development documents were not delivered")
        try:
            data = _read_exact(target, ref["bytes"])
        except ProjectError as error:
            raise ProjectError("development documents were not delivered") from error
        except OSError as error:
            raise ProjectError("development documents were not delivered") from error
        if hashlib.sha256(data).hexdigest() != ref["sha256"]:
            raise ProjectError("development document checksum does not match")
    return destination


def installed_runtime_mode(repository):
    """Read runtime_mode from the installed Main checkout of this repository.

    Tests never read the host plists. A missing key keeps the Preview clone.
    Duplicate checkouts that disagree stay on Preview.
    """
    if os.environ.get("PYTEST_CURRENT_TEST"):
        mode = os.environ.get("APP_RUNTIME_MODE_OVERRIDE", "")
        return mode if mode in {"single", "dual"} else ""
    if not isinstance(repository, str) or repository in {"", "layho/web-app-init-base-env"}:
        return ""
    root = Path("/Library/LaunchDaemons")
    if not root.is_dir():
        return ""
    modes = []
    for path in sorted(root.glob("com.appinit.*.web.plist")):
        if ".preview." in path.name or path.is_symlink() or not path.is_file():
            continue
        try:
            data = plistlib.loads(path.read_bytes())
        except (OSError, ValueError, TypeError, plistlib.InvalidFileException):
            continue
        work = data.get("WorkingDirectory") if isinstance(data, dict) else None
        if not isinstance(work, str) or not work.startswith("/"):
            continue
        checkout = Path(work)
        if checkout.name.endswith("-preview") or checkout.is_symlink() or not checkout.is_dir():
            continue
        try:
            meta = json.loads((checkout / ".app-init.json").read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            continue
        if not isinstance(meta, dict) or meta.get("repository") != repository:
            continue
        mode = meta.get("runtime_mode")
        if mode in {"single", "dual"}:
            modes.append(mode)
    if "dual" in modes:
        return "dual"
    return "single" if modes else ""


class Project:
    def __init__(self, socket, token, repo, workspaces, *, forge=None):
        self.socket, self.token = socket, token
        self.repo = repository(repo)
        self.workspaces = Path(workspaces).resolve()
        self.forge = forge or Forge(self.repo, budget_connection=(socket, token))
        self.identity = self.call("identity")
        if self.identity["repository"] != self.repo or self.identity["environment"] != "preview":
            raise ProjectError("project token does not match the configured Preview")
        self.root = self.workspaces / identifier(self.identity["project"]) / "preview"
        if self.root.resolve() != self.root:
            raise ProjectError("project workspace path contains a symlink")
        self.root.mkdir(parents=True, exist_ok=True)

    def call(self, endpoint, data=None):
        return request(self.socket, "/v1/" + endpoint, token=self.token, data=data)

    def credential_args(self):
        return git_credential_args(self.identity["project"], self.identity["environment"])

    @contextmanager
    def tick_lock(self):
        fd = os.open(self.root / ".consume.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "r+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield

    def prepare(self, task):
        checkout = self.root / identifier(task)
        if checkout.resolve() != checkout:
            raise ProjectError("task workspace path contains a symlink")
        if checkout.exists():
            if git(checkout, "branch", "--show-current") != task_branch(task):
                raise ProjectError("existing workspace belongs to another branch")
            pin_baseline(checkout)
            return checkout
        with TemporaryDirectory(dir=self.root, prefix=".clone-") as staging:
            target = Path(staging) / "checkout"
            baseline = "main" if installed_runtime_mode(self.repo) == "single" else "preview"
            git(staging, *self.credential_args(), "clone", "--single-branch",
                "--branch", baseline, "--", self.forge.remote, str(target))
            git(target, "switch", "-c", task_branch(task))
            # HEAD here is the cloned delivery baseline. Do not derive it later from a moved branch.
            git(target, "update-ref", "refs/agent/baseline", "HEAD")
            # The executor gets a local branch. Only the project bridge pushes.
            git(target, "remote", "remove", "origin")
            target.rename(checkout)
        return checkout

    def consume_sources(self):
        processed = 0
        root = os.environ.get("APP_FEEDBACK_DOCUMENT_ROOT")
        handoffs = []
        for event in self.call("events")["events"]:
            payload = event.get("payload") if isinstance(event, dict) else None
            documents = payload.get("documents") if isinstance(payload, dict) else None
            record = _handoff_record(event, documents)
            project_name = _bridge_project(self)
            if project_name:
                record["project"] = project_name
            repo = _bridge_repository(self)
            try:
                checkout = self.prepare(event["task"])
                if _document_refs(documents):
                    if not root:
                        raise ProjectError("development document root is not configured")
                    install_task_documents(checkout, documents, root)
                    record["handoff"] = "copied"
                    record["checksum_match"] = True
                else:
                    record["handoff"] = "no_files"
                self.call("execution/request", {"sequence": event["sequence"]})
                self.call("events/ack", {"sequence": event["sequence"]})
                record["acked"] = True
            except ProjectError as error:
                record["handoff"] = "failed"
                record["reason"] = _handoff_code(error)
                record["acked"] = False
                handoffs.append(record)
                _remember_handoff(handoffs, repo)
                raise
            except subprocess.CalledProcessError:
                record["handoff"] = "failed"
                record["reason"] = "operation_failed"
                record["acked"] = False
                handoffs.append(record)
                _remember_handoff(handoffs, repo)
                raise
            handoffs.append(record)
            _remember_handoff(handoffs, repo)
            processed += 1
        return processed

    def queue_integration(self, checkout, job, base):
        # Fetch into a clean repository with the trusted credential. The task
        # checkout receives only a local Git object and an immutable ref.
        # A ref that already names this Preview is left untouched so a running
        # executor is not fetched over.
        ref = integration_ref(base)
        try:
            already = git(checkout, "rev-parse", ref) == base
        except (OSError, subprocess.CalledProcessError):
            already = False
        if not already:
            with TemporaryDirectory(prefix="agent-base-") as staging:
                git(staging, "init", "--bare")
                git(staging, *self.credential_args(), "fetch", "--no-tags", "--",
                    self.forge.remote, "refs/heads/preview:" + ref)
                if git(staging, "rev-parse", ref) != base:
                    return
                # Executor-owned loose object buckets can be read-only for
                # this bridge. Retain the trusted fetch in Git's pack directory
                # instead of unpacking into those existing buckets.
                # Import only this repository's exact ref. Fetch's default
                # on-demand submodule discovery reads the executor's index.
                git(checkout, "fetch", "--keep", "--no-tags", "--no-recurse-submodules",
                    "--", staging, ref + ":" + ref)
        self.call("execution/integrate", {"id": job["id"], "base": base})

    def _queue_successor_outside_preview(self, execution_id, task, checked, pr_sha, preview):
        """Integrate a later commit that missed the current Preview.

        The recorded check stays the ancestor. A ready pull request is left
        alone while its head is still that check. Once the branch has moved
        and this Preview is not inside the new head, the old receipt cannot
        match, so the current Preview is queued. The local commit stays.
        """
        checkout = self.root / task
        if not valid_sha(pr_sha):
            return
        try:
            if not ancestor(checkout, checked, pr_sha):
                return
            contained = self.forge.commit_in_preview(preview, pr_sha)
        except (OSError, subprocess.CalledProcessError, ProjectError):
            return
        if contained is not False:
            return
        try:
            if ancestor(checkout, preview, pr_sha):
                return
        except (OSError, subprocess.CalledProcessError):
            return
        try:
            self.queue_integration(checkout, {"id": execution_id}, preview)
        except RequestError as error:
            if error.status != 409:
                raise
        except (OSError, subprocess.CalledProcessError, ProjectError):
            return

    def _refresh_unmerged_drafts(self):
        """Queue integration for a delivered commit Preview has not absorbed.

        A draft whose checked commit is still the pull request head is refreshed
        as before. A ready pull request whose head is that same commit stays
        with CI. A later commit that still contains the check is integrated
        when the current Preview is outside that commit. The local commit is
        not deleted.
        """
        payload = self.call("execution/activity")
        rows = payload.get("executions") if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            return
        try:
            preview = self.forge.preview_head()
        except (ProjectError, AttributeError):
            return
        if not valid_sha(preview):
            return
        pending = []
        for item in rows:
            if not isinstance(item, dict):
                continue
            if item.get("state") != "completed" or not item.get("delivered") or item.get("reason") == "no_change":
                continue
            execution_id = item.get("id")
            head = item.get("checked_head")
            if type(execution_id) is not int or not valid_sha(head):
                continue
            try:
                task = identifier(item.get("task"))
            except ServiceError:
                continue
            checkout = self.root / task
            if (not checkout.is_dir() or checkout.is_symlink()
                    or checkout.resolve() != checkout):
                continue
            try:
                if ancestor(checkout, head, preview):
                    continue
            except (OSError, subprocess.CalledProcessError):
                continue
            pending.append((execution_id, task, head))
        if not pending:
            return
        try:
            pulls = self.forge.open_pulls()
        except (ProjectError, AttributeError):
            return
        if not isinstance(pulls, list):
            return
        by_branch = {}
        for pr in pulls:
            if not isinstance(pr, dict):
                continue
            ref = (pr.get("head") or {}).get("ref")
            repo = ((pr.get("head") or {}).get("repo") or {}).get("full_name")
            if not isinstance(ref, str) or repo != getattr(self.forge, "repo", repo):
                continue
            by_branch.setdefault(ref, []).append(pr)
        for execution_id, task, head in pending:
            matches = by_branch.get(task_branch(task)) or []
            if len(matches) != 1:
                continue
            pr = matches[0]
            pr_sha = (pr.get("head") or {}).get("sha")
            if pr_sha != head:
                self._queue_successor_outside_preview(execution_id, task, head, pr_sha, preview)
                continue
            title = pr.get("title") if isinstance(pr.get("title"), str) else ""
            if pr.get("draft") is not True and re.match(r"(?i)^(?:draft|wip)\b", title.strip()) is None:
                continue
            # merge-base is false when the Preview object is missing locally.
            # Queue only when the forge compare says the commit is still outside.
            try:
                contained = self.forge.commit_in_preview(preview, head)
            except ProjectError:
                continue
            if contained is not False:
                continue
            try:
                self.queue_integration(self.root / task, {"id": execution_id}, preview)
            except RequestError as error:
                if error.status != 409:
                    raise
            except (OSError, subprocess.CalledProcessError, ProjectError):
                continue

    def _reopen_empty_documents(self):
        """Requeue a completed development task that cannot prove a local result.

        A real commit past the baseline is left in place for publish. A recorded
        no-change, a delivered check, and a current candidate stay unchanged.
        """
        payload = self.call("execution/activity")
        rows = payload.get("executions") if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            return
        for item in rows:
            if not isinstance(item, dict):
                continue
            if item.get("state") != "completed" or item.get("delivered") or item.get("reason") == "no_change":
                continue
            execution = item.get("id")
            if type(execution) is not int:
                continue
            try:
                task = identifier(item.get("task"))
            except ServiceError:
                continue
            checkout = self.root / task
            if checkout.is_symlink() or (checkout.exists() and checkout.resolve() != checkout):
                continue
            if not checkout.is_dir():
                self.call("execution/reopen-uncommitted", {"id": execution})
                continue
            try:
                head = git(checkout, "rev-parse", "HEAD")
            except (OSError, subprocess.CalledProcessError):
                self.call("execution/reopen-uncommitted", {"id": execution})
                continue
            recorded = item.get("checked_head")
            if isinstance(recorded, str) and valid_sha(recorded) and recorded != head:
                continue
            if development_is_unproven(checkout, task):
                self.call("execution/reopen-uncommitted", {"id": execution})

    def publish(self, job):
        task = identifier(job["task"])
        branch = task_branch(task)
        checkout = self.root / task
        head = job["checked_head"]
        if not valid_sha(head) or (checkout.exists() and checkout.resolve() != checkout):
            raise ProjectError("missing exact local check")
        # An empty or unbaselined worktree is not a delivery, for every development task.
        # A missing directory is handled by the recovery scan; an already-pushed head can
        # still bind the remote branch when this bridge no longer has the checkout.
        if checkout.is_dir() and not checkout.is_symlink() and development_is_unproven(
                checkout, task, checked_head=head):
            if type(job.get("id")) is int:
                self.call("execution/reopen-uncommitted", {"id": job["id"]})
            return None
        pr = self.forge.find(branch)
        if pr is None:
            # An owner PR already carries this checked commit. Bind that PR
            # instead of pushing agent/<task> and opening a second one.
            pr = self.forge.adopt_checked(head)
            adopted = pr is not None
        else:
            adopted = False
            self.forge.check_pull(pr, branch)
        if not adopted and (pr is None or pr["head"]["sha"] != head):
            # Import the immutable commit into a clean repo. GitHub credentials
            # are available only to the new repository.
            with TemporaryDirectory(prefix="agent-push-") as root:
                git(root, "init", "--bare")
                ref = f"refs/heads/{branch}"
                remote = git(root, *self.credential_args(), "ls-remote",
                             "--heads", "--", self.forge.remote, ref).split()
                if remote != [head, ref]:
                    git(root, "fetch", "--no-tags", "--", str(checkout), ref)
                    if git(root, "rev-parse", "FETCH_HEAD") != head:
                        raise ProjectError("task HEAD changed after local checks")
                    if remote and not (len(remote) == 2 and remote[1] == ref and valid_sha(remote[0])):
                        raise ProjectError("remote task branch is invalid")
                    if remote:
                        git(root, *self.credential_args(), "fetch", "--no-tags", "--",
                            self.forge.remote, ref + ":refs/agent/remote-tip")
                        if git(root, "rev-parse", "refs/agent/remote-tip") != remote[0]:
                            return None
                        # Another delivery already owns this branch. Do not
                        # force-push it, and do not fail the rest of this tick.
                        if not ancestor(root, remote[0], head):
                            return None
                    git(root, *self.credential_args(), "push", "--",
                        self.forge.remote, f"{head}:{ref}")
            display_title = job.get("title") if isinstance(job.get("title"), str) and job["title"].strip() else "Development task " + task
            pr = self.forge.create(branch, display_title[:240]) if pr is None else self.forge.pull(pr["number"])
        if adopted:
            pr = self.forge.check_bound(self.forge.pull(pr["number"]), head)
        else:
            self.forge.check_pull(pr, branch)
        if pr["head"]["sha"] != head:
            # GitHub can serve the old PR head immediately after the branch push.
            return None
        base = self.forge.preview_head()
        if not valid_sha(base):
            raise ProjectError("current Preview SHA is invalid")
        if not ancestor(checkout, base, head):
            kind, delivered = self.forge.preview_outcome(pr, head)
            if kind == "delivered":
                return delivered
            if kind == "own":
                return None
            self.queue_integration(checkout, job, base)
            return None
        if not adopted:
            # Quality Guard (W02): trusted rules resolved from the approved
            # base must pass before the PR is marked Ready.
            verify_ready(checkout, head, base, self.identity["project"], self.identity["environment"])
            pr = self.forge.ready(pr, branch, head)
        candidate = self.forge.candidate(pr)
        if candidate is None or candidate["base"] != base:
            # A failed exact-candidate receipt is not delivery. Reassign only
            # when the log names exit 41, 42 or 43. Leave every other failure
            # on this check so the next tick can read the log again.
            if candidate is None and getattr(self.forge, "forge_provider", "") == "gitea":
                failed = self.forge.repairable_failure(pr, base)
                if failed is not None:
                    self.call("execution/repair", {"id": job["id"], **failed})
            return None
        # Gitea leaves merge_commit_sha empty. The receipt already names the
        # deterministic merge, but Preview has not absorbed it. Recording the
        # check as delivered here would skip a later baseline refresh.
        # preview_outcome records the same quadruple once that merge is Preview.
        provider = getattr(self.forge, "forge_provider", "")
        if provider == "gitea" and not valid_sha(pr.get("merge_commit_sha")):
            return None
        return candidate

    def _acknowledge_finished_slot(self, slot):
        """Record the Actions receipt for a delivery Preview already contains.

        The slot stays until that receipt is stored. A missing or mismatched
        receipt leaves the slot in place. The status, the merge commit, and
        Preview ancestry all have to name the same quadruple.
        """
        if not isinstance(slot, dict):
            return False
        pr = slot.get("pr")
        head, base, merge, tree = (slot.get(name) for name in ("head", "base", "merge", "tree"))
        if type(pr) is not int or not all(map(valid_sha, (head, base, merge, tree))):
            return False
        try:
            statuses = self.forge.api(f"repos/{self.repo}/commits/{head}/statuses")
            commit = self.forge.api(f"repos/{self.repo}/git/commits/{merge}")
            preview = self.forge.preview_head()
            contained = self.forge.api(f"repos/{self.repo}/compare/{preview}...{merge}")
        except ProjectError:
            return False
        run = matching_actions_success(statuses, head, base, merge, tree)
        if (run is None or commit_parents(commit) != [base, head] or commit_tree(commit) != tree
                or not valid_sha(preview) or not compare_contains(contained)):
            return False
        try:
            recorded = self.call("execution/actions-receipt", {
                "pr": pr, "head": head, "base": base, "merge": merge, "tree": tree, "run_id": run,
            })
        except RequestError as error:
            if error.status != 409:
                raise
            return False
        sequence = recorded.get("sequence") if isinstance(recorded, dict) else None
        if type(sequence) is int:
            # The row only releases the slot. Acknowledging it stops a later
            # publisher from treating this historical receipt as a new deployment.
            try:
                self.call("macci/results/ack", {"sequence": sequence})
            except RequestError as error:
                if error.status != 404:
                    raise
        self.call("macci/published", {"merge": merge})
        return True

    def _checked_queue(self):
        payload = self.call("execution/checked")
        if not isinstance(payload, dict):
            return []
        jobs = payload.get("jobs")
        if not isinstance(jobs, list):
            return []
        slot = payload.get("slot")
        if jobs or not isinstance(slot, dict):
            return jobs
        if not self._acknowledge_finished_slot(slot):
            return []
        payload = self.call("execution/checked")
        refreshed = payload.get("jobs") if isinstance(payload, dict) else None
        return refreshed if isinstance(refreshed, list) else []

    def tick(self, *, admit_only=False):
        with self.tick_lock():
            # One document copy can fail its git command. The checked queue
            # still runs, and the copy is retried on the next tick.
            handoff_error = None
            try:
                self.consume_sources()
            except (ProjectError, subprocess.CalledProcessError) as error:
                handoff_error = error
            if admit_only:
                if handoff_error is not None:
                    raise handoff_error
                return None
            self._reopen_empty_documents()
            self._refresh_unmerged_drafts()
            jobs = self._checked_queue()
            if not jobs:
                if handoff_error is not None:
                    raise handoff_error
                return None
            first_error = None
            for job in jobs:
                try:
                    candidate = self.publish(job)
                except Exception as error:
                    if first_error is None:
                        first_error = error
                    continue
                if candidate is None:
                    continue
                self.call("execution/delivered", {"id": job["id"], "candidate": candidate})
                return candidate
            if first_error is not None:
                raise first_error
            if handoff_error is not None:
                raise handoff_error
            return None


# Full messages only. A substring such as "not configured" also appears in
# credential and forge failures, and those are not a missing document root.
_HANDOFF_CODES = {
    "development document root is not configured": "root_unavailable",
    "development document root is unavailable": "root_unavailable",
    "project git credential is not configured": "credential_unconfigured",
    "project git credential is unavailable": "credential_unavailable",
    "project git credential is unsafe": "credential_unsafe",
    "forge token is not configured": "forge_unconfigured",
    "development document reference is invalid": "invalid_reference",
    "development document size does not match": "size_mismatch",
    "development document is missing": "missing",
    "development document checksum does not match": "checksum_mismatch",
    "task document version changed": "version_changed",
    "development documents were not delivered": "not_delivered",
    "task document directory is unsafe": "unsafe_path",
    "task document path is unsafe": "unsafe_path",
    "project workspace path contains a symlink": "unsafe_path",
    "task workspace path contains a symlink": "unsafe_path",
    "existing workspace belongs to another branch": "workspace_conflict",
    "project token does not match the configured Preview": "identity_mismatch",
}


def _handoff_code(error):
    text = str(error)
    coded = _HANDOFF_CODES.get(text)
    if coded:
        return coded
    prefix = "forge rejected request: "
    suffix = text[len(prefix):] if text.startswith(prefix) else ""
    if suffix.isdigit() and len(suffix) == 3:
        return "forge_rejected"
    return "blocked"


def _bridge_repository(bridge):
    return getattr(bridge, "repo", None)


def _bridge_project(bridge):
    identity = getattr(bridge, "identity", None)
    name = identity.get("project") if isinstance(identity, dict) else None
    if isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}\Z", name):
        return name
    return None


def _clip(value, limit):
    return value if isinstance(value, str) and len(value) <= limit else None


def _handoff_record(event, documents):
    external = event.get("external_id") if isinstance(event, dict) else None
    task = event.get("task") if isinstance(event, dict) else None
    sequence = event.get("sequence") if isinstance(event, dict) else None
    return {
        "external_id": external if isinstance(external, str) and len(external) <= 40 else None,
        "task": task if isinstance(task, str) and len(task) <= 80 else None,
        "sequence": sequence if type(sequence) is int else None,
        "documents": status_documents(documents),
        "handoff": "pending",
        "acked": False,
    }


def _remember_handoff(items, repository):
    try:
        publish_runtime_status("project", {"handoff": list(items[-20:])}, repository=repository)
    except Exception:
        return


def _public_feedback(item):
    if not isinstance(item, dict):
        return None
    execution, pr = item.get("execution"), item.get("pr")
    head = item.get("head")
    return {
        "external_id": _clip(item.get("external_id"), 40),
        "execution": execution if type(execution) is int else None,
        "state": _clip(item.get("state"), 40),
        "hold_reason": _clip(item.get("hold_reason"), 80),
        "pr": pr if type(pr) is int else None,
        "head": head if valid_sha(head) else None,
    }


def _public_stages(item):
    timeline = item.get("timeline") if isinstance(item, dict) else None
    if not isinstance(timeline, list):
        return []
    stages = []
    for event in timeline:
        stage = event.get("stage") if isinstance(event, dict) else None
        if isinstance(stage, str) and re.fullmatch(r"[a-z0-9_]{1,40}", stage):
            stages.append(stage)
        if len(stages) == 40:
            break
    return stages


def _public_execution(item):
    if not isinstance(item, dict):
        return None
    execution = item.get("id")
    head = item.get("checked_head")
    delivered = item.get("delivered")
    if delivered in (0, 1):
        delivered = bool(delivered)
    elif type(delivered) is not bool:
        delivered = None
    from .execution import POSTURES, execution_posture
    posture = item.get("posture")
    if posture not in POSTURES:
        posture = execution_posture(
            item.get("state"), item.get("reason"), item.get("hold_reason"),
            recovery=item.get("recovery") is True)
    count = item.get("recovery_count")
    if type(count) is not int or not 0 <= count <= 1000:
        count = 0
    return {
        "id": execution if type(execution) is int else None,
        "task": _clip(item.get("task"), 80),
        "state": _clip(item.get("state"), 40),
        "reason": _clip(item.get("reason"), 120),
        "hold_reason": _clip(item.get("hold_reason"), 80),
        "title": _clip(item.get("title"), 160),
        "checked_head": head if valid_sha(head) else None,
        "delivered": delivered,
        "posture": posture,
        "recovery": item.get("recovery") is True,
        "recovery_count": count,
        "documents": item.get("documents") is True,
        "timeline": _public_stages(item),
    }


def publish_project_activity(project):
    """Publish task and execution rows from the existing application endpoints."""
    try:
        feedback = project.call("execution/feedback")
        activity = project.call("execution/activity")
    except Exception:
        return
    if not isinstance(feedback, dict) or not isinstance(activity, dict):
        return
    rows = [item for item in (_public_feedback(row) for row in (feedback.get("feedback") or [])[:40])
            if item is not None]
    executions = [item for item in (_public_execution(row) for row in (activity.get("executions") or [])[:40])
                  if item is not None]
    publish_runtime_status("project", {"feedback": rows, "executions": executions},
                           repository=getattr(project, "repo", None))


def watch_problem(error):
    from app.github_budget import BudgetDeferred, classify

    if isinstance(error, BudgetDeferred):
        return ("rate_limited", error.retry_at) if error.retry_at else ("budget_unavailable", None)
    if isinstance(error, (RequestError, HTTPError)):
        status = error.status if isinstance(error, RequestError) else error.code
        rate = classify(status, error.headers, now=int(time.time())) if isinstance(error, HTTPError) else {}
        if status == 429 or rate.get("throttle"):
            return "rate_limited", rate.get("retry_at")
        if status == 409:
            return "conflict", None
        if status in (401, 403):
            return "permission_denied", None
        if status >= 500:
            return "service_unavailable", None
        return "request_rejected", None
    if isinstance(error, ServiceUnavailable):
        if isinstance(error.__cause__, PermissionError):
            return "permission_denied", None
        return "service_unavailable", None
    if isinstance(error, PermissionError):
        return "permission_denied", None
    if isinstance(error, BlockingIOError):
        return "conflict", None
    if isinstance(error, (URLError, OSError, subprocess.TimeoutExpired)):
        return "network_or_io", None
    if isinstance(error, subprocess.CalledProcessError):
        return "operation_failed", None
    return "project_blocked", None


def _watch_detail(error):
    """Short public failure text. Long credentials and paths are not status."""
    text = " ".join(str(error).split())
    text = re.sub(r"[A-Za-z0-9_/+:=-]{24,}", "[redacted]", text)
    return text[:180]


def watch_project(cycle, diagnostics, *, sleep=time.sleep, repository=None):
    previous = None
    failures = 0
    problem = last_written = None
    while True:
        delay = 5
        try:
            result = cycle()
        except (RequestError, ProjectError, ServiceUnavailable, OSError, sqlite3.OperationalError, subprocess.SubprocessError) as error:
            category, retry_at = watch_problem(error)
            failures = failures + 1 if category == problem else 1
            problem = category
            alert = category in {"permission_denied", "request_rejected", "project_blocked"}
            delay = min(300, (60 if alert else 5) * 2 ** min(failures - 1, 6))
            if category == "rate_limited":
                delay = max(60, delay, min(86400, (retry_at or 0) - time.time()))
            record = {"state": "blocked" if alert else "retrying", "category": category,
                      "attempts": failures, "retry_at": int(time.time() + delay),
                      "detail": _watch_detail(error)}
            if failures == 1:
                print(json.dumps(record), file=sys.stderr, flush=True)
        else:
            if result != previous:
                print(json.dumps(result), flush=True)
            previous = result
            failures, problem = 0, None
            record = {"state": "running"}
        try:
            if record != last_written:
                diagnostics.parent.mkdir(parents=True, exist_ok=True)
                with NamedTemporaryFile(mode="w", dir=diagnostics.parent, delete=False) as stream:
                    staging = Path(stream.name)
                    try:
                        json.dump(record, stream)
                        stream.flush()
                        os.fsync(stream.fileno())
                        os.replace(staging, diagnostics)
                        last_written = record
                    finally:
                        staging.unlink(missing_ok=True)
        except OSError:
            print("project watcher diagnostics could not be persisted", file=sys.stderr, flush=True)
        watch = {"state": record.get("state")}
        if isinstance(record.get("category"), str):
            watch["category"] = record["category"]
        if type(record.get("attempts")) is int:
            watch["attempts"] = record["attempts"]
        if type(record.get("retry_at")) is int:
            watch["retry_at"] = record["retry_at"]
        if isinstance(record.get("detail"), str) and record["detail"]:
            watch["detail"] = record["detail"]
        publish_runtime_status("project", {"watch": watch}, repository=repository)
        sleep(delay)

def run_delivery_cycle(project, release, *, accept_sha=None):
    """Advance an isolated release, then let the bridge record the checked delivery.

    ``absorbed`` means Preview already contains the tested merge and the
    Actions receipt still has to be stored. That pass must not be skipped.
    A following pass stores the receipt, and the release then deploys it.
    """
    delivery = release.tick(accept_sha=accept_sha) if release else None
    candidate = None
    if not accept_sha:
        block = delivery is not None and delivery.get("state") not in {"complete", "absorbed"}
        candidate = project.tick(admit_only=block)
        if isinstance(delivery, dict) and delivery.get("state") == "absorbed":
            project.tick(admit_only=False)
            delivery = release.tick()
    return {"candidate": candidate, "delivery": delivery}


def main():
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--socket", type=Path, required=True)
    parser.add_argument("--token-file", type=Path, required=True)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--workspaces", type=Path, required=True)
    parser.add_argument("--watch", action="store_true")
    parser.add_argument("--release-state", type=Path)
    parser.add_argument("--deployment-adapter", type=Path)
    parser.add_argument("--accept-sha")
    args = parser.parse_args()
    if bool(args.release_state) != bool(args.deployment_adapter) or (args.accept_sha and not args.release_state):
        parser.error("delivery requires a state path and a deployment adapter")
    if args.accept_sha and (args.watch or not valid_sha(args.accept_sha)):
        parser.error("acceptance requires one exact SHA and a single invocation")
    repo = repository(args.repository)
    project = release = None
    if args.release_state:
        from .release import IsolatedRelease

        adapter = args.deployment_adapter
        if not adapter.is_absolute() or not adapter.is_file():
            parser.error("deployment adapter must be an existing absolute executable")

        def deploy(environment, sha):
            subprocess.run([str(adapter), "deploy", environment, sha], check=True, timeout=300)

        def observe(environment):
            try:
                raw = subprocess.check_output([str(adapter), "observe", environment], text=True, timeout=20)
                return json.loads(raw)
            except (OSError, subprocess.SubprocessError, ValueError):
                return None


    def cycle():
        nonlocal project, release
        try:
            token = read_token(args.token_file)
        except (OSError, RuntimeError, UnicodeError) as error:
            raise PermissionError("project credential unavailable") from error
        if project is None or project.token != token:
            project = Project(args.socket, token, repo, args.workspaces)
            release = None
        if args.release_state and release is None:
            release = IsolatedRelease(project, args.release_state, deploy, observe)
        try:
            return run_delivery_cycle(project, release, accept_sha=args.accept_sha)
        finally:
            publish_project_activity(project)

    if args.watch:
        key = hashlib.sha256(repo.encode()).hexdigest()
        watch_project(cycle, args.workspaces / f".watch-{key}.json", repository=repo)
    else:
        print(json.dumps(cycle()), flush=True)


if __name__ == "__main__":
    main()
