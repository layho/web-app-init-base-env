from contextlib import nullcontext
import json
import os
import subprocess
from types import SimpleNamespace

import pytest

from deploy.agent_service.project import ProjectError, git
from deploy.agent_service.release import IsolatedRelease


def test_isolated_release_recovers_after_push_and_accepts_exact_sha(tmp_path, monkeypatch):
    from deploy.agent_service import release as release_module
    from deploy.agent_service import macci
    import sqlite3

    now = [1000]
    monkeypatch.setattr(release_module.time, "time", lambda: now[0])
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript(macci.SCHEMA)
    binding = SimpleNamespace(project="fixture", environment="preview")
    repo = "fixture/w03"
    origin, work = tmp_path / "origin", tmp_path / "work"
    origin.mkdir()
    work.mkdir()
    git(origin, "init", "--bare")
    git(work, "init", "-b", "preview")
    for key, value in {"user.name": "W03", "user.email": "w03@localhost", "commit.gpgsign": "false"}.items():
        git(work, "config", key, value)
    marker = work / "feature.txt"
    marker.write_text("base")
    git(work, "add", "feature.txt")
    git(work, "commit", "-m", "base")
    base = git(work, "rev-parse", "HEAD")
    git(work, "push", str(origin), "HEAD:refs/heads/main", "HEAD:refs/heads/preview")
    git(work, "switch", "-c", "agent/task")
    marker.write_text("tested")
    git(work, "commit", "-am", "feature")
    head = git(work, "rev-parse", "HEAD")
    git(work, "switch", "preview")
    git(work, "merge", "--no-ff", "agent/task", "-m", "candidate")
    merge, tree = git(work, "show", "-s", "--format=%H %T").split()
    git(work, "push", str(origin), "HEAD:refs/pull/1/merge")
    result = dict(repository=repo, project="fixture", environment="preview", task="task", pr=1,
                  head=head, base=base, merge=merge, tree=tree, run_id="1" * 32, sequence=1,
                  current=True, state="success")
    receipts = [result]
    db.execute("INSERT INTO macci_candidates VALUES (1, 'fixture', 'preview', 'task', 1, ?, ?, ?, ?, 1)",
               (head, base, merge, tree))
    db.execute("INSERT INTO macci_results VALUES (1, ?, 1, ?, 0)", (result["run_id"], json.dumps(result)))

    def api(path):
        if "/branches/" in path:
            branch = path.rsplit("/", 1)[1]
            return {"commit": {"sha": git(origin, "rev-parse", f"refs/heads/{branch}")}}
        return {"private": True, "full_name": repo}

    def call(endpoint, data=None):
        if endpoint == "delivery/status":
            return macci.delivery_status(db, binding)
        if endpoint == "delivery/report":
            return macci.report_delivery(db, binding, **data)
        if endpoint == "delivery/accept":
            return macci.accept_delivery(db, binding, **data)
        if endpoint == "macci/results":
            return {"results": list(receipts)}
        if endpoint == "macci/published":
            assert data == {"merge": merge}
            return {"released": True}
        assert data == {"sequence": 1}
        receipts.clear()

    forge = SimpleNamespace(
        api=api, remote=str(origin), pull=lambda _pr: {"draft": False},
        check_pull=lambda pr, branch, expected: pr if (branch, expected) == ("agent/task", head) else None,
        candidate=lambda _pr: {key: result[key] for key in ("pr", "head", "base", "merge", "tree")},
    )
    project = SimpleNamespace(forge=forge, repo=repo, tick_lock=nullcontext,
                              identity={"project": "fixture"}, call=call)
    observed = {}
    attempts = []

    def deploy(branch, sha):
        attempts.append((branch, sha))
        if len(attempts) == 1:
            raise subprocess.TimeoutExpired("fixture deployment interrupted", 1)
        observed[branch] = {"healthy": True, "sha": sha}

    def delivery():
        return IsolatedRelease(project, tmp_path / "delivery.sqlite", deploy, observed.get)

    interrupted = delivery()

    def push_not_sent(*_):
        raise subprocess.TimeoutExpired("fixture push not sent", 1)

    interrupted.advance = push_not_sent
    with pytest.raises(subprocess.TimeoutExpired):
        interrupted.tick()
    with pytest.raises(ProjectError, match="not verified"):
        delivery().tick(accept_sha=merge)
    assert git(origin, "rev-parse", "refs/heads/preview") == base
    assert delivery().tick() == {"state": "recovering", "sha": merge}
    assert delivery().tick() == {"state": "recovering", "sha": merge}
    assert attempts == [("preview", merge)]
    now[0] += 10
    assert git(origin, "rev-parse", "refs/heads/preview") == merge
    assert receipts == []
    assert delivery().tick() == {"state": "preview", "sha": merge}
    with pytest.raises(ProjectError, match="does not match"):
        delivery().tick(accept_sha=base)
    assert git(origin, "rev-parse", "refs/heads/main") == base
    db.execute("UPDATE delivery_observations SET observed_at=unixepoch()-121")
    assert call("delivery/status")["delivery"]["state"] == "recovering"
    from deploy.agent_service.store import ServiceError
    with pytest.raises(ServiceError, match="does not match"):
        call("delivery/accept", {"merge": merge})
    assert delivery().tick() == {"state": "preview", "sha": merge}
    observed["preview"] = {"healthy": False, "sha": base}
    assert call("delivery/accept", {"merge": merge})["delivery"]["state"] == "accepted"
    git(origin, "update-ref", "refs/heads/preview", base)
    assert delivery().tick() == {"state": "changed", "sha": merge}
    assert git(origin, "rev-parse", "refs/heads/main") == base
    with pytest.raises(ProjectError, match="not verified"):
        delivery().tick(accept_sha=merge)
    assert attempts == [("preview", merge), ("preview", merge)]
    git(origin, "update-ref", "refs/heads/preview", merge)
    assert delivery().tick() == {"state": "preview", "sha": merge}
    assert git(origin, "rev-parse", "refs/heads/main") == base
    assert delivery().tick(accept_sha=merge) == {"state": "complete", "sha": merge}
    assert delivery().tick(accept_sha=merge) == {"state": "complete", "sha": merge}
    assert git(origin, "rev-parse", "refs/heads/main") == merge
    assert attempts == [("preview", merge), ("preview", merge), ("preview", merge), ("main", merge)]


