"""Project-side delivery of exact MacCI candidates to an isolated application."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
from tempfile import TemporaryDirectory

from .project import ProjectError, git, task_branch, valid_sha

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
        sha = self.project.forge.api(f"repos/{self.project.repo}/branches/{branch}")["commit"]["sha"]
        if not valid_sha(sha):
            raise ProjectError("remote branch SHA unavailable")
        return sha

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
        with TemporaryDirectory(prefix="agent-delivery-") as scratch:
            git(scratch, "init", "--bare")
            branch_ref = "refs/heads/" + branch
            candidate_ref = (f"refs/pull/{row['pr']}/merge" if branch == "preview" else "refs/heads/preview")
            git(scratch, "-c", "credential.helper=!gh auth git-credential", "fetch", "--no-tags", "--", remote,
                f"{candidate_ref}:refs/remotes/candidate", f"{branch_ref}:refs/remotes/target")
            observed = git(scratch, "rev-parse", "refs/remotes/candidate")
            if observed != row["merge"] or git(scratch, "rev-parse", "refs/remotes/target") != row["base"]:
                raise ProjectError("fetched refs no longer match MacCI")
            if git(scratch, "show", "-s", "--format=%P %T", observed).split() != [
                row["base"], row["head"], row["tree"],
            ]:
                raise ProjectError("commit parents or tree differ from the test receipt")
            try:
                git(scratch, "-c", "credential.helper=!gh auth git-credential", "push", "--", remote,
                    f"{observed}:{branch_ref}")
            except (OSError, subprocess.SubprocessError):
                if self.head(branch) != observed:
                    raise
        if self.head(branch) != row["merge"]:
            raise ProjectError(f"GitHub has not observed the tested SHA on {branch}")

    def verify_runtime(self, branch, sha):
        current = self.observe(branch)
        if current != {"healthy": True, "sha": sha}:
            self.deploy(branch, sha)
            current = self.observe(branch)
        if current != {"healthy": True, "sha": sha} or self.head(branch) != sha:
            raise ProjectError(f"{branch} runtime does not match the tested SHA")

    def tick(self, *, accept_sha=None):
        with self.project.tick_lock(), closing(sqlite3.connect(self.state)) as db:
            db.row_factory = sqlite3.Row
            db.execute("""CREATE TABLE IF NOT EXISTS deliveries (
                sha TEXT PRIMARY KEY, receipt TEXT NOT NULL, state TEXT NOT NULL
            )""")
            current = db.execute("SELECT * FROM deliveries WHERE state != 'complete'").fetchone()
            last = db.execute("SELECT sha FROM deliveries WHERE state='complete' ORDER BY rowid DESC LIMIT 1").fetchone()
            remote = self.project.call("delivery/status")["delivery"]
            if last and remote and remote["merge"] == last["sha"] and remote["state"] == "accepted":
                self.project.call("delivery/report", {"merge": last["sha"], "state": "complete"})
            if last:
                # Repeat the idempotent release acknowledgement after a crash
                # between persisting the observed deployment and contacting IPC.
                self.project.call("macci/published", {"merge": last["sha"]})
            if not accept_sha and remote and remote["state"] == "accepted":
                accept_sha = remote["merge"]
            if accept_sha:
                if not valid_sha(accept_sha) or current is None or current["sha"] != accept_sha:
                    completed = db.execute(
                        "SELECT 1 FROM deliveries WHERE sha=? AND state='complete'", (accept_sha,),
                    ).fetchone()
                    if completed:
                        return {"state": "complete", "sha": accept_sha}
                    raise ProjectError("acceptance does not match the running Preview")
                if current["state"] == "preview":
                    if self.observe("preview") != {"healthy": True, "sha": accept_sha}:
                        raise ProjectError("Preview is unhealthy or changed before acceptance")
                    self.project.call("delivery/report", {"merge": accept_sha, "state": "preview"})
                    self.project.call("delivery/accept", {"merge": accept_sha})
                    db.execute("UPDATE deliveries SET state='accepted' WHERE sha=?", (accept_sha,))
                    db.commit()
                elif current["state"] != "accepted":
                    raise ProjectError("Preview deployment is not verified")
                current = db.execute("SELECT * FROM deliveries WHERE sha=?", (accept_sha,)).fetchone()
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
            if current is None:
                return {"state": "complete", "sha": last["sha"]} if last else None
            row = json.loads(current["receipt"])
            if current["state"] == "pending":
                self.advance(row, "preview")
                self.verify_runtime("preview", row["merge"])
                db.execute("UPDATE deliveries SET state='preview' WHERE sha=?", (row["merge"],))
                db.commit()
                self.project.call("delivery/report", {"merge": row["merge"], "state": "preview"})
                return {"state": "preview", "sha": row["merge"]}
            if current["state"] == "accepted":
                self.advance(row, "main")
                self.verify_runtime("main", row["merge"])
                db.execute("UPDATE deliveries SET state='complete' WHERE sha=?", (row["merge"],))
                db.commit()
                self.project.call("delivery/report", {"merge": row["merge"], "state": "complete"})
                self.project.call("macci/published", {"merge": row["merge"]})
                return {"state": "complete", "sha": row["merge"]}
            if self.observe("preview") == {"healthy": True, "sha": row["merge"]}:
                self.project.call("delivery/report", {"merge": row["merge"], "state": "preview"})
            return {"state": "preview", "sha": row["merge"]}
