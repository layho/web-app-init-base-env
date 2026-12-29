"""Isolated Gitea Actions gate. These tests never contact a forge."""
import base64
import hashlib
import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest

import merge_preview as m
import merge_refresh
import publish_main as publish

HEAD, BASE, MERGE, TREE = ("a" * 40, "b" * 40, "c" * 40, "d" * 40)
RUN = 25
WORKFLOW = b"trusted-workflow\n"


def _enable(monkeypatch, preview="c4-macci-full-base", main="c4-macci-full-main"):
    monkeypatch.setenv("MACCI_FORGE_API", m.ISOLATED_ORIGIN)
    monkeypatch.setenv("MACCI_ISOLATED_REPO", m.ISOLATED_REPO)
    monkeypatch.setenv("MACCI_ISOLATED_PREVIEW", preview)
    monkeypatch.setenv("MACCI_ISOLATED_MAIN", main)


def _foundation(monkeypatch):
    monkeypatch.setenv("MACCI_FORGE_API", m.ISOLATED_ORIGIN)
    monkeypatch.setenv("MACCI_ISOLATED_REPO", m.FOUNDATION_REPO)
    monkeypatch.delenv("MACCI_ISOLATED_PREVIEW", raising=False)
    monkeypatch.delenv("MACCI_ISOLATED_MAIN", raising=False)


def _release_notes(version, required=True):
    raw = json.dumps([{"version": version, "acceptance_required": required}]).encode()
    return {"encoding": "base64", "content": base64.b64encode(raw).decode()}


def _description(**overrides):
    values = {"run": RUN, "head": HEAD, "base": BASE, "merge": MERGE, "tree": TREE}
    values.update(overrides)
    return (f"run={values['run']} job=exact-candidate head={values['head']} "
            f"base={values['base']} merge={values['merge']} tree={values['tree']}")


def _status(description=None, state="success", context=m.ACTIONS_CONTEXT, creator=None, sid=3):
    return {"id": sid, "context": context, "status": state,
            "description": _description() if description is None else description,
            "creator": creator}


def _run(path="delivery-ci.yml@refs/pull/14/head", conclusion="success"):
    return {"id": RUN, "status": "completed", "conclusion": conclusion, "head_sha": HEAD,
            "event": "pull_request", "path": path}


def _jobs(name=m.ACTIONS_JOB, conclusion="success", total=None):
    rows = [{"name": name, "status": "completed", "conclusion": conclusion, "head_sha": HEAD}]
    return {"jobs": rows, "total_count": len(rows) if total is None else total}


def _ref(sha=HEAD, name="refs/pull/14/head"):
    return [{"ref": name, "object": {"type": "commit", "sha": sha}}]


def _contents(raw=WORKFLOW):
    return {"encoding": "base64", "content": base64.b64encode(raw).decode()}


def _pin(monkeypatch, raw=WORKFLOW):
    monkeypatch.setattr(m, "TRUSTED_WORKFLOW_SHA256", hashlib.sha256(raw).hexdigest())


def test_pin_is_a_sha256():
    assert len(m.TRUSTED_WORKFLOW_SHA256) == 64
    assert all(character in "0123456789abcdef" for character in m.TRUSTED_WORKFLOW_SHA256)


def test_formal_delivery_workflow_is_the_trusted_bytes():
    raw = (Path(__file__).resolve().parents[2] / ".gitea/workflows/delivery-ci.yml").read_bytes()
    assert hashlib.sha256(raw).hexdigest() == m.TRUSTED_WORKFLOW_SHA256
    text = raw.decode()
    assert "delivery-ci/exact-candidate" in text
    assert "container-ci/exact-candidate" not in text
    assert "GITHUB_BASE_REF" in text and "GITHUB_HEAD_REF" in text
    assert "deterministic_merge" in text
    assert "runs-on: v080-ci-container" in text
    assert "runs-on: v080-ci-offline" in text
    assert "docker-init" in text
    assert "runs-on: ubuntu-latest" not in text
    assert "runs-on: host" not in text
    assert "V080_DEP_LOCK_SHA" in text
    assert "host.docker.internal:3000" in text
    assert "127.0.0.1:3000" not in text
    assert "docker.sock" in text and "docker build" not in text and "docker run" not in text
    assert "--network" not in text and "ld.so.preload" not in text and "DOCKERFILE" not in text
    assert "preview-src" not in text and "candidate-head" not in text
    assert text.count("secrets.GITHUB_TOKEN") == 2
    assert "job=exact-candidate" in text
    assert "delivery-base" not in text and "c4-macci-full" not in text