def test_deterministic_merge_pins_utc_on_a_non_utc_host(tmp_path, monkeypatch):
    from deploy.macci.merge_refresh import deterministic_merge

    monkeypatch.setenv("TZ", "Asia/Shanghai")
    origin, work = tmp_path / "origin", tmp_path / "work"
    origin.mkdir()
    work.mkdir()
    git(origin, "init", "--bare")
    git(work, "init", "-b", "preview")
    for key, value in {"user.name": "W03", "user.email": "w03@localhost", "commit.gpgsign": "false"}.items():
        git(work, "config", key, value)
    marker = work / "feature.txt"
    marker.write_text("base")
    git(work, "add", "feature.txt")
    git(work, "commit", "-m", "base")
    base = git(work, "rev-parse", "HEAD")
    git(work, "push", str(origin), "HEAD:refs/heads/preview")
    git(work, "switch", "-c", "agent/task")
    marker.write_text("tested")
    git(work, "commit", "-am", "feature")
    head = git(work, "rev-parse", "HEAD")
    git(work, "push", str(origin), "HEAD:refs/heads/agent/task")
    merge = deterministic_merge(origin, base, head)
    text = git(origin, "cat-file", "-p", merge)
    assert " +0000\n" in text
    assert " +0800" not in text
    assert git(origin, "rev-parse", merge + "^1") == base
    assert git(origin, "rev-parse", merge + "^2") == head


