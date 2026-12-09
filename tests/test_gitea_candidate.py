"""Gitea candidate registration uses the Actions quadruple, not merge_commit_sha."""

import subprocess
from pathlib import Path

from deploy.agent_service.project import (
    Forge, Project, actions_failure_report, actions_receipt, commit_parents, commit_tree, git,
)

HEAD = "b" * 40
BASE = "a" * 40
MERGE = "c" * 40
TREE = "d" * 40


def _description(head=HEAD, base=BASE, merge=MERGE, tree=TREE, run=316):
    return (f"run={run} job=exact-candidate head={head} base={base} "
            f"merge={merge} tree={tree}")


def _status(state, description, *, context="delivery-ci/exact-candidate", number=9):
    return {"id": number, "context": context, "status": state, "description": description}


def test_receipt_uses_the_newest_exact_candidate_row():
    rows = [
        _status("success", "Successful in 1s", context="delivery-ci / exact-candidate (pull_request)", number=6),
        _status("failure", _description(run=300), number=4),
        _status("success", _description(), number=9),
    ]
    assert actions_receipt(rows, HEAD)["state"] == "success"
    assert actions_receipt(rows, HEAD)["merge"] == MERGE
    pending = [_status("pending", _description(), number=11)]
    assert actions_receipt(pending, HEAD) is None


def test_gitea_commit_tree_may_be_nested():
    assert commit_tree({"tree": {"sha": TREE}}) == TREE
    assert commit_tree({"commit": {"tree": {"sha": TREE}}}) == TREE
    assert commit_parents({"parents": [{"sha": BASE}, {"sha": HEAD}]}) == [BASE, HEAD]


def test_gitea_candidate_comes_from_the_actions_receipt_when_merge_sha_is_absent():
    forge = Forge("layho/web-app-init-base-env")
    forge.forge_provider = "gitea"
    forge.preview_head = lambda: BASE

    def api(path, *fields):
        assert path.endswith("/statuses")
        return [_status("success", _description())]

    forge.api = api
    pr = {"number": 170, "head": {"sha": HEAD}, "merge_commit_sha": None}
    assert forge.candidate(pr) == {"pr": 170, "head": HEAD, "base": BASE, "merge": MERGE, "tree": TREE}


def test_failed_receipt_for_the_current_base_is_not_a_candidate():
    forge = Forge("layho/web-app-init-base-env")
    forge.forge_provider = "gitea"
    forge.preview_head = lambda: BASE
    forge.api = lambda path, *fields: [_status("failure", _description(run=318))]
    pr = {"number": 170, "head": {"sha": HEAD}, "merge_commit_sha": None}
    assert forge.candidate(pr) is None


def test_stale_receipt_base_is_not_the_current_preview_candidate():
    forge = Forge("layho/web-app-init-base-env")
    forge.forge_provider = "gitea"
    forge.preview_head = lambda: "e" * 40
    forge.api = lambda path, *fields: [_status("success", _description())]
    pr = {"number": 170, "head": {"sha": HEAD}, "merge_commit_sha": None}
    assert forge.candidate(pr) is None


def test_github_merge_sha_still_requires_parents_and_tree():
    forge = Forge("example/repo")
    forge.forge_provider = "github"
    forge.preview_head = lambda: BASE
    seen = {}

    def api(path, *fields):
        seen["path"] = path
        return {"tree": {"sha": TREE}, "parents": [{"sha": BASE}, {"sha": HEAD}]}

    forge.api = api
    pr = {"number": 12, "head": {"sha": HEAD}, "merge_commit_sha": MERGE}
    assert forge.candidate(pr)["tree"] == TREE
    assert seen["path"].endswith("/git/commits/" + MERGE)