def test_github_gate_stays_closed_without_the_isolated_opt_in(monkeypatch):
    monkeypatch.delenv("MACCI_FORGE_API", raising=False)
    monkeypatch.delenv("MACCI_ISOLATED_REPO", raising=False)
    assert m.isolated_drill() is False
    assert m.active_repo() == m.REPO
    assert m.remote_url() == m.REMOTE
    assert m.branch_name("preview") == "preview"
    assert m.target_ref() == "refs/heads/preview"
    row = {"context": m.CONTEXT, "creator": None, "state": "success",
           "description": f"base={BASE} merge={MERGE} passed"}
    assert m.test_receipt_reason([row], HEAD, BASE, MERGE) == "test_receipt_creator_missing"
    pr = {"state": "open", "draft": False, "mergeable": True, "mergeable_state": "clean",
          "author_association": "OWNER", "user": {"login": m.OWNER}, "number": 7,
          "base": {"ref": "preview", "sha": BASE, "repo": {"full_name": m.REPO}},
          "head": {"sha": HEAD, "repo": {"full_name": m.REPO}}, "merge_commit_sha": None}
    assert m.eligible(pr) is False


def test_loopback_forge_alone_does_not_accept_gitea_omissions(monkeypatch):
    monkeypatch.setenv("MACCI_FORGE_API", m.ISOLATED_ORIGIN)
    monkeypatch.delenv("MACCI_ISOLATED_REPO", raising=False)
    assert m.isolated_drill() is False
    pr = {"state": "open", "draft": False, "mergeable": True, "user": {"login": m.OWNER},
          "number": 10, "base": {"ref": "preview", "sha": BASE, "repo": {"full_name": m.REPO}},
          "head": {"sha": HEAD, "repo": {"full_name": m.REPO}}}
    assert m.eligible(pr) is False


def test_foundation_repo_keeps_preview_and_main(monkeypatch):
    monkeypatch.setenv("MACCI_FORGE_API", m.ISOLATED_ORIGIN)
    monkeypatch.setenv("MACCI_ISOLATED_REPO", m.FOUNDATION_REPO)
    monkeypatch.delenv("MACCI_ISOLATED_PREVIEW", raising=False)
    monkeypatch.delenv("MACCI_ISOLATED_MAIN", raising=False)
    assert m.isolated_drill() is False
    assert m.foundation_gitea() is True
    assert m.gitea_transport() is True
    assert m.active_repo() == m.FOUNDATION_REPO
    assert m.branch_name("preview") == "preview"
    assert m.branch_name("main") == "main"
    assert m.target_ref() == "refs/heads/preview"
    assert m.remote_url() == m.ISOLATED_ORIGIN + "/" + m.FOUNDATION_REPO + ".git"
    pr = {"state": "open", "draft": False, "mergeable": True, "user": {"login": m.OWNER},
          "number": 1,
          "base": {"ref": "preview", "sha": BASE, "repo": {"full_name": m.FOUNDATION_REPO}},
          "head": {"sha": HEAD, "repo": {"full_name": m.FOUNDATION_REPO}}}
    assert m.eligible(pr) is True
    pr["base"]["repo"]["full_name"] = m.ISOLATED_REPO
    pr["head"]["repo"]["full_name"] = m.ISOLATED_REPO
    assert m.eligible(pr) is False
    monkeypatch.setenv("MACCI_ISOLATED_PREVIEW", "delivery-base")
    with pytest.raises(ValueError):
        m.branch_name("preview")
    monkeypatch.delenv("MACCI_ISOLATED_PREVIEW", raising=False)
    monkeypatch.setenv("MACCI_ISOLATED_REPO", "layho/other")
    assert m.isolated_drill() is False
    assert m.foundation_gitea() is False
    with pytest.raises(ValueError):
        m.active_repo()
    with pytest.raises(ValueError):
        m.remote_url()


def test_display_host_cannot_open_the_drill(monkeypatch):
    monkeypatch.setenv("MACCI_FORGE_API", "https://git.layho.com")
    monkeypatch.setenv("MACCI_ISOLATED_REPO", m.ISOLATED_REPO)
    assert m.isolated_drill() is False
    with pytest.raises(ValueError):
        m.remote_url()


def test_isolated_eligibility_uses_the_contract_repo(monkeypatch):
    _enable(monkeypatch, preview="delivery-base")
    pr = {"state": "open", "draft": False, "mergeable": True, "mergeable_state": None,
          "author_association": None, "user": {"login": m.OWNER}, "number": 14,
          "merge_commit_sha": None,
          "base": {"ref": "delivery-base", "sha": BASE, "repo": {"full_name": m.ISOLATED_REPO}},
          "head": {"sha": HEAD, "repo": {"full_name": m.ISOLATED_REPO}}}
    assert m.eligible(pr) is True
    pr["user"] = {"login": "other"}
    assert m.eligible(pr) is False
    pr["user"] = {"login": m.OWNER}
    pr["draft"] = True
    assert m.eligible(pr) is False
    pr["draft"] = False
    pr["title"] = "Draft: runner isolation must not merge"
    assert m.eligible(pr) is False
    pr["title"] = "WIP feature"
    assert m.eligible(pr) is False
    pr["title"] = "  Draft: spaced"
    assert m.eligible(pr) is False
    pr["title"] = "drafting the notes"
    assert m.eligible(pr) is True
    monkeypatch.setenv("MACCI_ISOLATED_REPO", m.FOUNDATION_REPO)
    monkeypatch.delenv("MACCI_ISOLATED_PREVIEW", raising=False)
    monkeypatch.delenv("MACCI_ISOLATED_MAIN", raising=False)
    pr["title"] = "Draft: formal candidate"
    pr["base"] = {"ref": "preview", "sha": BASE, "repo": {"full_name": m.FOUNDATION_REPO}}
    pr["head"] = {"sha": HEAD, "repo": {"full_name": m.FOUNDATION_REPO}}
    assert m.eligible(pr) is False
    pr["title"] = "formal container delivery"
    assert m.eligible(pr) is True
    with pytest.raises(ValueError):
        monkeypatch.setenv("MACCI_ISOLATED_PREVIEW", "refs/../preview")
        m.branch_name("preview")


