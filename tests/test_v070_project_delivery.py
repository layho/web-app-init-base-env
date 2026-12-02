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