def _host(tmp_path, forge):
    class Host(Project):
        def call(self, endpoint, data=None):
            if endpoint != "identity":
                raise AssertionError(endpoint)
            return {"repository": "layho/web-app-init-base-env", "environment": "preview", "project": "demo"}

        def queue_integration(self, checkout, job, base):
            self.integrated = base

    project = Host(Path("/dev/null"), "token", "layho/web-app-init-base-env", tmp_path / "ws", forge=forge)
    project.integrated = None
    return project


def _checkout(project, task):
    checkout = project.root / task
    checkout.mkdir()
    git(checkout, "init", "-b", "agent/" + task)
    subprocess.run(["/usr/bin/git", "-C", str(checkout), "-c", "user.name=Test",
                    "-c", "user.email=test@localhost", "-c", "commit.gpgsign=false",
                    "commit", "--allow-empty", "-m", "base"], check=True)
    git(checkout, "update-ref", "refs/agent/baseline", "HEAD")
    # An empty commit is not a development result. The publish path needs a real file.
    (checkout / "work.txt").write_text("work\n")
    git(checkout, "add", "--", "work.txt")
    subprocess.run(["/usr/bin/git", "-C", str(checkout), "-c", "user.name=Test",
                    "-c", "user.email=test@localhost", "-c", "commit.gpgsign=false",
                    "commit", "-m", "head"], check=True)
    return git(checkout, "rev-parse", "HEAD")


def test_preview_tip_that_is_the_tested_merge_is_delivered_instead_of_integrated(tmp_path):
    class Bridge(Forge):
        def __init__(self):
            super().__init__("layho/web-app-init-base-env")
            self.forge_provider = "gitea"

        def find(self, branch):
            return {"number": 170, "state": "open", "draft": False,
                    "base": {"ref": "preview", "repo": {"full_name": self.repo}},
                    "head": {"ref": branch, "sha": self.head, "repo": {"full_name": self.repo}}}

        def check_pull(self, pr, branch):
            return pr

        def preview_head(self):
            return "f" * 40

        def preview_outcome(self, pr, head):
            return "delivered", {"pr": 170, "head": head, "base": BASE, "merge": "f" * 40, "tree": TREE}

    forge = Bridge()
    project = _host(tmp_path, forge)
    forge.head = _checkout(project, "task170")
    candidate = project.publish({"task": "task170", "checked_head": forge.head})
    assert candidate["merge"] == "f" * 40
    assert project.integrated is None


def test_preview_outcome_reads_the_tested_tip():
    forge = Forge("layho/web-app-init-base-env")
    forge.forge_provider = "gitea"
    forge.preview_head = lambda: MERGE

    def api(path, *fields):
        if path.endswith("/statuses"):
            return [_status("success", _description())]
        return {"commit": {"tree": {"sha": TREE}}, "parents": [{"sha": BASE}, {"sha": HEAD}]}

    forge.api = api
    kind, delivered = forge.preview_outcome({"number": 170}, HEAD)
    assert kind == "delivered"
    assert delivered == {"pr": 170, "head": HEAD, "base": BASE, "merge": MERGE, "tree": TREE}


def test_preview_outcome_waits_when_this_head_is_merged_without_success():
    forge = Forge("layho/web-app-init-base-env")
    forge.forge_provider = "gitea"
    forge.preview_head = lambda: MERGE
    forge.api = lambda path, *fields: (
        [_status("failure", _description(run=318))] if path.endswith("/statuses")
        else {"tree": {"sha": TREE}, "parents": [{"sha": BASE}, {"sha": HEAD}]})
    assert forge.preview_outcome({"number": 170}, HEAD) == ("own", None)


def test_preview_outcome_is_foreign_when_preview_merged_another_head():
    forge = Forge("layho/web-app-init-base-env")
    forge.forge_provider = "gitea"
    forge.preview_head = lambda: MERGE
    forge.api = lambda path, *fields: {
        "tree": {"sha": TREE}, "parents": [{"sha": BASE}, {"sha": "e" * 40}]}
    assert forge.preview_outcome({"number": 170}, HEAD) == ("foreign", None)


