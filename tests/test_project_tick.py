from contextlib import contextmanager
import subprocess

from deploy.agent_service.project import Forge, Project, integration_ref


def test_blocked_task_does_not_starve_next_checked_task():
    project = Project.__new__(Project)

    @contextmanager
    def lock():
        yield

    project.tick_lock = lock
    project.consume_sources = lambda: 0
    jobs = [{"id": 1, "task": "a"}, {"id": 2, "task": "b"}]
    delivered = []

    def call(endpoint, data=None):
        if endpoint == "execution/activity":
            return {"executions": []}
        if endpoint == "execution/checked":
            return {"jobs": jobs}
        if endpoint == "execution/delivered":
            delivered.append(data)
            return {}
        raise AssertionError(endpoint)

    project.call = call

    def publish(job):
        if job["id"] == 1:
            raise RuntimeError("stale task branch")
        return {"pr": 9}

    project.publish = publish
    assert project.tick() == {"pr": 9}
    assert delivered == [{"id": 2, "candidate": {"pr": 9}}]


def test_document_git_failure_still_publishes_a_checked_task():
    project = Project.__new__(Project)

    @contextmanager
    def lock():
        yield

    project.tick_lock = lock

    def consume():
        raise subprocess.CalledProcessError(128, ["git", "fetch"])

    project.consume_sources = consume
    delivered = []

    def call(endpoint, data=None):
        if endpoint == "execution/activity":
            return {"executions": []}
        if endpoint == "execution/checked":
            return {"jobs": [{"id": 4, "task": "t", "checked_head": "a" * 40}]}
        if endpoint == "execution/delivered":
            delivered.append(data)
            return {}
        raise AssertionError(endpoint)

    project.call = call
    project.publish = lambda job: {"pr": 9}
    assert project.tick() == {"pr": 9}
    assert delivered == [{"id": 4, "candidate": {"pr": 9}}]


def test_document_git_failure_is_retried_when_the_queue_is_empty():
    project = Project.__new__(Project)

    @contextmanager
    def lock():
        yield

    project.tick_lock = lock
    project.consume_sources = lambda: (_ for _ in ()).throw(
        subprocess.CalledProcessError(128, ["git", "fetch"]))

    def call(endpoint, data=None):
        if endpoint == "execution/activity":
            return {"executions": []}
        if endpoint == "execution/checked":
            return {"jobs": []}
        raise AssertionError(endpoint)

    project.call = call
    try:
        project.tick()
    except subprocess.CalledProcessError as error:
        assert error.returncode == 128
    else:
        raise AssertionError("empty queue must retry the document copy")


def test_finished_preview_slot_is_acknowledged_before_the_next_check():
    project = Project.__new__(Project)
    project.repo = "example/queue"

    @contextmanager
    def lock():
        yield

    project.tick_lock = lock
    project.consume_sources = lambda: 0
    head, base, merge, tree = ("a" * 40, "b" * 40, "c" * 40, "d" * 40)
    slot = {"pr": 7, "head": head, "base": base, "merge": merge, "tree": tree}
    calls = []

    def call(endpoint, data=None):
        calls.append((endpoint, data))
        if endpoint == "execution/activity":
            return {"executions": []}
        if endpoint == "execution/checked":
            if not any(name == "macci/published" for name, _ in calls):
                return {"jobs": [], "slot": slot}
            return {"jobs": [{"id": 2, "task": "next", "checked_head": "e" * 40}]}
        if endpoint == "execution/actions-receipt":
            return {"sequence": 1}
        if endpoint == "macci/results/ack":
            return {"sequence": 1}
        if endpoint == "macci/published":
            return {"released": True}
        if endpoint == "execution/delivered":
            return {}
        raise AssertionError(endpoint)

    class Forge:
        def api(self, path):
            if path.endswith("/statuses"):
                return [{"context": "delivery-ci/exact-candidate", "status": "success", "id": 4,
                         "description": f"run=322 job=exact-candidate head={head} base={base} merge={merge} tree={tree}"}]
            if "/git/commits/" in path:
                return {"parents": [{"sha": base}, {"sha": head}], "commit": {"tree": {"sha": tree}}}
            if "/compare/" in path:
                return {"commits": [], "total_commits": 0}
            raise AssertionError(path)

        def preview_head(self):
            return "f" * 40

    project.call = call
    project.forge = Forge()
    project.publish = lambda job: {"pr": 8, "head": job["checked_head"], "base": base, "merge": merge, "tree": tree}
    assert project.tick()["pr"] == 8
    assert ("execution/actions-receipt", {
        "pr": 7, "head": head, "base": base, "merge": merge, "tree": tree, "run_id": "322",
    }) in calls
    assert ("macci/results/ack", {"sequence": 1}) in calls
    assert ("macci/published", {"merge": merge}) in calls


