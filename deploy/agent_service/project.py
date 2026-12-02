"""Project-side source consumption and GitHub candidate handoff."""

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import subprocess
import time
from tempfile import TemporaryDirectory

from .client import ServiceUnavailable, request
from .macci import SHA
from .store import identifier, repository


class ProjectError(RuntimeError):
    pass


def valid_sha(value):
    return isinstance(value, str) and SHA.fullmatch(value) is not None


def task_branch(task):
    return "agent/" + identifier(task)


def git(path, *args):
    return subprocess.check_output(
        ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", "-C", str(path), *args],
        text=True, timeout=120, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    ).strip()


def integration_ref(base):
    if not valid_sha(base):
        raise ProjectError("invalid integration base")
    return f"refs/agent/integration/{base}"


def ancestor(checkout, older, newer):
    result = subprocess.run(["/usr/bin/git", "-C", str(checkout), "merge-base", "--is-ancestor", older, newer],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
    return result.returncode == 0


class Forge:
    """Operate on the single repository bound to the project configuration."""

    def __init__(self, repo, *, budget_connection=None):
        self.repo = repository(repo)
        self.owner = self.repo.split("/", 1)[0]
        self.remote = f"https://github.com/{self.repo}.git"
        self.budget_connection = budget_connection

    def api(self, path, *fields):
        from app.github_budget import gh_json
        return gh_json(path, fields, connection=self.budget_connection)

    def pull(self, number):
        return self.api(f"repos/{self.repo}/pulls/{number}")

    def find(self, branch):
        rows = self.api(f"repos/{self.repo}/pulls", "--method", "GET", "-f", "state=open",
                        "-f", f"head={self.owner}:{branch}")
        if len(rows) > 1:
            raise ProjectError("multiple open PRs for task branch")
        return rows[0] if rows else None

    def create(self, branch, title):
        try:
            return self.api(f"repos/{self.repo}/pulls", "-f", f"title={title}",
                            "-f", f"head={branch}", "-f", "base=preview", "-F", "draft=true")
        except (subprocess.SubprocessError, OSError):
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
        return self.api(f"repos/{self.repo}/branches/preview")["commit"]["sha"]

    def candidate(self, pr):
        base = self.preview_head()
        head, merge = pr["head"]["sha"], pr.get("merge_commit_sha")
        if not all(map(valid_sha, (head, base, merge))):
            return None
        commit = self.api(f"repos/{self.repo}/git/commits/{merge}")
        tree = commit.get("tree", {}).get("sha")
        if [parent["sha"] for parent in commit.get("parents", [])] != [base, head] or not valid_sha(tree):
            return None
        return dict(pr=pr["number"], head=head, base=base, merge=merge, tree=tree)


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
            return checkout
        with TemporaryDirectory(dir=self.root, prefix=".clone-") as staging:
            target = Path(staging) / "checkout"
            git(staging, "-c", "credential.helper=!gh auth git-credential", "clone", "--single-branch",
                "--branch", "preview", "--", self.forge.remote, str(target))
            git(target, "switch", "-c", task_branch(task))
            # The executor gets a local branch. Only the project bridge pushes.
            git(target, "remote", "remove", "origin")
            target.rename(checkout)
        return checkout

    def consume_sources(self):
        processed = 0
        for event in self.call("events")["events"]:
            self.prepare(event["task"])
            self.call("execution/request", {"sequence": event["sequence"]})
            self.call("events/ack", {"sequence": event["sequence"]})
            processed += 1
        return processed

    def queue_integration(self, checkout, job, base):
        # Fetch into a clean repository with the trusted credential. The task
        # checkout receives only a local Git object and an immutable ref.
        ref = integration_ref(base)
        with TemporaryDirectory(prefix="agent-base-") as staging:
            git(staging, "init", "--bare")
            git(staging, "-c", "credential.helper=!gh auth git-credential", "fetch", "--no-tags", "--",
                self.forge.remote, "refs/heads/preview:" + ref)
            if git(staging, "rev-parse", ref) != base:
                return
            git(checkout, "fetch", "--no-tags", "--", staging, ref + ":" + ref)
        self.call("execution/integrate", {"id": job["id"], "base": base})

    def publish(self, job):
        task = identifier(job["task"])
        branch = task_branch(task)
        checkout = self.root / task
        head = job["checked_head"]
        if not valid_sha(head) or checkout.resolve() != checkout:
            raise ProjectError("missing exact local check")
        pr = self.forge.find(branch)
        if pr is not None:
            self.forge.check_pull(pr, branch)
        if pr is None or pr["head"]["sha"] != head:
            # Import the immutable commit into a clean repo. GitHub credentials
            # are available only to the new repository.
            with TemporaryDirectory(prefix="agent-push-") as root:
                git(root, "init", "--bare")
                ref = f"refs/heads/{branch}"
                remote = git(root, "-c", "credential.helper=!gh auth git-credential", "ls-remote",
                             "--heads", "--", self.forge.remote, ref).split()
                if remote != [head, ref]:
                    git(root, "fetch", "--no-tags", "--", str(checkout), ref)
                    if git(root, "rev-parse", "FETCH_HEAD") != head:
                        raise ProjectError("task HEAD changed after local checks")
                    git(root, "-c", "credential.helper=!gh auth git-credential", "push", "--",
                        self.forge.remote, f"{head}:{ref}")
            pr = self.forge.create(branch, "Development task " + task) if pr is None else self.forge.pull(pr["number"])
        self.forge.check_pull(pr, branch)
        if pr["head"]["sha"] != head:
            # GitHub can serve the old PR head immediately after the branch push.
            return None
        base = self.forge.preview_head()
        if not valid_sha(base):
            raise ProjectError("current Preview SHA is invalid")
        if not ancestor(checkout, base, head):
            self.queue_integration(checkout, job, base)
            return None
        pr = self.forge.ready(pr, branch, head)
        candidate = self.forge.candidate(pr)
        if candidate is not None and candidate["base"] != base:
            return None
        return candidate

    def tick(self, *, admit_only=False):
        with self.tick_lock():
            self.consume_sources()
            if admit_only:
                return None
            jobs = self.call("execution/checked")["jobs"]
            if not jobs:
                return None
            job = jobs[0]
            candidate = self.publish(job)
            if candidate is None:
                return None
            self.call("execution/delivered", {"id": job["id"], "candidate": candidate})
            return candidate



def main():
    import argparse
    from .github import read_token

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
    project = Project(args.socket, read_token(args.token_file), args.repository, args.workspaces)
    release = None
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

        release = IsolatedRelease(project, args.release_state, deploy, observe)

    previous = None
    while True:
        try:
            delivery = release.tick(accept_sha=args.accept_sha) if release else None
            candidate = None
            if not args.accept_sha:
                candidate = project.tick(admit_only=delivery is not None and delivery["state"] != "complete")
            result = {"candidate": candidate, "delivery": delivery}
            if result != previous or not args.watch:
                print(json.dumps(result), flush=True)
            previous = result
        except (ProjectError, ServiceUnavailable, OSError, subprocess.SubprocessError) as error:
            if not args.watch:
                raise
            print(f"project delivery deferred: {type(error).__name__}", flush=True)
        if not args.watch:
            break
        time.sleep(5)


if __name__ == "__main__":
    main()