def test_gitea_receipt_waits_until_preview_absorbs_the_merge(tmp_path, monkeypatch):
    import deploy.agent_service.project as project_module
    monkeypatch.setattr(project_module, "verify_ready", lambda *a, **k: None)

    class Bridge(Forge):
        def __init__(self):
            super().__init__("layho/web-app-init-base-env")
            self.forge_provider = "gitea"

        def find(self, branch):
            return {"number": 170, "state": "open", "draft": False, "merge_commit_sha": None,
                    "base": {"ref": "preview", "repo": {"full_name": self.repo}},
                    "head": {"ref": branch, "sha": self.head, "repo": {"full_name": self.repo}}}

        def check_pull(self, pr, branch, head=None):
            return pr

        def ready(self, pr, branch, head):
            return pr

        def preview_head(self):
            return self.base

        def candidate(self, pr):
            return {"pr": 170, "head": self.head, "base": self.base, "merge": MERGE, "tree": TREE}

    forge = Bridge()
    project = _host(tmp_path, forge)
    checkout = project.root / "task172"
    checkout.mkdir()
    git(checkout, "init", "-b", "agent/task172")
    subprocess.run(["/usr/bin/git", "-C", str(checkout), "-c", "user.name=Test",
                    "-c", "user.email=test@localhost", "-c", "commit.gpgsign=false",
                    "commit", "--allow-empty", "-m", "base"], check=True)
    forge.base = git(checkout, "rev-parse", "HEAD")
    git(checkout, "update-ref", "refs/agent/baseline", forge.base)
    (checkout / "work.txt").write_text("work\n")
    git(checkout, "add", "--", "work.txt")
    subprocess.run(["/usr/bin/git", "-C", str(checkout), "-c", "user.name=Test",
                    "-c", "user.email=test@localhost", "-c", "commit.gpgsign=false",
                    "commit", "-m", "head"], check=True)
    forge.head = git(checkout, "rev-parse", "HEAD")
    assert project.publish({"task": "task172", "checked_head": forge.head}) is None
    assert project.integrated is None


def test_exact_candidate_exit_codes_map_to_one_repair_phase():
    pytest_log = (
        "FAILED tests/test_demo.py::test_one - AssertionError\n"
        "##[error]Process completed with exit code 41.\n"
    )
    assert actions_failure_report(pytest_log) == {
        "phase": "pytest-failed",
        "failures": [{"file": "tests/test_demo.py", "test": "test_one"}],
    }
    assert actions_failure_report("##[error]Process completed with exit code 42.\n") == {
        "phase": "compile-failed", "failures": [{"category": "compile-failed"}],
    }
    assert actions_failure_report("##[error]Process completed with exit code 43.\n")["phase"] == "frontend-failed"
    assert actions_failure_report("##[error]Process completed with exit code 2.\n") is None
    both = ("##[error]Process completed with exit code 41.\n"
            "##[error]Process completed with exit code 43.\n")
    assert actions_failure_report(both) is None
    assert actions_failure_report("pytest failed without an exit line\n") is None


def test_actions_failure_reads_only_the_exact_candidate_job():
    forge = Forge("layho/web-app-init-base-env")
    forge.forge_provider = "gitea"
    seen = []

    def api(path, *fields):
        seen.append(path)
        return {"jobs": [
            {"id": 1, "name": "prepare", "conclusion": "success"},
            {"id": 2, "name": "exact-candidate", "conclusion": "failure"},
            {"id": "9", "name": "exact-candidate", "conclusion": "failure"},
        ]}

    forge.api = api
    forge._gitea_text = lambda path: "##[error]Process completed with exit code 43.\n"
    assert forge.actions_failure("348")["phase"] == "frontend-failed"
    assert seen == ["repos/layho/web-app-init-base-env/actions/runs/348/jobs"]
    forge._gitea_text = lambda path: "##[error]Process completed with exit code 7.\n"
    assert forge.actions_failure("348") is None
    assert forge.actions_failure("0") is None