def test_github_title_prefix_is_not_a_draft(monkeypatch):
    monkeypatch.delenv("MACCI_FORGE_API", raising=False)
    monkeypatch.delenv("MACCI_ISOLATED_REPO", raising=False)
    pr = {"state": "open", "draft": False, "title": "Draft: github uses the boolean",
          "mergeable": True, "mergeable_state": "clean", "author_association": "OWNER",
          "user": {"login": m.OWNER}, "number": 7,
          "base": {"ref": "preview", "sha": BASE, "repo": {"full_name": m.REPO}},
          "head": {"sha": HEAD, "repo": {"full_name": m.REPO}}, "merge_commit_sha": MERGE}
    assert m.eligible(pr) is True
    pr["draft"] = True
    assert m.eligible(pr) is False


def test_actions_receipt_accepts_only_the_pinned_run(monkeypatch):
    _enable(monkeypatch)
    _pin(monkeypatch)
    calls = []

    def api(token, path):
        calls.append(path)
        if path.startswith("/actions/runs/25/jobs"):
            return _jobs()
        if path.startswith("/git/refs/"):
            return _ref()
        if path.startswith("/actions/runs/25"):
            return _run()
        if path.startswith("/contents/"):
            return _contents()
        raise AssertionError(path)

    with patch.object(m, "api", side_effect=api):
        assert m.actions_receipt_reason([_status(creator=None)], HEAD, BASE, MERGE, TREE, "token") is None
    assert any(path.startswith("/contents/.gitea/workflows/delivery-ci.yml?ref=") for path in calls)
    automatic = _status(context="delivery-ci / exact-candidate (pull_request)", description="Successful in 2m8s")
    assert m.actions_receipt_reason([automatic], HEAD, BASE, MERGE, TREE, "token") == "actions_receipt_missing"
    assert m.actions_receipt_reason(
        [_status(sid=1), _status(sid=2, state="failure")], HEAD, BASE, MERGE, TREE, "token"
    ) == "actions_receipt_not_success"
    assert m.actions_receipt_reason(
        [_status(description="run=25 job=exact-candidate head=none base=none merge=none tree=none")],
        HEAD, BASE, MERGE, TREE, "token") == "actions_receipt_candidate_mismatch"
    assert m.actions_receipt_reason(
        [_status(creator={"login": "other"})], HEAD, BASE, MERGE, TREE, "token"
    ) == "actions_creator_untrusted"

    def wrong_hash(token, path):
        if path.startswith("/git/refs/"):
            return _ref()
        if path.startswith("/contents/"):
            return _contents(b"other-workflow\n")
        if path.startswith("/actions/runs/25/jobs"):
            return _jobs()
        return _run()

    with patch.object(m, "api", side_effect=wrong_hash):
        assert m.actions_receipt_reason([_status()], HEAD, BASE, MERGE, TREE, "token") == "actions_workflow_untrusted"
    with patch.object(m, "api", return_value=_run(path="deep-ci.yml@refs/heads/ci-deep")):
        assert m.actions_receipt_reason([_status()], HEAD, BASE, MERGE, TREE, "token") == "actions_workflow_untrusted"

    def other_ref(token, path):
        if path.startswith("/git/refs/"):
            return _ref(sha="e" * 40, name="refs/heads/not-the-pr-head")
        if path.startswith("/contents/"):
            return _contents()
        return _run(path="delivery-ci.yml@refs/heads/not-the-pr-head")

    with patch.object(m, "api", side_effect=other_ref):
        assert m.actions_receipt_reason([_status()], HEAD, BASE, MERGE, TREE, "token") == "actions_workflow_untrusted"

    def jobs_for(token, path):
        if path.endswith("/jobs"):
            return _jobs(conclusion="failure")
        if path.startswith("/git/refs/"):
            return _ref()
        if path.startswith("/contents/"):
            return _contents()
        return _run()

    with patch.object(m, "api", side_effect=jobs_for):
        assert m.actions_receipt_reason([_status()], HEAD, BASE, MERGE, TREE, "token") == "actions_job_untrusted"
    hidden = jobs_for

    def incomplete(token, path):
        if path.endswith("/jobs"):
            return _jobs(total=2)
        return hidden(token, path)

    with patch.object(m, "api", side_effect=incomplete):
        assert m.actions_receipt_reason([_status()], HEAD, BASE, MERGE, TREE, "token") == "actions_job_untrusted"

    def null_conclusion(token, path):
        if path.endswith("/jobs"):
            return _jobs(conclusion=None)
        return hidden(token, path)

    with patch.object(m, "api", side_effect=null_conclusion):
        assert m.actions_receipt_reason([_status()], HEAD, BASE, MERGE, TREE, "token") == "actions_job_untrusted"


