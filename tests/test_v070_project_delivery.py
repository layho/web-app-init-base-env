from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from deploy.agent_service.project import ProjectError, git
from deploy.agent_service.release import IsolatedRelease


def test_isolated_release_recovers_after_push_and_accepts_exact_sha(tmp_path):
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

    def api(path):
        if "/branches/" in path:
            branch = path.rsplit("/", 1)[1]
            return {"commit": {"sha": git(origin, "rev-parse", f"refs/heads/{branch}")}}
        return {"private": True, "full_name": repo}

    def call(endpoint, data=None):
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
            raise RuntimeError("fixture deployment interrupted")
        observed[branch] = {"healthy": True, "sha": sha}

    def delivery():
        return IsolatedRelease(project, tmp_path / "delivery.sqlite", deploy, observed.get)

    with pytest.raises(RuntimeError, match="interrupted"):
        delivery().tick()
    assert git(origin, "rev-parse", "refs/heads/preview") == merge
    assert receipts == []
    assert delivery().tick() == {"state": "preview", "sha": merge}
    with pytest.raises(ProjectError, match="does not match"):
        delivery().tick(accept_sha=base)
    assert git(origin, "rev-parse", "refs/heads/main") == base
    assert delivery().tick(accept_sha=merge) == {"state": "complete", "sha": merge}
    assert delivery().tick(accept_sha=merge) == {"state": "complete", "sha": merge}
    assert git(origin, "rev-parse", "refs/heads/main") == merge
    assert attempts == [("preview", merge), ("preview", merge), ("main", merge)]


def test_published_repair_waits_for_pr_projection_without_repush(tmp_path, monkeypatch):
    from deploy.agent_service import project as module

    head, old = "1" * 40, "2" * 40
    branch = "agent/task"
    stale = {"number": 1, "head": {"sha": old}}
    fresh = {"number": 1, "head": {"sha": head}}
    observed = iter((stale, fresh))
    expected = {"head": head}
    forge = SimpleNamespace(
        remote="https://github.com/example/fixture.git", find=lambda _branch: stale,
        pull=lambda _number: next(observed), check_pull=lambda pr, *_args: pr,
        ready=lambda pr, *_args: pr, candidate=lambda _: expected,
    )
    bridge = object.__new__(module.Project)
    bridge.root = tmp_path
    bridge.forge = forge

    def exact_remote(_path, *args):
        if args[:2] == ("init", "--bare"):
            return ""
        if "ls-remote" in args:
            return f"{head}\trefs/heads/{branch}"
        pytest.fail("already published head must not be pushed again")

    monkeypatch.setattr(module, "git", exact_remote)
    job = {"task": "task", "checked_head": head}
    assert bridge.publish(job) is None
    assert bridge.publish(job) == expected


def test_waiting_acceptance_still_admits_development_without_publishing():
    from deploy.agent_service.project import Project

    bridge = object.__new__(Project)
    calls = []
    bridge.tick_lock = nullcontext
    bridge.consume_sources = lambda: calls.append("new sources admitted")
    bridge.call = lambda *_args: pytest.fail("held project must not publish another delivery")
    assert bridge.tick(admit_only=True) is None
    assert calls == ["new sources admitted"]