def test_delivered_draft_outside_preview_requests_one_integration(tmp_path, monkeypatch):
    from deploy.agent_service import project as bridge

    project = Project.__new__(Project)

    @contextmanager
    def lock():
        yield

    project.tick_lock = lock
    project.consume_sources = lambda: 0
    project.root = tmp_path
    task = "task1"
    checkout = tmp_path / task
    checkout.mkdir()
    subprocess.run(["/usr/bin/git", "-C", str(checkout), "init", "-q"], check=True)
    subprocess.run(["/usr/bin/git", "-C", str(checkout), "config", "user.email", "t@t"], check=True)
    subprocess.run(["/usr/bin/git", "-C", str(checkout), "config", "user.name", "t"], check=True)
    subprocess.run(["/usr/bin/git", "-C", str(checkout), "commit", "--allow-empty", "-qm", "head"], check=True)
    head = subprocess.check_output(["/usr/bin/git", "-C", str(checkout), "rev-parse", "HEAD"], text=True).strip()
    remote = tmp_path / "preview.git"
    subprocess.run(["/usr/bin/git", "init", "--bare", "-q", str(remote)], check=True)
    seed = tmp_path / "seed"
    seed.mkdir()
    subprocess.run(["/usr/bin/git", "-C", str(seed), "init", "-q"], check=True)
    subprocess.run(["/usr/bin/git", "-C", str(seed), "config", "user.email", "t@t"], check=True)
    subprocess.run(["/usr/bin/git", "-C", str(seed), "config", "user.name", "t"], check=True)
    (seed / "README.md").write_text("A real preview change\n")
    subprocess.run(["/usr/bin/git", "-C", str(seed), "add", "README.md"], check=True)
    subprocess.run(["/usr/bin/git", "-C", str(seed), "commit", "-qm", "preview"], check=True)
    subprocess.run(["/usr/bin/git", "-C", str(seed), "push", "-q", str(remote), "HEAD:refs/heads/preview"], check=True)
    preview = subprocess.check_output(["/usr/bin/git", "--git-dir", str(remote), "rev-parse", "refs/heads/preview"], text=True).strip()
    blob = subprocess.check_output(
        ["/usr/bin/git", "-C", str(seed), "rev-parse", "HEAD:README.md"], text=True,
    ).strip()
    blocked_bucket = checkout / ".git" / "objects" / blob[:2]
    blocked_bucket.mkdir(exist_ok=True)
    blocked_bucket.chmod(0o555)
    # Git's on-demand submodule discovery otherwise opens the index, even
    # when the bridge requests only one ref from its local staging repository.
    index = checkout / ".git" / "index"
    subprocess.run(["/usr/bin/git", "-C", str(checkout), "read-tree", "HEAD"], check=True)
    index.chmod(0o000)
    fetched = []
    original_git = bridge.git

    def observe_git(path, *args):
        if path == checkout and args[:1] == ("fetch",):
            fetched.append(args)
        return original_git(path, *args)

    monkeypatch.setattr(bridge, "git", observe_git)
    calls = []

    def call(endpoint, data=None):
        calls.append((endpoint, data))
        if endpoint == "execution/activity":
            return {"executions": [{
                "id": 21, "task": task, "state": "completed", "delivered": True,
                "checked_head": head, "reason": None,
            }]}
        if endpoint == "execution/checked":
            return {"jobs": []}
        if endpoint == "execution/integrate":
            return {"execution": 30}
        raise AssertionError(endpoint)

    class Forge:
        def preview_head(self):
            return preview

        def open_pulls(self):
            return [{"draft": True, "title": "WIP: ordinary",
                     "head": {"ref": "agent/" + task, "sha": head}}]

        def commit_in_preview(self, preview_sha, commit):
            assert preview_sha == preview and commit == head
            return False

    project.call = call
    project.credential_args = lambda: []
    project.forge = Forge()
    project.forge.remote = str(remote)
    try:
        assert project.tick() is None
        assert list((checkout / ".git" / "objects" / "pack").glob("*.pack"))
        assert not (blocked_bucket / blob[2:]).exists()
        assert len(fetched) == 1 and "--no-recurse-submodules" in fetched[0]
    finally:
        index.chmod(0o644)
        blocked_bucket.chmod(0o755)
    assert ("execution/integrate", {"id": 21, "base": preview}) in calls
    stored = subprocess.check_output(
        ["/usr/bin/git", "-C", str(checkout), "rev-parse", integration_ref(preview)], text=True,
    ).strip()
    assert stored == preview