def test_gitea_advance_rebuilds_the_merge_without_a_pull_ref(tmp_path, monkeypatch):
    """Gitea does not publish refs/pull/N/merge. The same deterministic commit is pushed."""
    from deploy.agent_service.release import IsolatedRelease
    from deploy.macci.merge_refresh import deterministic_merge

    origin, work = tmp_path / "origin", tmp_path / "work"
    origin.mkdir()
    work.mkdir()
    git(origin, "init", "--bare")
    git(work, "init", "-b", "preview")
    for key, value in {"user.name": "W03", "user.email": "w03@localhost", "commit.gpgsign": "false"}.items():
        git(work, "config", key, value)
    marker = work / "feature.txt"
    marker.write_text("base")
    git(work, "add", "feature.txt")
    git(work, "commit", "-m", "base")
    base = git(work, "rev-parse", "HEAD")
    git(work, "push", str(origin), "HEAD:refs/heads/preview")
    git(work, "switch", "-c", "agent/task")
    marker.write_text("tested")
    git(work, "commit", "-am", "feature")
    head = git(work, "rev-parse", "HEAD")
    git(work, "push", str(origin), f"HEAD:refs/heads/agent/task")
    merge = deterministic_merge(origin, base, head)
    tree = git(origin, "rev-parse", merge + "^{tree}")
    apps = tmp_path / "apps"
    apps.mkdir()
    helper = apps / "fixture-git-credential"
    helper.write_text("#!/bin/sh\nTOKEN_FILE=/srv/apps/fixture-forge.token\nprintf 'username=layho\\n'\n")
    helper.chmod(0o700)
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setenv("BASE_PROJECT_GIT_CREDENTIAL_HELPER", str(helper))
    row = {"pr": 4, "head": head, "base": base, "merge": merge, "tree": tree, "task": "task"}

    def api(path):
        if "/branches/" in path:
            branch = path.rsplit("/", 1)[1]
            return {"commit": {"sha": git(origin, "rev-parse", f"refs/heads/{branch}")}}
        return {"private": True, "full_name": "fixture/w03"}

    forge = SimpleNamespace(
        api=api, remote=str(origin), repo="fixture/w03",
        pull=lambda _pr: {"draft": False, "head": {"sha": head, "ref": "agent/task"}},
        check_pull=lambda pr, branch, expected: pr if (branch, expected) == ("agent/task", head) else None,
        candidate=lambda _pr: {key: row[key] for key in ("pr", "head", "base", "merge", "tree")},
    )
    project = SimpleNamespace(
        forge=forge, repo="fixture/w03", tick_lock=nullcontext,
        identity={"project": "fixture", "environment": "preview"},
        credential_args=lambda: ("-c", "credential.helper=", "-c", "credential.helper=!" + str(helper)),
    )
    # credential_args() on the real project also checks the helper file. Use that gate.
    from deploy.agent_service.project import git_credential_args
    project.credential_args = lambda: git_credential_args("fixture", "preview")
    release = IsolatedRelease(project, tmp_path / "delivery.sqlite", lambda *_args: None, lambda *_args: None)
    release.advance(row, "preview")
    assert git(origin, "rev-parse", "refs/heads/preview") == merge
    assert not (origin / "refs" / "pull").exists()