def test_stale_candidate_is_refreshed_once(monkeypatch, tmp_path, capsys):
    _enable(monkeypatch)
    monkeypatch.setenv("MACCI_CANDIDATE_REFRESH_DIR", str(tmp_path))
    newer = "e" * 40
    posts = []
    statuses = [_status(description=_description(base=BASE), sid=9)]

    def api(token, path):
        if path.startswith("/actions/runs"):
            return {"workflow_runs": [{"id": 25, "head_sha": HEAD, "status": "completed"}]}
        if path.startswith("/branches/"):
            return {"commit": {"id": newer}}
        if path.startswith("/compare/"):
            return {"merge_base_commit": {"sha": "f" * 40}}
        raise AssertionError(path)

    def post(token, origin, path, data=None, method=None):
        posts.append((path, data, method))
        return None

    with patch.object(m, "api", side_effect=api), patch("runner.gitea_api", side_effect=post):
        m._maybe_refresh_stale_candidate("token", 14, HEAD, newer, statuses)
        m._maybe_refresh_stale_candidate("token", 14, HEAD, newer, statuses)
    assert posts == [(
        "/repos/layho/v080-gitea-contract-test/actions/runs/25/rerun", None, "POST")]
    assert (tmp_path / f"14-{HEAD}-{newer}").is_file()
    assert "candidate refresh requested" in capsys.readouterr().out


def test_delivered_or_busy_candidate_is_not_refreshed(monkeypatch, tmp_path):
    _enable(monkeypatch)
    monkeypatch.setenv("MACCI_CANDIDATE_REFRESH_DIR", str(tmp_path))
    newer = "e" * 40
    posts = []
    statuses = [_status(description=_description(base=BASE), sid=9)]

    def post(token, origin, path, data=None, method=None):
        posts.append(path)
        return None

    def contained(token, path):
        if path.startswith("/branches/"):
            return {"commit": {"id": HEAD}}
        raise AssertionError(path)

    with patch.object(m, "api", side_effect=contained), patch("runner.gitea_api", side_effect=post):
        m._maybe_refresh_stale_candidate("token", 14, HEAD, newer, statuses)
    assert posts == []

    def busy(token, path):
        if path.startswith("/actions/runs"):
            return {"workflow_runs": [{"head_sha": HEAD, "status": "running"}]}
        if path.startswith("/branches/"):
            return {"commit": {"id": newer}}
        if path.startswith("/compare/"):
            return {"merge_base_commit": {"sha": "f" * 40}}
        raise AssertionError(path)

    with patch.object(m, "api", side_effect=busy), patch("runner.gitea_api", side_effect=post):
        m._maybe_refresh_stale_candidate("token", 14, HEAD, newer, statuses)
    assert posts == []
    assert list(tmp_path.iterdir()) == []
    m._maybe_refresh_stale_candidate("token", 14, HEAD, BASE, statuses)
    m._maybe_refresh_stale_candidate(
        "token", 14, HEAD, newer, [_status(description=_description(head="ab" * 20), sid=9)])
    assert posts == []


def test_failed_candidate_refresh_is_not_repeated(monkeypatch, tmp_path):
    _enable(monkeypatch)
    monkeypatch.setenv("MACCI_CANDIDATE_REFRESH_DIR", str(tmp_path))
    newer = "e" * 40
    posts = []
    statuses = [_status(description=_description(base=BASE), sid=9)]

    def api(token, path):
        if path.startswith("/actions/runs"):
            return {"workflow_runs": [{"head_sha": HEAD, "status": "completed"}]}
        if path.startswith("/branches/"):
            return {"commit": {"id": newer}}
        if path.startswith("/compare/"):
            return {"merge_base_commit": {"sha": "f" * 40}}
        raise AssertionError(path)

    def post(token, origin, path, data=None, method=None):
        posts.append(path)
        raise OSError("rerun failed")

    with patch.object(m, "api", side_effect=api), patch("runner.gitea_api", side_effect=post):
        m._maybe_refresh_stale_candidate("token", 14, HEAD, newer, statuses)
        m._maybe_refresh_stale_candidate("token", 14, HEAD, newer, statuses)
    assert posts == ["/repos/layho/v080-gitea-contract-test/actions/runs/25/rerun"]
    assert (tmp_path / f"14-{HEAD}-{newer}").is_file()


def test_actions_receipt_is_unreachable_on_the_github_path(monkeypatch):
    monkeypatch.delenv("MACCI_ISOLATED_REPO", raising=False)
    assert m.actions_receipt_reason([_status()], HEAD, BASE, MERGE, TREE, "token") == "actions_receipt_missing"


