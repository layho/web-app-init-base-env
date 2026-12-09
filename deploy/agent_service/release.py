"""Project-side delivery of exact MacCI candidates to an isolated application."""

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import time
from tempfile import TemporaryDirectory

from .client import RequestError
from .project import (
    ProjectError, actions_receipt, git, installed_runtime_mode, task_branch, valid_sha,
)
from .store import ServiceError

RECEIPT = ("repository", "project", "environment", "task", "pr", "head", "base", "merge", "tree", "run_id")


class IsolatedRelease:
    """Persist intent before GitHub or deployment effects and reconcile by SHA."""

    def __init__(self, project, state, deploy, observe):
        self.project, self.state = project, Path(state)
        self.deploy, self.observe = deploy, observe
        repo = project.forge.api(f"repos/{project.repo}")
        if (not repo.get("private") or repo.get("full_name", "").lower() != project.repo
                or project.repo in {"layho/web-app-init-base-env", "layho/macmini-office-app-panel",
                                    "layho/xiongzhan-ti-hunter"}):
            raise ProjectError("release requires an explicitly configured isolated private repository")

    def head(self, branch):
        body = self.project.forge.api(f"repos/{self.project.repo}/branches/{branch}")
        commit = body.get("commit") if isinstance(body, dict) else None
        sha = commit.get("sha") or commit.get("id") if isinstance(commit, dict) else None
        if not valid_sha(sha):
            raise ProjectError("remote branch SHA unavailable")
        return sha

    def _git_auth(self):
        """GitHub keeps its gh helper. Gitea uses only this application's helper."""
        if os.getenv("APP_FORGE_PROVIDER", "").strip().lower() == "gitea":
            return self.project.credential_args()
        return ("-c", "credential.helper=!gh auth git-credential")

    def _fetch_candidate(self, scratch, auth, remote, candidate_ref, branch_ref, row):
        """Fetch the tested merge. Gitea has no pull merge ref, so rebuild it."""
        try:
            git(scratch, *auth, "fetch", "--no-tags", "--", remote,
                f"{candidate_ref}:refs/remotes/candidate", f"{branch_ref}:refs/remotes/target")
            return git(scratch, "rev-parse", "refs/remotes/candidate")
        except (OSError, subprocess.CalledProcessError):
            if (os.getenv("APP_FORGE_PROVIDER", "").strip().lower() != "gitea"
                    or not str(candidate_ref).startswith("refs/pull/")):
                raise
        task_ref = "refs/heads/" + task_branch(row["task"])
        git(scratch, *auth, "fetch", "--no-tags", "--", remote,
            "refs/heads/preview:refs/remotes/base",
            f"{task_ref}:refs/remotes/head",
            f"{branch_ref}:refs/remotes/target")
        if (git(scratch, "rev-parse", "refs/remotes/base") != row["base"]
                or git(scratch, "rev-parse", "refs/remotes/head") != row["head"]):
            raise ProjectError("rebuilt refs do not match the test receipt")
        from deploy.macci.merge_refresh import deterministic_merge
        observed = deterministic_merge(scratch, row["base"], row["head"])
        if observed != row["merge"]:
            raise ProjectError("rebuilt merge does not match the test receipt")
        git(scratch, "update-ref", "refs/remotes/candidate", observed)
        return observed

    def _gitea(self):
        return os.getenv("APP_FORGE_PROVIDER", "").strip().lower() == "gitea"

    def _report_recovering(self, sha):
        """Record a retry. A receipt that is not stored yet must not hide the git error."""
        try:
            self.report(sha, "recovering")
        except (ServiceError, RequestError) as error:
            if error.status != 409 or "verified MacCI result" not in str(error):
                raise

    def _gitea_receipt_row(self):
        """Success receipt whose Preview ref is still the tested base.

        Gitea does not fill merge_commit_sha and does not publish a pull
        merge ref. The foundation coordinator pushes that merge for the
        foundation repository only. An isolated application uses this row
        to push the same commit. A failure receipt is not a row.
        """
        if not self._gitea() or self.project.identity.get("environment") != "preview":
            return None
        payload = self.project.call("execution/checked")
        jobs = payload.get("jobs") if isinstance(payload, dict) else None
        if not isinstance(jobs, list):
            return None
        forge = self.project.forge
        for job in jobs:
            if not isinstance(job, dict):
                continue
            task, head = job.get("task"), job.get("checked_head")
            if not isinstance(task, str) or not valid_sha(head):
                continue
            try:
                branch = task_branch(task)
            except ServiceError:
                continue
            pr = forge.find(branch)
            if not isinstance(pr, dict) or pr.get("draft") or type(pr.get("number")) is not int:
                continue
            if (pr.get("head") or {}).get("sha") != head:
                continue
            candidate = forge.candidate(pr)
            if not isinstance(candidate, dict):
                continue
            expected = {key: candidate.get(key) for key in ("pr", "head", "base", "merge", "tree")}
            if expected["pr"] != pr["number"] or expected["head"] != head:
                continue
            if not all(valid_sha(expected[name]) for name in ("base", "merge", "tree")):
                continue
            if self.head("preview") != expected["base"]:
                continue
            try:
                statuses = forge.api(f"repos/{self.project.repo}/commits/{head}/statuses")
            except (OSError, ProjectError):
                continue
            receipt = actions_receipt(statuses, head)
            if (receipt is None or receipt["state"] != "success"
                    or receipt["merge"] != expected["merge"] or receipt["tree"] != expected["tree"]
                    or receipt["base"] != expected["base"]):
                continue
            return {
                "repository": self.project.repo,
                "project": self.project.identity["project"],
                "environment": self.project.identity["environment"],
                "task": task,
                "run_id": receipt["run"],
                **expected,
            }
        return None

    def advance(self, row, branch):
        actual = self.head(branch)
        if actual == row["merge"]:
            return
        if actual != row["base"]:
            raise ProjectError(f"{branch} moved outside the delivery candidate")
        if branch == "preview":
            forge = self.project.forge
            pull = forge.check_pull(forge.pull(row["pr"]), task_branch(row["task"]), row["head"])
            if pull["draft"] or forge.candidate(pull) != {key: row[key] for key in ("pr", "head", "base", "merge", "tree")}:
                raise ProjectError("current PR is different from the tested candidate")
        elif self.head("preview") != row["merge"]:
            raise ProjectError("Preview ref no longer matches acceptance")
        remote = self.project.forge.remote
        auth = self._git_auth()
        with TemporaryDirectory(prefix="agent-delivery-") as scratch:
            git(scratch, "init", "--bare")
            branch_ref = "refs/heads/" + branch
            candidate_ref = (f"refs/pull/{row['pr']}/merge" if branch == "preview" else "refs/heads/preview")
            observed = self._fetch_candidate(scratch, auth, remote, candidate_ref, branch_ref, row)
            if observed != row["merge"] or git(scratch, "rev-parse", "refs/remotes/target") != row["base"]:
                raise ProjectError("fetched refs no longer match MacCI")
            if git(scratch, "show", "-s", "--format=%P %T", observed).split() != [
                row["base"], row["head"], row["tree"],
            ]:
                raise ProjectError("commit parents or tree differ from the test receipt")
            try:
                git(scratch, *auth, "push", "--", remote, f"{observed}:{branch_ref}")
            except (OSError, subprocess.SubprocessError):
                if self.head(branch) != observed:
                    raise
        if self.head(branch) != row["merge"]:
            raise ProjectError(f"GitHub has not observed the tested SHA on {branch}")

    def verify_runtime(self, branch, sha):
        current = self.observe(branch)
        if current != {"healthy": True, "sha": sha}:
            if self.head(branch) != sha:
                raise ProjectError(f"{branch} ref no longer matches the tested SHA")
            self.deploy(branch, sha)
            current = self.observe(branch)
        if current != {"healthy": True, "sha": sha} or self.head(branch) != sha:
            raise ProjectError(f"{branch} runtime does not match the tested SHA")

    def report(self, sha, state):
        return self.project.call("delivery/report", {"merge": sha, "state": state})["delivery"]

    def reconcile_preview(self, db, sha):
        # Record each attempt before calling the adapter. After a restart the
        # observed deployment wins, even if the original response was lost.
        if self.observe("preview") == {"healthy": True, "sha": sha}:
            db.execute("DELETE FROM preview_retries WHERE sha=?", (sha,))
            db.commit()
            return self.report(sha, "preview")["state"]
        state = self.report(sha, "recovering")["state"]
        now = int(time.time())
        retry = db.execute("SELECT attempts, retry_at FROM preview_retries WHERE sha=?", (sha,)).fetchone()
        if retry and retry["retry_at"] > now:
            return state
        if self.head("preview") != sha:
            return self.preview_changed(db, sha)
        attempts = min(6, retry["attempts"] + 1) if retry else 1
        db.execute("INSERT OR REPLACE INTO preview_retries VALUES (?, ?, ?)",
                   (sha, attempts, now + min(300, 10 * 2 ** (attempts - 1))))
        db.commit()
        try:
            self.deploy("preview", sha)
        except (OSError, subprocess.SubprocessError):
            # A timeout or an interrupted response can follow a successful switch.
            pass
        if self.head("preview") != sha:
            return self.preview_changed(db, sha)
        if self.observe("preview") != {"healthy": True, "sha": sha}:
            return state
        db.execute("DELETE FROM preview_retries WHERE sha=?", (sha,))
        db.commit()
        return self.report(sha, "preview")["state"]

    def preview_changed(self, db, sha):
        db.execute("UPDATE deliveries SET state='preview' WHERE sha=?", (sha,))
        db.commit()
        return self.report(sha, "changed")["state"]

    def tick(self, *, accept_sha=None):
        # Single mode has one publisher: the application coordinator. This
        # path must not also deploy Main or Preview.
        if installed_runtime_mode(self.project.repo) == "single":
            return {"state": "complete"}
        with self.project.tick_lock(), closing(sqlite3.connect(self.state)) as db:
            db.row_factory = sqlite3.Row
            db.execute("""CREATE TABLE IF NOT EXISTS deliveries (
                sha TEXT PRIMARY KEY, receipt TEXT NOT NULL, state TEXT NOT NULL
            )""")
            current = db.execute("SELECT * FROM deliveries WHERE state != 'complete'").fetchone()
            last = db.execute("SELECT sha FROM deliveries WHERE state='complete' ORDER BY rowid DESC LIMIT 1").fetchone()
            remote = self.project.call("delivery/status")["delivery"]
            if last and remote and remote["merge"] == last["sha"] and remote["state"] in ("accepted", "recovering_accepted"):
                self.project.call("delivery/report", {"merge": last["sha"], "state": "complete"})
            if last:
                # Repeat the idempotent release acknowledgement after a crash
                # between persisting the observed deployment and contacting IPC.
                self.project.call("macci/published", {"merge": last["sha"]})
            db.execute("""CREATE TABLE IF NOT EXISTS preview_retries (
                sha TEXT PRIMARY KEY, attempts INTEGER NOT NULL, retry_at INTEGER NOT NULL
            )""")
            if accept_sha and (not valid_sha(accept_sha) or current is None or current["sha"] != accept_sha):
                completed = db.execute(
                    "SELECT 1 FROM deliveries WHERE sha=? AND state='complete'", (accept_sha,),
                ).fetchone()
                if completed:
                    return {"state": "complete", "sha": accept_sha}
                raise ProjectError("acceptance does not match the running Preview")
            if accept_sha and current["state"] == "pending":
                raise ProjectError("Preview deployment is not verified")
            for result in self.project.call("macci/results")["results"]:
                if (result["project"], result["environment"], result["repository"]) != (
                    self.project.identity["project"], "preview", self.project.repo,
                ):
                    raise ProjectError("MacCI receipt is outside this project")
                if not result["current"] or result["state"] != "success":
                    self.project.call("macci/results/ack", {"sequence": result["sequence"]})
                    continue
                if current is not None and current["sha"] != result["merge"]:
                    continue
                binding = {key: result[key] for key in RECEIPT}
                db.execute("INSERT OR IGNORE INTO deliveries VALUES (?, ?, 'pending')",
                           (result["merge"], json.dumps(binding)))
                db.commit()
                self.project.call("macci/results/ack", {"sequence": result["sequence"]})
                current = db.execute("SELECT * FROM deliveries WHERE state != 'complete'").fetchone()
            if current is None and not accept_sha:
                row = self._gitea_receipt_row()
                if row is not None:
                    db.execute("INSERT OR IGNORE INTO deliveries VALUES (?, ?, 'pending')",
                               (row["merge"], json.dumps({key: row[key] for key in RECEIPT})))
                    db.commit()
                    try:
                        self.advance(row, "preview")
                    except (OSError, ProjectError, subprocess.SubprocessError):
                        self._report_recovering(row["merge"])
                        raise
                    return {"state": "absorbed", "sha": row["merge"]}
            if current is None:
                return {"state": "complete", "sha": last["sha"]} if last else None
            row = json.loads(current["receipt"])
            sha = row["merge"]
            try:
                actual = self.head("preview")
            except (OSError, ProjectError, subprocess.SubprocessError):
                self._report_recovering(sha)
                raise
            if current["state"] == "pending" and actual == row["base"] and not accept_sha:
                try:
                    self.advance(row, "preview")
                    actual = self.head("preview")
                except (OSError, ProjectError, subprocess.SubprocessError):
                    self._report_recovering(sha)
                    raise
            try:
                if actual != sha:
                    state = self.preview_changed(db, sha)
                else:
                    state = self.reconcile_preview(db, sha)
            except (ServiceError, RequestError) as error:
                if error.status != 409 or "verified MacCI result" not in str(error):
                    raise
                return {"state": "absorbed", "sha": sha}
            if state == "preview":
                db.execute("UPDATE deliveries SET state='preview' WHERE sha=?", (sha,))
                db.commit()
                if accept_sha:
                    state = self.project.call("delivery/accept", {"merge": sha})["delivery"]["state"]
            if state != "accepted":
                if accept_sha and state != "preview":
                    raise ProjectError("Preview deployment is not verified")
                return {"state": state, "sha": sha}
            db.execute("UPDATE deliveries SET state='accepted' WHERE sha=?", (sha,))
            db.commit()
            if self.head("preview") != sha:
                return {"state": self.preview_changed(db, sha), "sha": sha}
            if self.observe("preview") != {"healthy": True, "sha": sha}:
                return {"state": self.report(sha, "recovering")["state"], "sha": sha}
            self.advance(row, "main")
            self.verify_runtime("main", sha)
            db.execute("UPDATE deliveries SET state='complete' WHERE sha=?", (sha,))
            db.commit()
            self.report(sha, "complete")
            self.project.call("macci/published", {"merge": sha})
            return {"state": "complete", "sha": sha}