def _gitea_release(tmp_path, monkeypatch, *, candidate_for):
    """Local bare origin and a Gitea release whose candidate comes from candidate_for."""
    from deploy.agent_service.project import git_credential_args
    from deploy.macci.merge_refresh import deterministic_merge

    origin, work = tmp_path / "origin", tmp_path / "work"
    origin.mkdir()
    work.mkdir()
    git(origin, "init", "--bare")
    git(work, "init", "-b", "preview")
    for key, value in {"user.name": "W03", "user.email": "w03@localhost", "commit.gpgsign": "false"}.items():
        git(work, "config", key, value)
    marker = work / "feature.txt"
    marker.write_text("base")
    git(work, "add", "feature.txt")
    git(work, "commit", "-m", "base")
    base = git(work, "rev-parse", "HEAD")
    git(work, "push", str(origin), "HEAD:refs/heads/preview")
    git(work, "switch", "-c", "agent/task")
    marker.write_text("tested")
    git(work, "commit", "-am", "feature")
    head = git(work, "rev-parse", "HEAD")
    git(work, "push", str(origin), "HEAD:refs/heads/agent/task")
    merge = deterministic_merge(origin, base, head)
    tree = git(origin, "rev-parse", merge + "^{tree}")
    apps = tmp_path / "apps"
    apps.mkdir()
    helper = apps / "fixture-git-credential"
    helper.write_text("#!/bin/sh\nTOKEN_FILE=/srv/apps/fixture-forge.token\nprintf 'username=layho\\n'\n")
    helper.chmod(0o700)
    monkeypatch.setenv("APP_FORGE_PROVIDER", "gitea")
    monkeypatch.setenv("BASE_PROJECT_GIT_CREDENTIAL_HELPER", str(helper))
    description = f"run=9 job=exact-candidate head={head} base={base} merge={merge} tree={tree}"

    def api(path):
        if path.endswith("/statuses"):
            return [{"id": 3, "context": "delivery-ci/exact-candidate", "status": "success",
                     "description": description}]
        if "/branches/" in path:
            branch = path.rsplit("/", 1)[1]
            return {"commit": {"id": git(origin, "rev-parse", f"refs/heads/{branch}")}}
        return {"private": True, "full_name": "fixture/w03"}

    calls = []

    def call(endpoint, data=None):
        calls.append((endpoint, data))
        if endpoint == "delivery/status":
            return {"delivery": None}
        if endpoint == "macci/results":
            return {"results": []}
        if endpoint == "execution/checked":
            return {"jobs": [{"id": 3, "task": "task", "checked_head": head}]}
        if endpoint == "delivery/report":
            return {"delivery": {"state": data["state"], "merge": data["merge"]}}
        raise AssertionError(endpoint)

    row = {"pr": 4, "head": head, "base": base, "merge": merge, "tree": tree, "task": "task"}
    forge = SimpleNamespace(
        api=api, remote=str(origin),
        find=lambda branch: {"number": 4, "draft": False, "head": {"sha": head, "ref": branch}},
        pull=lambda _pr: {"draft": False, "head": {"sha": head, "ref": "agent/task"}},
        check_pull=lambda pr, branch, expected: pr if (branch, expected) == ("agent/task", head) else None,
        candidate=lambda _pr: candidate_for(row),
    )
    project = SimpleNamespace(
        forge=forge, repo="fixture/w03", tick_lock=nullcontext, call=call,
        identity={"project": "fixture", "environment": "preview"},
        credential_args=lambda: git_credential_args("fixture", "preview"),
    )
    deployed = []
    observed = {}

    def deploy(branch, sha):
        deployed.append((branch, sha))
        observed[branch] = {"healthy": True, "sha": sha}

    release = IsolatedRelease(project, tmp_path / "delivery.sqlite", deploy, observed.get)
    return release, origin, merge, calls, deployed


def test_gitea_release_absorbs_a_success_receipt_without_a_pull_ref(tmp_path, monkeypatch):
    release, origin, merge, calls, deployed = _gitea_release(
        tmp_path, monkeypatch, candidate_for=lambda row: {key: row[key] for key in ("pr", "head", "base", "merge", "tree")},
    )
    assert release.tick() == {"state": "absorbed", "sha": merge}
    assert git(origin, "rev-parse", "refs/heads/preview") == merge
    assert not (origin / "refs" / "pull").exists()
    assert deployed == []
    assert [name for name, _data in calls] == ["delivery/status", "macci/results", "execution/checked"]
    # The receipt is stored by the bridge before the next tick deploys.
    assert release.tick() == {"state": "preview", "sha": merge}
    assert deployed == [("preview", merge)]