def test_isolated_push_does_not_signal_production(monkeypatch):
    _enable(monkeypatch, preview="delivery-base", main="delivery-main")
    calls = []

    def git(folder, *args, accepted_timeout=None):
        calls.append(args)
        if args[:3] == ("show", "-s", "--format=%H %P"):
            return f"{MERGE} {BASE} {HEAD}"
        if args[:2] == ("rev-parse", "refs/macci/base"):
            return BASE
        if args[:2] == ("rev-parse", "refs/macci/head"):
            return HEAD
        return ""

    with patch.object(m, "authorization", return_value=(HEAD, BASE, MERGE, "owner-continuous-preview")), \
            patch.object(m, "git", side_effect=git), \
            patch.object(merge_refresh, "deterministic_merge", return_value=MERGE), \
            patch.object(m, "api", return_value={"commit": {"sha": MERGE}}), \
            patch.object(m, "request_preview_update", side_effect=AssertionError("production signal")):
        assert m.merge_one("token", 14) is True
    pushes = [args for args in calls if args and args[0] == "push"]
    assert pushes == [("push", "--porcelain",
                       "http://127.0.0.1:3000/layho/v080-gitea-contract-test.git",
                       MERGE + ":refs/heads/delivery-base")]


def test_foundation_merge_signals_the_production_updater(monkeypatch):
    monkeypatch.setenv("MACCI_FORGE_API", m.ISOLATED_ORIGIN)
    monkeypatch.setenv("MACCI_ISOLATED_REPO", m.FOUNDATION_REPO)
    monkeypatch.delenv("MACCI_ISOLATED_PREVIEW", raising=False)
    monkeypatch.delenv("MACCI_ISOLATED_MAIN", raising=False)
    calls = []

    def git(folder, *args, accepted_timeout=None):
        calls.append(args)
        if args[:3] == ("show", "-s", "--format=%H %P"):
            return f"{MERGE} {BASE} {HEAD}"
        if args[:2] == ("rev-parse", "refs/macci/base"):
            return BASE
        if args[:2] == ("rev-parse", "refs/macci/head"):
            return HEAD
        return ""

    with patch.object(m, "authorization", return_value=(HEAD, BASE, MERGE, "owner-continuous-preview")), \
            patch.object(m, "preview_frozen", return_value=False) as frozen, \
            patch.object(m, "git", side_effect=git), \
            patch.object(merge_refresh, "deterministic_merge", return_value=MERGE), \
            patch.object(m, "api", return_value={"commit": {"sha": MERGE}}), \
            patch.object(m, "request_preview_update", return_value=True) as signal:
        assert m.merge_one("token", 14) is True
    assert frozen.call_count == 2
    assert signal.call_count == 1
    pushes = [args for args in calls if args and args[0] == "push"]
    assert pushes == [("push", "--porcelain",
                       m.ISOLATED_ORIGIN + "/" + m.FOUNDATION_REPO + ".git",
                       MERGE + ":refs/heads/preview")]
    assert all(m.REMOTE not in args for args in calls)
    assert all("token" not in " ".join(str(part) for part in args) for args in calls)


def _candidate_git(calls):
    def git(folder, *args, accepted_timeout=None):
        calls.append(args)
        if args[:3] == ("show", "-s", "--format=%H %P"):
            return f"{MERGE} {BASE} {HEAD}"
        if args[:2] == ("rev-parse", "refs/macci/base"):
            return BASE
        if args[:2] == ("rev-parse", "refs/macci/head"):
            return HEAD
        return ""

    return git


@pytest.mark.parametrize("case", ["publishing", "unaccepted"])
def test_foundation_merge_holds_unaccepted_or_publishing_preview(monkeypatch, capsys, case):
    _foundation(monkeypatch)
    preview, main = "e" * 40, "f" * 40
    calls = []

    def api(token, path):
        if path == "/branches/preview":
            return {"commit": {"sha": preview}}
        if path == "/branches/main":
            return {"commit": {"sha": main}}
        if path.startswith("/contents/app/release_notes.json?ref="):
            sha = path.rsplit("=", 1)[1]
            version = "0.8.11" if case == "publishing" and sha == preview else "0.8.10"
            return _release_notes(version)
        if case == "unaccepted" and path in {"/git/commits/" + main, "/git/commits/" + preview}:
            return {"sha": path.rsplit("/", 1)[1], "tree": {"sha": TREE},
                    "parents": [], "message": "not a publication merge"}
        raise AssertionError(path)

    with patch.object(m, "authorization", return_value=(HEAD, BASE, MERGE, "owner-continuous-preview")), \
            patch.object(m, "git", side_effect=_candidate_git(calls)), \
            patch.object(m, "api", side_effect=api), \
            patch.object(m, "request_preview_update", side_effect=AssertionError("production signal")):
        assert m.merge_one("token", 14) is False
    assert calls == []
    assert "PR #14: preview gate blocked: acceptance_freeze" in capsys.readouterr().out


def test_foundation_merge_rechecks_freeze_before_the_push(monkeypatch, capsys):
    _foundation(monkeypatch)
    calls = []
    with patch.object(m, "authorization", return_value=(HEAD, BASE, MERGE, "owner-continuous-preview")), \
            patch.object(m, "preview_frozen", side_effect=[False, True]), \
            patch.object(m, "git", side_effect=_candidate_git(calls)), \
            patch.object(merge_refresh, "deterministic_merge", return_value=MERGE), \
            patch.object(m, "api", return_value={"commit": {"sha": MERGE}}), \
            patch.object(m, "request_preview_update", side_effect=AssertionError("production signal")):
        assert m.merge_one("token", 14) is False
    assert any(args and args[0] == "fetch" for args in calls)
    assert not any(args and args[0] == "push" for args in calls)
    assert "PR #14: preview gate blocked: acceptance_freeze" in capsys.readouterr().out