def test_delivered_commit_already_in_preview_is_not_integrated(tmp_path):
    project = Project.__new__(Project)

    @contextmanager
    def lock():
        yield

    project.tick_lock = lock
    project.consume_sources = lambda: 0
    project.root = tmp_path
    task = "task1"
    checkout = tmp_path / task
    checkout.mkdir()
    subprocess.run(["/usr/bin/git", "-C", str(checkout), "init", "-q"], check=True)
    subprocess.run(["/usr/bin/git", "-C", str(checkout), "config", "user.email", "t@t"], check=True)
    subprocess.run(["/usr/bin/git", "-C", str(checkout), "config", "user.name", "t"], check=True)
    subprocess.run(["/usr/bin/git", "-C", str(checkout), "commit", "--allow-empty", "-qm", "head"], check=True)
    head = subprocess.check_output(["/usr/bin/git", "-C", str(checkout), "rev-parse", "HEAD"], text=True).strip()
    calls = []

    def call(endpoint, data=None):
        calls.append((endpoint, data))
        if endpoint == "execution/activity":
            return {"executions": [{
                "id": 21, "task": task, "state": "completed", "delivered": True,
                "checked_head": head, "reason": None,
            }]}
        if endpoint == "execution/checked":
            return {"jobs": []}
        raise AssertionError(endpoint)

    class Forge:
        def preview_head(self):
            return "f" * 40

        def open_pulls(self):
            return [{"draft": True, "title": "WIP: ordinary",
                     "head": {"ref": "agent/" + task, "sha": head}}]

        def commit_in_preview(self, preview, commit):
            return True

    project.call = call
    project.forge = Forge()
    assert project.tick() is None
    assert all(name != "execution/integrate" for name, _ in calls)


def test_ready_delivered_pr_is_not_refreshed(tmp_path):
    project = Project.__new__(Project)

    @contextmanager
    def lock():
        yield

    project.tick_lock = lock
    project.consume_sources = lambda: 0
    project.root = tmp_path
    task = "task1"
    checkout = tmp_path / task
    checkout.mkdir()
    subprocess.run(["/usr/bin/git", "-C", str(checkout), "init", "-q"], check=True)
    subprocess.run(["/usr/bin/git", "-C", str(checkout), "config", "user.email", "t@t"], check=True)
    subprocess.run(["/usr/bin/git", "-C", str(checkout), "config", "user.name", "t"], check=True)
    subprocess.run(["/usr/bin/git", "-C", str(checkout), "commit", "--allow-empty", "-qm", "head"], check=True)
    head = subprocess.check_output(["/usr/bin/git", "-C", str(checkout), "rev-parse", "HEAD"], text=True).strip()
    calls = []

    def call(endpoint, data=None):
        calls.append((endpoint, data))
        if endpoint == "execution/activity":
            return {"executions": [{
                "id": 49, "task": task, "state": "completed", "delivered": True,
                "checked_head": head, "reason": None,
            }]}
        if endpoint == "execution/checked":
            return {"jobs": []}
        raise AssertionError(endpoint)

    class Forge:
        def preview_head(self):
            return "f" * 40

        def open_pulls(self):
            return [{"draft": False, "title": "Development task",
                     "head": {"ref": "agent/" + task, "sha": head}}]

        def commit_in_preview(self, preview, commit):
            raise AssertionError("ready PR is not compared again")

    project.call = call
    project.forge = Forge()
    assert project.tick() is None
    assert all(name != "execution/integrate" for name, _ in calls)