def test_gitea_release_does_not_absorb_a_failed_receipt(tmp_path, monkeypatch):
    release, origin, _merge, calls, deployed = _gitea_release(
        tmp_path, monkeypatch, candidate_for=lambda _row: None,
    )
    base = git(origin, "rev-parse", "refs/heads/preview")
    assert release.tick() is None
    assert git(origin, "rev-parse", "refs/heads/preview") == base
    assert deployed == []
    assert "execution/checked" in [name for name, _data in calls]


def test_github_release_does_not_read_checked_jobs_without_a_result(tmp_path, monkeypatch):
    release, origin, _merge, calls, deployed = _gitea_release(
        tmp_path, monkeypatch, candidate_for=lambda row: {key: row[key] for key in ("pr", "head", "base", "merge", "tree")},
    )
    monkeypatch.delenv("APP_FORGE_PROVIDER")
    base = git(origin, "rev-parse", "refs/heads/preview")
    assert release.tick() is None
    assert git(origin, "rev-parse", "refs/heads/preview") == base
    assert deployed == []
    assert "execution/checked" not in [name for name, _data in calls]


def test_absorbed_preview_still_records_the_checked_delivery():
    from deploy.agent_service.project import run_delivery_cycle

    class Release:
        def __init__(self):
            self.calls = 0

        def tick(self, accept_sha=None):
            assert accept_sha is None
            self.calls += 1
            if self.calls == 1:
                return {"state": "absorbed", "sha": "a" * 40}
            return {"state": "preview", "sha": "a" * 40}

    class Bridge:
        def __init__(self):
            self.modes = []

        def tick(self, *, admit_only=False):
            self.modes.append(admit_only)
            return {"pr": 2} if len(self.modes) == 1 else None

    release, bridge = Release(), Bridge()
    result = run_delivery_cycle(bridge, release)
    assert result == {"candidate": {"pr": 2}, "delivery": {"state": "preview", "sha": "a" * 40}}
    assert bridge.modes == [False, False]
    assert release.calls == 2
    waiting = Bridge()
    blocked = run_delivery_cycle(waiting, SimpleNamespace(tick=lambda accept_sha=None: {"state": "preview", "sha": "b" * 40}))
    assert waiting.modes == [True]
    assert blocked["candidate"] == {"pr": 2}


def test_published_repair_waits_for_pr_projection_without_repush(tmp_path, monkeypatch):
    from deploy.agent_service import project as module

    head, old = "1" * 40, "2" * 40
    branch = "agent/task"
    stale = {"number": 1, "head": {"sha": old}}
    fresh = {"number": 1, "head": {"sha": head}}
    observed = iter((stale, fresh))
    expected = {"head": head, "base": "b" * 40}
    forge = SimpleNamespace(
        remote="https://github.com/example/fixture.git", find=lambda _branch: stale,
        pull=lambda _number: next(observed), check_pull=lambda pr, *_args: pr,
        ready=lambda pr, *_args: pr, candidate=lambda _: expected, preview_head=lambda: expected["base"],
    )
    bridge = object.__new__(module.Project)
    bridge.root = tmp_path
    bridge.forge = forge
    bridge.identity = {"project": "demo", "environment": "preview"}
    helper = tmp_path / "apps" / "demo-git-credential"
    helper.parent.mkdir()
    helper.write_text("#!/bin/sh\nTOKEN_FILE=/srv/apps/demo-forge.token\ncat \"$TOKEN_FILE\"\n")
    os.chmod(helper, 0o700)
    monkeypatch.setenv("BASE_PROJECT_GIT_CREDENTIAL_HELPER", str(helper))

    def exact_remote(_path, *args):
        if args[:2] == ("init", "--bare"):
            return ""
        if "ls-remote" in args:
            return f"{head}\trefs/heads/{branch}"
        pytest.fail("already published head must not be pushed again")

    monkeypatch.setattr(module, "git", exact_remote)
    monkeypatch.setattr(module, "ancestor", lambda *_args: True)
    # The Quality Guard gate is covered by tests/test_verify.py; this fixture
    # only models the repush projection and treats the gate as passed.
    monkeypatch.setattr(module, "verify_ready", lambda *_args, **_kwargs: {})
    job = {"task": "task", "checked_head": head}
    assert bridge.publish(job) is None
    assert bridge.publish(job) == expected