def test_foundation_recovery_still_rebuilds_while_preview_is_held(monkeypatch):
    _foundation(monkeypatch)
    preview, main, old, rebuilt = "e" * 40, "f" * 40, "1" * 40, "9" * 40
    calls = []

    def git(folder, *args, accepted_timeout=None):
        calls.append(args)
        if args[:2] == ("rev-parse", "refs/recover/preview"):
            return preview
        if args[:2] == ("rev-parse", "refs/recover/main"):
            return main
        if args[:2] == ("rev-parse", "refs/recover/head"):
            return HEAD
        # The head is not already on Preview or Main. A zero status would look done.
        if args[:2] == ("merge-base", "--is-ancestor") and args[2] == HEAD:
            raise m.subprocess.CalledProcessError(1, args)
        return ""

    def api(token, path):
        if path == "/branches/preview":
            return {"commit": {"sha": preview}}
        if path == "/branches/main":
            return {"commit": {"sha": main}}
        if path == "/commits/" + HEAD + "/statuses?per_page=100":
            return [{"context": m.ACTIONS_CONTEXT, "state": "success",
                     "created_at": "2026-12-29T00:00:00+08:00",
                     "description": f"head={HEAD} base={old} merge={MERGE}"}]
        raise AssertionError(path)

    folder = str(Path(m.__file__).resolve().parents[1] / "app-init")
    import sys
    if folder not in sys.path:
        sys.path.append(folder)
    import delivery_lane

    class Lane:
        queue_action = staticmethod(delivery_lane.queue_action)

        @staticmethod
        def combine(run, head, baselines):
            return rebuilt, []

    pr = {"number": 14, "head": {"sha": HEAD, "ref": "codex/candidate"}}
    with patch.object(m, "api", side_effect=api), \
            patch.object(m, "git", side_effect=git), \
            patch.object(m, "_delivery_lane", return_value=Lane), \
            patch.object(m, "preview_frozen", side_effect=AssertionError("recovery reads the freeze")):
        assert m.recover_stale_candidate("token", pr) is True
    pushes = [args for args in calls if args and args[0] == "push"]
    assert pushes == [("push", m.ISOLATED_ORIGIN + "/" + m.FOUNDATION_REPO + ".git",
                       rebuilt + ":refs/heads/codex/candidate")]
    assert all("--force" not in args and "--force-with-lease" not in args for args in pushes)


def test_isolated_fetch_keeps_the_token_out_of_argv(monkeypatch, tmp_path):
    _enable(monkeypatch)
    monkeypatch.setattr(m, "read_token", lambda: "unit-test-token")
    seen = {}

    class Proc:
        returncode = 0
        pid = 4321

        def communicate(self, timeout=None):
            return ("", None)

        def poll(self):
            return 0

        def wait(self):
            return 0

    def popen(cmd, env, **kwargs):
        seen["cmd"] = cmd
        seen["env"] = env
        return Proc()

    monkeypatch.setattr(m.subprocess, "Popen", popen)
    m.git(tmp_path, "fetch", "origin")
    assert "unit-test-token" not in " ".join(seen["cmd"])
    assert "://" not in Path(seen["env"]["GIT_ASKPASS"]).read_text()
    assert "unit-test-token" not in Path(seen["env"]["GIT_ASKPASS"]).read_text()
    assert seen["env"]["MACCI_GIT_TOKEN"] == "unit-test-token"
    assert "GIT_SSH_COMMAND" not in seen["env"]
    mode = os.stat(seen["env"]["GIT_ASKPASS"]).st_mode & 0o777
    assert mode == 0o700
    seen.clear()
    m.git(tmp_path, "rev-parse", "HEAD")
    assert "MACCI_GIT_TOKEN" not in seen["env"]