def test_ready_successor_outside_preview_is_integrated(tmp_path):
    project = Project.__new__(Project)

    @contextmanager
    def lock():
        yield

    project.tick_lock = lock
    project.consume_sources = lambda: 0
    project.root = tmp_path
    task = "task1"
    checkout = tmp_path / task
    checkout.mkdir()
    subprocess.run(["/usr/bin/git", "-C", str(checkout), "init", "-q"], check=True)
    subprocess.run(["/usr/bin/git", "-C", str(checkout), "config", "user.email", "t@t"], check=True)
    subprocess.run(["/usr/bin/git", "-C", str(checkout), "config", "user.name", "t"], check=True)
    subprocess.run(["/usr/bin/git", "-C", str(checkout), "commit", "--allow-empty", "-qm", "checked"], check=True)
    checked = subprocess.check_output(["/usr/bin/git", "-C", str(checkout), "rev-parse", "HEAD"], text=True).strip()
    subprocess.run(["/usr/bin/git", "-C", str(checkout), "commit", "--allow-empty", "-qm", "integrated"], check=True)
    successor = subprocess.check_output(["/usr/bin/git", "-C", str(checkout), "rev-parse", "HEAD"], text=True).strip()
    remote = tmp_path / "preview.git"
    subprocess.run(["/usr/bin/git", "init", "--bare", "-q", str(remote)], check=True)
    seed = tmp_path / "seed"
    seed.mkdir()
    subprocess.run(["/usr/bin/git", "-C", str(seed), "init", "-q"], check=True)
    subprocess.run(["/usr/bin/git", "-C", str(seed), "config", "user.email", "t@t"], check=True)
    subprocess.run(["/usr/bin/git", "-C", str(seed), "config", "user.name", "t"], check=True)
    subprocess.run(["/usr/bin/git", "-C", str(seed), "commit", "--allow-empty", "-qm", "preview"], check=True)
    subprocess.run(["/usr/bin/git", "-C", str(seed), "push", "-q", str(remote), "HEAD:refs/heads/preview"], check=True)
    preview = subprocess.check_output(
        ["/usr/bin/git", "--git-dir", str(remote), "rev-parse", "refs/heads/preview"], text=True).strip()
    calls = []

    def call(endpoint, data=None):
        calls.append((endpoint, data))
        if endpoint == "execution/activity":
            return {"executions": [{
                "id": 21, "task": task, "state": "completed", "delivered": True,
                "checked_head": checked, "reason": None,
            }]}
        if endpoint == "execution/checked":
            return {"jobs": []}
        if endpoint == "execution/integrate":
            return {"execution": 40}
        raise AssertionError(endpoint)

    class Forge:
        def preview_head(self):
            return preview

        def open_pulls(self):
            return [{"draft": False, "title": "Development task",
                     "head": {"ref": "agent/" + task, "sha": successor}}]

        def commit_in_preview(self, preview_sha, commit):
            assert preview_sha == preview and commit == successor
            return False

    project.call = call
    project.credential_args = lambda: []
    project.forge = Forge()
    project.forge.remote = str(remote)
    assert project.tick() is None
    assert ("execution/integrate", {"id": 21, "base": preview}) in calls
    assert subprocess.check_output(
        ["/usr/bin/git", "-C", str(checkout), "rev-parse", "HEAD"], text=True,
    ).strip() == successor