def _local_git(repo, *args):
    subprocess.run(
        ["/usr/bin/git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@localhost",
         "-c", "commit.gpgsign=false", *args],
        check=True, capture_output=True, text=True)


def _task_checkout(path):
    path.mkdir(parents=True)
    _local_git(path, "init", "-b", "agent/task348")
    (path / "note.txt").write_text("base\n")
    _local_git(path, "add", "note.txt")
    _local_git(path, "commit", "-m", "base")
    _local_git(path, "update-ref", "refs/agent/baseline", "HEAD")
    (path / "note.txt").write_text("head\n")
    _local_git(path, "commit", "-am", "head")
    return git(path, "rev-parse", "HEAD")


def test_diverged_remote_branch_is_left_in_place(tmp_path):
    from deploy.agent_service.project import Project

    bare = tmp_path / "remote.git"
    _local_git(tmp_path, "init", "--bare", str(bare))
    other = tmp_path / "other"
    other.mkdir()
    _local_git(other, "init", "-b", "agent/task348")
    (other / "note.txt").write_text("other\n")
    _local_git(other, "add", "note.txt")
    _local_git(other, "commit", "-m", "other")
    _local_git(other, "push", str(bare), "HEAD:refs/heads/agent/task348")
    before = git(bare, "rev-parse", "refs/heads/agent/task348")
    head = _task_checkout(tmp_path / "ws" / "task348")
    bridge = Project.__new__(Project)
    bridge.root = tmp_path / "ws"
    bridge.credential_args = lambda: ()
    bridge.forge = SimpleNamespace(
        remote=str(bare), find=lambda _branch: None, adopt_checked=lambda _head: None,
        create=lambda *_args: pytest.fail("a diverged branch must not open another pull request"))
    assert bridge.publish({"task": "task348", "checked_head": head, "id": 37}) is None
    assert git(bare, "rev-parse", "refs/heads/agent/task348") == before


def test_fast_forward_remote_branch_is_still_pushed(tmp_path):
    from deploy.agent_service.project import Project

    bare = tmp_path / "remote.git"
    _local_git(tmp_path, "init", "--bare", str(bare))
    checkout = tmp_path / "ws" / "task348"
    head = _task_checkout(checkout)
    _local_git(checkout, "push", str(bare), "refs/agent/baseline:refs/heads/agent/task348")
    bridge = Project.__new__(Project)
    bridge.root = tmp_path / "ws"
    bridge.credential_args = lambda: ()

    def create(branch, _title):
        return {"number": 1, "head": {"sha": head, "ref": branch}}

    bridge.forge = SimpleNamespace(
        remote=str(bare), find=lambda _branch: None, adopt_checked=lambda _head: None, create=create,
        check_pull=lambda pr, _branch: pr, preview_head=lambda: (_ for _ in ()).throw(ProjectError("stop after push")))
    with pytest.raises(ProjectError, match="stop after push"):
        bridge.publish({"task": "task348", "checked_head": head, "id": 38})
    assert git(bare, "rev-parse", "refs/heads/agent/task348") == head


def test_waiting_acceptance_still_admits_development_without_publishing():
    from deploy.agent_service.project import Project

    bridge = object.__new__(Project)
    calls = []
    bridge.tick_lock = nullcontext
    bridge.consume_sources = lambda: calls.append("new sources admitted")
    bridge.call = lambda *_args: pytest.fail("held project must not publish another delivery")
    assert bridge.tick(admit_only=True) is None
    assert calls == ["new sources admitted"]