def test_open_pr_counts_only_after_preview_is_the_tested_commit(monkeypatch):
    _enable(monkeypatch, preview="delivery-base")
    data = {"schema": 1, "candidate_sha": MERGE, "expected_main_sha": BASE, "version": "0.8.0",
            "test_head": HEAD, "test_base": BASE, "tested_merge": MERGE, "tree": TREE}
    commit = {"parents": [{"sha": BASE}, {"sha": HEAD}], "tree": {"sha": TREE}}
    pull = {"state": "open", "merged": False, "merge_commit_sha": "e" * 40,
            "head": {"sha": HEAD, "repo": {"full_name": m.ISOLATED_REPO}},
            "base": {"ref": "delivery-base", "repo": {"full_name": m.ISOLATED_REPO}}}

    def api(token, path):
        if path.startswith("/git/commits/"):
            return commit
        if path == "/branches/delivery-base":
            return {"commit": {"sha": MERGE}}
        raise AssertionError(path)

    with patch.object(m, "api", side_effect=api), \
            patch.object(m, "all_pages", return_value=[pull]), \
            patch.object(m, "actions_receipt_reason", return_value=None):
        assert m.isolated_publish_evidence("token", data) is True
        # A delivered PR can be closed for record cleanup; once Preview is the
        # exact tested candidate the closed PR is still valid integration
        # evidence (it was integrated by the coordinator's direct push).
        pull["state"] = "closed"
        pull["merged"] = False
        pull["merge_commit_sha"] = None
        assert m.isolated_publish_evidence("token", data) is True
        pull["state"] = "open"

    child = "e" * 40

    def later_preview(token, path):
        if path.startswith("/git/commits/"):
            return commit
        if path == "/branches/delivery-base":
            return {"commit": {"sha": child}}
        if path == "/compare/" + child + "..." + MERGE:
            return {"total_commits": 0, "commits": []}
        raise AssertionError(path)

    with patch.object(m, "api", side_effect=later_preview), \
            patch.object(m, "all_pages", return_value=[pull]), \
            patch.object(m, "actions_receipt_reason", return_value=None):
        assert m.isolated_publish_evidence("token", data) is True
        assert data["candidate_sha"] == MERGE

    def other_preview(token, path):
        if path.startswith("/git/commits/"):
            return commit
        if path == "/branches/delivery-base":
            return {"commit": {"sha": "f" * 40}}
        if path == "/compare/" + ("f" * 40) + "..." + MERGE:
            return {"total_commits": 2, "commits": [{"sha": MERGE}, {"sha": "b" * 40}]}
        raise AssertionError(path)

    with patch.object(m, "api", side_effect=other_preview), \
            patch.object(m, "all_pages", return_value=[pull]), \
            patch.object(m, "actions_receipt_reason", return_value=None):
        assert m.isolated_publish_evidence("token", data) is False

    def missing_base(token, path):
        if path.startswith("/git/commits/"):
            return commit
        if path == "/branches/delivery-base":
            return {"commit": {"sha": child}}
        if path == "/compare/" + child + "..." + MERGE:
            return {"total_commits": 0}
        raise AssertionError(path)

    with patch.object(m, "api", side_effect=missing_base), \
            patch.object(m, "all_pages", return_value=[pull]), \
            patch.object(m, "actions_receipt_reason", return_value=None):
        assert m.isolated_publish_evidence("token", data) is False

    def compare_down(token, path):
        if path.startswith("/git/commits/"):
            return commit
        if path == "/branches/delivery-base":
            return {"commit": {"sha": child}}
        if path.startswith("/compare/"):
            raise OSError("compare unavailable")
        raise AssertionError(path)

    with patch.object(m, "api", side_effect=compare_down), \
            patch.object(m, "all_pages", return_value=[pull]), \
            patch.object(m, "actions_receipt_reason", return_value=None):
        assert m.isolated_publish_evidence("token", data) is False


def test_publisher_isolated_acceptance_skips_the_production_receipt(monkeypatch):
    _enable(monkeypatch)
    data = {"schema": 1, "candidate_sha": MERGE, "expected_main_sha": BASE, "version": "0.8.0",
            "test_head": HEAD, "test_base": BASE, "tested_merge": MERGE, "tree": TREE}
    issue = {"title": f"[BASE-ACCEPTANCE {MERGE}]", "state": "open", "number": 40,
             "author_association": None, "user": {"login": "layho"},
             "body": publish.MARKER + __import__("json").dumps(data)}
    issue["pull_request"] = None
    assert publish.parse(issue) == data
    monkeypatch.delenv("MACCI_ISOLATED_REPO", raising=False)
    assert publish.parse(issue) is None
    _enable(monkeypatch)
    with patch.object(publish.m, "api", return_value=issue), \
            patch.object(publish, "local_receipt", side_effect=AssertionError("production receipt")):
        assert publish.accepted("token", 40) == data
    monkeypatch.setenv("MACCI_FORGE_API", m.ISOLATED_ORIGIN)
    assert publish._close_state("completed") == {"state": "closed"}
    monkeypatch.delenv("MACCI_FORGE_API", raising=False)
    monkeypatch.delenv("MACCI_ISOLATED_REPO", raising=False)
    assert publish._close_state("not_planned") == {"state": "closed", "state_reason": "not_planned"}


def test_foundation_acceptance_requires_the_deployment_receipt(monkeypatch):
    monkeypatch.setenv("MACCI_FORGE_API", m.ISOLATED_ORIGIN)
    monkeypatch.setenv("MACCI_ISOLATED_REPO", m.FOUNDATION_REPO)
    monkeypatch.delenv("MACCI_ISOLATED_PREVIEW", raising=False)
    monkeypatch.delenv("MACCI_ISOLATED_MAIN", raising=False)
    data = {"schema": 1, "candidate_sha": MERGE, "expected_main_sha": BASE, "version": "0.8.0",
            "test_head": HEAD, "test_base": BASE, "tested_merge": MERGE, "tree": TREE}
    issue = {"title": f"[BASE-ACCEPTANCE {MERGE}]", "state": "open", "number": 40,
             "author_association": None, "user": {"login": "layho"},
             "body": publish.MARKER + __import__("json").dumps(data), "pull_request": None}
    assert publish.parse(issue) == data
    with patch.object(publish.m, "api", return_value=issue), \
            patch.object(publish, "local_receipt", return_value=False) as receipt:
        assert publish.accepted("token", 40) is None
    receipt.assert_called_once_with(MERGE, 40)
    _enable(monkeypatch)
    with patch.object(publish.m, "api", return_value=issue), \
            patch.object(publish, "local_receipt", side_effect=AssertionError("production receipt")):
        assert publish.accepted("token", 40) == data