def test_ready_successor_on_current_preview_is_not_integrated(tmp_path):
    project = Project.__new__(Project)

    @contextmanager
    def lock():
        yield

    project.tick_lock = lock
    project.consume_sources = lambda: 0
    project.root = tmp_path
    task = "task1"
    checkout = tmp_path / task
    checkout.mkdir()
    subprocess.run(["/usr/bin/git", "-C", str(checkout), "init", "-q"], check=True)
    subprocess.run(["/usr/bin/git", "-C", str(checkout), "config", "user.email", "t@t"], check=True)
    subprocess.run(["/usr/bin/git", "-C", str(checkout), "config", "user.name", "t"], check=True)
    subprocess.run(["/usr/bin/git", "-C", str(checkout), "commit", "--allow-empty", "-qm", "preview"], check=True)
    preview = subprocess.check_output(["/usr/bin/git", "-C", str(checkout), "rev-parse", "HEAD"], text=True).strip()
    subprocess.run(["/usr/bin/git", "-C", str(checkout), "commit", "--allow-empty", "-qm", "checked"], check=True)
    checked = subprocess.check_output(["/usr/bin/git", "-C", str(checkout), "rev-parse", "HEAD"], text=True).strip()
    subprocess.run(["/usr/bin/git", "-C", str(checkout), "commit", "--allow-empty", "-qm", "integrated"], check=True)
    successor = subprocess.check_output(["/usr/bin/git", "-C", str(checkout), "rev-parse", "HEAD"], text=True).strip()
    calls = []

    def call(endpoint, data=None):
        calls.append((endpoint, data))
        if endpoint == "execution/activity":
            return {"executions": [{
                "id": 21, "task": task, "state": "completed", "delivered": True,
                "checked_head": checked, "reason": None,
            }]}
        if endpoint == "execution/checked":
            return {"jobs": []}
        raise AssertionError(endpoint)

    class Forge:
        def preview_head(self):
            return preview

        def open_pulls(self):
            return [{"draft": False, "title": "Development task",
                     "head": {"ref": "agent/" + task, "sha": successor}}]

        def commit_in_preview(self, preview_sha, commit):
            assert commit == successor
            return False

    project.call = call
    project.forge = Forge()
    assert project.tick() is None
    assert all(name != "execution/integrate" for name, _ in calls)


def test_open_pulls_reads_the_second_gitea_page(monkeypatch):
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setenv("APP_FORGE_BASE_URL", "http://127.0.0.1:3000/api/v1")
    monkeypatch.setenv("APP_FORGE_TOKEN", "t" * 40)
    forge = Forge("layho/demo")
    calls = []

    def api(path, *fields):
        calls.append((path, fields))
        page = "1"
        for token in fields:
            if token.startswith("page="):
                page = token.split("=", 1)[1]
        if page == "1":
            return [{"head": {"ref": "other", "repo": {"full_name": "layho/demo"}}}] * 50
        return [{"number": 206, "draft": True, "title": "WIP: ordinary",
                 "head": {"ref": "agent/task1", "sha": "ab" * 20, "repo": {"full_name": "layho/demo"}}}]

    forge.api = api
    found = forge.open_pulls()
    assert [row.get("number") for row in found if row.get("number") == 206] == [206]
    assert calls[0][1] == ("--method", "GET", "-f", "state=open", "-f", "limit=50", "-f", "page=1")
    assert calls[1][1] == ("--method", "GET", "-f", "state=open", "-f", "limit=50", "-f", "page=2")
    compared = {}

    def compare(path, *fields):
        compared["path"] = path
        return {"total_commits": 0}

    forge.api = compare
    assert forge.commit_in_preview("cd" * 20, "ab" * 20) is True
    assert compared["path"] == "repos/layho/demo/compare/" + ("cd" * 20) + "..." + ("ab" * 20)
    forge.api = lambda path, *fields: {"commits": []}
    assert forge.commit_in_preview("cd" * 20, "ab" * 20) is None


def test_unproven_slot_is_not_acknowledged():
    project = Project.__new__(Project)
    project.repo = "example/queue"

    @contextmanager
    def lock():
        yield

    project.tick_lock = lock
    project.consume_sources = lambda: 0
    head, base, merge, tree = ("a" * 40, "b" * 40, "c" * 40, "d" * 40)
    calls = []

    def call(endpoint, data=None):
        calls.append(endpoint)
        if endpoint == "execution/activity":
            return {"executions": []}
        if endpoint == "execution/checked":
            return {"jobs": [], "slot": {"pr": 7, "head": head, "base": base, "merge": merge, "tree": tree}}
        raise AssertionError(endpoint)

    class Forge:
        def api(self, path):
            if path.endswith("/statuses"):
                return [{"context": "delivery-ci/exact-candidate", "status": "failure", "id": 4,
                         "description": f"run=322 job=exact-candidate head={head} base={base} merge={merge} tree={tree}"}]
            if "/git/commits/" in path:
                return {"parents": [{"sha": base}, {"sha": head}], "commit": {"tree": {"sha": tree}}}
            if "/compare/" in path:
                return {"commits": [{}], "total_commits": 1}
            raise AssertionError(path)

        def preview_head(self):
            return "f" * 40

    project.call = call
    project.forge = Forge()
    assert project.tick() is None
    assert "execution/actions-receipt" not in calls
    assert "macci/published" not in calls