@pytest.mark.parametrize("kind", ["text", "semantic"])
def test_exact_preview_integration_exposes_real_conflict_or_joint_regression(tmp_path, kind):
    import sys
    from threading import Event

    from deploy.agent_service.executor import check_and_commit, integration_context
    from deploy.agent_service.project import ancestor, integration_ref

    checkout = tmp_path / "work"
    checkout.mkdir()
    git(checkout, "init", "-b", "preview")
    for key, value in {"user.name": "Fixture", "user.email": "fixture@localhost", "commit.gpgsign": "false"}.items():
        git(checkout, "config", key, value)
    policy = checkout / "policy.txt"
    policy.write_text("original\n")
    git(checkout, "add", ".")
    git(checkout, "commit", "-m", "initial Preview")
    initial = git(checkout, "rev-parse", "HEAD")
    git(checkout, "switch", "-c", "agent/task")
    git(checkout, "update-ref", "refs/agent/baseline", initial)
    if kind == "text":
        policy.write_text("task\n")
    else:
        (checkout / "copied.txt").write_text("original\n")
    git(checkout, "add", ".")
    git(checkout, "commit", "-m", "task B")
    head = git(checkout, "rev-parse", "HEAD")
    git(checkout, "switch", "preview")
    policy.write_text("accepted\n")
    git(checkout, "commit", "-am", "accepted task A")
    base = git(checkout, "rev-parse", "HEAD")
    git(checkout, "update-ref", integration_ref(base), base)
    git(checkout, "switch", "agent/task")
    file = "policy.txt" if kind == "text" else "copied.txt"
    target = "accepted\ntask\n" if kind == "text" else "accepted\n"
    regression = [sys.executable, "-c", f"from pathlib import Path; assert Path({file!r}).read_text()=={target!r}, 'joint behavior changed'"]
    observed = integration_context(checkout, {"base": base, "head": head}, regression, tmp_path, None)
    assert observed["conflicts"] == (["policy.txt"] if kind == "text" else [])
    if kind == "semantic":
        assert "joint behavior changed" in observed["regression"]
    (checkout / file).write_text(target)
    merged = check_and_commit(checkout, "task", regression, tmp_path, Event())
    assert git(checkout, "show", "-s", "--format=%P", merged).split() == [head, base]
    assert ancestor(checkout, base, merged)


def test_watch_continues_after_real_ipc_responses(tmp_path):
    import socketserver
    import threading
    from tempfile import TemporaryDirectory
    from urllib.error import URLError

    from deploy.agent_service import project

    replies = iter([(409, "{}"), (429, "{}"), (503, "<offline>"), (403, "{}"), (200, '{"ok":true}')])

    class Server(socketserver.StreamRequestHandler):
        def handle(self):
            if not self.rfile.readline():
                return
            while self.rfile.readline().strip():
                pass
            status, body = next(replies)
            self.wfile.write(f"HTTP/1.1 {status} Test\r\nContent-Length: {len(body)}\r\n\r\n{body}".encode())

    diagnostics = tmp_path / "watch.json"
    history = []
    cycles = 0

    def cycle():
        nonlocal cycles
        cycles += 1
        if cycles == 5:
            raise URLError("fixture DNS failure")
        return project.request(path, "/v1/identity")

    def sleep(delay):
        history.append((json.loads(diagnostics.read_text()), delay))
        if len(history) == 6:
            raise KeyboardInterrupt

    with TemporaryDirectory(dir="/tmp", prefix="agent-watch-") as short:
        path = short + "/ipc"
        with socketserver.UnixStreamServer(path, Server) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                with pytest.raises(KeyboardInterrupt):
                    project.watch_project(cycle, diagnostics, sleep=sleep)
            finally:
                server.shutdown()
                thread.join()
    assert [(entry.get("category"), delay) for entry, delay in history] == [
        ("conflict", 5), ("rate_limited", 60), ("service_unavailable", 5),
        ("permission_denied", 60), ("network_or_io", 5), (None, 5),
    ]
    assert history[3][0]["state"] == "blocked"
    assert history[-1][0] == {"state": "running"}