def test_current_base_failure_is_reassigned_and_an_unknown_exit_is_not(tmp_path, monkeypatch):
    import deploy.agent_service.project as project_module
    monkeypatch.setattr(project_module, "verify_ready", lambda *a, **k: None)

    class Bridge(Forge):
        def __init__(self):
            super().__init__("layho/web-app-init-base-env")
            self.forge_provider = "gitea"
            self.report = {"run_id": "348", "pr": 170, "head": "", "base": "",
                           "merge": MERGE, "tree": TREE, "phase": "pytest-failed",
                           "failures": [{"file": "tests/test_demo.py", "test": "test_one"}]}

        def find(self, branch):
            return {"number": 170, "state": "open", "draft": False, "merge_commit_sha": None,
                    "base": {"ref": "preview", "repo": {"full_name": self.repo}},
                    "head": {"ref": branch, "sha": self.head, "repo": {"full_name": self.repo}}}

        def check_pull(self, pr, branch, head=None):
            return pr

        def ready(self, pr, branch, head):
            return pr

        def preview_head(self):
            return self.base

        def candidate(self, pr):
            return None

        def repairable_failure(self, pr, base):
            if self.report is None:
                return None
            return {**self.report, "head": self.head, "base": self.base}

    class Host(Project):
        def call(self, endpoint, data=None):
            if endpoint == "identity":
                return {"repository": "layho/web-app-init-base-env", "environment": "preview", "project": "demo"}
            self.calls.append((endpoint, data))
            return {"state": "pending"}

    forge = Bridge()
    project = Host(Path("/dev/null"), "token", "layho/web-app-init-base-env", tmp_path / "ws", forge=forge)
    project.calls = []
    checkout = project.root / "task348"
    checkout.mkdir()
    git(checkout, "init", "-b", "agent/task348")
    subprocess.run(["/usr/bin/git", "-C", str(checkout), "-c", "user.name=Test",
                    "-c", "user.email=test@localhost", "-c", "commit.gpgsign=false",
                    "commit", "--allow-empty", "-m", "base"], check=True)
    forge.base = git(checkout, "rev-parse", "HEAD")
    git(checkout, "update-ref", "refs/agent/baseline", forge.base)
    (checkout / "work.txt").write_text("work\n")
    git(checkout, "add", "--", "work.txt")
    subprocess.run(["/usr/bin/git", "-C", str(checkout), "-c", "user.name=Test",
                    "-c", "user.email=test@localhost", "-c", "commit.gpgsign=false",
                    "commit", "-m", "head"], check=True)
    forge.head = git(checkout, "rev-parse", "HEAD")
    assert project.publish({"task": "task348", "checked_head": forge.head, "id": 7}) is None
    endpoint, payload = project.calls[-1]
    assert endpoint == "execution/repair"
    assert payload["id"] == 7 and payload["phase"] == "pytest-failed" and payload["run_id"] == "348"
    forge.report = None
    project.calls.clear()
    assert project.publish({"task": "task348", "checked_head": forge.head, "id": 7}) is None
    assert project.calls == []


def test_foreign_preview_move_still_queues_integration(tmp_path):
    class Bridge(Forge):
        def __init__(self):
            super().__init__("layho/web-app-init-base-env")
            self.forge_provider = "gitea"

        def find(self, branch):
            return {"number": 170, "state": "open", "draft": False,
                    "base": {"ref": "preview", "repo": {"full_name": self.repo}},
                    "head": {"ref": branch, "sha": self.head, "repo": {"full_name": self.repo}}}

        def check_pull(self, pr, branch):
            return pr

        def preview_head(self):
            return "f" * 40

        def preview_outcome(self, pr, head):
            return "foreign", None

    forge = Bridge()
    project = _host(tmp_path, forge)
    forge.head = _checkout(project, "task171")
    assert project.publish({"task": "task171", "checked_head": forge.head}) is None
    assert project.integrated == "f" * 40