def test_foundation_token_does_not_fall_back_to_github(monkeypatch, tmp_path):
    monkeypatch.setenv("MACCI_FORGE_API", m.ISOLATED_ORIGIN)
    monkeypatch.setenv("MACCI_ISOLATED_REPO", m.FOUNDATION_REPO)
    monkeypatch.delenv("MACCI_ISOLATED_PREVIEW", raising=False)
    monkeypatch.delenv("MACCI_ISOLATED_MAIN", raising=False)
    gitea = tmp_path / "gitea-token"
    gitea.write_text("gitea-token-value-0123456789\n")
    gitea.chmod(0o600)
    github = tmp_path / "github-token"
    github.write_text("github-token-value-0123456789\n")
    github.chmod(0o600)
    monkeypatch.setattr(m, "GITEA_TOKEN", gitea)
    monkeypatch.setattr(m, "ROOT", tmp_path)
    monkeypatch.setattr(m, "shared_token_path", lambda: (_ for _ in ()).throw(AssertionError("github credential")))
    assert m.read_token() == "gitea-token-value-0123456789"
    gitea.unlink()
    with pytest.raises(OSError):
        m.read_token()
    monkeypatch.delenv("MACCI_ISOLATED_REPO", raising=False)
    with pytest.raises(ValueError):
        m.read_token()
    with pytest.raises(ValueError):
        m.api("token", "/pulls/1")


def test_gitea_preview_contains_uses_compare_ancestry_shape(monkeypatch):
    _enable(monkeypatch, preview="delivery-base")
    paths = []

    def api(token, path):
        paths.append(path)
        if path == "/branches/delivery-base":
            return {"commit": {"sha": BASE}}
        if path == f"/compare/{BASE}...{HEAD}":
            return {"total_commits": 0, "commits": []}
        raise AssertionError(path)

    with patch.object(m, "api", side_effect=api):
        assert m._preview_contains("token", HEAD) is True
    assert paths == ["/branches/delivery-base", f"/compare/{BASE}...{HEAD}"]

    def unrelated(token, path):
        if path == "/branches/delivery-base":
            return {"commit": {"sha": BASE}}
        if path == f"/compare/{BASE}...{HEAD}":
            return {"total_commits": 2, "commits": [{"sha": HEAD}, {"sha": "c" * 40}]}
        raise AssertionError(path)

    with patch.object(m, "api", side_effect=unrelated):
        assert m._preview_contains("token", HEAD) is False

    def incomplete(token, path):
        if path == "/branches/delivery-base":
            return {"commit": {"sha": BASE}}
        if path == f"/compare/{BASE}...{HEAD}":
            return {"total_commits": 0}
        raise AssertionError(path)

    with patch.object(m, "api", side_effect=incomplete):
        assert m._preview_contains("token", HEAD) is False


def test_integrated_gitea_pr_is_not_authorized_as_a_new_candidate(monkeypatch):
    _enable(monkeypatch, preview="delivery-base")
    repo = m.ISOLATED_REPO
    pull = {"state": "open", "draft": False, "mergeable": True,
            "user": {"login": m.OWNER}, "number": 14,
            "base": {"ref": "delivery-base", "sha": BASE, "repo": {"full_name": repo}},
            "head": {"sha": HEAD, "repo": {"full_name": repo}}}

    def api(token, path):
        if path == "/pulls/14":
            return pull
        if path == "/branches/delivery-base":
            return {"commit": {"sha": BASE}}
        if path == f"/compare/{BASE}...{HEAD}":
            return {"total_commits": 0, "commits": []}
        raise AssertionError(path)

    with patch.object(m, "api", side_effect=api), \
            patch.object(m, "_isolated_merge", side_effect=AssertionError("already integrated")), \
            patch.object(m, "gate_block", return_value=None) as blocked:
        assert m._isolated_authorization("token", 14) is None
    blocked.assert_called_once_with(14, "head_already_in_preview")


def test_switch_helper_names_the_foundation_binding():
    import importlib.util
    path = Path(__file__).resolve().parents[2] / "scripts" / "forge_switch.py"
    spec = importlib.util.spec_from_file_location("forge_switch_commands", path)
    switch = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(switch)
    assert switch.ACTIVATE_ENV == {
        "MACCI_FORGE_API": m.ISOLATED_ORIGIN,
        "MACCI_ISOLATED_REPO": m.FOUNDATION_REPO,
    }
    assert switch.CREDENTIAL == "~/.config/v080-gitea/token"
    assert "MACCI_ISOLATED_PREVIEW" not in switch.ACTIVATE_ENV
